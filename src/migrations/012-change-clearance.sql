-- Edge events never had endpoint revisions. Don't guess their old visibility
-- from current tags (or from timestamps, which a transaction can share).
-- NULL for existing rows; no backfill or rewrite. Capture all tags, not only
-- today's hiding tags: clearance is evaluated under the reader's settings.
ALTER TABLE change ADD COLUMN endpoint_tags text[];

CREATE OR REPLACE FUNCTION edge_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM brain_change_lock();
    INSERT INTO change (edge_id, op, by, endpoint_tags)
        SELECT NEW.id, CASE WHEN TG_OP = 'INSERT' THEN 'linked' ELSE 'unlinked' END,
               coalesce(NEW.retracted_by, NEW.created_by), s.tags || d.tags
        FROM node s, node d
        WHERE s.id = NEW.src AND d.id = NEW.dst AND s.deleted_at IS NULL AND d.deleted_at IS NULL;
    IF FOUND THEN
        PERFORM pg_notify('brain_change', '');
    END IF;
    RETURN NULL;
END $$;

-- The feed and its after=now cursor both read change under this policy.
-- An event is visible only if the caller can see the subject now AND could
-- see that write. With no hidden tags there is no clearance uncertainty,
-- including for legacy events whose historical evidence isn't available.
ALTER POLICY cleared ON change
    USING (EXISTS (SELECT FROM node n WHERE n.id = change.node_id
                   AND (n.revision = change.revision OR cardinality(brain_hidden()) = 0
                        OR EXISTS (SELECT FROM revision r WHERE r.node_id = n.id AND r.revision = change.revision)))
           OR (coalesce(NOT (endpoint_tags && brain_hidden()), cardinality(brain_hidden()) = 0)
               AND EXISTS (SELECT FROM edge e
                           JOIN node s ON s.id = e.src AND s.deleted_at IS NULL
                           JOIN node d ON d.id = e.dst AND d.deleted_at IS NULL
                           WHERE e.id = change.edge_id)))
    WITH CHECK (EXISTS (SELECT FROM node n WHERE n.id = change.node_id)
                OR EXISTS (SELECT FROM edge e WHERE e.id = change.edge_id));
