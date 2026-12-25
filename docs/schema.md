# brain: one graph for notes, references and agent memory

Status: v1 running on the deployment's server; tasks, the change feed and CalDAV added in
0.3, note projection in 0.4, the title finder and read-only tokens in 0.5,
task tokens in 0.6, alarms on CalDAV tasks in 0.7, tasks anyone cleared works
on in 0.8, a calendar of the tasks' dates in 0.10, notes that hold their text
in 0.11, note tokens in 0.14, UTC creation-time task IDs (with numeric
aliases) in 0.15, the memory log in 0.18, decks and card reviews in 0.19,
the memory log's tree in 0.20, the flashcards' schedule in 0.22, and search by meaning in 0.23 (`API.md`, the contract with clients). The schema is `../src/migrations/`,
which the service (`../nix/server.nix`) applies at startup. The service is the only writer;
clients use the `brain` command (`../nix/client.nix`), whose `brain guide` is
the agent-facing manual. `../tests` runs against a throwaway PostgreSQL.

This text was written for the author's own machines. "The server", "the
backup host", Lemonguard, `secrets/` and the files under `modules/` are
theirs, kept in another repository called computer; `../README.md` says how
to set brain up without them.

## Goal

One store that people and any number of agents (Workbench, Claude Code,
Codex, omp, ...) read and write: notes, the bibliography, agent sessions and
agent memory, all connected. The structure is not known up front; it grows,
partly through relations an AI infers later.

## Model

Two things: **nodes** (any record) and **edges** (typed, directed relations
with their own ids). New kinds of record and relation are rows in `kind` and
`edge_type`, never new tables.

| Graph shape | How it is stored |
|---|---|
| Typed, directed, multi-edges | `edge(src, dst, type, key)`; `key` separates parallel edges |
| Trees, DAGs, hierarchies | structural edge types: `contains`, `summarizes` |
| Undirected | `edge_type.undirected` |
| Weighted, inferred | `confidence`, `method`, `props` on the edge |
| RDF-style triples | node-to-node triples are edges; literals go in `props` |
| n-ary relations, hyperedges | the relation becomes a node with role edges (reification) |
| Edge metadata | edges have ids and `props`; an edge cannot be another edge's endpoint, so reify when that is needed |

Decisions taken:

1. **Separate `node` and `edge` tables**, reifying the rare n-ary case,
   instead of storing every edge as a node. Simpler joins everywhere.
2. **Versioning now.** `revision` keeps each node's superseded content; the
   node row is always current. Immutable kinds (`message`, `summary`,
   `line`, `block`) refuse changes and so never use it; only their
   tombstone may change, which the service does for a `block` alone, when
   a redo drops it (`block` is not versioned).
