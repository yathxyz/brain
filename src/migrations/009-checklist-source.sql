-- Not an edge or a task prop: neither a task's graph neighbors nor its
-- revisions and feed may disclose the identity of an inaccessible source.
CREATE TABLE task_checklist_source (
    task_id uuid PRIMARY KEY REFERENCES node(id) ON DELETE CASCADE,
    note_id uuid REFERENCES node(id) ON DELETE SET NULL
);
CREATE INDEX task_checklist_source_note_idx ON task_checklist_source (note_id);

-- The service needs to distinguish an unsourced repeat from an unavailable
-- source to warn the latter. Reading its text always goes through node RLS.
ALTER TABLE task_checklist_source ENABLE ROW LEVEL SECURITY;
ALTER TABLE task_checklist_source FORCE ROW LEVEL SECURITY;
CREATE POLICY cleared ON task_checklist_source
    USING (EXISTS (SELECT FROM node WHERE id = task_id AND kind = 'task'))
    WITH CHECK (EXISTS (SELECT FROM node WHERE id = task_id AND kind = 'task')
                AND EXISTS (SELECT FROM node WHERE id = note_id AND kind = 'note'
                            AND deleted_at IS NULL AND NOT (props ? 'sources')));

-- node_write from 006, with one addition: a task writer may request the
-- next revision for a change to off-row state. It goes through the same
-- history, actor and feed machinery as a change to the task's own fields.
-- Neither the reason for the revision nor the note's identity is recorded.
CREATE OR REPLACE FUNCTION node_write() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    ceiling trust := brain_trust();
    k kind;
    task_work boolean;
BEGIN
    NEW.tags := ARRAY(SELECT DISTINCT lower(normalize(t, NFKC)) COLLATE "C" FROM unnest(NEW.tags) t ORDER BY 1);
    IF EXISTS (SELECT FROM unnest(NEW.tags) t WHERE t IS NULL OR t !~ '^[^\s"(),:+.-][^\s"(),:]{0,63}$') THEN
        RAISE EXCEPTION 'a tag is at most 64 characters, with no space and none of " ( ) , : in it, and starts with none of + - .';
    END IF;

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

    IF (NEW.id, NEW.created_at, NEW.created_by, NEW.created_in)
       IS DISTINCT FROM (OLD.id, OLD.created_at, OLD.created_by, OLD.created_in) THEN
        RAISE EXCEPTION 'node %: id and creation are not writable', OLD.id;
    END IF;
    NEW.updated_at := OLD.updated_at;
    NEW.updated_by := OLD.updated_by;
    NEW.deleted_by := OLD.deleted_by;
    IF NEW.deleted_at IS DISTINCT FROM OLD.deleted_at THEN
        NEW.deleted_at := CASE WHEN NEW.deleted_at IS NULL THEN NULL ELSE now() END;
        NEW.deleted_by := CASE WHEN NEW.deleted_at IS NULL THEN NULL ELSE brain_actor() END;
    END IF;

    IF NEW.revision IS DISTINCT FROM OLD.revision THEN
        IF OLD.kind <> 'task' OR NEW.kind <> 'task' OR NEW.revision IS DISTINCT FROM OLD.revision::bigint + 1 THEN
            RAISE EXCEPTION 'node %: only the next revision of a task may be requested', OLD.id;
        END IF;
    ELSIF (NEW.kind, NEW.title, NEW.body, NEW.props, NEW.tags, NEW.trust, NEW.occurred_at, NEW.deleted_at)
          IS NOT DISTINCT FROM
          (OLD.kind, OLD.title, OLD.body, OLD.props, OLD.tags, OLD.trust, OLD.occurred_at, OLD.deleted_at) THEN
        RETURN NEW;
    END IF;

    IF ceiling < 'owner' THEN
        IF EXISTS (SELECT FROM unnest(OLD.tags) t WHERE t = ANY (brain_hiding()) AND t <> ALL (NEW.tags)) THEN
            RAISE EXCEPTION 'node %: a tag that hides a record is dropped with owner trust, not %', OLD.id, ceiling;
        END IF;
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
        INSERT INTO revision (node_id, revision, kind, title, body, props, tags, trust,
                              occurred_at, deleted_at, written_at, written_by)
            VALUES (OLD.id, OLD.revision, OLD.kind, OLD.title, OLD.body, OLD.props, OLD.tags,
                    OLD.trust, OLD.occurred_at, OLD.deleted_at, OLD.updated_at, OLD.updated_by);
    END IF;
    NEW.revision := OLD.revision + 1;
    NEW.updated_at := now();
    NEW.updated_by := brain_actor();
    RETURN NEW;
END $$;
