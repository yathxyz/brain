-- brain: one property graph for notes, references, agent sessions and agent
-- memory. Design: docs/investigations/brain-schema.md.
--
-- Every record is a node and every relation an edge with its own id. New
-- kinds of record and relation are rows in `kind` and `edge_type`, never new
-- tables. Writers never delete: nodes are tombstoned, edges retracted, and a
-- node's superseded versions are kept in `revision`. Only a superuser
-- DELETEs, to purge what must not be kept (a leaked secret).
--
-- The service (pkgs/brain) is the only writer. Per transaction it sets:
--   brain.actor      the writing actor's node id (every write needs one)
--   brain.clearance  the scopes this caller may read and write, an ltree[]
--   brain.trust      the most this caller's writes are believed
--   brain.session    the caller's session, free text (advisory)
-- Row-level security applies to the table owner too: without a clearance,
-- nothing is visible. Applied by the service in one transaction.

CREATE EXTENSION IF NOT EXISTS ltree;
CREATE EXTENSION IF NOT EXISTS vector;

-- How far a record is believed: owner rows feed automation, agent rows are
-- proposals until the owner promotes them, external rows are imported claims.
CREATE TYPE trust AS ENUM ('external', 'agent', 'owner');

CREATE FUNCTION brain_actor() RETURNS uuid
LANGUAGE plpgsql STABLE AS $$
DECLARE
    actor text := current_setting('brain.actor', true);
BEGIN
    IF actor IS NULL OR actor = '' THEN
        RAISE EXCEPTION 'brain.actor is not set: every write needs an actor';
    END IF;
    RETURN actor::uuid;
END $$;

CREATE FUNCTION brain_trust() RETURNS trust
LANGUAGE plpgsql STABLE AS $$
DECLARE
    ceiling text := current_setting('brain.trust', true);
BEGIN
    IF ceiling IS NULL OR ceiling = '' THEN
        RAISE EXCEPTION 'brain.trust is not set: every write needs a trust ceiling';
    END IF;
    RETURN ceiling::trust;
END $$;

CREATE FUNCTION brain_clearance() RETURNS ltree[]
LANGUAGE sql STABLE AS $$
    SELECT coalesce(nullif(current_setting('brain.clearance', true), '')::ltree[], '{}')
$$;

CREATE FUNCTION brain_session() RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT nullif(current_setting('brain.session', true), '')
$$;

-- Vocabularies. `schema` is a JSON Schema for a kind's props, checked by the
-- writing service. An immutable kind's content never changes (log records);
-- an unversioned kind keeps no old versions (mirrors of files kept elsewhere).
CREATE TABLE kind (
    name        text PRIMARY KEY,
    description text NOT NULL,
    immutable   boolean NOT NULL DEFAULT false,
    versioned   boolean NOT NULL DEFAULT true,
    schema      jsonb
);

-- `inverse` names the relation read backwards, for backlinks ("cited by").
CREATE TABLE edge_type (
    name        text PRIMARY KEY,
    description text NOT NULL,
    inverse     text,
    undirected  boolean NOT NULL DEFAULT false
);

CREATE TABLE node (
    id          uuid PRIMARY KEY DEFAULT uuidv7(),
    kind        text NOT NULL REFERENCES kind(name),
    title       text,
    body        text,
    props       jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(props) = 'object'),
    -- Who may see it: a path such as infra.backup under one of five roots.
    -- Clearances are path prefixes.
    scope       ltree NOT NULL
                CHECK (subpath(scope, 0, 1)::text IN ('pub', 'ref', 'work', 'infra', 'self')),
    trust       trust NOT NULL,
    -- When the thing happened (message sent, paper published), as opposed to
    -- when it was recorded.
    occurred_at timestamptz,
    revision    integer NOT NULL DEFAULT 1,
    created_at  timestamptz NOT NULL DEFAULT now(),
    created_by  uuid NOT NULL REFERENCES node(id),
    created_in  text,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    updated_by  uuid NOT NULL REFERENCES node(id),
    deleted_at  timestamptz,
    deleted_by  uuid REFERENCES node(id),
    -- A tsvector holds at most 1 MB, so only the start of a long body counts.
    search      tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('english', left(coalesce(body, ''), 100000)), 'B')
    ) STORED
);

-- Earlier versions only: the current one is the node row itself. Deleting
-- and undeleting are versions too.
CREATE TABLE revision (
    node_id     uuid NOT NULL REFERENCES node(id),
    revision    integer NOT NULL,
    kind        text NOT NULL,
    title       text,
    body        text,
    props       jsonb NOT NULL,
    scope       ltree NOT NULL,
    trust       trust NOT NULL,
    occurred_at timestamptz,
    deleted_at  timestamptz,
    written_at  timestamptz NOT NULL,
    written_by  uuid NOT NULL REFERENCES node(id),
    PRIMARY KEY (node_id, revision)
);

