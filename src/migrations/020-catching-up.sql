-- Catching up with what changed (docs/API.md §6): with what trust each write
-- came, how far the owner has read, and which closing records they have
-- acknowledged.

-- change.by says who wrote, not with what trust, and the record's own trust
-- does not tell it either: an agent changes a task the owner made. NULL for
-- the rows there are; the service says what the record tells of those.
ALTER TABLE change ADD COLUMN trust trust;

-- 003's, with the writer's trust.
CREATE OR REPLACE FUNCTION node_change() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    op text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        op := 'created';
    ELSIF NEW.deleted_at IS NOT NULL AND OLD.deleted_at IS NULL THEN
        op := 'deleted';
    ELSIF NEW.deleted_at IS NULL AND OLD.deleted_at IS NOT NULL THEN
        op := 'restored';
    ELSIF NEW.revision <> OLD.revision THEN
        op := 'changed';
    ELSE
        RETURN NULL;
    END IF;
    PERFORM brain_change_lock();
    INSERT INTO change (node_id, op, revision, by, trust)
        VALUES (NEW.id, op, NEW.revision, NEW.updated_by, brain_trust());
    PERFORM pg_notify('brain_change', '');
    RETURN NULL;
END $$;

-- The owner's one position in the feed. Neither it nor an acknowledgement is
-- a node, so setting one makes no row in `change`. The service shows a caller
-- the last change it can see up to the position, never the bare number.
CREATE TABLE caught_up (
    one boolean PRIMARY KEY DEFAULT true CHECK (one),
    seq bigint NOT NULL,
    at  timestamptz NOT NULL DEFAULT now(),
    by  uuid NOT NULL REFERENCES node(id)
);

-- Of the text that was read: a record whose title or body has changed since
-- no longer has the digest, and waits to be acknowledged again.
CREATE FUNCTION brain_text_digest(title text, body text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT md5(coalesce(title, '') || E'\n' || coalesce(body, ''))
$$;

CREATE TABLE acknowledged (
    node_id uuid PRIMARY KEY REFERENCES node(id) ON DELETE CASCADE,
    digest  text NOT NULL,
    at      timestamptz NOT NULL DEFAULT now(),
    by      uuid NOT NULL REFERENCES node(id)
);

-- Read as the record is; written with owner trust alone.
ALTER TABLE caught_up ENABLE ROW LEVEL SECURITY;
ALTER TABLE caught_up FORCE ROW LEVEL SECURITY;
CREATE POLICY seen ON caught_up FOR SELECT USING (true);
CREATE POLICY added ON caught_up FOR INSERT WITH CHECK (brain_trust() = 'owner');
CREATE POLICY moved ON caught_up FOR UPDATE USING (brain_trust() = 'owner');

ALTER TABLE acknowledged ENABLE ROW LEVEL SECURITY;
ALTER TABLE acknowledged FORCE ROW LEVEL SECURITY;
CREATE POLICY seen ON acknowledged FOR SELECT USING (EXISTS (SELECT FROM node WHERE id = node_id));
CREATE POLICY added ON acknowledged FOR INSERT
    WITH CHECK (brain_trust() = 'owner' AND EXISTS (SELECT FROM node WHERE id = node_id));
CREATE POLICY changed ON acknowledged FOR UPDATE
    USING (brain_trust() = 'owner' AND EXISTS (SELECT FROM node WHERE id = node_id));

-- The owner does not begin with a pile, nor is a task held by an old record:
-- all there is counts as read. A deleted record is not there: restored, it is new.
INSERT INTO caught_up (seq, by) SELECT max(seq), brain_actor() FROM change HAVING max(seq) IS NOT NULL;
INSERT INTO acknowledged (node_id, digest, by)
SELECT id, brain_text_digest(title, body), brain_actor() FROM node
WHERE kind = 'note' AND deleted_at IS NULL AND tags @> '{closing-record}';
