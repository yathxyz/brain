-- The memory log's tree (docs/API.md §13): one-line summaries over the
-- lines. A block summarises the lines lo..hi, both included, of an aligned
-- range: its width hi-lo+1 a power of two of at least 2, lo a multiple of it.
-- A block is a node of its own immutable kind, carrying the log's tag; its
-- identifier block:lo-hi:g names it, g its generation, and it summarizes its
-- two halves (the halves' blocks, or two lines). The service is its only
-- writer (POST /v1/log/blocks); a redo tombstones it, and a later
-- compression of the same range writes a new block of the next generation.

-- Writers could give a record a block: identifier until now; one would take
-- a block's name. Stop here instead, as 013 does for line:.
DO $$
BEGIN
    IF EXISTS (SELECT FROM identifier WHERE scheme = 'block') THEN
        RAISE EXCEPTION 'block: identifiers are held already, and the memory log names its summaries with them: '
                        'remove them (SELECT * FROM identifier WHERE scheme = ''block'') and start brain again';
    END IF;
END $$;

-- Unversioned: its content never changes, and a tombstone needs no copy of it.
INSERT INTO kind (name, description, immutable, versioned) VALUES
    ('block', 'A summary of an aligned range of the memory log; never changed', true, false);

-- One row per complete aligned block of the log (all its lines exist),
-- settled or not: live_id is the block's live summary, NULL while it is due.
-- generation is the one the next (or current) summary of the range carries;
-- a redo bumps it, and an answer to an older prompt is refused by it.
CREATE TABLE log_block (
    width      bigint,
    lo         bigint,
    generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0),
    live_id    uuid REFERENCES node(id),
    PRIMARY KEY (width, lo),
    CHECK (width >= 2 AND width & (width - 1) = 0),
    CHECK (lo >= 0 AND lo % width = 0)
);
-- The next due block (ORDER BY width, lo) and how many are due.
CREATE INDEX log_block_due_idx ON log_block (width, lo) WHERE live_id IS NULL;

-- A row is seen and written by whoever sees the line at its position lo,
-- the expression of node_line_pos_idx (013), so that index finds it.
ALTER TABLE log_block ENABLE ROW LEVEL SECURITY;
ALTER TABLE log_block FORCE ROW LEVEL SECURITY;
CREATE POLICY cleared ON log_block
    USING (EXISTS (SELECT FROM node WHERE kind = 'line' AND (props->>'pos')::int = lo))
    WITH CHECK (EXISTS (SELECT FROM node WHERE kind = 'line' AND (props->>'pos')::int = lo));

-- The rows of the lines already written: every complete aligned block of
-- the first T lines.
INSERT INTO log_block (width, lo)
SELECT w.width, lo
FROM (SELECT coalesce(max((props->>'pos')::int) + 1, 0)::bigint AS t FROM node WHERE kind = 'line') lines,
     generate_series(1, 62) AS level,
     LATERAL (SELECT 1::bigint << level AS width) w,
     generate_series(0::bigint, lines.t - w.width, w.width) AS lo
WHERE w.width <= lines.t;
