"""Generate and cache OpenAI-compatible embeddings for graph nodes."""

import hashlib

from openai import OpenAI, OpenAIError

from config import settings
from services.db_service import is_sensitive_column
from .graph_client import run_cypher_http


def safe_sample_values(column):
    if is_sensitive_column(column["name"]):
        return []
    return column.get("sample_values", [])


def table_embedding_text(table):
    parts = [
        f"Table: {table['name']}",
        f"Description: {table.get('description') or table.get('ddl_summary') or ''}",
    ]
    for column in sorted(table.get("columns", []), key=lambda item: item["name"]):
        samples = ", ".join(map(str, safe_sample_values(column)))
        parts.append(f"Column: {column['name']}; sample values: {samples}")
    return "\n".join(parts)


def column_embedding_text(table_name, column):
    samples = ", ".join(map(str, safe_sample_values(column)))
    return (
        f"Table: {table_name}\nColumn: {column['name']}\n"
        f"Type: {column.get('type', '')}\nSample values: {samples}"
    )


def verified_query_embedding_text(prompt, sql):
    return f"Question: {prompt}\nVerified SQL: {sql}"


def _source_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def embed_texts(texts):
    if not texts:
        return []
    try:
        client = OpenAI(
            api_key=settings.embedding_api_key,
            base_url=settings.embedding_base_url,
        )
        response = client.embeddings.create(
            model=settings.embedding_model,
            input=texts,
            dimensions=settings.embedding_dimensions,
        )
    except OpenAIError as error:
        raise RuntimeError(f"Embedding request failed: {error}") from error
    embeddings = [item.embedding for item in sorted(response.data, key=lambda item: item.index)]
    if len(embeddings) != len(texts) or any(
        len(embedding) != settings.embedding_dimensions for embedding in embeddings
    ):
        raise RuntimeError(
            f"Embedding model returned vectors that do not have "
            f"{settings.embedding_dimensions} dimensions"
        )
    return embeddings


def vector_index_name(label):
    return f"{label.lower()}_embedding_{settings.embedding_dimensions}"


def embedding_properties(label, records):
    """Return embedding properties, reusing vectors whose source has not changed."""
    if not records:
        return {}

    rows = run_cypher_http(
        "UNWIND $records AS record OPTIONAL MATCH (n) "
        "WHERE n.id = record.id AND $label IN labels(n) "
        "RETURN record.id AS id, n.embedding_source_hash AS source_hash, "
        "size(n.embedding) AS dimensions",
        {"records": [{"id": record["id"]} for record in records], "label": label},
    )
    existing = {row["id"]: row for row in rows}
    changed = [
        record for record in records
        if (
            existing.get(record["id"], {}).get("source_hash") != _source_hash(record["text"])
            or existing.get(record["id"], {}).get("dimensions") != settings.embedding_dimensions
        )
    ]
    embeddings = embed_texts([record["text"] for record in changed])
    result = {
        record["id"]: {
            "embedding": None,
            "embedding_source_hash": None,
        }
        for record in records
    }
    for record, embedding in zip(changed, embeddings):
        result[record["id"]] = {
            "embedding": embedding,
            "embedding_source_hash": _source_hash(record["text"]),
        }
    return result


def save_embedding_properties(label, properties):
    records = [
        {"id": node_id, **values}
        for node_id, values in properties.items()
        if values["embedding"] is not None
    ]
    if records:
        run_cypher_http(
            "UNWIND $records AS record MATCH (n) "
            "WHERE n.id = record.id AND $label IN labels(n) "
            "SET n.embedding = record.embedding, n.embedding_source_hash = record.embedding_source_hash",
            {"records": records, "label": label},
        )
