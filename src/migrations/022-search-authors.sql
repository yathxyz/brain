-- What a search by words reads (001): a reference is found by its authors and
-- editors too, and a letter is one letter however it was typed (é, or e and an
-- accent, as in file names from a Mac). The table is rewritten, which takes as
-- long as it takes; nothing but this column changes. It does not wait for ever
-- behind another program's open transaction: the service starts again and tries.
SET LOCAL statement_timeout = 0;
SET LOCAL lock_timeout = '1min';
ALTER TABLE node ALTER COLUMN search SET EXPRESSION AS (
    setweight(to_tsvector('english', normalize(coalesce(title, ''))), 'A') ||
    setweight(to_tsvector('english', normalize(left(coalesce(body, ''), 100000))), 'B') ||
    setweight(to_tsvector('english', CASE WHEN kind = 'reference' THEN normalize(left(
        jsonb_path_query_array(coalesce(props->'author', '[]') || coalesce(props->'editor', '[]'), '$[*].*')::text,
        20000)) ELSE '' END), 'C')
);
