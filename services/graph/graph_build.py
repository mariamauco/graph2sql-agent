"""Neo4j schema graph construction helpers."""

import re
from difflib import get_close_matches

from config import settings
from services.aliases_map import DB_ALIASES
from services.db_service import extract_schema, provide_working
from .graph_client import run_cypher_http
from .graph_embeddings import (
	column_embedding_text, embedding_properties, safe_sample_values, save_embedding_properties,
	table_embedding_text, vector_index_name, verified_query_embedding_text,
)

VECTOR_LABELS = ("Table", "Column", "VerifiedQuery")


def create_schema_index():
	# Index names, aliases, and safe sample values for prompt matching.
	return run_cypher_http(
		"CREATE FULLTEXT INDEX schema_index IF NOT EXISTS "
		"FOR (n:Table|Column) ON EACH [n.name, n.aliases, n.sample_values]"
	)


def get_aliases(name):
	words = re.sub(r"([a-z])([A-Z])", r"\1 \2", name).lower().split("_")
	aliases = set(words + [name.lower()])
	for word in words:
		for abbreviation, meanings in DB_ALIASES.items():
			candidates = [abbreviation, *meanings]
			if word == abbreviation or word in meanings:
				aliases.update(meanings)
			elif len(word) >= 3 and get_close_matches(word, candidates, n=1, cutoff=0.8):
				aliases.update(meanings)
	aliases.discard("tbl")
	aliases.discard("mstr")
	return sorted(aliases)


def upsert_database(db_name):
	# MERGE makes setup safe to run repeatedly.
	return run_cypher_http("MERGE (d:Database {name: $db_name})", {"db_name": db_name})


def upsert_table(db_name, table):
	table_name = table["name"]
	return run_cypher_http(
		"MERGE (t:Table {id: $id}) SET t.db_name = $db_name, t.name = $name, "
		"t.aliases = $aliases, t.row_count = $row_count, t.ddl_summary = $ddl_summary "
		"WITH t MATCH (d:Database {name: $db_name}) MERGE (d)-[:HAS_TABLE]->(t)",
		{
			"id": f"{db_name}.{table_name}", "db_name": db_name, "name": table_name,
			"aliases": get_aliases(table_name), "row_count": table.get("row_count", 0),
			"ddl_summary": table.get("description") or table.get("ddl_summary", ""),
		},
	)


def upsert_column(db_name, table_name, column):
	# The SQLite profiler omits sensitive samples; enforce it again here.
	samples = safe_sample_values(column)
	return run_cypher_http(
		"MERGE (c:Column {id: $id}) SET c.db_name = $db_name, c.table_name = $table_name, "
		"c.name = $name, c.data_type = $data_type, c.is_pk = $is_pk, "
		"c.is_nullable = $is_nullable, c.sample_values = $sample_values, c.aliases = $aliases, "
		"c.date_format = $date_format "
		"WITH c MATCH (t:Table {id: $table_id}) MERGE (t)-[:HAS_COLUMN]->(c)",
		{
			"id": f"{db_name}.{table_name}.{column['name']}", "db_name": db_name,
			"table_name": table_name, "name": column["name"],
			"data_type": column.get("type", ""),
			"is_pk": column.get("is_pk", column.get("pk", False)),
			"is_nullable": column.get("is_nullable", not column.get("notnull", False)),
			"sample_values": samples, "aliases": get_aliases(column["name"]),
			"date_format": column.get("date_format"),
			"table_id": f"{db_name}.{table_name}",
		},
	)


def _drop_stale_vector_indexes():
	wanted = {vector_index_name(label) for label in VECTOR_LABELS}
	indexes = run_cypher_http("SHOW VECTOR INDEXES YIELD name RETURN name")
	for row in indexes:
		name = row["name"]
		if name.startswith(("table_embedding_", "column_embedding_", "verifiedquery_embedding_")) and name not in wanted:
			run_cypher_http("DROP INDEX $name IF EXISTS", {"name": name})


def create_vector_indexes():
	for label in VECTOR_LABELS:
		index_name = vector_index_name(label)
		run_cypher_http(
			f"CYPHER 25 CREATE VECTOR INDEX {index_name} IF NOT EXISTS "
		f"FOR (n:{label}) ON n.embedding WITH [n.db_name] "
			"OPTIONS {indexConfig: {`vector.dimensions`: $dimensions, "
			"`vector.similarity_function`: 'cosine'}}",
			{"dimensions": settings.embedding_dimensions},
		)
	run_cypher_http("CALL db.awaitIndexes(300)")