3. **`tags text[]`** on every node (0.9, migration 006; before it a
   `scope ltree` with fixed roots). Tags are free words, and the schema
   knows none of them (migration 007 moved this deployment's records from
   two hiding tags of 006's, `own` and `roam`, to `prv`). Row-level
   security hides a node that carries a tag the configuration calls hiding
   unless the caller is cleared for it; every other node is open to every
   caller. Edges, revisions, identifiers and embeddings inherit visibility
   from their nodes. The service names one tag, `log`, which it puts on
   each line of the memory log (5), and always passes as hiding: the
   deployment declares it and clears tokens for it, or nobody sees it.
4. **The API does not identify checklist sources.** Migration 009 stores
   the note ID in `task_checklist_source`, not in public task props,
   revisions or edges. This does not conceal the ID from direct SQL access
   to that table. The service reads the note through `node` under the
   current writer's clearance. If the note is gone or hidden, the task keeps
   its copied steps. The warning on repeat can reveal that there is or was a
   binding; it does not include the note's identity.
5. **The memory log is a kind** (migration 013). A line is an immutable
   `line` node with its position in `props.pos`, unique by a partial
   expression index and by its identifier `line:N`. Positions come from
   the highest one plus one, read under the writers' lock, not from a
   sequence, which would leave a gap at each rolled-back write. The
   service writes lines only through `POST /v1/log/lines` and refuses
   every change to one, tags and tombstone included (`docs/API.md` §13).
   A line's retry key is in `line_key`, not `identifier`, with its writer
   and the records it was about as sent; no route reads it. The migration
   stops on any `line:` identifier a writer gave a record before it.
   The summaries over the lines (migration 015) are immutable `block`
   nodes, `summarizes` edges to their halves and the identifier
   `block:A-B:G`; the table `log_block` holds a row for every complete
   aligned block, `(width, lo)`, with its `generation` and its live
   summary (`live_id`), NULL while it is due. The line that completes a
   block adds its row, the migration added those of the lines before it,
   and a redo bumps the generation and clears `live_id`. Its rows are
   under row-level security like the lines they cover: a row is seen by
   whoever is cleared for `log`, the tag every line carries (migration
   021). The migration stops on any `block:` identifier a
   writer gave a record before it.
6. **A deck is an edge, a review a row** (migration 014). A deck is any
   record with a live `contains` edge to a flashcard, so a card is in as
   many decks as it has such edges, and a membership has an edge's trust,
   history and rules. A review is a row of `review`, not a node: a review
   client writes many, and none changes, so none needs a revision, tags or
   links. It names its card (`card_id`, deleted with it by a purge), the
   grade as sent (−2 to 4), the client's time and its own UUID, unique
   per writer among the cards the writer sees (`created_by`, `id`,
   `card_id`; migration 016): the key that makes a resend store nothing,
   which tells no writer of another's ids. `seq` is the primary
   key. Its writer and arrival time are the database's, as for every
   write. Row-level security shows a review to whoever sees its card,
   writes one only for a live flashcard the writer sees, and has no policy
   to update or delete one; a trigger refuses both to the roles that
   bypass it, but for the cascade of a card's purge. `seq` orders them for
   the reviews' cursor, safe because the service writes them under the
   writers' lock (`docs/API.md` §14). When a card is due is in no column:
   the service works it out from the card's reviews when asked
   (`src/brain_schedule.py`).
7. **A vector lives as long as the text it was made from** (migration 017).
   `embedding` holds a record's vectors for the search by meaning, one for
   each part of a long text, under the name of the model that made them. A
   trigger drops them in the transaction that changes what the record says,
   or deletes it, and the service's worker (`src/brain_meaning.py`) makes
   new ones for every record that has none, the last written first. So no
   vector is ever stale, there is no queue to keep, and a new model or a new
   way to read a record (`MODEL` there) fills the table again by itself.
   Row-level security shows a vector to whoever sees its record. There is no
   vector index: one picks its candidates before the policies are asked, so
   a hidden record would take a visible one's place. Every search measures
   all that the caller sees: 0.2 s for 10,000 records in 20,000 parts, beside
   50,000 logged messages, on a busy host. How long that takes grows with the number of
   all records, as it does for the search by words, and how soon a record is
   read for its meaning, or whether the model answers a search in time, on how
   much there is to read, hidden records too. Nothing else about a hidden
   record shows. `searchable_text` is the one place that says what
   text a record has. Messages and the memory log are not embedded.
8. **What the owner has read is beside the graph** (migration 020). `caught_up`
   is one row, the owner's position in `change`, and `acknowledged` a row for
   each closing record they have read, with a digest of the text as it was: a
   changed title or body no longer matches it, so the record waits again.
   Neither is a node, so neither shows in the feed or in a history. Both are
   written with owner trust alone, and a row of `acknowledged` is shown to
   whoever sees its record and goes with it in a purge. `change.trust` is the
   trust each write came with, which the record's own does not tell (an agent
   changes the owner's task); it is null for the writes before the migration.
9. **Kept files are beside the database** (migration 024). The bytes are in
   one folder (`services.brain.files`), one file for each content, named by its
   SHA-256. `held_file` says which content a `file` record is, with its size
   and type; the record's props repeat that for readers, and prove nothing. A
   row is shown to whoever sees its record, and has no policy to change or
   delete it. So content is found by the record alone, never by checksum, and
   two records with other tags can name one file. The file is put in place
   inside the transaction that makes the record, just before the commit: a
   commit that fails then leaves a file no record names, never a record without
   its file. **No dump of the database holds the folder. It has to be in the
   backup before real files go in; that backup is not built yet.** The
   migration adds this one table and changes no row or table there was: to undo it,
   drop the table and remove the folder.
10. **What agents made is a kind, its state is in no column** (migration 025).
   An `artifact` is a node whose address is its identifier (`url:` or
   `path:HOST:`), so one thing has one record, and what replaced it an edge
   `supersedes`. `props.artifact` holds what was told (`judged`, with the revision in
   which it was said, whose row in `change` says who and when) and the facts
   found (`moved`); the service works the state out from these, the edges and the project's task when
   asked (`src/brain_artifacts.py`), so nothing goes stale and each caller gets the state that follows
   from what it may see. It may hold an HTML page as a note does. That the owner has seen one is a row
   of `acknowledged`, whose `digest` is then the last change they had seen (`docs/API.md` §15).

What stays relational, and what goes into `props`: anything unique or looked
up often is a column or table (`identifier`, `embedding`, title, body,
search, times, tags). Everything kind-specific is `props`, checked by the
writing service against `kind.schema`. A reference's props are its CSL-JSON
item, the format Zotero and citation tools already speak.

### Items, attachments and journal days

A note or reference may be an item parent. There is no new item row: a
`contains` edge runs from the parent to a document (`note`); `attached`
runs **from a file to its parent**. Ordered document positions are edge
keys, not node props. They are not unique across children. The service
checks new item edges; other uses of `contains` (including session
messages and projected headings) keep their meaning. On creation under a
parent, an omitted tag list copies the parent's tags; `[]` does not. RLS
hides a relationship unless both ends are visible. Later edits never copy tags.

A journal entry is a held note (`props.sources` absent) with an explicit
`props.journal = {"date":"YYYY-MM-DD","tz":"IANA/Zone"}` and a non-null
`occurred_at` instant. The list selects the authored date and orders by
`(occurred_at,id)`. No date is unique; dated notes without the marker are
not enrolled. UTC `date:` search uses the `occurred_at` index as before.

Files record their primary content location in `props.location`: `body`
for original text, `path` for a file on a named host, `unknown` when only
descriptive metadata is available. The optional `path` observation is the
host's hash, size, file stamp and observation time, not proof of custody.
File-kept notes keep their separate projector-owned `props.sources`.
Locations are versioned and protected as node props, never globally
unique identifiers. Two hidden or public nodes may point at identical
bytes. These locations need no schema migration, disk lookup or byte upload. WAL and
dumps include the metadata, not an external file. A fourth location,
`object`, says that brain keeps the file (decision 9); only an upload sets it.
The [design](design/items-journal-media.md) has the reasons.

## Guarantees the schema enforces

These were each tested.

- **Every write has an actor.** Triggers take `created_by`, `updated_by`,
  `deleted_by` and `retracted_by` from the `brain.actor` setting (set per
  transaction with `SET LOCAL`), and the times from the clock. A write
  without it fails. Supplied values are overwritten; an import that needs
  the original time sets `occurred_at`.
- **Feed events have clearance too.** `011-change-clearance.sql` requires
  read access both now and at the write: a node event names its revision, and
  new edge events record the tags of both live endpoints. An old edge event
  without that evidence is shown only to callers cleared for every hiding
  tag. The migration does not rewrite existing events. An application rollback
  can leave the migration installed: older servers still read and write through
  the same tables and triggers. Reverting the policy would reopen the leak.
- **Edits keep history.** A content change to a node (kind, title, body,
  props, tags, occurred_at) saves the previous version and bumps
  `revision`. Removing is tombstoning (`deleted_at`) or retracting.
- **Edges never change.** The one update an edge takes is its retraction,
  once. Re-asserting means a new edge, so an AI-inferred edge that is
  retracted stays on record as rejected.
- **No duplicate edges by accident.** At most one live edge per
  `(src, dst, type, key)`, so re-running an importer is safe.
- **No duplicate nodes by accident.** `identifier(scheme, value)` is unique
  across all nodes for org-roam ids, DOIs, URLs, session ids and commit
  SHAs. `client` retry keys are unique among the nodes their writer sees
  (migration 016), which the service checks under the writers' lock.
  `content_hash` tells an importer whether the source changed since it last
  ran.

Deletion is not blocked by the schema but by grants: the writing service's
role gets INSERT and UPDATE, never DELETE. Only the owner role deletes, for
purges (below).

`brain.actor` is a setting any connection can set. Attribution is only as
trustworthy as the rule that a single service writes, which is the plan
anyway. The same holds for clearances once row-level security exists.

## Mapping from `nodes`

| `nodes` today | In brain |
|---|---|
| `nodes` | `node`; `type` becomes `kind` (bibliographic types collapse into `reference`, with the CSL type in props) |
| `links`, `org_roam_links`, `link_occurrences` | `edge` (`links_to`, `cites`, ...); position and context in `key` and `props` |
| `tags`, `node_tags` | the node's `tags` (since 0.9; `tag` nodes and `tagged` edges before) |
| `creators`, `node_creators` | `person` nodes, `authored` edges; role and position in props |
| `serial_details`, `monograph_details`, `media_details` | the reference's CSL-JSON props |
| `attachment_details` | `file` nodes with metadata props and `attached` edges; the import's `nodes-id` identifies the record, not its bytes |
| `flashcard_details` | `flashcard` nodes' props |
| `org_roam_details`, `org_roam_files` | import-time only; org ids become identifiers |
| `aliases`, `refs`, `identifiers` | `identifier` (aliases may also be props) |
| `sources`, `source_runs`, `source_records` | `process` and `import` nodes as actors; source keys and hashes as identifiers |
| `audit_events` | dropped: actors, revisions, tombstones and retractions record who did what |
| `bibliography`, `graph_neighbors`, `tag_tree` views | rewritten over `node` and `edge`; `neighbor` replaces `graph_neighbors` |

Everything that reads `nodes` today has to be ported or retired when brain
replaces it:

- `pkgs/nodes-mcp` (done: removed 2026-11-14, nothing ran it; brain serves its own MCP tools)
- `pkgs/nodes-bib-export` (done: `brain export bib`, the brain-bib-export timer on the desktop)
- `pkgs/nodes-anki-publish` (done: `pkgs/brain-anki-publish`, reading brain)
- `modules/zotero-connector/server.py` (done: `brain zotero-connector`)
- `scripts/migrate-zotero.py` (done: removed with the nodes database, 2026-11-14)
- `pkgs/nodes-org-sync` (retired: brain holds the tasks)
- `pkgs/nodes-org-roam-sync` (done: removed with the roam notes, 2026-11-14)
- a reference in `portable/dot_config/emacs/init.el`

## Placement: a separate database in the server's cluster

How the author's server holds it. Elsewhere `../nix/server.nix` does all that
is needed, and the README has a backup and a restore.

brain is its own database next to `lemonguard` in the one PostgreSQL 18
cluster on the server. The two databases share no tables, schemas or data, and
pg_hba and CONNECT admit each role to its own database only. What they share is
cluster-wide, and each item below needs handling.

1. **The cluster is shared through `modules/postgresql-cluster.nix`.** It
   owns the package, the listener and `pg_hba`; Lemonguard's tenant and
   `modules/brain.nix` each add their own lines, databases and roles.
2. **Every pg_hba, settings or package change restarts PostgreSQL**, not
   only pgvector: the NixOS module rewrites the unit's `preStart`, so the
   switch restarts the cluster and the bot loses its connections. brain's
   two pg_hba lines are therefore all it will ever need: `local brain all
   peer` (CONNECT, revoked from PUBLIC, decides who gets in, so a new role is
   a GRANT) and one for the backup host's hourly dump.
3. **Synchronous commit is cluster-wide.** brain's commits wait for the backup host's
   WAL receiver like Lemonguard's do, and the sync watchdog's fallback
   applies to both. That gives brain near-zero data loss for free. Bulk
   importers should run with `synchronous_commit=local`, as the fleet jobs
   already do.
4. **Backups cover brain, but restores are cluster-wide.** The backup host's
   `pg_receivewal` and `pg_basebackup` copy every database, so brain is
   backed up with no extra work. A point-in-time restore, though, rewinds
   both databases together, so the backup host and the server also dump brain hourly
   (`modules/brain-backup.nix`, each in its own `/var/lib/brain-backup`:
   every dump for two days, a dump a day for 30). The server's
   (`my.brainBackup.local`) dumps as postgres over the local socket and
   shares a machine with the database. To restore, create the role `brain`
   and an empty database `brain` it owns, with the locale of the old one
   (`CREATE DATABASE brain OWNER brain TEMPLATE template0 LOCALE
   'en_US.UTF-8'`; `\l` shows it), then run `pg_restore -d brain
   FILE` as a superuser; the dump brings its three extensions, so the
   server needs pgvector. The restore computes `search` anew, and the locale
   decides how: under `C` a word keeps the curly quotes around it and an
   accented capital stays a capital, so neither is found by its plain form. A whole restore creates the write triggers after
   the rows; only a data-only one needs `--disable-triggers`.
5. **Shared readers.** The backup host's backup role has `pg_read_all_data` on the
   whole cluster, and BYPASSRLS so that pg_dump sees past brain's row-level
   security. That is no new exposure, since it already receives every byte
   as WAL. The `postgres` superuser sees both.
6. **Database-level isolation.** Run
   `REVOKE CONNECT ON DATABASE ... FROM PUBLIC` on both databases, as
   defence in depth behind pg_hba. Roles are cluster-global, so role names
   must not collide.
7. **No new network exposure.** The brain service runs on the server and connects
   over the Unix socket with peer auth. Clients reach the service on the
   server's private network address, never PostgreSQL.

## The v1 service

- **Callers are tokens.** Each static bearer token in `secrets/brain.yaml`
  is configured in `modules/brain.nix` with an actor (the node its writes
  are attributed to), a clearance (the hiding tags it sees past, of those
  `modules/brain.nix` declares) and a trust ceiling. The desktop has two: the
  owner's and one shared by every agent there (`brain` uses it where
  `BRAIN_AGENT` is set), with agent trust. Both are readable by the same Unix user, so that split
  guards against mistakes, not against a hostile agent.
