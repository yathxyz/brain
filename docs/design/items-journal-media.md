# Items, journal entries and media — 2026-12-10

## An item is a view, not another kind
Use a `reference` for a citable item or a `note` for a collection with its own
Markdown introduction. A journal entry can have a video. Projected notes
keep their text in files; the parent doesn't hold a second copy of any part.

- To order documents, link `parent contains note` with key `doc:000010`,
  `doc:000020`, etc. Exactly six ASCII digits after `doc:`. Leave gaps to
  insert later. The service reserves this prefix on `contains`: check the
  live endpoint kinds, reject self-links and malformed keys when writing.
  Ordinary `contains` still works for session messages and projected sections.
- Read direct note children with these keys first, in key order. Include
  unkeyed note children next (older Zotero records); other keys are not
  document positions. A Zotero save should use the source's note order.
  For media, keep Zotero's direction: `file attached parent`. New attachments
  need live endpoints of those kinds and no key. Files follow the documents.
  Break ties by part ID, then edge ID. A part can appear in more than one
  place. Keys are positions, not globally unique slots.
- Opening the item returns the parent and the current visible parts with
  their bodies, props, revisions and edge keys. One level only: following
  another collection is a separate open, so a cycle cannot cause recursion.
  Page by the last returned position, not a row offset (up to 20 parts per call).
  Ordinary show still gives the graph neighborhood. Search still matches
  each node's own text and tags, not an imaginary combined document.
- Tags apply to nodes, not trees. A hidden parent returns not found. A
  hidden part leaves no row, title, placeholder or count in an open item.
  A visible part of a hidden parent remains searchable and readable alone;
  its links do not reveal the parent. When creating a part, omitted tags
  copy its parents' tags (union); the reply names the tags copied. An explicit
  list, even `[]`, takes precedence. Later edits and links never copy tags.
- Deletion tombstones just the named node. A deleted parent no longer
  opens as an item; its parts survive. A deleted part or retracted link is
  omitted. Restoring a node brings its still-live links back into the view.
  Revising a part does not advance the parent's revision or vice versa.
  Each node has its own history; a link is changed by retracting and
  asserting, not by revising a node. There is no whole-item revision.
  The view uses current kinds; changing kind can remove a part from it.

## Journal and dates

An entry is a live held Markdown `note` (no `props.sources`) with an instant
in `occurred_at` and explicit `props.journal`, e.g.
`{"date":"2026-12-10","tz":"Europe/Paris"}`. This is the author's chosen
calendar date and IANA zone; UTC is the default zone. A dated ordinary note
is not an entry. Task due and scheduled dates describe work, not occurrences.

Create with date, body and explicit tags (`[]` means open); default the title
to the date. The CLI can use `BRAIN_NOTE_TAGS`; otherwise require an explicit
tag or public choice. Several creates make distinct entries. If supplied,
the occurrence instant must fall on the authored day in that zone. Otherwise
use the first instant of the day: first midnight if repeated, first valid
time if midnight was skipped. Reject a skipped day.

List by **stored date**, one day or two inclusive dates. Never infer membership
from the reader's clock or a pair of midnights. Sort by instant then UUID;
continue after the last visible pair. Time-zone changes in the display do
not move an entry. No retroactive enrollment or one-entry-per-day key.

In search, `date:YYYY-MM-DD` and `date:YYYY-MM-DD..YYYY-MM-DD` mean one
**UTC** day or an inclusive range of UTC days. Both dates are required in
a range. Four/two/two ASCII digits, real Gregorian dates, end not before
start; reject bounds whose following day cannot be represented. No times,
relative dates, fallback to creation time, or session time zone. Missing
`occurred_at` does not match (`not date:…` includes undated records).
This term composes with the existing boolean grammar in HTTP, CLI and MCP.

## Where the content lives

Ordinary records hold **text only**, in `body`. A held note, including a
journal entry, needs no locator. File-kept notes keep `props.sources`: the
projector owns that list of paths relative to its configured notes root.
Several files can mention one heading; these are not copies of one byte
stream. Do not copy the list into a second location field. An editor on the
projector's host opens those files; brain indexes their structure, not bytes.

A `file` uses **one authoritative `props.location` object**, for example
`{"kind":"path","host":"files.example.org","path":"/path/to/flight.mp4"}`.

- `{"kind":"body"}`: the node's non-null text body is the original. Brain
  revisions and database backups cover it. For every other location the
  body, if present, is descriptive/searchable text, not the original.
