-- What a search by words reads (001): a reference is found by the names of its
-- authors and editors too, and a letter is one letter however it was typed (é,
-- or e and an accent, as in file names from a Mac). The table is rewritten,
-- which takes as long as it takes. It does not wait for ever behind another
-- program's open transaction: the service starts again and tries.
-- 0.26.0 had this as 022-search-authors.sql, which read every field of an
-- author. A database that ran that one runs this one too.
SET LOCAL statement_timeout = 0;
SET LOCAL lock_timeout = '1min';
DROP INDEX node_memory_title_trgm;
ALTER TABLE node ALTER COLUMN search SET EXPRESSION AS (
    setweight(to_tsvector('english', normalize(coalesce(title, ''))), 'A') ||
    setweight(to_tsvector('english', normalize(left(coalesce(body, ''), 100000))), 'B') ||
    setweight(to_tsvector('english', CASE WHEN kind = 'reference' THEN normalize(left(
        jsonb_path_query_array(coalesce(props->'author', '[]') || coalesce(props->'editor', '[]'),
            '$[*] ? (@.type() == "object").keyvalue() ? (@.key == "family" || @.key == "given" || @.key == "literal"
             || @.key == "suffix" || @.key == "dropping-particle" || @.key == "non-dropping-particle").value')::text,
        20000)) ELSE '' END), 'C')
);
-- The titles that a new memory is compared with (002), read the same way.
CREATE INDEX node_memory_title_trgm ON node USING gin (normalize(title) gin_trgm_ops) WHERE kind = 'memory';
-- PostgreSQL forgot what it knew of the column, and would not notice by itself.
ANALYZE node;