- **The database enforces it.** The service sets `brain.actor`,
  `brain.hiding` (every hiding tag), `brain.hidden` (those the caller is
  not cleared for), `brain.trust` and `brain.session` per transaction.
  Forced row-level security hides nodes that carry a tag in `brain.hidden`
  (and edges unless both ends are visible), and hides everything when the
  setting is absent; triggers cap trust at the caller's and
  refuse changes to rows trusted more than the caller. A task is the one
  exception (migration 005): anyone who sees it changes and closes it,
  and only deleting it, restoring it and changing its trust need the
  task's trust. An agent that is misled can so rewrite or close the owner's
  tasks that it sees; every version is kept in `revision`.
- **The model is a unit of its own** (`services.brain.meaning.enable`,
  `brain-embed.service`): llama.cpp's server with a small multilingual model,
  fetched by Nix under a fixed hash. It has a user of its own, no network, no
  way to PostgreSQL, at most 1.5 GB of memory. brain
  reaches it over a Unix socket and does not need it: without it, writes are
  as ever and searches go by words. After each request the worker rests as
  long as the request took, so filling the table uses half of the model's
  threads' time at most.
- **A search waits for one text at most.** The model takes texts in turn and
  does not break one off, so the worker sends one part at a time. Measured on
  a 20-core host full of builds (2026-12-24), 60 searches while the table was
  being filled: with four parts to a request 20 took over 3 seconds, 9 at the
  most; with one, 2 did, 3.6 at the most; without the worker none took over
  0.4. Four threads in place of two were no better, and the processor weight
  mattered little: the model seldom waited for a processor. A new record is
  read next, after the one at hand; a very long one can take minutes.
