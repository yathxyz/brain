-- Before this key was reserved, a task writer could store any value in it.
-- Remove collisions, even on tombstoned tasks, which can later be restored.
-- Equal closed and last_done stamps are not evidence of a final completion;
-- only a completion witnessed after this migration may set the mark.
UPDATE node SET props = props - 'date_list_exhausted_through'
WHERE kind = 'task' AND props ? 'date_list_exhausted_through';
