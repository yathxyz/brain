-- The files brain keeps itself. The bytes are in a folder beside the
-- database (services.brain.files), one file for each content, named by its
-- SHA-256. A row here says which content a `file` record is; the record's
-- props repeat it for readers and are no proof of it.
--
-- One new table and nothing else: no row or table there was is changed. To
-- undo it, DROP TABLE held_file and remove the folder. The records stay, as
-- descriptions of files that are gone.
CREATE TABLE held_file (
    node_id uuid PRIMARY KEY REFERENCES node(id) ON DELETE CASCADE,
    sha256  text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    size    bigint NOT NULL CHECK (size >= 0),
    -- The media type, as the first bytes tell it.
    mime    text NOT NULL
);

-- Seen by whoever sees the record. No policy to change or delete a row: a
-- record's file is the one it was made with.
ALTER TABLE held_file ENABLE ROW LEVEL SECURITY;
ALTER TABLE held_file FORCE ROW LEVEL SECURITY;
CREATE POLICY seen ON held_file FOR SELECT USING (EXISTS (SELECT FROM node n WHERE n.id = node_id));
CREATE POLICY added ON held_file FOR INSERT WITH CHECK (EXISTS (SELECT FROM node n WHERE n.id = node_id));
