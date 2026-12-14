"""Neo4j graph retrieval and query-memory helpers."""

import hashlib
import re

from .graph_client import run_cypher_http
from .graph_embeddings import (
	embed_texts, embedding_properties, verified_query_embedding_text, vector_index_name,
)


def is_date_related_question(prompt):
	return bool(re.search(
		r"\b(date|time|day|month|year|recent|recently|latest|oldest|before|after|since|until|"
		r"january|february|march|april|may|june|july|august|september|october|november|december|"
		r"(?:19|20)\d{2})\b",
		prompt, re.I,
	))


def _search_query(prompt):
	# Keep stop words and Lucene punctuation out of the full-text query.
	stop_words = {"a", "an", "and", "are", "between", "by", "for", "from", "how", "is", "of", "the", "to", "what", "with"}
	words = [word for word in re.findall(r"[a-zA-Z0-9_]+", prompt.lower()) if word not in stop_words]
	return " OR ".join(f'"{word}"' for word in words) or "*"


def _join_paths(table_ids):
	# This traverses schema edges; SQLite performs the eventual row join.
	return run_cypher_http(
		"UNWIND $table_ids AS from_id UNWIND $table_ids AS to_id "
		"WITH from_id, to_id WHERE from_id < to_id "
		"MATCH (a:Table {id: from_id}), (b:Table {id: to_id}) "
		"MATCH p = allShortestPaths((a)-[:REFERENCES_TABLE|SEMANTIC_JOIN*]-(b)) "
		"UNWIND range(0, size(nodes(p)) - 2) AS i "
		"WITH p, relationships(p)[i] AS r, nodes(p)[i] AS from, nodes(p)[i + 1] AS to "
		"WHERE r.join_condition IS NOT NULL "
		"RETURN DISTINCT [table IN nodes(p) | table.id] AS path_table_ids, "
		"from.name AS from_table, to.name AS to_table, r.join_condition AS join_condition",
		{"table_ids": table_ids},
	)


def _vector_table_hits(vector, db_name, limit):
	return run_cypher_http(
		f"CYPHER 25 MATCH (t:Table) SEARCH t IN (VECTOR INDEX {vector_index_name('Table')} "
		"FOR $vector WHERE t.db_name = $db_name "
		"LIMIT $limit) SCORE AS score RETURN t.id AS id, score ORDER BY score DESC",
		{"vector": vector, "db_name": db_name, "limit": limit},
	)


def _vector_column_hits(vector, db_name, limit):
	return run_cypher_http(
		f"CYPHER 25 MATCH (c:Column) SEARCH c IN (VECTOR INDEX {vector_index_name('Column')} "
		"FOR $vector WHERE c.db_name = $db_name "
		"LIMIT $limit) SCORE AS score WITH c.table_name AS table_name, max(score) AS score "
		"MATCH (t:Table {db_name: $db_name, name: table_name}) "
		"RETURN t.id AS id, score ORDER BY score DESC",
		{"vector": vector, "db_name": db_name, "limit": limit},
	)


def _fulltext_table_hits(db_name, prompt, limit):
	return run_cypher_http(
		"CALL db.index.fulltext.queryNodes('schema_index', $query) YIELD node, score "
		"WHERE node.db_name = $db_name OPTIONAL MATCH (owner:Table)-[:HAS_COLUMN]->(node) "
		"WITH coalesce(owner, node) AS table, max(score) AS score "
		"WHERE table IS NOT NULL RETURN table.id AS id, score ORDER BY score DESC LIMIT $limit",
		{"query": _search_query(prompt), "db_name": db_name, "limit": limit},
	)


def _fused_anchors(*sources):
	anchors = {}
	for name, source in sources:
		seen = set()
		for rank, hit in enumerate(source, 1):
			table_id = hit["id"]
			anchor = anchors.setdefault(table_id, {"id": table_id, "score": 0, "sources": {}})
			if table_id not in seen:
				anchor["score"] += 1 / (60 + rank)
				anchor["sources"][name] = {"rank": rank, "score": hit.get("score")}
				seen.add(table_id)
	return sorted(anchors.values(), key=lambda anchor: (-anchor["score"], anchor["id"]))