def _refresh_embeddings():
	tables = run_cypher_http(
		"MATCH (t:Table) OPTIONAL MATCH (t)-[:HAS_COLUMN]->(c:Column) "
		"WITH t, collect(CASE WHEN c IS NULL THEN null ELSE {id: c.id, name: c.name, "
		"type: c.data_type, sample_values: c.sample_values} END) AS columns "
		"RETURN t.id AS id, t.name AS name, t.ddl_summary AS ddl_summary, columns"
	)
	table_records = []
	column_records = []
	for table in tables:
		table_metadata = {"name": table["name"], "description": table.get("ddl_summary"), "columns": table["columns"]}
		table_records.append({"id": table["id"], "text": table_embedding_text(table_metadata)})
		column_records.extend({
			"id": column["id"], "text": column_embedding_text(table["name"], column),
		} for column in table["columns"])
	queries = run_cypher_http(
		"MATCH (q:VerifiedQuery) RETURN q.id AS id, q.prompt AS prompt, q.sql AS sql"
	)
	query_records = [{
		"id": query["id"], "text": verified_query_embedding_text(query["prompt"], query["sql"]),
	} for query in queries]
	for label, records in (("Table", table_records), ("Column", column_records), ("VerifiedQuery", query_records)):
		save_embedding_properties(label, embedding_properties(label, records))


def _upsert_foreign_key(db_name, table_name, foreign_key):
	# Store a column edge and a direct table join hint for path finding.
	ref_table = foreign_key["ref_table"]
	from_col = foreign_key["from_col"]
	to_col = foreign_key["to_col"]
	join = f"{table_name}.{from_col} = {ref_table}.{to_col}"
	return run_cypher_http(
		"MATCH (a:Column {id: $from_id}), (b:Column {id: $to_id}) "
		"MERGE (a)-[:FOREIGN_KEY {from_col: $from_col, to_col: $to_col}]->(b) "
		"WITH a, b MATCH (ta:Table {id: $from_table}), (tb:Table {id: $to_table}) "
		"MERGE (ta)-[r:REFERENCES_TABLE {join_condition: $join}]->(tb) "
		"SET r.join_condition = $join",
		{
			"from_id": f"{db_name}.{table_name}.{from_col}",
			"to_id": f"{db_name}.{ref_table}.{to_col}", "from_col": from_col,
			"to_col": to_col, "from_table": f"{db_name}.{table_name}",
			"to_table": f"{db_name}.{ref_table}", "join": join,
		},
	)


def _remove_stale_schema(db_name, metadata):
	tables = metadata.get("tables", [])
	table_ids = [f"{db_name}.{table['name']}" for table in tables]
	column_ids = [
		f"{db_name}.{table['name']}.{column['name']}"
		for table in tables
		for column in table.get("columns", [])
	]
	params = {"db_name": db_name, "table_ids": table_ids, "column_ids": column_ids}
	run_cypher_http(
		"MATCH (:Column {db_name: $db_name})-[r:FOREIGN_KEY]->() DELETE r",
		{"db_name": db_name},
	)
	run_cypher_http(
		"MATCH (:Table {db_name: $db_name})-[r:REFERENCES_TABLE]->() DELETE r",
		{"db_name": db_name},
	)
	run_cypher_http(
		"MATCH (c:Column {db_name: $db_name}) WHERE NOT (c.id IN $column_ids) DETACH DELETE c",
		params,
	)
	run_cypher_http(
		"MATCH (t:Table {db_name: $db_name}) WHERE NOT (t.id IN $table_ids) DETACH DELETE t",
		params,
	)


def build_graph(db_name, metadata):
	"""Create/update nodes, relationships, and the full-text index."""
	cache_path = settings.data_dir / "working" / f"{db_name}_graph.json"
	try:
		cache_path.unlink()
	except FileNotFoundError:
		pass

	_drop_stale_vector_indexes()
	tables = metadata.get("tables", [])

	# Create nodes before relationships so every endpoint exists.
	_remove_stale_schema(db_name, metadata)
	upsert_database(db_name)
	for table in tables:
		upsert_table(db_name, table)
		for column in table.get("columns", []):
			upsert_column(db_name, table["name"], column)

	foreign_keys = [
		(table["name"], foreign_key)
		for table in metadata.get("tables", [])
		for foreign_key in table.get("foreign_keys", [])
	]
	for table_name, foreign_key in foreign_keys:
		_upsert_foreign_key(db_name, table_name, foreign_key)
	create_schema_index()
	_refresh_embeddings()
	run_cypher_http("MATCH (n) WHERE n.embedding_model IS NOT NULL REMOVE n.embedding_model")
	run_cypher_http("MATCH (:VerifiedQuery)-[r:TOUCHES]->() DELETE r")
	create_vector_indexes()

	columns = sum(len(table.get("columns", [])) for table in tables)
	return {
		"tables_count": len(tables), "columns_count": columns,
		"foreign_keys_count": len(foreign_keys),
		"edges_count": len(tables) + columns + len(foreign_keys) * 2,
	}


def refresh_graph_from_db(db_name, db_path):
	"""Re-extract the working database schema and synchronize its graph."""
	working_path = provide_working(db_path)
	metadata = extract_schema(working_path)
	return metadata, build_graph(db_name, metadata)