- `{"kind":"unknown"}`: metadata only; no known way to open the original.
  This is the explicit default for new files. A URL, display filename or
  old string such as `zotero-storage` is not a trusted locator. Interpret
  old missing or string locations as unknown; don't invent a host, scan
  the filesystem or rewrite history. Record a known location by revision.
- `kind: "path"`: `host` is a stable lowercase DNS-style machine name, not
  a URL; `path` is an absolute POSIX filename on it, without `.` or `..`
  components. These are names, not permission to connect or open. An optional
  `observed` object records **all** of `at` (timestamp with UTC offset),
  `mtime_ns` (filesystem modification stamp in nanoseconds since the epoch),
  `size` (bytes) and `sha256` (64 lowercase hex digits). Omit the observation
  rather than making one up. `at` is when the host observed the file, not
  the note's `occurred_at`. Record-level size/hash claims, if also supplied,
  must agree with the primary path observation.
- `kind: "object"` (future, service-written only): `store` is a configured
  logical store name, not an endpoint or credential. `key` is the SHA-256,
  equal to `props.sha256`; `props.size` is the verified byte count. One
  optional `path_copy` uses the full path shape above, including the matching
  observation at copy time. Thus one record can name a held and an external
  copy. The object alone is authoritative; no automatic fallback or sync.
  We do not keep an arbitrary list of mirrors. An object-shaped prop is
  never evidence of a verified binding, even in old rows and revisions.

`filename` is for display, `mime` a media type and `duration` optional
seconds. New metadata writes may describe a path or text, never assert
held bytes. A filename, URL or matching digest does not grant access.

### Pointing is not holding

For a path the host's file is the original. Its indexer hashes a stable read
(check the file stamp and size before and after). On a later observation,
a changed stamp or size calls for rehashing; a changed hash means different
bytes. Stamps alone cannot prove equality: rehash before copying. Keep the
last observation when the host is offline; it is evidence about the past,
not a promise of availability. Only the host's backup protects the file.
Deleting its record never unlinks it; deleting it on disk leaves a stale
pointer. A verified held object instead has an integrity and backup
obligation for as long as a retained record or restore point needs it.

On another machine a cleared client shows “on files.example.org:
/path/to/flight.mp4”, not a clickable local filename. Only an authorized
editor daemon on **that host** may serve/open it with its own filesystem
permissions, allowed roots and symlink checks. Do not SSH, mount, fetch a
URL or proxy a remote disk from brain. No authorized route means metadata only.

A path can disclose a login name or a project. It is metadata of the file
node, never an identifier, parent prop or label copied onto an edge. Show
it only under that node's clearance, including in history, item reads and
the change feed. Hidden means not found or omitted, not “redacted path”,
not a host name, count or path-bearing error. Full-text search indexes
titles/bodies, not locations. Don't put sensitive paths in public titles
or logs. Anyone cleared for the record can see its paths; tag accordingly.

### Known limits

Identifiers are globally unique: a conflict on a guessed key can reveal it
is occupied even when lookup gives 404. Numeric feed cursors are global:
gaps can reflect private activity or rollbacks, not an exact hidden-row count.
Old edge events lack event-time tag evidence; only fully cleared readers
can replay those events. Private node revisions stay out of public feeds.

### Directory or collection?

Both can give a folder one name. Prefer an indexed item when the files
matter individually: one file node per file, attached to the parent, and
ordered `contains` links for its document notes. Members can be searched,
revised, reused and hidden separately. Indexing thousands means thousands
of records and links; hiding the parent does not hide them.

A repository checkout or a camera card may matter only as one bundle.
One opaque directory pointer would cost one record with one set of tags;
no walk, no child search, no per-file clearance, and no claim that a
directory stamp hashes its contents. It would not be an indexed collection
or a stable backup. Reserve that option for a future bundle use case;
do not ship directory locations, recursive indexing or implicit archives now.

### Change location, not identity (when byte storage exists)

To adopt a path, have the authorized host stream a stable read to brain.
Verify size and digest against the expected observation; if it changed,
report drift and require a new observation, not a silent replacement. After
verified put, switch the **same node** to `object` with the old `path_copy`
in one revision-checked transaction. The external original is untouched.
To evict, the chosen host first writes a new file without clobbering another,
flushes it, reopens and verifies it against the held digest, then confirms
the path observation. Only then change that node to `path` with its current
revision as precondition. A failed transfer or stale revision leaves the old
authority intact. Edges and UUID never move. Eviction drops the current
binding, not history or backups; the collector below decides when bytes go.

