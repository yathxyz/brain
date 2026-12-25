-- The rule that a task never waits for one hidden from some who see it (019)
-- can now be asked for once all records of a retag are written, instead of
-- after each: retagging both ends of a wait at once is allowed, whichever is
-- written first. Everywhere else it is asked at once, as before.
DROP TRIGGER task_wait_tags ON node;
CREATE CONSTRAINT TRIGGER task_wait_tags AFTER UPDATE OF tags ON node
    DEFERRABLE INITIALLY IMMEDIATE
    FOR EACH ROW WHEN (NEW.kind = 'task' AND NEW.tags IS DISTINCT FROM OLD.tags)
    EXECUTE FUNCTION task_wait_tags();