CREATE TABLE edge (
    id           uuid PRIMARY KEY DEFAULT uuidv7(),
    src          uuid NOT NULL REFERENCES node(id),
    dst          uuid NOT NULL REFERENCES node(id),
    type         text NOT NULL REFERENCES edge_type(name),
    -- Distinguishes parallel edges of one type between the same pair (say,
    -- two links at different positions). Without a key there is at most one.
    key          text NOT NULL DEFAULT '',
    props        jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(props) = 'object'),
    -- manual, parser, agent, embedding, ...
    method       text NOT NULL,
    -- NULL when asserted; otherwise how sure an inference is.
    confidence   real CHECK (confidence BETWEEN 0 AND 1),
    trust        trust NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    created_by   uuid NOT NULL REFERENCES node(id),
    created_in   text,
    retracted_at timestamptz,
    retracted_by uuid REFERENCES node(id)
);

-- External keys: org-roam ids, DOIs, URLs, session ids, commit SHAs.
-- Importing the same thing twice finds the node instead of making a second
-- one; `content_hash` tells an importer whether the source changed.
CREATE TABLE identifier (
    scheme       text NOT NULL,
    value        text NOT NULL,
    node_id      uuid NOT NULL REFERENCES node(id),
    content_hash text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    created_by   uuid NOT NULL REFERENCES node(id),
    PRIMARY KEY (scheme, value)
);

-- `revision` is the node revision embedded; an older one is stale. Vector
-- indexes need a fixed dimension, so each model gets its own partial index.
CREATE TABLE embedding (
    node_id    uuid NOT NULL REFERENCES node(id),
    model      text NOT NULL,
    revision   integer NOT NULL,
    vec        vector NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (node_id, model)
);

CREATE INDEX node_kind_idx ON node(kind);
CREATE INDEX node_updated_at_idx ON node(updated_at);
CREATE INDEX node_occurred_at_idx ON node(occurred_at);
CREATE INDEX node_created_in_idx ON node(created_in);
CREATE INDEX node_scope_idx ON node USING gist(scope);
CREATE INDEX node_props_idx ON node USING gin(props jsonb_path_ops);
CREATE INDEX node_search_idx ON node USING gin(search);
CREATE INDEX edge_src_idx ON edge(src, type);
CREATE INDEX edge_dst_idx ON edge(dst, type);
CREATE UNIQUE INDEX edge_live_key_idx ON edge(src, dst, type, key)
    WHERE retracted_at IS NULL;
CREATE INDEX identifier_node_idx ON identifier(node_id);

-- Attribution, session and times come from the settings and the clock, never
-- from the writer: an import that needs the original time sets occurred_at.
-- Trust is capped at the caller's ceiling, and nobody changes a row trusted
-- more than they are. A change keeps the old version and bumps the revision;
-- immutable kinds refuse it. Creation is fixed once written.
CREATE FUNCTION node_write() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    ceiling trust := brain_trust();
    k kind;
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

    IF OLD.trust > ceiling THEN
        RAISE EXCEPTION 'node % is % trust; % cannot change it', OLD.id, OLD.trust, ceiling;
    END IF;
    IF NEW.trust > ceiling THEN
        RAISE EXCEPTION 'node %: % cannot raise trust to %', OLD.id, ceiling, NEW.trust;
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

CREATE TRIGGER node_write BEFORE INSERT OR UPDATE ON node
    FOR EACH ROW EXECUTE FUNCTION node_write();

-- An edge never changes; the one write it takes is its retraction, by someone
-- trusted at least as much as the edge.
CREATE FUNCTION edge_write() RETURNS trigger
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
    NEW.retracted_at := now();
    NEW.retracted_by := brain_actor();
    RETURN NEW;
END $$;

CREATE TRIGGER edge_write BEFORE INSERT OR UPDATE ON edge
    FOR EACH ROW EXECUTE FUNCTION edge_write();

-- An identifier names one node for good. Only its content_hash moves, and
-- only for whoever created it or the owner, so importers never take over
-- each other's identifiers.
CREATE FUNCTION identifier_write() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.created_at := now();
        NEW.created_by := brain_actor();
        RETURN NEW;
    END IF;
    IF (NEW.scheme, NEW.value, NEW.node_id, NEW.created_at, NEW.created_by)
       IS DISTINCT FROM (OLD.scheme, OLD.value, OLD.node_id, OLD.created_at, OLD.created_by) THEN
        RAISE EXCEPTION 'identifier %:%: only content_hash is writable', OLD.scheme, OLD.value;
    END IF;
    IF OLD.created_by <> brain_actor() AND brain_trust() < 'owner' THEN
        RAISE EXCEPTION 'identifier %:% belongs to another writer', OLD.scheme, OLD.value;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER identifier_write BEFORE INSERT OR UPDATE ON identifier
    FOR EACH ROW EXECUTE FUNCTION identifier_write();