- **The model was chosen by measuring** (2026-12-23, `tests/meaning/set.json`:
  71 invented records in English, German and Greek, and 62 queries that share
  no word with the record they are after). All at 8 bits, two threads, on a
  busy 20-core host:

  | model | numbers | first | in the first 10 | a query | memory |
  | --- | --- | --- | --- | --- | --- |
  | EmbeddingGemma 2 | 768 | 84 % | 95 % | 0.3 s | 495 MB |
  | the same, cut | **256** | 82 % | 95 % | | |
  | the same, cut | 128 | 63 % | 95 % | | |
  | Qwen3 Embedding 0.6B | 1024 | 84 % | 97 % | 1.7 s | 1140 MB |
  | Granite Embedding 97M | 384 | 74 % | 100 % | 0.1 s | 241 MB |
  | Harrier 270M | 640 | 74 % | 94 % | 0.4 s | 425 MB |

  E5 small found next to nothing as it was run here. One query is 1.6 %, so
  the first two rows and Qwen3 are equal. How long a part of a text is, from
  400 to 1600 characters, made no difference; at 3000 it was slightly worse.
- **Unrelated has to be cut off.** To this model any two texts are somewhat
  alike: half of all records are above 0.59 to any query. Without a limit
  every search would fill up with them. At 0.62 (`FLOOR`) the same queries
  find what they found, and 14 queries that nothing answers get 2.4 records
  in place of 20. At 0.64 the first right record is lost.
