"""Run resumable Spider benchmark evaluations."""

import argparse
import csv
import json
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Make project modules importable when this file is run as a script.
sys.path.insert(0, str(ROOT))

from config import settings
from services.agent_service import USE_VERIFIED_QUERIES, _complete, _generate_sql, _sql_from_response, _token_usage
from services.db_service import extract_schema
from services.graph.graph_build import build_graph
from services.graph.graph_query import get_subgraph, save_verified_query
from services.graph.graph_client import run_cypher_http

TRAIN_FILE = ROOT / "data" / "spider_databases" / "train_spider.json"
RESULTS_DIR = Path(__file__).parent / "results"
VQ_SUFFIX = "VQs" if USE_VERIFIED_QUERIES else "noVQs"
JSON_FILE = RESULTS_DIR / f"benchmarks-{VQ_SUFFIX}.json"
CSV_FILE = RESULTS_DIR / f"benchmarks-{VQ_SUFFIX}.csv"
TEST_B_TRACE_FILE = RESULTS_DIR / f"test_b_traces-{VQ_SUFFIX}.json"
TEST_C_TRACE_FILE = RESULTS_DIR / f"test_c_traces-{VQ_SUFFIX}.json"
SCORING_VERSION = 2
TEST_C_VERSION = 12
FIELDS = [
    "testmode", "status", "queryid", "db_id", "query", "question",
    "question_toks_length", "query_toks_length", "latency_ms",
    "prompt_tokens", "completion_tokens", "total_tokens", "accuracy", "anchor_k",
    "generated_sql", "graph_tables_count", "test_c_version", "scoring_version", "error",
]


def _key(row):
    """Identify results by mode, query, and Test C anchor count."""
    anchor_k = str(row["anchor_k"]) if row.get("testmode") == "test_c" and row.get("anchor_k") else None
    return row.get("testmode"), str(row.get("queryid")), anchor_k


def _load_results():
    # Merge CSV and JSON so a partial write to either file can be resumed.
    rows = {}
    if CSV_FILE.exists():
        with CSV_FILE.open(newline="") as file:
            rows.update((_key(row), row) for row in csv.DictReader(file))
    if JSON_FILE.exists():
        try:
            rows.update((_key(row), row) for row in json.loads(JSON_FILE.read_text()))
        except (json.JSONDecodeError, TypeError):
            pass
    return list(rows.values())


def _save_results(rows):
    """Rewrite both result files from the current set of benchmark rows."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    JSON_FILE.write_text(json.dumps(rows, indent=2))
    with CSV_FILE.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        # Flatten multiline text so each benchmark result stays on one CSV line.
        writer.writerows({
            key: value.replace("\r", " ").replace("\n", " ") if isinstance(value, str) else value
            for key, value in row.items()
        } for row in rows)


def _save_trace(path, trace):
    """Save one trace per query, replacing an earlier attempt."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    traces = json.loads(path.read_text()) if path.exists() and path.stat().st_size else []
    traces = [row for row in traces if (row["queryid"], row.get("anchor_k")) != (trace["queryid"], trace.get("anchor_k"))]
    traces.append(trace)
    path.write_text(json.dumps(traces, indent=2, default=str))


def flush_memory(db_name):
    """Clear saved query memory for one benchmark graph."""
    run_cypher_http(
        "MATCH (q:VerifiedQuery {db_name: $db_name}) DETACH DELETE q",
        {"db_name": db_name},
    )


def _source_database(db_id):
    """Find the Spider source DB, or a selected/test DB copy as fallback."""
    candidates = [
        settings.data_dir / "spider_databases" / "database" / db_id / f"{db_id}.sqlite",
        settings.data_dir / f"{db_id}.sqlite",
        settings.data_dir / "spider_databases" / "test_database" / db_id / f"{db_id}.sqlite",
    ]
    if source := next((path for path in candidates if path.is_file()), None):
        return source
    raise FileNotFoundError(f"Spider database not found for {db_id}")


