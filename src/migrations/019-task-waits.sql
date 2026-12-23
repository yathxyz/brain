-- A task may wait for another (docs/design/task-dependencies.md). A wait is a
-- waits_for edge between two tasks; whether its task is blocked is computed
-- from the blockers' state when asked, never stored.
INSERT INTO edge_type (name, description, inverse, undirected) VALUES
    ('waits_for',     'The source, a task, may not start before the destination, a task, is done', 'blocks', false),
    ('goes_ahead_of', 'The owner lets the source go ahead though it waits for the destination', 'passed by', false);

-- The tags on a record that hide it under the service's settings.
CREATE FUNCTION brain_hiding_of(tags text[]) RETURNS text[]
LANGUAGE sql STABLE AS $$
    SELECT ARRAY(SELECT t FROM unnest(tags) t WHERE t = ANY (brain_hiding()))
$$;

-- edge_write is 001's with the rules for waits. Anyone may set one, so that an
-- agent can write down what the owner says. Ending one, or letting its task go
-- ahead, takes the owner's trust: else whoever is blocked could free itself.
-- For slips, the session that set a wait may end it for ten minutes. A session
-- is the client's own word (brain.session), so that guards against mistakes only.
CREATE OR REPLACE FUNCTION edge_write() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    ceiling trust := brain_trust();
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.trust := least(coalesce(NEW.trust, ceiling), ceiling);
        NEW.created_at := now();
        NEW.created_by := brain_actor();
        NEW.created_in := brain_session();
        NEW.retracted_at := NULL;
        NEW.retracted_by := NULL;
        IF NEW.type = 'goes_ahead_of' AND NEW.trust < 'owner' THEN
            RAISE EXCEPTION 'only the owner lets a waiting task go ahead: this needs owner trust';
        END IF;
        -- Whoever sees the waiting task must see what it waits for: a wait then
        -- never has to be kept from a reader, or hint at a hidden record.
        IF NEW.type = 'waits_for' AND EXISTS (
            SELECT FROM node s, node d WHERE s.id = NEW.src AND d.id = NEW.dst
            AND NOT brain_hiding_of(d.tags) <@ s.tags) THEN
            RAISE EXCEPTION 'a task cannot wait for one that is hidden from some who see it: give it the same hiding tags first';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.retracted_at IS NOT NULL OR NEW.retracted_at IS NULL
       OR (NEW.id, NEW.src, NEW.dst, NEW.type, NEW.key, NEW.props, NEW.method,
           NEW.confidence, NEW.trust, NEW.created_at, NEW.created_by, NEW.created_in)
          IS DISTINCT FROM
          (OLD.id, OLD.src, OLD.dst, OLD.type, OLD.key, OLD.props, OLD.method,
           OLD.confidence, OLD.trust, OLD.created_at, OLD.created_by, OLD.created_in) THEN
        RAISE EXCEPTION 'edge %: the only change allowed is retracting it once', OLD.id;
    END IF;
    IF OLD.trust > ceiling THEN
        RAISE EXCEPTION 'edge % is % trust; % cannot retract it', OLD.id, OLD.trust, ceiling;
    END IF;
    IF OLD.type = 'waits_for' AND ceiling < 'owner'
       AND NOT coalesce(OLD.created_in = brain_session() AND now() < OLD.created_at + interval '10 minutes', false) THEN
        RAISE EXCEPTION 'only the owner ends a wait: this needs owner trust';
    END IF;
    NEW.retracted_at := now();
    NEW.retracted_by := brain_actor();
    RETURN NEW;
END $$;

-- The same rule when a task at either end of a wait changes its tags. A task
-- the writer cannot see is passed over, or the refusal would tell of it. That
-- leaves the rule open to writers each cleared for a tag the other is not,
-- which takes two hiding tags in use on tasks.
CREATE FUNCTION task_wait_tags() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM edge e JOIN node s ON s.id = e.src JOIN node d ON d.id = e.dst
               WHERE NEW.id IN (e.src, e.dst) AND e.type = 'waits_for' AND e.retracted_at IS NULL
               AND NOT brain_hiding_of(d.tags) <@ s.tags) THEN
        RAISE EXCEPTION 'a task cannot wait for one that is hidden from some who see it: hide the waiting task first, or show it last';
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER task_wait_tags AFTER UPDATE OF tags ON node
    FOR EACH ROW WHEN (NEW.kind = 'task' AND NEW.tags IS DISTINCT FROM OLD.tags)
    EXECUTE FUNCTION task_wait_tags();