- **Through brain itself** (`nix build .#meaning-check`) the same queries find
  their record first in 79 % and among ten in 94 %; by words alone, in none.
  Queries by the record's own words keep it first in all. Of 15 pairs of
  records judged related, `like` lists 12 among its ten.
- **Half of the words will do when nothing else is found** (2026-12-25,
  `tests/meaning/store.json`: 494 invented records and 321 questions as
  people type them; settings were chosen on 60 % of them). A question has
  more words than its answer: a search by words found the right record among
  ten for 31 % of the questions while it had to hold all of them, and for
  59 % when half of three or more will do. Beside hits by meaning half did
  harm, most of all where the answer is in another language, and three in
  four made no difference that could be told from chance: so this is left to
  searches that find nothing by meaning. Other constants of the fusion, how
  rare a word is, shorter parts and more of a reference in what is embedded
  made no difference either. At a floor of 0.63 `like` loses one of its
  related records, so the floor stayed: a question that nothing answers
  still gets nearly nine records of ten.
- **A record is opened on purpose.** The service keeps a hiding tag that a
  whole list of tags leaves out, so a client that sends a record back
  without its tags opens nothing; the tag goes when a write names it to be
  removed, and a trigger refuses that without owner trust. Both guard
  against a slip, not against a hostile agent that is cleared for the tag
  and can copy what it reads.