def _working_database(db_id, copied):
    """Copy each database once per run into an isolated benchmark working folder."""
    if db_id not in copied:
        destination = settings.data_dir / "working" / "benchmarks" / f"{db_id}.sqlite"
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_source_database(db_id), destination)
        copied.add(db_id)
    return settings.data_dir / "working" / "benchmarks" / f"{db_id}.sqlite"


def _schema(db_path):
    """Read user-created DDL from SQLite; no separate schema.sql is needed."""
    with sqlite3.connect(db_path) as connection:
        statements = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type IN ('table', 'index', 'view', 'trigger') "
            "AND name NOT LIKE 'sqlite_%' AND sql IS NOT NULL ORDER BY type, name"
        ).fetchall()
    return "\n\n".join(statement[0] for statement in statements)


def _missing_database_row(query_id, example, error, testmode):
    """Record a skipped query when its source SQLite database is unavailable."""
    return {
        "testmode": testmode, "status": "missing_database", "queryid": query_id,
        "db_id": example["db_id"], "query": example["query"],
        "question": example["question"],
        "question_toks_length": len(example.get("question_toks") or []),
        "query_toks_length": len(example.get("query_toks") or []),
        "latency_ms": None, "prompt_tokens": None, "completion_tokens": None,
        "total_tokens": None, "accuracy": None, "generated_sql": "", "error": str(error),
    }


def _execute(db_path, sql, tables_read=None):
    """Run one SQL statement and return its rows for result comparison."""
    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA query_only = ON")
        if tables_read is not None:
            def record_read(action, table, column, database, source):
                if action == sqlite3.SQLITE_READ and database == "main":
                    tables_read.add(table)
                return sqlite3.SQLITE_OK

            connection.set_authorizer(record_read)
        return connection.execute(sql).fetchall()


def _count_tie_rows(db_path, gold_sql):
    """Return every row tied for the best COUNT(*) group in a LIMIT 1 gold query."""
    match = re.match(
        r"\s*SELECT\s+(?P<columns>.+?)\s+FROM\s+(?P<source>.+?)\s+"
        r"GROUP\s+BY\s+(?P<group>.+?)\s+ORDER\s+BY\s+COUNT\s*\(\s*\*\s*\)\s*"
        r"(?P<direction>ASC|DESC)?\s+LIMIT\s+1\s*;?\s*$",
        gold_sql, re.I | re.S,
    )
    if not match:
        return None

    columns, source, group = (match.group(name).strip() for name in ("columns", "source", "group"))
    best = "MAX" if (match.group("direction") or "").upper() == "DESC" else "MIN"
    sql = (
        f"SELECT {columns} FROM {source} GROUP BY {group} "
        f"HAVING COUNT(*) = (SELECT {best}(n) FROM "
        f"(SELECT COUNT(*) AS n FROM {source} GROUP BY {group}))"
    )
    try:
        return set(_execute(db_path, sql))
    except sqlite3.Error:
        return None


def _execution_accuracy(db_path, predicted, expected, gold_sql):
    """Score exact rows, allowing all equally best COUNT(*) rows for LIMIT 1 gold."""
    predicted, expected = set(predicted), set(expected)
    if predicted == expected:
        return 1.0
    tied_rows = _count_tie_rows(db_path, gold_sql)
    if tied_rows is not None and expected and expected.issubset(tied_rows):
        return float(predicted == tied_rows)
    return 0.0


