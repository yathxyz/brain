-- Notes are projected from their files by the server's edwind (docs/API.md §11).
-- The files hold their history, so brain keeps no old versions of a note.
UPDATE kind SET versioned = false WHERE name = 'note';

-- `brain mirror`, which the projector replaces, wrote the one path of a note
-- as props.source. The projector keeps the paths whose files hold the note's
-- id, props.sources, and takes the mirror's notes over by them.
UPDATE node
   SET props = (props - 'source') || jsonb_build_object('sources', jsonb_build_array(props->'source'))
 WHERE kind = 'note' AND props ? 'hash' AND jsonb_typeof(props->'source') = 'string';
