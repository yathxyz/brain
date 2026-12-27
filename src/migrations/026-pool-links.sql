-- Links between pages of a collection that people try things in: parts, what is
-- built of them, what happened when somebody tried it, and what that supports
-- (docs/API.md §4, `link:`). Nothing in the service treats them specially.
INSERT INTO edge_type (name, description, inverse, undirected) VALUES
    ('needs',         'The destination must be right before the source',        'needed by',    false),
    ('goes_with',     'Chosen or tuned together',                               NULL,           true),
    ('fights_with',   'More of one spoils the other',                           NULL,           true),
    ('uses',          'The source is built of the destination',                 'used by',      false),
    ('trial_of',      'The source tells what happened when somebody tried the destination', 'tried in', false),
    ('after',         'The source follows the destination and answers it',      'followed by',  false),
    ('supported_by',  'The destination is evidence for the source',             'supports',     false),
    ('contradicted_by', 'The destination is evidence against the source',       'speaks against', false);
