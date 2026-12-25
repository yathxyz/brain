-- A row of log_block was seen by whoever sees the line at its position. Under
-- row-level security that question reads every line of the log, once for each
-- block looked up, and a wake looks up some 200. Every line carries the tag
-- log and no other, so the tag alone says the same, and a purged line no
-- longer takes the blocks that start at it out of sight.
DROP POLICY cleared ON log_block;
CREATE POLICY cleared ON log_block
    USING (NOT ('{log}'::text[] && brain_hidden())) WITH CHECK (NOT ('{log}'::text[] && brain_hidden()));
