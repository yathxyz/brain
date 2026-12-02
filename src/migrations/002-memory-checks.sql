-- Near-duplicate detection for memories (brain_server.py, similar_memories):
-- trigram similarity of titles.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX node_memory_title_trgm ON node USING gin (title gin_trgm_ops) WHERE kind = 'memory';

-- Short ids: the last 8 hex digits, the random part of a UUIDv7 (find_node).
CREATE INDEX node_short_id ON node (right(id::text, 8));