def _table_context(table_ids, anchor_ids, paths):
	# Keep all anchor columns; bridge tables need only the columns used by joins.
	join_columns = {}
	for path in paths:
		for table_name, column_name in re.findall(r"([\w]+)\.([\w]+)", path["join_condition"]):
			join_columns.setdefault(table_name, set()).add(column_name)
	rows = run_cypher_http(
		"MATCH (t:Table) WHERE t.id IN $table_ids OPTIONAL MATCH (t)-[:HAS_COLUMN]->(c:Column) "
		"RETURN t.id AS id, t.name AS name, t.aliases AS aliases, t.row_count AS row_count, "
		"c.name AS column_name, c.data_type AS data_type, c.is_pk AS is_pk, "
		"c.is_nullable AS is_nullable, c.sample_values AS sample_values, "
		"c.date_format AS date_format ORDER BY t.name, c.name",
		{"table_ids": table_ids},
	)
	tables = {}
	for row in rows:
		table = tables.setdefault(row["id"], {
			"id": row["id"], "name": row["name"], "aliases": row.get("aliases", []),
			"row_count": row.get("row_count", 0), "columns": [], "foreign_keys": [],
		})
		if row.get("column_name") is not None:
			if row["id"] not in anchor_ids and row["column_name"] not in join_columns.get(row["name"], set()):
				continue
			table["columns"].append({
				"name": row["column_name"], "type": row.get("data_type", ""),
				"is_pk": row.get("is_pk", False), "is_nullable": row.get("is_nullable", True),
				"sample_values": row.get("sample_values", []),
				"date_format": row.get("date_format"),
			})
	foreign_keys = run_cypher_http(
		"MATCH (t:Table)-[:HAS_COLUMN]->(source:Column)-[:FOREIGN_KEY]->(target:Column) "
		"WHERE t.id IN $table_ids "
		"RETURN t.id AS table_id, source.name AS from_col, "
		"target.table_name AS ref_table, target.name AS to_col",
		{"table_ids": table_ids},
	)
	for foreign_key in foreign_keys:
		table = tables.get(foreign_key["table_id"])
		if table is not None and (
			foreign_key["table_id"] in anchor_ids
			or foreign_key["from_col"] in join_columns.get(table["name"], set())
		):
			table["foreign_keys"].append({
				"from_col": foreign_key["from_col"],
				"ref_table": foreign_key["ref_table"],
				"to_col": foreign_key["to_col"],
			})
	return list(tables.values())


def _context_string(tables, joins, verified, date_related=False):
	# Include constraints the model needs to produce safe, executable SQL.
	lines = ["Tables:"]
	for table in tables:
		lines.append(f"- {table['name']}:")
		for column in table["columns"]:
			flags = [column.get("type") or "type unspecified"]
			if column.get("is_pk"):
				flags.append("PRIMARY KEY")
			flags.append("NULLABLE" if column.get("is_nullable", True) else "NOT NULL")
			if column.get("sample_values"):
				flags.append(f"samples: {column['sample_values']}")
			if date_related and column.get("date_format"):
				flags.append(f"date format: {column['date_format']}")
			lines.append(f"  - {column['name']} ({'; '.join(flags)})")
		for foreign_key in table.get("foreign_keys", []):
			lines.append(
				f"  - FOREIGN KEY {foreign_key['from_col']} -> "
				f"{foreign_key['ref_table']}.{foreign_key['to_col']}"
			)
	lines.append("Join paths:")
	seen_joins = set()
	for join in joins:
		condition = join["join_condition"]
		if condition not in seen_joins:
			lines.append(f"- {condition}")
			seen_joins.add(condition)
	if verified:
		lines.append("Verified queries:")
		lines.extend(f"- {query['prompt']}: {query['sql']}" for query in verified)
	return "\n".join(lines)


