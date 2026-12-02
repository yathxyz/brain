-- Tags replace scopes. A record carries free tags, words its writer chooses,
-- and every caller sees every record, but for the tags the deployment says
-- hide one (the service's `hiding` setting): a record that carries such a tag
-- is seen and written only by callers cleared for it. No tag has a meaning
-- in this schema. Per transaction the service now sets, beside brain.actor,
-- brain.trust and brain.session:
--   brain.hiding  every tag that hides a record, a text[]
--   brain.hidden  those of them this caller is not cleared for, a text[]
-- Unset, brain.hidden hides everything.
--
-- A tag is a word: no space and none of " ( ) , : in it, so it can be written
-- in a search (tag:x), a command (+x -x), an Org headline and a CATEGORIES
-- line. Tags are stored lower case, in one Unicode form (NFKC), sorted and
-- once each (node_write), so a tag hides a record however it was typed.

CREATE FUNCTION brain_hidden() RETURNS text[]
LANGUAGE sql STABLE AS $$
    SELECT nullif(current_setting('brain.hidden', true), '')::text[]
$$;

CREATE FUNCTION brain_hiding() RETURNS text[]
LANGUAGE plpgsql STABLE AS $$
DECLARE
    hiding text := current_setting('brain.hiding', true);
BEGIN
    IF hiding IS NULL OR hiding = '' THEN
        RAISE EXCEPTION 'brain.hiding is not set: every write needs the tags that hide a record';
    END IF;
    RETURN hiding::text[];
END $$;

-- The records are moved as they are: no new revisions, and every row seen
-- whatever this transaction's settings. Every row is rewritten, which takes
-- as long as it takes.
SET LOCAL statement_timeout = 0;
ALTER TABLE node DISABLE TRIGGER node_write;
ALTER TABLE node DISABLE ROW LEVEL SECURITY;
ALTER TABLE revision DISABLE ROW LEVEL SECURITY;

ALTER TABLE node ADD COLUMN tags text[] NOT NULL DEFAULT '{}';
ALTER TABLE revision ADD COLUMN tags text[] NOT NULL DEFAULT '{}';

-- What a scope becomes, so that nobody sees more than before. pub and ref
-- were open to every caller: no tag for pub, the tag ref for ref. work and
-- infra were for the owner and the agents on the owner's hosts: prv, and the
-- old name. self was the owner's alone: own. self.notes, the notes edwind
-- projects, was also read by Edwin's finder: roam. The rest of a path
-- (work.thesis) stays as tags.
CREATE FUNCTION pg_temp.scope_tags(scope ltree) RETURNS text[]
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN l[1] = 'self' AND l[2] = 'notes' THEN ARRAY['roam'] || l[3:]
        WHEN l[1] = 'self' THEN ARRAY['own'] || l[2:]
        WHEN l[1] IN ('work', 'infra') THEN ARRAY['prv'] || l
        WHEN l[1] = 'ref' THEN l
        ELSE l[2:]
    END
    FROM (SELECT string_to_array(scope::text, '.') AS l) s
$$;

-- A tag as node_write takes it, from words written under the old rules; NULL
-- when nothing is left.
CREATE FUNCTION pg_temp.tag(word text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT nullif(left(ltrim(regexp_replace(lower(normalize(word, NFKC)), '[\s"(),:]+', '_', 'g'), '+-.'), 64), '')
$$;

CREATE FUNCTION pg_temp.tags(words text[]) RETURNS text[]
LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(array_agg(DISTINCT t ORDER BY t), '{}')
    FROM (SELECT pg_temp.tag(w) COLLATE "C" AS t FROM unnest(words) w) x WHERE t IS NOT NULL
$$;

CREATE FUNCTION pg_temp.listed(props jsonb) RETURNS text[]
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN jsonb_typeof(props->'tags') = 'array'
                THEN ARRAY(SELECT jsonb_array_elements_text(props->'tags')) ELSE '{}' END
$$;

-- A task's tags were props.tags, and so were the Org tags of a projected
-- note. (A flashcard's props.tags are its Anki tags and stay where they are.)
UPDATE node SET
    tags = pg_temp.tags(pg_temp.scope_tags(scope)
                        || CASE WHEN kind IN ('task', 'note') THEN pg_temp.listed(props) ELSE '{}' END),
    props = CASE WHEN kind IN ('task', 'note') THEN props - 'tags' ELSE props END;
UPDATE revision SET
    tags = pg_temp.tags(pg_temp.scope_tags(scope)
                        || CASE WHEN kind = 'task' THEN pg_temp.listed(props) ELSE '{}' END),
    props = CASE WHEN kind = 'task' THEN props - 'tags' ELSE props END;

-- A tag used to be a record too, tied to what carried it by a `tagged` edge.
-- Its name becomes a tag of each record that carried it, when everyone who
-- sees the carrier saw the tag record too: it was open to all, or hidden as
-- the carrier is. No name is shown to more callers than before.
CREATE FUNCTION pg_temp.hidden_by(scope ltree) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN l[1] = 'self' AND l[2] = 'notes' THEN 'roam' WHEN l[1] = 'self' THEN 'own'
                WHEN l[1] IN ('work', 'infra') THEN 'prv' END
    FROM (SELECT string_to_array(scope::text, '.') AS l) s
$$;

-- These tags hide a record only where the deployment says they do. Without
-- them in its `hiding`, what was kept from a caller would now be open to
-- it: stop, and leave the database as it was.
DO $$
DECLARE
    missing text[];
BEGIN
    SELECT array_agg(DISTINCT pg_temp.hidden_by(scope)) INTO missing
    FROM (SELECT scope FROM node UNION ALL SELECT scope FROM revision) s
    WHERE NOT pg_temp.hidden_by(scope) = ANY(brain_hiding());
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 006 hides the records of the old scopes under the tags %: declare each in the service''s hiding setting, with the tokens cleared for it, and start the service again', missing;
    END IF;
END $$;

UPDATE node n SET tags = pg_temp.tags(n.tags || carried.names)
FROM (
    SELECT e.src, array_agg(t.title) AS names
    FROM edge e JOIN node t ON t.id = e.dst AND t.kind = 'tag' JOIN node s ON s.id = e.src
    WHERE e.type = 'tagged' AND e.retracted_at IS NULL AND t.deleted_at IS NULL AND t.title IS NOT NULL
      AND (pg_temp.hidden_by(t.scope) IS NULL OR pg_temp.hidden_by(t.scope) = pg_temp.hidden_by(s.scope))
    GROUP BY e.src
) carried
WHERE n.id = carried.src;

DROP POLICY cleared ON node;
DROP POLICY cleared ON revision;
ALTER TABLE node DROP COLUMN scope;
ALTER TABLE revision DROP COLUMN scope;
DROP FUNCTION brain_clearance();
CREATE INDEX node_tags_idx ON node USING gin(tags);

-- node_write is 005's with tags where the scope was, and two rules for them:
-- they are stored lower case, in one Unicode form, once each and sorted as
-- Python sorts them (so a list read back equals the one sent), and a tag that hides a
-- record is dropped from it only with owner trust. Dropping one shows the
-- record to more callers, so an agent that can see a hidden record cannot
-- open it up with one retag. (It can still copy what it reads into a new
-- record: this guards against a slip, not against a hostile agent.)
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

    IF (NEW.kind, NEW.title, NEW.body, NEW.props, NEW.tags, NEW.trust, NEW.occurred_at, NEW.deleted_at)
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

-- Who sees what: a record none of whose tags is hidden from the caller. A
-- write must leave the record where its writer still sees it, so nobody adds
-- a tag they are not cleared for. An old version is seen when its own tags
-- allow it and the record as it is now does.
CREATE POLICY cleared ON node
    USING (NOT (tags && brain_hidden())) WITH CHECK (NOT (tags && brain_hidden()));
CREATE POLICY cleared ON revision
    USING (NOT (tags && brain_hidden()) AND EXISTS (SELECT FROM node n WHERE n.id = node_id))
    WITH CHECK (NOT (tags && brain_hidden()));

ALTER TABLE node ENABLE ROW LEVEL SECURITY;
ALTER TABLE revision ENABLE ROW LEVEL SECURITY;
ALTER TABLE node ENABLE TRIGGER node_write;

-- The tag records and their edges are left as history: retracted and
-- tombstoned by the service, as any writer's would be. Where there were
-- none, the kind and the relation go.
UPDATE edge SET retracted_at = now() WHERE type = 'tagged' AND retracted_at IS NULL;
UPDATE node SET deleted_at = now() WHERE kind = 'tag' AND deleted_at IS NULL;
DELETE FROM edge_type WHERE name = 'tagged' AND NOT EXISTS (SELECT FROM edge WHERE type = 'tagged');
DELETE FROM kind WHERE name = 'tag' AND NOT EXISTS (SELECT FROM node WHERE kind = 'tag');
UPDATE edge_type SET description = 'Hierarchy: a session its messages, a note its sections'
    WHERE name = 'contains';