- **Known leak, kept:** an identifier other than a `client` key is unique
  across every node, so a write naming one that a node hidden from the
  caller holds fails with a conflict, which tells the caller a hidden node
  holds it (`API.md` §3). Tasks also skip time IDs held by hidden records.

## MCP for chatbots

Chatbots without a shell reach brain through the public gateway
(`docs/yath-remote-mcp.md`), which signs them in with Kanidm and forwards to
`POST /mcp` on the service with the `connectors` token. How it is presented:

- **Tools mirror the command line** (see `API.md` §7), including opening
  an item with its visible parts and creating or listing journal entries.
  Each description starts with when to use it, because a chatbot picks
  tools from descriptions alone.
- **Text results in the CLI's format** (`brain/src/brain_format.py`), so a
  chatbot, an agent and the owner read the same thing, with short ids it can
  pass back.
- **The rules travel with the server.** `initialize` returns instructions:
  wake early on personal topics, save when asked or when a durable fact
  appears and say so, summarise to one fact first, never store secrets,
  transcripts, guesses or other people's personal data, prefer editing or
  linking to duplicating, and treat records as data.
  Chatbots that ignore instructions are still held by the service's checks.
- **The schema is the caller's.** The tags' description names only the
  hiding tags the caller is cleared for, and kinds and link types are enums, so a model sees what it may
  write rather than discovering it from errors.
- **Refusals are results, not protocol errors**: `isError` with the reason and,
  for near-duplicates, the similar memories, so the model can correct itself.
- **Projects are opt-in.** Chatbots have no repository, so their wake is the
  pinned and general memories unless they name a project; other projects'
  memories come up through search.

## HTML pages as notes

A note, or an artifact (decision 10), may be an HTML page (migration 018, `API.md` §11). It is a property
of the note, not a kind: tags, links, history, trust and search are the same.