def test_a(query_id, example, db_path):
    """Use the raw SQLite schema to generate and evaluate one SQL query."""
    # Count tokens reported by the model for all calls made by Test A.
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    started = time.perf_counter()
    # Test A uses the complete schema as context and makes no graph queries.
    generated_sql = _generate_sql(example["question"], _schema(db_path), "qa", usage=usage)
    error = ""
    # A SQL execution error makes this prediction incorrect, but still records the run.
    try:
        predicted = set(_execute(db_path, generated_sql))
    except sqlite3.Error as exc:
        predicted, error = set(), str(exc)
    latency_ms = round((time.perf_counter() - started) * 1000, 2)

    # Spider execution accuracy compares unordered result sets.
    try:
        expected = set(_execute(db_path, example["query"]))
        accuracy = 0.0 if error else _execution_accuracy(db_path, predicted, expected, example["query"])
    except sqlite3.Error as exc:
        accuracy, error = 0.0, error or f"Gold SQL failed: {exc}"

    return {
        "testmode": "test_a", "status": "completed", "queryid": query_id,
        "db_id": example["db_id"],
        "query": example["query"], "question": example["question"],
        "question_toks_length": len(example.get("question_toks") or []),
        "query_toks_length": len(example.get("query_toks") or []),
        "latency_ms": latency_ms, **usage, "accuracy": accuracy,
        "generated_sql": generated_sql, "error": error,
    }


def test_b(query_id, example, db_path):
    """Let the model inspect SQLite with up to three SQL tool calls, then score its SQL."""
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    started = time.perf_counter()
    trace = {
        "queryid": query_id, "db_id": example["db_id"],
        "question": example["question"], "events": [],
    }
    messages = [
        {"role": "system", "content": (
            "Answer the database question by inspecting SQLite with query_sqlite. "
            "Use no more than three inspection calls. Then return one executable, "
            "read-only SQLite query starting with SELECT or WITH."
        )},
        {"role": "user", "content": example["question"]},
    ]
    tools = [{"type": "function", "function": {
        "name": "query_sqlite",
        "description": "Run a read-only SELECT query against the SQLite database.",
        "parameters": {
            "type": "object",
            "properties": {"sql": {"type": "string", "description": "A SQLite SELECT query."}},
            "required": ["sql"],
            "additionalProperties": False,
        },
    }}]
    generated_sql = None

    # Require one inspection first, then let the model inspect or produce final SQL.
    for call_number in range(3):
        response = _complete(
            messages=messages,
            tools=tools,
            tool_choice="required" if call_number == 0 else "auto",
        )
        if response.usage:
            usage["prompt_tokens"] += response.usage.prompt_tokens
            usage["completion_tokens"] += response.usage.completion_tokens
            usage["total_tokens"] += response.usage.total_tokens

        message = response.choices[0].message
        if not message.tool_calls:
            try:
                generated_sql = _sql_from_response(message.content, "qa")
            except ValueError:
                # If the model explained its findings instead, request SQL explicitly below.
                messages.append({"role": "assistant", "content": message.content or ""})
            break

        assistant_tool_calls = []
        for call in message.tool_calls:
            serialized_call = {
                "id": call.id, "type": "function",
                "function": {"name": call.function.name, "arguments": call.function.arguments},
            }
            if getattr(call, "extra_content", None):
                serialized_call["extra_content"] = call.extra_content
            assistant_tool_calls.append(serialized_call)
        messages.append({
            "role": "assistant", "content": message.content,
            "tool_calls": assistant_tool_calls,
        })
        for tool_call in message.tool_calls:
            sql = ""
            try:
                sql = json.loads(tool_call.function.arguments)["sql"]
                if not sql.lstrip().upper().startswith("SELECT"):
                    raise ValueError("Only SELECT queries are allowed for inspection")
                result = _execute(db_path, sql)[:20]
                trace["events"].append({
                    "type": "tool_result", "sql": sql, "result": result,
                })
            except (ValueError, KeyError, sqlite3.Error) as error:
                result = {"error": str(error)}
                trace["events"].append({
                    "type": "tool_error", "sql": sql or tool_call.function.arguments,
                    "error": str(error),
                })
            messages.append({
                "role": "tool", "tool_call_id": tool_call.id,
                "content": json.dumps(result, default=str),
            })

    # If the third call was still an inspection, request the final SQL without tools.
    if generated_sql is None:
        messages.append({"role": "system", "content": "Return one read-only SQLite query starting with SELECT or WITH."})
        response = _complete(messages)
        if response.usage:
            usage["prompt_tokens"] += response.usage.prompt_tokens
            usage["completion_tokens"] += response.usage.completion_tokens
            usage["total_tokens"] += response.usage.total_tokens
        for _ in range(3):
            try:
                generated_sql = _sql_from_response(response.choices[0].message.content, "qa")
                break
            except ValueError:
                messages.extend([
                    {"role": "assistant", "content": response.choices[0].message.content or ""},
                    {"role": "user", "content": "Return only one executable SQLite query starting with SELECT or WITH. No explanation."},
                ])
                response = _complete(messages)
                if response.usage:
                    usage["prompt_tokens"] += response.usage.prompt_tokens
                    usage["completion_tokens"] += response.usage.completion_tokens
                    usage["total_tokens"] += response.usage.total_tokens
        else:
            raise ValueError("The model did not return a read-only SQLite query")

    error = ""
    try:
        predicted = set(_execute(db_path, generated_sql))
    except sqlite3.Error as exc:
        predicted, error = set(), str(exc)
    latency_ms = round((time.perf_counter() - started) * 1000, 2)

    try:
        expected = set(_execute(db_path, example["query"]))
        accuracy = 0.0 if error else _execution_accuracy(db_path, predicted, expected, example["query"])
    except sqlite3.Error as exc:
        accuracy, error = 0.0, error or f"Gold SQL failed: {exc}"

    trace["events"].append({"type": "final_sql", "sql": generated_sql})
    trace["accuracy"] = accuracy
    _save_trace(TEST_B_TRACE_FILE, trace)

    return {
        "testmode": "test_b", "status": "completed", "queryid": query_id,
        "db_id": example["db_id"], "query": example["query"],
        "question": example["question"],
        "question_toks_length": len(example.get("question_toks") or []),
        "query_toks_length": len(example.get("query_toks") or []),
        "latency_ms": latency_ms, **usage, "accuracy": accuracy,
        "generated_sql": generated_sql, "error": error,
    }