## Byte storage (design only)

The private store speaks `put(sha256, stream)`, `get(sha256, start, end)`
(byte offsets, end exclusive; omit bounds for the whole stream), `head`
(exists and length) and idempotent `delete`, both by hash. Same bytes, same
key. Put verifies and publishes atomically, never overwriting different
bytes or exposing partial content. A directory backend stages on the same
filesystem and publishes under `sha256/aa/<hex>`; an S3-compatible backend
stages privately, completes and verifies before publication, and aborts
unfinished multipart uploads. Neither backend interprets filenames as keys.

A separate authenticated binary upload route streams bounded chunks. Leave
the 2 MiB limit on JSON unchanged: no base64 and no long database transaction
while receiving a video. Check declared size early, count actual bytes, hash
as they arrive, sniff MIME from bytes (use `application/octet-stream` if
unknown); accept optional duration from a bounded media probe. Reject an
incomplete stream, excess length or wrong expected digest and discard staging.
Start with a configurable 1 GiB per object, a bounded number of uploads and
a staging-space quota. Refuse when capacity is exhausted. No public bucket.

Only after successful put and verification may brain commit a byte-backed
file node, its props and a service-only binding to the verified object.
Ordinary metadata writes cannot create or change that binding. Expose bytes
only by live file ID after normal token and tag checks. Stream from either
backend through brain, including single HTTP byte ranges (206; 416 if
unsatisfiable); no direct URLs to remember or share. The SHA is a prop,
not an `identifier`: two separately hidden file nodes may describe the same
bytes, with different filenames, histories and owners. Deduplicate bytes,
not records; don't disclose whether an upload reused somebody else's bytes.

A failed metadata commit can leave an orphan. Never delete on unlink or
tombstone. A privileged offline collector marks verified hashes across all
tags, including tombstones and retained revisions. Protect in-flight puts,
wait a grace period longer than upload/backup windows, recheck under a
per-hash lock before sweeping; dry-run first. Clean abandoned staging too.

WAL replication, the change feed and the hourly PostgreSQL dumps carry
metadata, text, edges and hash references, **never media bytes**. Back up
immutable objects separately, off-host and encrypted. Pin referenced objects
while taking each database backup and copying its objects; keep a manifest
of hashes with the dump and retain bytes at least through the last supported
restore point that needs them (including WAL recovery). Restore and verify
both stores against that manifest before serving downloads.

## Searchable attachment text: decision needed

The file node's body is already searchable, versioned and subject to its
tags. A PDF extract or a video transcript there would also enter history,
replication and dumps. Today's rule says not to save transcripts. The
existing secret check scans title, body and serialized props; passing a
pattern check is not consent or proof of redaction.

Options for the owner: keep metadata and a human-written summary only;
allow reviewed, bounded document extracts but no transcripts; or approve
an explicit consent/retention exception for particular transcripts. For
either extraction option use the normal checked write path, reject detected
secrets before saving anything and do not log rejected text. Decide who may
run extraction and where; never send private media to a service by default.
No automatic extraction or transcript exception ships with journal support.

## Delivery

Built (0.27): one folder, uploads and downloads (API §12, schema decision 9).
It differs from the above: `location` is `{"kind":"object"}` alone, files lie
side by side in the folder, and there is no S3, adoption, collector or backup.

1. Date search: test grammar, inclusive bounds, offset crossings and negation.
2. Metadata and links: test both clients, order keys, endpoint checks,
   old unkeyed documents, location validation and path privacy. Never open
   a path or accept a held-object binding during a metadata write.
3. Item open: test order, independent revisions, tombstones, hidden parts
   and a hidden parent with a visible part, through the caller's clearance.
4. Journal: test authored days, repeated/skipped midnight, range continuations
   and access in each client. No byte store is needed.
5. After the owner picks storage location, credentials, quotas and backup
   retention: implement the private directory backend and streaming API;
   test interrupted/oversize uploads, wrong hashes, ranges and hidden nodes.
   Add S3 against the same contract tests. Rehearse restore and collection,
   including a crash between put and commit, before enabling reclamation.
   Test adoption/eviction with drift, stale revisions, failure and retained history.
6. Only after the text policy decision: test extraction limits, refusal on
   secrets and clearance, and the agreed removal/retention behavior.
