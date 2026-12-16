-- The memory log (docs/API.md §13): one line per memory, at
-- most 280 bytes, append-only, numbered 0, 1, 2 … without gaps. A line is a
-- node of its own immutable kind; props.pos is its position, and its
-- identifier line:N names it. The service is the only writer of both
-- (POST /v1/log/lines): it takes the brain-change lock, reads the highest
-- position and writes the next. A sequence would leave a gap at every
-- rolled-back write.

-- Writers could give a record a line: identifier until now; one would take a
-- position from the log and stop it at that line. Stop here instead.
DO $$
BEGIN
    IF EXISTS (SELECT FROM identifier WHERE scheme = 'line') THEN
        RAISE EXCEPTION 'line: identifiers are held already, and the memory log numbers its lines with them: '
                        'remove them (SELECT * FROM identifier WHERE scheme = ''line'') and start brain again';
    END IF;
END $$;

INSERT INTO kind (name, description, immutable) VALUES
    ('line', 'One line of the memory log; never changed', true);

-- The highest position at once, and a second guard beside line:N against two
-- lines at one position.
CREATE UNIQUE INDEX node_line_pos_idx ON node (((props->>'pos')::int)) WHERE kind = 'line';

-- A line's retry key, kept apart from identifiers: a client: identifier is
-- unique across every record, so a token outside the log could tell a key
-- is a line's by its conflict. With the key: who wrote the line and the
-- records it was about, as sent, to tell a retry from another request
-- whatever has been hidden since. No route reads this table.
CREATE TABLE line_key (
    value text PRIMARY KEY,
    line_id uuid NOT NULL UNIQUE REFERENCES node(id) ON DELETE CASCADE,
    actor uuid NOT NULL REFERENCES node(id),
    about uuid[] NOT NULL
);
ALTER TABLE line_key ENABLE ROW LEVEL SECURITY;
ALTER TABLE line_key FORCE ROW LEVEL SECURITY;
CREATE POLICY cleared ON line_key
    USING (EXISTS (SELECT FROM node WHERE id = line_id AND kind = 'line'))
    WITH CHECK (EXISTS (SELECT FROM node WHERE id = line_id AND kind = 'line'));