def test_c(query_id, example, db_path, anchor_k=2):
    """Generate from graph context and embed verified SQL saved as query memory."""
    started = time.perf_counter()
    usage = _token_usage()
    graph_name = f"benchmark_{db_path.stem}"
    trace = {"queryid": query_id, "anchor_k": anchor_k, "db_id": example["db_id"], "question": example["question"], "events": []}
    flow = []
    try:
        phase_started = time.perf_counter()
        subgraph = get_subgraph(graph_name, example["question"], USE_VERIFIED_QUERIES, anchor_k)
        flow.append({"step": "graph_retrieval", "duration_ms": round((time.perf_counter() - phase_started) * 1000, 2)})
        trace["tables"] = [table["name"] for table in subgraph["tables"]]
        trace["anchor_tables"] = subgraph["anchor_tables"]
        trace["anchor_details"] = subgraph["anchor_details"]
        trace["anchor_expansion_words"] = subgraph["anchor_expansion_words"]
        trace["bridge_tables"] = subgraph["bridge_tables"]
        trace["join_paths"] = subgraph["join_paths"]
        phase_started = time.perf_counter()
        sql = _generate_sql(
            example["question"], subgraph["prompt_context_str"], "qa", usage=usage, trace=trace
        )
        flow.append({"step": "generate_sql", "duration_ms": round((time.perf_counter() - phase_started) * 1000, 2)})
    except Exception as exc:
        trace["events"].append({"type": "generation_error", "error": str(exc)})
        trace["telemetry"] = {
            "question": example["question"], "flow": flow,
            "total_latency_ms": round((time.perf_counter() - started) * 1000, 2),
            **usage,
        }
        _save_trace(TEST_C_TRACE_FILE, trace)
        raise
    trace["events"].append({"type": "generated_sql", "sql": sql})
    error = ""
    phase_started = time.perf_counter()
    try:
        predicted_rows = _execute(db_path, sql)
        predicted = set(predicted_rows)
        trace["events"].append({"type": "execution_result", "row_count": len(predicted_rows), "rows": predicted_rows[:100]})
        flow.append({"step": "execute_sql", "status": "completed", "duration_ms": round((time.perf_counter() - phase_started) * 1000, 2)})
    except sqlite3.Error as exc:
        predicted, error = set(), str(exc)
        trace["events"].append({"type": "execution_error", "error": error})
        flow.append({"step": "execute_sql", "status": "failed", "duration_ms": round((time.perf_counter() - phase_started) * 1000, 2)})
    phase_started = time.perf_counter()
    gold_tables = set()
    try:
        expected_rows = _execute(db_path, example["query"], gold_tables)
        expected = set(expected_rows)
        accuracy = 0.0 if error else _execution_accuracy(db_path, predicted, expected, example["query"])
    except sqlite3.Error as exc:
        accuracy, error = 0.0, error or f"Gold SQL failed: {exc}"
        expected_rows = []
    flow.append({"step": "score_result", "duration_ms": round((time.perf_counter() - phase_started) * 1000, 2)})
    trace["gold_sql"] = example["query"]
    trace["expected_rows"] = expected_rows[:100]
    trace["accuracy"] = accuracy
    retrieved_tables = {table.lower() for table in trace.get("tables", [])}
    gold_tables = {table.lower() for table in gold_tables}
    table_coverage = {
        "gold_tables": sorted(gold_tables),
        "retrieved_tables": sorted(retrieved_tables),
        "missing_gold_tables": sorted(gold_tables - retrieved_tables),
        "extra_retrieved_tables": sorted(retrieved_tables - gold_tables),
        "recall": len(gold_tables & retrieved_tables) / len(gold_tables) if gold_tables else 1.0,
    }
    trace["table_coverage"] = table_coverage
    if accuracy and USE_VERIFIED_QUERIES:
        phase_started = time.perf_counter()
        save_verified_query(graph_name, example["question"], sql)
        flow.append({"step": "save_verified_query", "duration_ms": round((time.perf_counter() - phase_started) * 1000, 2)})

    trace["telemetry"] = {
        "database": graph_name,
        "question": example["question"],
        "flow": flow,
        "retrieval": {
            "mode": subgraph["retrieval_mode"],
            "schema_table_count": subgraph["schema_table_count"],
            "context_table_count": len(subgraph["tables"]),
            "anchor_tables": subgraph["anchor_tables"],
            "anchor_details": subgraph["anchor_details"],
            "anchor_expansion_words": subgraph["anchor_expansion_words"],
            "bridge_tables": subgraph["bridge_tables"],
            "join_paths": subgraph["join_paths"],
            "verified_query_count": len(subgraph["verified_queries"]),
            "context_char_count": len(subgraph["prompt_context_str"]),
        },
        "table_coverage": table_coverage,
        "sql_prompt_messages": trace.get("prompt", []),
        "generated_sql": sql,
        "returned_row_count": len(predicted),
        "retry_count": 0,
        "accuracy": accuracy,
        "llm_model": settings.llm_model,
        "total_latency_ms": round((time.perf_counter() - started) * 1000, 2),
        **usage,
    }
    _save_trace(TEST_C_TRACE_FILE, trace)

    return {
        "testmode": "test_c", "status": "completed", "queryid": query_id, "anchor_k": anchor_k,
        "db_id": example["db_id"], "query": example["query"],
        "question": example["question"],
        "question_toks_length": len(example.get("question_toks") or []),
        "query_toks_length": len(example.get("query_toks") or []),
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        **usage, "accuracy": accuracy,
        "generated_sql": sql, "error": error,
    }


