-- What agents made for the owner: a page, a film, a build, a report, wherever
-- it is kept (docs/API.md §15). The record is a node like any other; what it
-- says of the thing is in its props, and its state is worked out when asked.
INSERT INTO kind (name, description, immutable, versioned) VALUES
    ('artifact', 'Something agents made for the owner, e.g. a page, film or build; props say where it is', false, true);

-- Who linked two records and when is read from the feed, by the link.
CREATE INDEX change_edge_idx ON change (edge_id) WHERE edge_id IS NOT NULL;

-- A web address names a record in one spelling (one_spelling in brain_location.py): scheme and host in small
-- letters, no usual port, / for no path. A record named by another one gets this name beside it. Where two would get the same,
-- the older has it, and the other keeps its spelling, by which it is not found any more.
INSERT INTO identifier (scheme, value, node_id)
SELECT 'url', plain, node_id FROM (
    SELECT i.value, i.node_id, i.created_at,
           lower(m[1]) || '://' || coalesce(m[2], '')
           || regexp_replace(lower(m[3]), CASE lower(m[1]) WHEN 'https' THEN ':(443)?$' ELSE ':(80)?$' END, '')
           || CASE WHEN m[4] LIKE '/%' THEN '' ELSE '/' END || m[4] AS plain
    FROM identifier i, regexp_match(i.value, '^(https?)://([^/?#]*@)?([^/?#@]*)(.*)$', 'i') m
    WHERE i.scheme = 'url') named
WHERE plain <> value
ORDER BY created_at, node_id, value
ON CONFLICT (scheme, value) WHERE scheme <> 'client' DO NOTHING;
