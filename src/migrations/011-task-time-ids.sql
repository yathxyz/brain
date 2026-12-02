-- Keep numeric task identifiers as lookup aliases. Only the time id is shown.
LOCK TABLE node IN SHARE ROW EXCLUSIVE MODE;

CREATE UNIQUE INDEX identifier_task_time_node_idx ON identifier (node_id)
    WHERE scheme = 'task' AND value ~ '^[0-9]{8}-[0-9]{6}$';

CREATE FUNCTION task_id(nid uuid) RETURNS text
LANGUAGE sql STABLE RETURN (
    SELECT value FROM identifier WHERE node_id = nid
        AND scheme = 'task' AND value ~ '^[0-9]{8}-[0-9]{6}$'
);

CREATE FUNCTION mint_task_id(nid uuid, candidate timestamp) RETURNS timestamp
LANGUAGE plpgsql AS $$
BEGIN
    LOOP
        -- The primary key also sees identifiers hidden by RLS and arbitrates
        -- concurrent inserts. An aborted writer leaves the second available.
        IF candidate >= timestamp '10000-01-01' THEN
            RAISE EXCEPTION 'task id is outside the four-digit year range';
        END IF;
        INSERT INTO identifier (scheme, value, node_id)
            VALUES ('task', to_char(candidate, 'YYYYMMDD-HH24MISS'), nid)
            ON CONFLICT (scheme, value) DO NOTHING;
        IF FOUND THEN
            RETURN candidate;
        END IF;
        candidate := candidate + interval '1 second';
    END LOOP;
END $$;

CREATE OR REPLACE FUNCTION task_identifier() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind = 'task' AND task_id(NEW.id) IS NULL THEN
        PERFORM mint_task_id(NEW.id, date_trunc('second', NEW.created_at AT TIME ZONE 'UTC'));
    END IF;
    RETURN NULL;
END $$;

DROP SEQUENCE task_number;

DO $$
DECLARE
    task record;
    next_second timestamp;
BEGIN
    -- Once a second is shifted, the entire range up to it has been taken
    -- for any subsequent creation in that range. Don't scan it repeatedly.
    FOR task IN SELECT id, created_at FROM node WHERE kind = 'task' ORDER BY created_at, id LOOP
        next_second := mint_task_id(task.id, greatest(next_second,
            date_trunc('second', task.created_at AT TIME ZONE 'UTC'))) + interval '1 second';
    END LOOP;
END $$;