def evaluate(n, testmode="test_a", anchor_k=2):
    """Run a benchmark mode over the first n Spider examples, resuming saved rows."""
    # Existing results are retained, and completed query IDs count toward n.
    examples = json.loads(TRAIN_FILE.read_text())
    rows = _load_results()
    completed = {
        _key(row) for row in rows
        if row.get("status") == "completed"
        and str(row.get("scoring_version")) == str(SCORING_VERSION)
        and (testmode != "test_c" or (
            str(row.get("test_c_version")) == str(TEST_C_VERSION)
            and str(row.get("anchor_k")) == str(anchor_k)
            and row.get("graph_tables_count")
        ))
    }
    copied = set()
    graph_table_counts = {}
    memory_flushed = set()
    run_test = {"test_a": test_a, "test_b": test_b, "test_c": test_c}[testmode]

    for query_id, example in enumerate(examples):
        # Limit by dataset position, so skipped results do not extend the run.
        if query_id >= n:
            break
        key = (testmode, str(query_id), str(anchor_k) if testmode == "test_c" else None)
        if key in completed:
            print(f"skip query {query_id}")
            continue

        try:
            working_db = _working_database(example["db_id"], copied)
        except FileNotFoundError as error:
            row = _missing_database_row(query_id, example, error, testmode)
            print(f"{example['db_id']} query {query_id}: skipped (missing SQLite)")
        else:
            try:
                if testmode == "test_c" and example["db_id"] not in memory_flushed:
                    flush_memory(f"benchmark_{example['db_id']}")
                    memory_flushed.add(example["db_id"])
                if testmode == "test_c" and example["db_id"] not in graph_table_counts:
                    graph_name = f"benchmark_{example['db_id']}"
                    graph = build_graph(graph_name, extract_schema(working_db))
                    if not graph["tables_count"]:
                        raise RuntimeError(f"No tables found while building graph for {example['db_id']}")
                    graph_table_counts[example["db_id"]] = graph["tables_count"]
                row = test_c(query_id, example, working_db, anchor_k) if testmode == "test_c" else run_test(query_id, example, working_db)
            except Exception as error:
                if testmode != "test_c":
                    raise
                row = {
                    "testmode": testmode, "status": "error", "queryid": query_id, "anchor_k": anchor_k,
                    "db_id": example["db_id"], "query": example["query"],
                    "question": example["question"],
                    "question_toks_length": len(example.get("question_toks") or []),
                    "query_toks_length": len(example.get("query_toks") or []),
                    "latency_ms": None, "prompt_tokens": None, "completion_tokens": None,
                    "total_tokens": None, "accuracy": 0.0,
                    "generated_sql": getattr(error, "generated_sql", ""), "error": str(error),
                }
        if testmode == "test_c":
            row["graph_tables_count"] = graph_table_counts.get(example["db_id"])
            row["test_c_version"] = TEST_C_VERSION
            row["anchor_k"] = anchor_k

        # Replace any earlier missing marker if the row is retried after data is added.
        row["scoring_version"] = SCORING_VERSION
        rows = [saved for saved in rows if _key(saved) != key]
        rows.append(row)
        completed.add(key)
        _save_results(rows)
        if row["status"] == "completed":
            print(f"{example['db_id']} query {query_id}: accuracy={row['accuracy']}")

    return rows


def main():
    """Parse the requested number of Spider queries and run the selected benchmark."""
    parser = argparse.ArgumentParser(description="Run a Spider benchmark mode")
    parser.add_argument("--n", type=int, required=True, help="number of initial train_spider queries to process")
    parser.add_argument("--testmode", choices=("test_a", "test_b", "test_c"), default="test_a")
    parser.add_argument("--anchor-k", type=int, choices=(2, 3), default=2, help="Test C base anchor count")
    args = parser.parse_args()
    evaluate(args.n, args.testmode, args.anchor_k)


if __name__ == "__main__":
    main()
