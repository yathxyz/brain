-- A task is work to be done by whoever it is handed to, the owner or an agent:
-- anyone cleared for its scope changes it and closes it, whatever its trust and
-- whoever made it. Who did is on the task (updated_by) and in its history, which
-- keeps every version. Three things stay with a caller trusted as much as the
-- task is: deleting it, bringing a deleted one back, and changing its trust, so
-- no one lowers a task's trust to delete it. Every other kind is as it was:
-- nobody changes a row trusted more than they are.
--
-- node_write is 001's with that one exception (task_work).
CREATE OR REPLACE FUNCTION node_write() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    ceiling trust := brain_trust();
    k kind;
    task_work boolean;
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.trust := least(coalesce(NEW.trust, ceiling), ceiling);
        NEW.revision := 1;
        NEW.created_at := now();
        NEW.created_by := brain_actor();
        NEW.created_in := brain_session();
        NEW.updated_at := NEW.created_at;
        NEW.updated_by := NEW.created_by;
        NEW.deleted_at := NULL;
        NEW.deleted_by := NULL;
        RETURN NEW;
    END IF;

    IF (NEW.id, NEW.created_at, NEW.created_by, NEW.created_in, NEW.revision)
       IS DISTINCT FROM (OLD.id, OLD.created_at, OLD.created_by, OLD.created_in, OLD.revision) THEN
        RAISE EXCEPTION 'node %: id, creation and revision are not writable', OLD.id;
    END IF;
    NEW.updated_at := OLD.updated_at;
    NEW.updated_by := OLD.updated_by;
    NEW.deleted_by := OLD.deleted_by;
    IF NEW.deleted_at IS DISTINCT FROM OLD.deleted_at THEN
        NEW.deleted_at := CASE WHEN NEW.deleted_at IS NULL THEN NULL ELSE now() END;
        NEW.deleted_by := CASE WHEN NEW.deleted_at IS NULL THEN NULL ELSE brain_actor() END;
    END IF;

    IF (NEW.kind, NEW.title, NEW.body, NEW.props, NEW.scope, NEW.trust, NEW.occurred_at, NEW.deleted_at)
       IS NOT DISTINCT FROM
       (OLD.kind, OLD.title, OLD.body, OLD.props, OLD.scope, OLD.trust, OLD.occurred_at, OLD.deleted_at) THEN
        RETURN NEW;
    END IF;

    task_work := OLD.kind = 'task' AND NEW.kind = 'task' AND NEW.trust = OLD.trust
                 AND NEW.deleted_at IS NOT DISTINCT FROM OLD.deleted_at;
    IF NOT task_work THEN
        IF OLD.trust > ceiling THEN
            RAISE EXCEPTION 'node % is % trust; % cannot change it', OLD.id, OLD.trust, ceiling;
        END IF;
        IF NEW.trust > ceiling THEN
            RAISE EXCEPTION 'node %: % cannot raise trust to %', OLD.id, ceiling, NEW.trust;
        END IF;
    END IF;
    SELECT * INTO k FROM kind WHERE name = OLD.kind;
    IF k.immutable AND (NEW.kind, NEW.title, NEW.body, NEW.props, NEW.occurred_at)
                       IS DISTINCT FROM (OLD.kind, OLD.title, OLD.body, OLD.props, OLD.occurred_at) THEN
        RAISE EXCEPTION 'node % is a % and its content cannot change', OLD.id, OLD.kind;
    END IF;
    IF k.versioned THEN
        INSERT INTO revision (node_id, revision, kind, title, body, props, scope, trust,
                              occurred_at, deleted_at, written_at, written_by)
            VALUES (OLD.id, OLD.revision, OLD.kind, OLD.title, OLD.body, OLD.props, OLD.scope,
                    OLD.trust, OLD.occurred_at, OLD.deleted_at, OLD.updated_at, OLD.updated_by);
    END IF;
    NEW.revision := OLD.revision + 1;
    NEW.updated_at := now();
    NEW.updated_by := brain_actor();
    RETURN NEW;
END $$;
