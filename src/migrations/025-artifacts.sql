-- What agents made for the owner: a page, a film, a build, a report, wherever
-- it is kept (docs/API.md §15). The record is a node like any other; what it
-- says of the thing is in its props, and its state is worked out when asked.
INSERT INTO kind (name, description, immutable, versioned) VALUES
    ('artifact', 'Something agents made for the owner, e.g. a page, film or build; props say where it is', false, true);

-- Who linked two records and when is read from the feed, by the link.
CREATE INDEX change_edge_idx ON change (edge_id) WHERE edge_id IS NOT NULL;