def get_subgraph(db_name, prompt, use_verified_queries=True, anchor_k=2):
	table_count = run_cypher_http(
		"MATCH (t:Table {db_name: $db_name}) RETURN count(t) AS count",
		{"db_name": db_name},
	)[0]["count"]
	query_vector = embed_texts([prompt])[0]
	terms = set(re.findall(r"[a-zA-Z0-9_]+", prompt.lower()))
	multiple_concept_words = sorted(terms & {"and", "between", "from", "by", "with"})
	candidate_k = 25
	candidates = _fused_anchors(
		("table_vector", _vector_table_hits(query_vector, db_name, candidate_k)),
		("column_vector", _vector_column_hits(query_vector, db_name, candidate_k)),
		("fulltext", _fulltext_table_hits(db_name, prompt, candidate_k)),
	)
	selected = candidates[:anchor_k]
	if multiple_concept_words:
		selected.extend(
			anchor for anchor in candidates[anchor_k:]
			if len(anchor["sources"]) > 1
		)
		selected = selected[:5]
	if not selected:
		raise RuntimeError("No embedded table or column anchors found; build the graph first.")
	anchor_ids = [anchor["id"] for anchor in selected]
	anchor_details = [
		{
			"table_id": anchor["id"], "rrf_score": anchor["score"],
			"selected_because": "multi_concept_source_agreement" if index >= anchor_k else "top_ranked",
			"matched_by": anchor["sources"],
		}
		for index, anchor in enumerate(selected)
	]

	paths = _join_paths(anchor_ids) if len(anchor_ids) > 1 else []
	path_table_ids = [
		table_id
		for path in paths
		for table_id in path.get("path_table_ids", [])
	]
	table_ids = list(dict.fromkeys(anchor_ids + path_table_ids))
	tables = _table_context(table_ids, set(anchor_ids), paths)
	joins = list({
		path["join_condition"]: {key: value for key, value in path.items() if key != "path_table_ids"}
		for path in paths
	}.values())
	verified = run_cypher_http(
		f"CYPHER 25 MATCH (q:VerifiedQuery) SEARCH q IN "
		f"(VECTOR INDEX {vector_index_name('VerifiedQuery')} FOR $vector "
		"WHERE q.db_name = $db_name LIMIT 2) "
		"SCORE AS score RETURN q.prompt AS prompt, q.sql AS sql ORDER BY score DESC",
		{"vector": query_vector, "db_name": db_name},
	) if use_verified_queries else []
	anchor_set = set(anchor_ids)
	return {
		"tables": tables, "join_paths": joins, "verified_queries": verified,
		"retrieval_mode": "hybrid_vector_fulltext",
		"schema_table_count": table_count,
		"anchor_details": anchor_details,
		"anchor_expansion_words": multiple_concept_words,
		"anchor_tables": [table["name"] for table in tables if table["id"] in anchor_set],
		"bridge_tables": [table["name"] for table in tables if table["id"] not in anchor_set],
		"prompt_context_str": _context_string(
			tables, joins, verified, is_date_related_question(prompt)
		),
	}


def save_verified_query(db_name, prompt, sql):
	query_id = hashlib.sha256(f"{db_name}:{prompt}:{sql}".encode()).hexdigest()
	embedding = embedding_properties("VerifiedQuery", [{
		"id": query_id, "text": verified_query_embedding_text(prompt, sql),
	}])[query_id]
	# Save only successful queries as semantic query memory.
	return run_cypher_http(
		"MERGE (q:VerifiedQuery {id: $id}) SET q.db_name = $db_name, q.prompt = $prompt, "
		"q.sql = $sql, q.created_at = datetime(), "
		"q.embedding = coalesce($embedding, q.embedding), "
		"q.embedding_source_hash = coalesce($embedding_source_hash, q.embedding_source_hash)",
		{
			"id": query_id, "db_name": db_name, "prompt": prompt, "sql": sql,
			**embedding,
		},
	)


def add_semantic_join(db_name, from_table, to_table, join_condition, description):
	# User-confirmed joins become future shortest-path edges.
	return run_cypher_http(
		"MATCH (a:Table {id: $from_id}), (b:Table {id: $to_id}) "
		"MERGE (a)-[r:SEMANTIC_JOIN {join_condition: $join_condition}]->(b) "
		"SET r.description = $description, r.created_by = 'user'",
		{"from_id": f"{db_name}.{from_table}", "to_id": f"{db_name}.{to_table}",
		 "join_condition": join_condition, "description": description},
	)
