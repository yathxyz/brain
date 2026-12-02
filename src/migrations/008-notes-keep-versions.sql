-- 004 turned versions off for notes because their files held the history.
-- A note may now hold its own text in brain (docs/API.md §11), and an
-- overwritten body must be kept as any other record's is. A projected note
-- gets small revisions too: its title, tags and props, without a body.
UPDATE kind SET versioned = true WHERE name = 'note';
