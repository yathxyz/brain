-- Search by meaning (docs/schema.md): the vectors of a record's text, one for
-- each part of a long one, made by a model on this host (brain_meaning.py).
-- 001's table held one vector a record and was never used.
--
-- A vector tells of the text it was made from. So it is there only while that
-- text is the record's: a change of what the record says, or its deletion,
-- drops its vectors in the same transaction, and the service's worker makes
-- new ones. A record that has none is one the worker has yet to read.
--
-- No vector index: one picks its candidates before the policies below are
-- asked, so a hidden record would take the place of a visible one, and its
-- absence would tell of it. Every search measures all the caller sees.
DROP TABLE embedding;
CREATE TABLE embedding (
    node_id uuid NOT NULL REFERENCES node(id) ON DELETE CASCADE,
    -- The model and the edition of the text it was given.
    model   text NOT NULL,
    part    integer NOT NULL CHECK (part >= 0),
    -- NULL: the record says nothing, or the model takes nothing of the part.
    vec     vector,
    PRIMARY KEY (node_id, model, part)
);
-- Kept in the row: a scan reads every vector.
ALTER TABLE embedding ALTER COLUMN vec SET STORAGE PLAIN;

ALTER TABLE embedding ENABLE ROW LEVEL SECURITY;
ALTER TABLE embedding FORCE ROW LEVEL SECURITY;
CREATE POLICY cleared ON embedding
    USING (EXISTS (SELECT FROM node n WHERE n.id = node_id));

CREATE FUNCTION embedding_drop() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM embedding WHERE node_id = NEW.id;
    RETURN NULL;
END $$;

CREATE TRIGGER embedding_drop AFTER UPDATE ON node
    FOR EACH ROW
    WHEN ((OLD.kind, OLD.title, OLD.body, OLD.props, OLD.deleted_at)
          IS DISTINCT FROM (NEW.kind, NEW.title, NEW.body, NEW.props, NEW.deleted_at))
    EXECUTE FUNCTION embedding_drop();
