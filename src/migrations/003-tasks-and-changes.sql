-- Tasks with numbers people can say and type, and a change feed clients can
-- follow (docs/API.md).

-- task:N. Every task gets the next number when it is created, or when a node
-- becomes a task. The service refuses `task` identifiers from writers, so the
-- sequence is the only source.
CREATE SEQUENCE task_number;

CREATE FUNCTION task_identifier() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind = 'task' AND NOT EXISTS (
        SELECT FROM identifier WHERE node_id = NEW.id AND scheme = 'task'
    ) THEN
        INSERT INTO identifier (scheme, value, node_id)
            VALUES ('task', nextval('task_number')::text, NEW.id);
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER task_identifier AFTER INSERT OR UPDATE OF kind ON node
    FOR EACH ROW EXECUTE FUNCTION task_identifier();

-- Tasks that existed before this migration.
INSERT INTO identifier (scheme, value, node_id)
SELECT 'task', nextval('task_number')::text, id
FROM (SELECT id FROM node WHERE kind = 'task' ORDER BY created_at) t;

CREATE INDEX node_task_state_idx ON node ((props->>'state')) WHERE kind = 'task';

-- The change feed: one row per write to a node or an edge, in commit order.
-- Writers take the brain-change advisory lock before their first write and
-- hold it to commit (the service takes it at the start of every write
-- request, so its row locks are always taken after it). Sequence numbers
-- therefore become visible in order, and a reader that has seen N has seen
-- everything below N: `seq` alone is a safe cursor.
CREATE TABLE change (
    seq      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id  uuid REFERENCES node(id),
    edge_id  uuid REFERENCES edge(id),
    -- created, changed, deleted, restored (nodes); linked, unlinked (edges)
    op       text NOT NULL,
    revision integer,
    at       timestamptz NOT NULL DEFAULT now(),
    by       uuid NOT NULL REFERENCES node(id),
    CHECK ((node_id IS NULL) <> (edge_id IS NULL))
);

CREATE INDEX change_node_idx ON change (node_id);

CREATE FUNCTION brain_change_lock() RETURNS void
LANGUAGE sql AS $$
    SELECT pg_advisory_xact_lock(hashtext('brain-change'))
$$;

CREATE FUNCTION node_change() RETURNS trigger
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
    INSERT INTO change (node_id, op, revision, by) VALUES (NEW.id, op, NEW.revision, NEW.updated_by);
    PERFORM pg_notify('brain_change', '');
    RETURN NULL;
END $$;

CREATE TRIGGER node_change AFTER INSERT OR UPDATE ON node
    FOR EACH ROW EXECUTE FUNCTION node_change();

CREATE FUNCTION edge_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM brain_change_lock();
    INSERT INTO change (edge_id, op, by)
        VALUES (NEW.id, CASE WHEN TG_OP = 'INSERT' THEN 'linked' ELSE 'unlinked' END,
                coalesce(NEW.retracted_by, NEW.created_by));
    PERFORM pg_notify('brain_change', '');
    RETURN NULL;
END $$;

CREATE TRIGGER edge_change AFTER INSERT OR UPDATE ON edge
    FOR EACH ROW EXECUTE FUNCTION edge_change();

-- A change is visible when what it is about is.
ALTER TABLE change FORCE ROW LEVEL SECURITY;
ALTER TABLE change ENABLE ROW LEVEL SECURITY;
CREATE POLICY cleared ON change
    USING (EXISTS (SELECT FROM node n WHERE n.id = node_id)
           OR EXISTS (SELECT FROM edge e WHERE e.id = edge_id));

