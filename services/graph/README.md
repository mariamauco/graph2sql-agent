# Graph Service

This package builds and queries the Neo4j schema graph through focused modules.

## Modules

```text
graph_client.py   Neo4j HTTP Query API v2 requests, response handling, and graph elements
graph_build.py    Database, table, column, relationship, and index setup
graph_query.py    Hybrid search, shortest paths, context, and query memory
graph_embeddings.py Embedding text, API calls, hashes, and vector-index names
```

Callers should import the focused graph functions:

```python
from services.graph.graph_build import build_graph
from services.graph.graph_query import get_subgraph
```

## Setup Flow

SQLite metadata from `db_service.extract_schema()` is passed to:

```text
metadata
   |
   v
build_graph()
   |
   +--> Database node
   +--> Table nodes and aliases
   +--> Column nodes and safe sample values
   +--> FOREIGN_KEY and REFERENCES_TABLE edges
   +--> schema_index full-text index
   +--> table, column, and VerifiedQuery embeddings
   +--> dimension-specific cosine vector indexes
```

The builder uses Cypher `MERGE`, so running setup repeatedly updates existing
nodes and relationships instead of duplicating them.

Embedding source text uses table names, optional table descriptions, column
names and types, and safe low-cardinality sample values. The SQLite extractor
does not currently provide table descriptions, so that part is empty unless a
caller supplies `description` or `ddl_summary`. Verified-query text combines
the question and successful SQL. Embeddings and source-text hashes are stored
on the nodes; setup backfills missing or changed vectors and reuses unchanged
ones. The model is fixed to `text-embedding-3-small`. `EMBEDDING_API_KEY`,
`EMBEDDING_BASE_URL`, and `EMBEDDING_DIMENSIONS` configure the endpoint and
vector size. Neo4j 2026.11
is required for the Cypher 25 filtered vector searches used here.

The graph contains:

```text
(Database)-[:HAS_TABLE]->(Table)
(Table)-[:HAS_COLUMN]->(Column)
(Column)-[:FOREIGN_KEY]->(Column)
(Table)-[:REFERENCES_TABLE]->(Table)
(Table)-[:SEMANTIC_JOIN]->(Table)
```

Table and column aliases are generated from identifier words and the shared
`services/aliases_map.py` abbreviation dictionary. Safe low-cardinality text
values are stored as `Column.sample_values`; sensitive columns are excluded.
Date-like columns also store a compact `date_format` hint inferred from up to
20 non-null values. Date hints are included in the LLM context only for
date-related questions and are refreshed with the schema graph.

## Query Flow

`get_subgraph(db_name, prompt, use_verified_queries=True, anchor_k=2)` performs
these steps:

1. Counts the database's tables and retrieves candidates from table and column cosine vector indexes and full-text search.
2. Fuses each source by reciprocal rank, maps column matches to their tables, and keeps the top two anchors by default. Questions containing multi-concept connectors such as `from`, `and`, or `between` can add up to three more when those candidates appear in multiple retrieval sources.
3. Records each anchor's fusion rank, source ranks, source scores, and selection reason.
4. Runs `allShortestPaths` only when there are at least two anchors, and only between those anchors. Path tables become bridges.
5. Includes all columns for anchors and only join-key columns for bridges.
6. Retrieves up to two same-database verified queries by vector similarity when query memory is enabled.
7. Formats the retrieved tables, joins, and verified queries as `prompt_context_str`.

Neo4j discovers the schema route. SQLite performs the actual row join later
when the generated SQL executes.

The returned shape is:

```python
{
    "tables": [...],
    "retrieval_mode": "hybrid_vector_fulltext",
    "schema_table_count": 24,
    "anchor_tables": [...],
    "bridge_tables": [...],
    "join_paths": [...],
    "verified_queries": [...],
    "prompt_context_str": "...",
}
```

The QA response telemetry records each flow step and its duration, the user
question and prompts sent for SQL generation, repair, and answer synthesis,
retrieval mode and table counts, anchor and bridge tables, join paths,
anchor selection evidence, verified-query count, context size, generated SQL,
returned row count, retries, and token usage.

## Query Memory

After a successful SQL execution, `save_verified_query()` stores the prompt and
SQL as an embedded `VerifiedQuery` node. Graph setup backfills embeddings for
existing query-memory nodes and removes legacy `TOUCHES` relationships. Future
subgraph requests retrieve up to two semantically similar queries from the
same database as few-shot examples.

`add_semantic_join()` stores a user-confirmed relationship when SQLite does
not contain the relevant foreign key. That edge is then available to future
shortest-path searches.

## Schema Refresh

After a schema edit, `refresh_graph_from_db(db_name, db_path)` reads metadata from
the working SQLite copy and passes it to `build_graph()`. The builder removes
stale column and table nodes and recreates the schema foreign-key relationships
before upserting the current schema. Semantic joins between tables that still
exist and verified-query memory are preserved.

Edit proposals are prepared by `run_edit_flow()` and do not mutate either
store. `apply_edit()` runs only after confirmation. Accepted SQL edits refresh
schema metadata, row counts, safe samples, and changed embeddings from the
working copy; semantic-join proposals call `add_semantic_join()` directly.

One pending proposal is held in process memory. It is lost if the agent restarts.

```text
User edit request
    |
    v
Hybrid vector/full-text search and anchor table selection
    |
    v
allShortestPaths + table/column context (types, PKs, FKs, samples)
    |
    v
LLM returns one SQL edit or semantic-join plan
    |
    v
Show proposal to user; do not mutate yet
    |
    v
User accepts proposal
    |
    +--> SQL DML/DDL runs on working SQLite copy
    |       |
    |       +--> ALTER/CREATE/DROP: re-extract schema and reconcile Neo4j
    |       +--> INSERT/UPDATE/DELETE: refresh row counts, samples, and changed embeddings
    |
    +--> semantic join: save SEMANTIC_JOIN
    |
    v
Return change summary, SQL/relationship, rows affected, and graph status
```

## HTTP Client

All Neo4j access goes through `graph_client.run_cypher_http()`:

```python
{
    "statement": "MATCH ... RETURN ...",
    "parameters": {"value": "..."},
}
```

Cypher values must be parameters, not string-interpolated user input. The
client uses `NEO4J_HTTP_URL`, `NEO4J_USER`, and `NEO4J_PASSWORD` from the
application configuration.

## Testing

Compile the package:

```bash
python3 -m py_compile services/graph/*.py
```

The graph modules can be tested without Neo4j by replacing
`graph_client.run_cypher_http` or the imported module helper with a mocked
function that returns representative rows. A live integration test requires
Neo4j to be running through Docker Compose.
