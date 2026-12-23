-- An HTML page kept as a note. The note's row holds what brain reads of the
-- page: its readable text is the body, so search, snippets, history, MCP and
-- everything else that reads a body needs to know nothing of HTML, and
-- props.page says that it is a page and which one (format, sha256, size,
-- source). The page itself, byte for byte, is here: once for each distinct
-- content its note has had, however many revisions name it. A page can be
-- megabytes, and node_write copies the whole row for a new tag.
CREATE TABLE page (
    node_id uuid NOT NULL REFERENCES node(id) ON DELETE CASCADE,
    sha256  text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    html    text NOT NULL,
    PRIMARY KEY (node_id, sha256)
);

-- A page is seen with a version of its note that names it: the note as it is
-- now, or an old version whose own tags allow it (006). A page of a version
-- the caller may not see is not there for them.
ALTER TABLE page ENABLE ROW LEVEL SECURITY;
ALTER TABLE page FORCE ROW LEVEL SECURITY;
CREATE POLICY cleared ON page
    USING (EXISTS (SELECT FROM node n WHERE n.id = node_id AND n.props->'page'->>'sha256' = sha256)
           OR EXISTS (SELECT FROM revision r WHERE r.node_id = page.node_id AND r.props->'page'->>'sha256' = sha256))
    WITH CHECK (EXISTS (SELECT FROM node n WHERE n.id = node_id AND n.props->'page'->>'sha256' = sha256));
