-- A retry key tells nothing of a record hidden from the caller. A client:
-- identifier was unique across every record, so a writer that sent a key a
-- hidden record held was refused, and learned that the record exists; the
-- same with a review id and a review of a card hidden since. From here on
-- such a key is taken as a free one: the write is stored, and the key names
-- both records, the hidden one too. A key held by a record the writer sees
-- is still refused, or answered with that record; the service checks that
-- under the writers' lock (brain_change_lock), since an index sees every row.
--
-- Every other identifier (a DOI, a URL, a session, a task's own number) is
-- the thing's own name and stays unique across all records.
--
-- The index for lookups is on the old key's columns alone: with node_id in
-- it, a value close to the size limit of an index row would stop the upgrade.
ALTER TABLE identifier DROP CONSTRAINT identifier_pkey;
CREATE INDEX identifier_lookup_idx ON identifier (scheme, value);
CREATE UNIQUE INDEX identifier_name_idx ON identifier (scheme, value) WHERE scheme <> 'client';

-- As in 012, naming the index above.
CREATE OR REPLACE FUNCTION mint_task_id(nid uuid, candidate timestamp) RETURNS timestamp
LANGUAGE plpgsql AS $$
BEGIN
    LOOP
        -- The index also sees identifiers hidden by RLS and arbitrates
        -- concurrent inserts. An aborted writer leaves the second available.
        IF candidate >= timestamp '10000-01-01' THEN
            RAISE EXCEPTION 'task id is outside the four-digit year range';
        END IF;
        INSERT INTO identifier (scheme, value, node_id)
            VALUES ('task', to_char(candidate, 'YYYYMMDD-HH24MISS'), nid)
            ON CONFLICT (scheme, value) WHERE scheme <> 'client' DO NOTHING;
        IF FOUND THEN
            RETURN candidate;
        END IF;
        candidate := candidate + interval '1 second';
    END LOOP;
END $$;

-- Two reviews under one id are of two cards, one of them hidden from the
-- writer when the second was sent.
ALTER TABLE review DROP CONSTRAINT review_created_by_id_key, ADD UNIQUE (created_by, id, card_id);