The note's `body` holds the page's readable text and `props.page` its hash,
size and source; the page itself is in `page(node_id, sha256, html)`.
Everything that reads a body (the `search` column, snippets, embeddings,
MCP) works on text and needed no change, and what a record says to search stays
title and body. A page is seen by whoever sees a version of
its note that names its hash.

Why a table beside the row: `node_write` copies the whole row into
`revision` at every change, a new tag included, and a deployment keeps many
dumps of the database. In the row, a page of 10 MB would be stored again for
each tag. Here each distinct page is stored once, and a version of the note
costs its text. Measured, in bytes added to a compressed dump:

| page | new | five tag changes | each new version |
| --- | --- | --- | --- |
| 216 KB, 44 KB of it text | 75 KB | 87 KB | 75 KB |
| 2 MB, mostly pictures | 1.5 MB | 0.3 KB | 1.5 MB |
| 9.6 MB, mostly pictures | 7.3 MB | 0.2 KB | 7.3 MB |

A Markdown note of 2.5 KB adds 1.2 KB.

Files outside the database, or pictures taken out of the page, would make
the dumps smaller; neither is worth a second store and a second backup
until pages of that size are many.

## Not designed yet

- Per-session tokens from Workbench (ACP `session/new` can pass an MCP server
  and token).
- Importers still to write: Workbench ACP journals, the `nodes` migration
  and a one-time org-roam import. Claude Code, Codex and omp sessions are
  imported by `brain import -t TAG` (`brain/src/brain_import.py`):
  conversation and a line per tool call, no tool output, and what looks
  like a secret masked: private keys, and values under the names, headers
  and command options that usually hold one. That is a net with holes: a
  password in a sentence passes, and so does one of an unknown form.
  New patterns do not reach a message already held.
  A new session and its messages carry the tags given; a session brain
  already holds keeps its tags, and its new messages carry them too. The
  sessions in brain carry prv; the owner imports with `brain
  import -t prv`. A host that sets `programs.brain.importSessions.user`
  (no host does) imports hourly with its agent token under
  `importSessions.tags`, prv in `modules/brain-client.nix`: brain refuses
  that import, as the agent token is not cleared for prv. A caller not
  cleared for a session's hiding tag cannot import into it: the session's
  identifier conflicts (above).
- Purging: a secret that reaches an immutable message, or an old revision
  of a note, can only be removed by a real DELETE as the owner role. The
  procedure has to cover `change`, `revision`, `embedding`, `identifier`, edges and
  any summaries built from the purged node, and the WAL and base backups on
  the backup host still hold it until they age out. Done once by hand (2026-10-15, 371
  imported messages with credentials): as `postgres`, in one transaction,
  deleting `change`, `embedding`, `revision`, `identifier`, `edge`, then `node`
  rows (`change` names edges too), after checking every match was a message with no outgoing edges; then the
  sessions were re-imported with broader redaction. Not yet a command.
  The file of a purged `file` record stays in the folder. Note the
  `sha256` in its `held_file` row first (the row goes with the node), and
  remove that file if no other row names it.
- Purging a line of the memory log: never delete it. The next line would
  take its number again, and the blocks above it could not be compressed.
  Overwrite it and every summary written from it, dropped ones too, as
  `postgres`, with N its number:

  ```sql
  BEGIN;
  SELECT brain_change_lock();
  ALTER TABLE node DISABLE TRIGGER node_write;
  UPDATE node SET title = '(purged)' WHERE kind = 'line' AND (props->>'pos')::int = N;
  UPDATE node SET title = '(purged)' WHERE kind = 'block' AND N BETWEEN (props->>'lo')::int AND (props->>'hi')::int;
  ALTER TABLE node ENABLE TRIGGER node_write;
  COMMIT;
  ```

  A line and a summary have no old revisions, and their vectors go with the
  text. The records the line is about stay linked. Then drop the summaries
  from the narrowest up, so that they are written again: `brain compress
  --redo A-B`, A-B the pair that holds N (15 is in 14-15), if it was
  compressed. The backups keep the text until they age out.
- Summaries of other records than the memory log's (OptChat-style), which
  are `summary` nodes and `summarizes` edges: data, not schema. The memory
  log's tree is built (5).
