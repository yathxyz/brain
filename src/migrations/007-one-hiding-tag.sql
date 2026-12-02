-- One hiding tag. 006 put what the old scope `self` held under own and roam,
-- so that the move to tags showed nobody more than before. The owner has
-- since settled on prv alone: what own or roam hid is hidden by prv from
-- here on, and those two tags go. The agents on the owner's hosts now see
-- these records; a caller cleared for nothing still does not.
--
-- Each record is changed as an owner changes one: a new revision where the
-- kind keeps them, and a row in the change feed, so the clients that follow
-- it take the new tags. A database that never had such records is left alone.
SET LOCAL statement_timeout = 0;

DO $$
BEGIN
    IF EXISTS (SELECT FROM node WHERE tags && ARRAY['own', 'roam']) AND NOT 'prv' = ANY (brain_hiding()) THEN
        RAISE EXCEPTION 'migration 007 hides under prv what the tags own and roam hid: declare prv in the service''s hiding setting, with the tokens cleared for it, and start the service again';
    END IF;
END $$;

UPDATE node SET tags = array_remove(array_remove(tags, 'own'), 'roam') || ARRAY['prv']
WHERE tags && ARRAY['own', 'roam'];