-- Who sees what. FORCE makes the policies bind the owning role as well, so
-- the service sees exactly its caller's clearance; a superuser bypasses them
-- (purges, restores). An edge is visible only when both ends are.
ALTER TABLE node FORCE ROW LEVEL SECURITY;
ALTER TABLE node ENABLE ROW LEVEL SECURITY;
CREATE POLICY cleared ON node
    USING (brain_clearance() @> scope) WITH CHECK (brain_clearance() @> scope);

ALTER TABLE revision FORCE ROW LEVEL SECURITY;
ALTER TABLE revision ENABLE ROW LEVEL SECURITY;
CREATE POLICY cleared ON revision
    USING (brain_clearance() @> scope AND EXISTS (SELECT FROM node n WHERE n.id = node_id))
    WITH CHECK (brain_clearance() @> scope);

ALTER TABLE edge FORCE ROW LEVEL SECURITY;
ALTER TABLE edge ENABLE ROW LEVEL SECURITY;
CREATE POLICY cleared ON edge
    USING (EXISTS (SELECT FROM node n WHERE n.id = src) AND EXISTS (SELECT FROM node n WHERE n.id = dst));

ALTER TABLE identifier FORCE ROW LEVEL SECURITY;
ALTER TABLE identifier ENABLE ROW LEVEL SECURITY;
CREATE POLICY cleared ON identifier
    USING (EXISTS (SELECT FROM node n WHERE n.id = node_id));

ALTER TABLE embedding FORCE ROW LEVEL SECURITY;
ALTER TABLE embedding ENABLE ROW LEVEL SECURITY;
CREATE POLICY cleared ON embedding
    USING (EXISTS (SELECT FROM node n WHERE n.id = node_id));

-- Live edges seen from each end: `rel` reads forwards from `src`, and as the
-- inverse (or the same name, if undirected) from `dst`. Backlinks of X are the
-- rows WHERE from_id = X AND NOT forward. Runs with the caller's policies.
CREATE VIEW neighbor WITH (security_invoker = true) AS
SELECT e.src AS from_id, e.dst AS to_id, e.type AS rel, true AS forward, e.id AS edge_id
FROM edge e
JOIN node d ON d.id = e.dst AND d.deleted_at IS NULL
WHERE e.retracted_at IS NULL
UNION ALL
SELECT e.dst, e.src,
       CASE WHEN t.undirected THEN t.name ELSE coalesce(t.inverse, t.name) END,
       false, e.id
FROM edge e
JOIN edge_type t ON t.name = e.type
JOIN node s ON s.id = e.src AND s.deleted_at IS NULL
WHERE e.retracted_at IS NULL;

INSERT INTO kind (name, description, immutable) VALUES
    ('person',    'A human: the owner, an author', false),
    ('agent',     'An AI agent identity (harness and host)', false),
    ('process',   'An importer, sync job or other program that writes', false),
    ('import',    'One run of a process; props hold its counts and status', false),
    ('note',      'A note written by a person or agent', false),
    ('memory',    'A fact, decision or outcome worth remembering across sessions', false),
    ('tag',       'A tag; tag hierarchies are contains edges', false),
    ('reference', 'A citable work; props are its CSL-JSON item', false),
    ('file',      'A stored file; identifiers give its hash', false),
    ('flashcard', 'A spaced-repetition card; props hold front, back, deck', false),
    ('task',      'Something to do; props hold state, due, scheduled, recur, waiting_on', false),
    ('session',   'An agent session in some harness', false),
    ('message',   'One message of a session, as logged', true),
    ('summary',   'A summary of other nodes (summarizes edges)', true);

INSERT INTO edge_type (name, description, inverse, undirected) VALUES
    ('contains',    'Hierarchy: a session its messages, a note its sections, a tag its subtags', 'part of', false),
    ('links_to',    'A link written in the source''s text', 'linked from', false),
    ('cites',       'A citation', 'cited by', false),
    ('authored',    'A person or agent authored the work', 'authored by', false),
    ('tagged',      'The source carries the tag', 'tag of', false),
    ('about',       'The source is about the destination', 'subject of', false),
    ('produced_by', 'The source was produced in the destination (a session)', 'produced', false),
    ('summarizes',  'The summary condenses the destination', 'summarized by', false),
    ('attached',    'The file is attached to the destination', 'has attachment', false),
    ('supersedes',  'The source replaces the destination, which stays for history', 'superseded by', false),
    ('similar_to',  'Related by content, usually inferred', NULL, true);

-- The service itself, the actor of its own bootstrap writes (the actors for
-- its tokens). The service sets brain.actor to this id while migrating. It
-- no longer sets a clearance (006-tags.sql), so this insert brings its own.
SELECT set_config('brain.clearance', '{pub}', true);
INSERT INTO node (id, kind, title, scope, trust)
    VALUES ('00000000-0000-0000-0000-000000000001', 'process', 'brain service', 'pub', 'owner');
