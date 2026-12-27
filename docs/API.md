# brain API (0.29)

The contract between brain and its clients: Edwin (edwind), Workbench, the
`brain` command, agents over MCP, and task apps over CalDAV. A change here
is a change to every client, so add to it rather than change it.

`brain --version` reports the installed client's package version without an
API request or token. MCP's `serverInfo.version` reports the server's package
version; the client and server can be checked independently.

brain replaces org-roam, org-agenda, CalDAV and agent memory. Edwin is the
editor and uses brain where it used org-roam; Workbench is the richer
interface around Edwin, and its task handling is a view onto brain. Both are
the author's; brain needs neither. "The server" and "the public gateway" are
the author's machines, and computer is the repository that configures them.

## 1. Who writes what

One writer per fact, not per file.

| Fact | Its one writer | Everyone else |
|---|---|---|
| Text of a note kept in a file | the files in `~/work/notes` on the server; any editor writes them | reads the files |
| Note structure in brain (notes kept in files, their links, org ids) | the server's edwind, the one projector (§11) | reads brain |
| Notes that hold their own text | brain (§11) | write through `/v1/nodes`, `brain new`, `brain edit` |
| Tasks | brain | write through §5: CLI, MCP, CalDAV, Edwin, Workbench |
| Flashcard reviews | brain, appended by a review client through `POST /v1/reviews` or MCP (§14) | read `GET /v1/reviews` |
| When a flashcard is due in brain | nobody: worked out from the reviews when asked (§14) | read `GET /v1/due` |
| Agent memory, decisions, references | brain | |
| Coding sessions | `brain import`, hourly where a host sets `programs.brain.importSessions.user` (no host does) | |

edwind keeps its own notes index as an editor cache (offline use, unsaved
text). brain answers the questions that cross kinds and hosts: a note's
tasks, what links to a task, the Workbench graph.

## 2. Access

Clients can send a static token as `Authorization: Bearer <token>`, or use
HTTP Basic with any user name and the token as the password (CalDAV clients).
Static tokens are declared in Nix (`services.brain.tokens.<label>`), each with:

- `actor`: the person or agent its writes are attributed to;
- `clearance`: the hiding tags it sees past (below); none by default;
- `trust`: the most its writes are believed (`external < agent < owner`).

Who reads a record (0.9). Every record carries tags (§3), free words that
brain's code knows none of but `log`, the memory log's (§13). A record is open to every token, read and
write, unless one of its tags is a hiding tag. Those are declared in Nix
beside the tokens (`services.brain.hiding.<tag>`, each with a line saying
who sees one), and a token sees and writes a record only when its
clearance lists every hiding tag the record carries. So a record with no
tags is public among brain's clients, a hiding tag is added to a record
like any other tag, and a new level of privacy is a line of configuration
and no change to brain. A hidden record answers 404, as one that does not
exist. `GET /v1/whoami` returns the hiding tags the token is cleared for
(`hiding`: tag to who sees one); a token is told of no tag it cannot use.
What brain answers is the same with hidden records and without
(`tests/test_twins.py`), but for an identifier one of them holds (§3). How
long it takes is not: most lists and searches grow slower with all records
there are, so who can compare can tell many hidden ones from none.

Records no longer have a `scope`: a request that carries one, in its body or
its query, is refused (400), so a client written for the scopes fails
rather than writes records more open than it meant.

The database enforces clearance (row-level security) and trust (an agent
cannot change or delete an owner's record). A task is the exception (0.8):
anyone cleared for it changes and closes it (§5). Dropping a hiding tag
from a record takes owner trust (403 otherwise), tasks included: an agent
hides a record and does not open one. `X-Brain-Session` names the
caller's session; writes record it.

A token declared with `projector = true` is for `POST /v1/projection` and
nothing else: brain refuses it on every other route, and refuses every
other token on that one (403 both ways).

A token declared with `readOnly = true` only reads: it is good for the
`GET` routes under `/v1` and refused (403) on everything else, MCP and
CalDAV included. It is for a program that shows brain's records to its
user and writes none, as edwind does for Edwin's node finder.

A token declared with `tasks = true` is for tasks: it is good for
`/v1/tasks` and `/v1/agenda` (§5) and refused (403) on everything else,
the other reads, MCP and CalDAV included. It is for a program that holds a
token where others can reach it and has tasks to write, as edwind does for
Edwin's agenda: with owner trust it adds, changes, closes and deletes the
owner's tasks within its clearance, and touches no other record. So it
sends a task's own fields only (`title`, `body`, `tags`, the
props of §5, and on a change `add_tags`, `remove_tags`, `deleted`,
`expect_revision` and `base_revision`): a request with `links`, `identifiers`, `props`,
`set_props` or `client_id` is refused (400), and a reference to a record
that is not a task answers 404, as one to no record does.
For this token the last eight hex digits need to be unique only among
tasks within its clearance. A matching note does not make a task ambiguous.
Writing `body` with this token stores the text but does not create or
retract edges, even if the text contains a link.
It cannot attach, detach or apply a checklist source. Completing a repeat
with it unticks the task's existing steps without reading the note (§5).

A token declared with `notes = true` is for notes. It finds nodes by name
with `GET /v1/titles` (without `q`, a list) and opens them with
`GET /v1/nodes/{ref}`, as Edwin's finder does through edwind. It can
add a note held in brain (§11) with `POST /v1/nodes`: send `kind: "note"`
and only `title`, `body` and `tags` beside it. With `PATCH /v1/nodes/{ref}`
it changes only those three fields on a held note, and must send the
integer `expect_revision` that the read showed as `revision`.

It cannot delete, change a kind or trust, give a note props or identifiers
(Org ids included), or send links by hand (links in the body still work).
Other fields or a missing revision are refused (400); a stale revision or
a note kept in a file answers 409, and a record of another kind answers
404 on a change. Clearance and trust still hold. Other routes, including
history, full-text search, MCP and CalDAV, refuse it (403) as for a task
token. It cannot also be for tasks, read-only or the projector's.

A token declared with `reviews = true` (0.19.1) is for a review client
(§14). It is good for `GET /v1/decks`, `GET /v1/decks/{ref}`,
`GET /v1/cards`, `GET /v1/due`, `GET /v1/reviews` and `POST /v1/reviews`, and refused
(403) on everything else: other reads (`/v1/whoami` included), deck
membership, nodes, edges, tasks, MCP and CalDAV. Clearance holds as for
any token: it sees and reviews only the cards its clearance reaches.

A token declared with `acknowledge = true` (0.25) is for the owner's buttons
on what agents finished, and nothing else: it is good for
`POST /v1/catchup/acknowledged` (closing records, §6, and artifacts, §15) and,
since 0.28, `POST /v1/artifacts/answered` (§15), and refused (403) on every other route,
every read, `POST /v1/catchup/seen`, MCP and CalDAV included. It needs
`trust = "owner"`, without which brain refuses to start, and its `actor` is
who acknowledged. Any reference but a live record of those within its
clearance answers the same 404, whether a record is there or not.

A token has at most one of `projector`, `readOnly`, `tasks`, `notes`,
`reviews` and `acknowledge`: brain refuses to start with a token that has two, and the
NixOS module refuses to build one.

### Provider access tokens (0.16)

A person can also sign in at an OpenID provider and send its **access token**
as `Authorization: Bearer <token>`. This is off unless `services.brain.oidc`
is configured. For example:

```nix
services.brain.oidc = {
  introspectionUrl = "https://id.example.org/oauth2/token/introspect";
  edgeHeader = "X-Brain-Edge"; # optional
  clients.phone = {
    scope = "brain";
    users = ["alice" "bob"];
    actor = { kind = "person"; name = "Phone users"; };
    clearance = [];
    trust = "external";
  };
};
```

Map the `brain` OAuth scope to the allowed group at the provider. For a
JWT-shaped bearer that matches no static token, brain posts `token` to the
provider for introspection (RFC 7662); the provider verifies the JWT, not
brain. Basic credentials are never introspected. Use HTTPS for the endpoint
(HTTP on `127.0.0.1` or `localhost` is allowed for tests).

The answer must have `active: true`, a configured `client_id`, that client's
scope as a whole word, a `username` in its required, non-empty `users` list
and a future `exp`. Both the group scope **and** the username must match.
If introspection includes `token_type`, it must be `access_token` or `bearer`
(case-insensitive). Confirm the field and its values against the real provider
for both access and refresh tokens before deployment.
Everyone accepted for `phone` writes as the same configured actor, with the
same clearance and trust; `GET /v1/whoami` reports `token: "oidc:phone"`.

Refusal answers 401 `unknown token`. Each server caches successes and
refusals by token digest for at most 60 seconds, never accepting past `exp`;
a revoked session can therefore still work for up to a minute. An unreachable
provider, a socket timeout (5 seconds), a non-JSON response or one over 64 KiB
gives 503. Brain also refuses an acceptance that took more than 60 seconds
(503); an overlapping response cannot overwrite a newer cache entry.

If a request carries the header named by `edgeHeader`, brain refuses static
tokens (401) regardless of its value. Without that header, both kinds work.
The public proxy must set it on every request, **overwriting** any value the
client sent. Brain must not be publicly reachable by any path that bypasses
the proxy: without the header it still accepts private static tokens.

### Terminal sign-in (including over SSH)

Register a **public** authorization-code client with PKCE S256, token endpoint
auth method `none`, and the exact redirect URI `https://brain.example.org/signin/callback`.
Add its client ID, required scope and allowed users to `services.brain.oidc.clients`
as above. Configure the CLI with the provider's actual endpoint URLs, for example:

```nix
programs.brain = {
  enable = true;
  login = {
    publicBaseUrl = "https://brain.example.org";
    authorizationUrl = "https://id.example.org/ui/oauth2";
    tokenUrl = "https://id.example.org/oauth2/token";
    clientId = "brain-cli";
    scopes = ["openid" "brain"];
    revocationUrl = "https://id.example.org/oauth2/token/revoke"; # optional
  };
};
```

Without the module, set `BRAIN_LOGIN_CONFIG` to the path of a JSON file with
the same fields. Without this configuration terminal sign-in is off. Run
`brain login`, open **your own terminal's link** in any browser, and confirm
only if its code matches your terminal. No local browser, callback listener,
device grant or client secret is needed.

With server OIDC enabled, `GET /signin/callback` displays the code but stores
nothing. Submitting the form (`POST /signin/confirm`, fields `state`, `code`)
makes the authorization code available once, for at most five minutes.
`POST /signin/poll` (form field `state`) returns `{"status":"pending"}` or
`{"code":"…"}`. These routes need no bearer and use no database; route both
devices to the same brain process. Configure public proxy access logs to
**omit callback query strings**: they carry a code and state. Only the CLI
exchanges the code and verifier and receives tokens from the provider. Provider
requests and CLI sign-in requests bypass environment proxies. Before saving a
new sign-in, the CLI checks its bearer at `/v1/whoami`; if brain refuses the
account, the previous sign-in stays in place.

### Who acts at the command line

`BRAIN_AGENT` alone decides (0.29), and no option changes it. The profile that
starts an agent harness sets it.

| `BRAIN_AGENT` | also in the environment | who acts | with |
|---|---|---|---|
| set (not empty, not `0`) | anything | an agent | `BRAIN_TOKEN_FILE` (`programs.brain.tokenFile`); without it, or if it cannot be read, the command stops |
| not set | a harness's mark | nobody: the command stops and names the harness | |
| not set | `BRAIN_OWNER_TOKEN_FILE` (`programs.brain.ownerTokenFile`) | the owner | that token; if it cannot be read, the command stops |
| not set | a stored sign-in | the owner | the sign-in |
| not set | neither, `BRAIN_TOKEN_FILE` or not | nobody: the command stops and asks for `brain login` | |

The marks are `CLAUDECODE` and `CLAUDE_CODE_SESSION_ID` (Claude Code), `OMPCODE`
and `OMP_BRAIN` (omp), `CODEX_THREAD_ID`, `CODEX_SESSION_ID`, `CODEX_CI`,
`CODEX_SANDBOX` and `CODEX_SANDBOX_NETWORK_DISABLED` (Codex), `ANTIGRAVITY_AGENT`
(Antigravity), and `AI_AGENT`, whose value is the harness's name.
An agent under a harness that leaves none of them, whose profile forgot
`BRAIN_AGENT`, acts as the owner. `brain login` is refused to an agent;
`brain logout` needs no identity and works everywhere.

This prevents mistakes and is no lock: a program that runs as the same user can
unset the variable, and can read the owner's token file and sign-in.

`brain whoami` says first who acts and why, then the token's actor and trust.
Where an agent has an owner's token, or the owner an agent's, it says that before
anything else.
Static tokens go to `BRAIN_URL`; stored sign-ins go only to their configured
`publicBaseUrl`. Neither follows a redirect: the CLI names the address it was
sent to.

### The stored sign-in

The CLI stores tokens in `$XDG_STATE_HOME/brain/login.json` (default
`~/.local/state/brain/login.json`, mode `0600`), bound to these client settings.
It refuses to read a symlink, a non-regular file, another user's file, or
one with any group or other permissions.
One command at a time refreshes under a lock, starting 60 seconds before
expiry or a quarter of the token lifetime, whichever is shorter. If the
provider omits `expires_in`, the CLI assumes 900 seconds. It saves the new
refresh token even if the accompanying access token is unusable. A provider
that cannot be reached, or answers without deciding (5xx, 429, a redirect),
leaves the sign-in as it is: try again. A refusal, or an answer that was
lost, ends it, and every command then says so until `brain login`: the CLI
never changes from the owner to an agent. `brain logout` removes local
credentials (including leftover temporary files) and requests revocation when
configured; it does not modify static token files.

## 3. Records

Everything is a node (`kind`, `title`, `body`, `props`, `tags`, `trust`,
`revision`, times and authors) or an edge (`src`, `type`, `dst`). A
reference to a node is any of:

- its id (a UUIDv7), or the last 8 hex digits of it when those are unique;
- a task's number, `20261201-151207`, short for `task:20261201-151207`;
- an identifier written `scheme:value`: `task:20261201-151207`, `org-id:…`, `doi:…`.

Anything else is refused (400) with these forms.

`occurred_at` is optional, including on tasks created by a general writer.
Use `YYYY-MM-DDTHH:MM:SS`, optional 1–6 fractional digits, then `Z` or
`±HH:MM`. A date alone or a wall-clock time without an offset is not an
instant. Task tokens still cannot set it. Actor IDs and names on reads
are both null when the actor is outside the caller's clearance.

Identifier schemes in use:

| Scheme | Meaning | Written by |
|---|---|---|
| `task` | the task's UTC creation-time ID, or a legacy numeric alias for lookup | brain only; refused from writers |
| `line` | a line's position in the memory log (§13) | brain only; refused from writers |
| `block` | a summary of the memory log, `block:A-B:G` (§13) | brain only; refused from writers |
| `brain-actor` | the person or agent a token writes as | brain only; refused from writers |
| `org-id` | an Org `:ID:` | the task importer; the projector (§11), the only writer that gives a note one |
| `ical-uid`, `ical-href` | a CalDAV client's UID and resource name | CalDAV, the task importer |
| `org-entry` | an Org heading without an ID, by file and outline path | the task importer |
| `control-task` | a control-panel work item | the task importer |
| `client` | a client's id for a create, so a retry is not a second create | any client (`client_id`) |
| `claude-session`, `codex-session`, `omp-session`, `…-message` | coding sessions | `brain import` |

An identifier's value takes 2048 bytes of UTF-8 at most. A web address (`url`) is kept and looked up with its
scheme and host in small letters, without the usual port and with `/` for no path (since 0.28); the rest counts as
written.
Every identifier but `client:KEY` is unique across the whole store, so a
write that gives one a hidden record holds answers 409, which tells the
caller that it is in use. Reading a hidden identifier gives 404, as for a
free one.

A `client:KEY` is unique among the records its writer sees. A task create
with a `client_id` held by a visible task returns that task, and any other
use of a visible record's key gives 409. A key that only hidden records
hold is taken as a free one, on every route and in a batch: the write is
stored, and nothing in the answer tells of the hidden record. Whoever sees
several records under one key gets, by `client:KEY` and on a retry, the one
whose key they wrote themselves, or else the oldest.

An identifier uniqueness conflict reports `identifier already exists: scheme:value`,
using only the identifier being claimed. This applies to `identifiers` on node
and task creates and edits, MCP's `brain_add`, session import, CalDAV `PUT`
and projection (§11).

Tags. A tag is a word of at most 64 characters with no space, none of
`" ( ) , :` and nothing that does not show, not starting with `+`, `-` or
`.`. brain keeps tags in lower case and in one Unicode form (NFKC), sorted,
each once, so a tag is the same tag however it was typed. A write gives
`tags` (the whole list; a string is split at spaces and commas) or
`add_tags` and `remove_tags`, not both. A record made without tags has
none.

A hiding tag is not part of the whole list: one that a record carries
stays when `tags` leaves it out, and goes only when `remove_tags` (or
`POST /v1/tag`) names it, with owner trust. So a client that sends a
record back without its tags (a task app that keeps no categories) opens
nothing by omission. A whole list may add a hiding tag.

## 4. Endpoints

| Method and path | What |
|---|---|
| `GET /v1/whoami` | the token's actor, clearance, trust and hiding tags |
| `GET /v1/kinds` | node kinds, edge types, hiding tags |
| `GET /v1/resolve?scheme=&value=` | the node an identifier names |
| `GET /v1/search?q=&kind=&tag=&by=&limit=` | search by words, meaning, tags and kinds (below) |
| `GET /v1/items/{ref}?limit=&after=` | a live note or reference with its visible document and file nodes (§12) |
| `POST /v1/journal`, `GET /v1/journal?date=&to=&tz=&limit=&after=` | create a held entry or list entries by authored dates (§12) |
| `POST /v1/zotero/items` | save a connector reference and its notes and file metadata atomically (§12) |
| `POST /v1/tag` | add and remove tags on every record a search finds (below) |
| `GET /v1/titles?q=&title=&kind=&tag=&after=&limit=` | nodes by name, for a finder, or all of them (below) |
| `GET /v1/recent?kind=&tag=&session=` | recently written nodes; session messages and the memory log only with their `kind`, as in search |
| `GET /v1/wake?project=&lines=&max_bytes=` | the memories a session starts with; with the memory log for a token cleared for it (§13) |
| `POST /v1/nodes` | add a node, with identifiers and links; answered as `GET` shows it (a task as `POST /v1/tasks` answers) |
| `GET /v1/nodes/{ref}`, `…/history` | a node, its links (500 at most; `more_links` is `true` when there are more); its earlier versions |
| `GET /v1/nodes/{ref}/like?limit=&kind=&tag=` | the nodes nearest to one in meaning, those already linked to it marked (below) |
| `GET /v1/nodes/{ref}/html?revision=` | the source of a note that is an HTML page, as plain text (§11) |
| `POST /v1/files` | keep a file: its bytes as the body (§12) |
| `GET /v1/nodes/{ref}/content` | the file brain keeps as this record; `HEAD` too (§12) |
| `PATCH /v1/nodes/{ref}` | change a node; an integer `expect_revision` refuses a stale write; `null` or omission sets no precondition; `deleted` is `true` or `false`, and `null` leaves it as it is |
| `POST /v1/edges`, `POST /v1/edges/{id}/retract` | link, unlink |
| `POST /v1/sessions` | a coding session's new messages (`brain import`), with the session's `tags`; later messages carry the tags the session has. A title the owner gave the session stays until the log's own changes. A session the owner deleted takes nothing: `deleted: true` |
| `GET /v1/tasks?state=&tag=&q=&limit=&offset=` | tasks (§5) |
| `POST /v1/tasks` | add a task |
| `PATCH /v1/tasks/{ref}` | change a task |
| `POST /v1/tasks/batch` | add, change and complete tasks in order, all or none (§5) |
| `GET /v1/agenda?from=&days=&tag=&projections=1` | overdue, then by day, then next actions, then what waits for another task |
| `GET /v1/tasks/waits` | open tasks that wait for another (§5) |
| `GET /v1/changes?after=&wait=&kind=&limit=` | the change feed (§6) |
| `GET /v1/catchup?new=1&kind=&tag=&limit=&before=&after=` | what changed, newest first, and what of it is new to the owner (§6) |
| `POST /v1/catchup/seen` | the owner has caught up to a cursor (§6) |
| `POST /v1/catchup/acknowledged` | the owner has read an agent's closing record (§6), or seen one artifact (§15) |
| `GET /v1/artifacts?state=&project=&tag=&news=1&limit=&offset=` | pages, films and builds made for the owner, each with its state (§15) |
| `POST /v1/artifacts` | tell brain of one, or what is now true of it (§15) |
| `POST /v1/artifacts/answered` | the owner has dealt with what one waited for (§15) |
| `POST /v1/log/lines` | add a line to the memory log (§13) |
| `GET /v1/log/blocks`, `POST /v1/log/blocks` | the compressions due, the next one's prompt; answer one (§13) |
| `POST /v1/log/redo` | drop a summary and those above it, to compress them again (§13) |
| `GET /v1/log/zoom?lo=&hi=&lines=&max_bytes=` | a summary's halves; without a range, the log as the wake prints it (§13) |
| `GET /v1/log/recall?q=` | the newest lines a regex matches (§13) |
| `GET /v1/decks`, `GET /v1/decks/{ref}?after=&limit=` | the decks, a deck's cards (§14) |
| `POST /v1/decks/{ref}/cards`, `…/cards/remove` | add cards to a deck, take them out (§14) |
| `GET /v1/cards?after=&limit=` | every card, with the decks it is in (§14) |
| `POST /v1/reviews`, `GET /v1/reviews?after=&card=&limit=` | append card reviews, read them (§14) |
| `GET /v1/due?deck=&limit=&new=&tz=` | the cards to review now, in order (§14) |
| `POST /v1/projection` | one note file's structure, from the projector (§11) |
| `POST /mcp` | the MCP tools (§7) |
| `/dav/…`, `/.well-known/caldav` | CalDAV (§9) |
| `GET /v1/health` | no token needed |

The search language (`q` of `/v1/search` and `/v1/tasks`, `query` of
`/v1/tag`) is notmuch's, cut down:

| Written | Finds |
|---|---|
| `growth cone`, `"growth cone"`, `-dish` | full text: both words stemmed, a phrase, not a word |
| `tag:home` | records that carry the tag |
| `kind:task` | records of that kind |
| `task:20261201-151207` | one task by its time ID or old numeric alias |
| `link:tried_in`, `-link:supported_by` | records with a link that reads so from their side, or with none; `/v1/kinds` lists how links read, `_` for a blank, and any other name is refused (400); a token for tasks cannot ask (403) |
| `date:2026-12-10`, `date:2026-12-10..2026-12-13` | `occurred_at` on a UTC day or inclusive range of UTC days |
| `a b`, `a and b` | both |
| `a or b` | either; `and` binds tighter |
| `not a`, `-tag:x`, `-(a or b)` | all but |
| `( … )` | grouping |
| `*` | everything |

A word with a colon that is none of these prefixes (e.g. `10:30`)
is a word. A dash between blanks and a single `"` (`27"`) say nothing;
typographic quotes count as `"`. Words that full text passes over (`the`,
`to`) neither find nor exclude anything, but a query of nothing else finds
everything. Full text reads the title, the first 100,000 characters of the
body, and the names of a reference's authors and editors. An empty query, or one that
cannot be read, is nested more than 50 deep or is longer than 4,000
characters, answers 400 with the reason. `/v1/search` alone is kinder to a sentence: three or more plain
words that are no query because an `and`, `or` or `not` among them joins
nothing (`is it worth it or not`) are read without those, and among plain
words a `not` after a helping verb (`the server does not boot`) excludes nothing. Results are
ranked by the words outside any `not`, then newest first. Messages, and
the memory log's lines and summaries (§13), are left out unless the query
asks for a kind (`-kind:task` asks for none).
`links=tried_in,uses` on `/v1/search` gives each result `links`: where those of its links lead
(`rel`, `id`, `kind`, `title`, `tags`).
Date operands require exactly `YYYY-MM-DD` in ASCII and a real Gregorian
date. No open ends, reversed ranges, times or relative dates. The end
must have a representable following day. The comparison includes the
first midnight and excludes the midnight after the last date. It does
not fall back to creation, update, task due or scheduled time.
`not date:…` includes undated nodes. CLI `brain search` and MCP
`brain_search.query` take the same terms.

**Search by meaning** (0.23). `/v1/search` finds a record in two ways: by
the words, as above, and by what they mean, so that `power cut` finds a
record on an outage, in English or another language. A model on brain's own
host does this, and no text leaves it (`schema.md`). `by=words` or
`by=meaning` asks for one way alone; the default is both, in one list:

- Only loose words are looked for by meaning. Tags, kinds, tasks, dates,
  `"phrases"` and everything under a `not` or `-` hold exactly in both ways.
  A query of nothing else is not looked for by meaning (400 with
  `by=meaning`), nor are messages and the memory log. Phrases and
  exclusions read what the search by words does, and not
  the props that are also read for meaning (a card's `front` and `back`, a
  reference's `abstract`). The loose words of all branches of an `or` are
  looked for together, among the records that any branch admits.
- Every record that `by=words` finds by all the words is there. Hits by meaning
  alone take the room that `limit` leaves. The order is by both rankings
  together (reciprocal rank fusion).
- When no record holds all the words and none is found by meaning (always
  so with `by=words` or without the model), the records that hold at least
  half of the loose words stand in, where there are three or more of these:
  those that hold more of them first.
  Words that full text passes over (`the`, `how`) do not count; tags, kinds,
  dates, phrases and exclusions hold exactly. Task lists and `POST /v1/tag`
  never do this.
- Each result has `by`: `words` if it holds them all, `some words` if it
  stands in, else `meaning`; and `similarity`, 0 to 1, or `null` if it is
  not among the nearest. A hit by
  meaning has `rank` `null`, and as `snippet` the passage it was found by.
  Records too far from the query are left out, but a hit by meaning is a
  guess: something is near to almost any query.
- The answer's `meaning` is `used`, `none` (nothing to look for by meaning),
  `unavailable` (the model did not answer, and these are the hits by words)
  or `off` (the service has no model). `by=meaning` then answers 503.

A new or changed record is found by meaning within about a minute, and
by words at once. Task lists and `POST /v1/tag` go by words alone, and by all
of them.

`/v1/nodes/{ref}/like` lists the nodes nearest to one, to find missing links
and duplicates: `{id, embedded, results}`, where each result has
`similarity`, the `snippet` nearest to it, and `linked`, the types of the
links between the two, `[]` for none. With `embedded` `false` the node has
not been read for its meaning yet, or says nothing.

`POST /v1/tag` takes `{"query": "…", "add": ["a"], "remove": ["b"],
"dry_run": false}` and changes every record the query finds, with no
limit, in one transaction. It answers `{matched, changed, unchanged,
refused, dry_run}`: `unchanged` already read so; `refused` are not the
caller's to change and are left alone (a record trusted above the caller
that is not a task; a projected note, whose tags are its file's, §11; a
line of the memory log, §13).
With `dry_run` nothing is written, the counts say what would be, and what
the change would be refused for is answered the same way.
Removing a hiding tag takes owner trust (403).

`/v1/titles` is for choosing a node by name as the name is typed, where
`/v1/search` is for finding text. A node matches when every word of `q` is
in its title, or every word is in one of its `props.aliases`; words match
in any order, in any case, and as parts of words. Names that start with
`q` come first, then shorter names; without `q` the nodes changed last.
`title=` keeps the nodes titled exactly so (case and all).
To list them all, give `after=` empty, and then the last `id` of each page
until a page is empty: they come in the order of their ids, so a node that
changes meanwhile is neither missed nor given twice. `after` with `q` is a
400. Nodes without a title are not listed.
Each result has `id`, `kind`, `title`, `tags`, `updated_at`, `alias` (the
alias that matched, when the title did not), `org_id` (its Org id, if it
has one), `path` (for a projected note, the file that holds it, §11), and
`number` (the task ID value, §5, or `null`).
Messages are left out unless `kind=message`, as in search.

Errors are JSON `{"error": "…"}` with the status that fits: 400 a bad
request, 401 no or unknown token, 403 trust, or a route the token is not
for, 404 not found or hidden from the token, 409 a conflict (stale revision, duplicate), 411 a
body without a `Content-Length`, 413 one over 2 MiB (these two close the
connection, once the rest of the body, up to 64 MiB, has been read and dropped). `POST /v1/nodes` and `PATCH /v1/nodes/{ref}` take 20 MiB (send UTF-8, not `\u` escapes), for an
HTML page (§11), once the token is known to be good for them.
Files have their own limits and errors (§12).
A text with more than 200 accents in a row answers 400.
503 means that another write was still running after 30 seconds: nothing was written, try again.
A duplicate live edge returns 409 naming the submitted endpoints, type and
key (empty if omitted). Retracting the edge frees that combination.
A request returns 400 if the agenda window's exclusive end or a repeating
task's next occurrence is outside the calendar range. A refused completion
leaves the task unchanged.

## 5. Tasks

A task is a node of kind `task`. Its human-facing ID is
`task:YYYYMMDD-HHMMSS`, from the node's creation time in UTC, rounded down
to the second. If that ID is taken, the database tries each following
second until it finds a free one, including across simultaneous writes.
On upgrade, existing tasks get IDs in creation order; their old numeric
IDs (e.g. `task:45`) still resolve and link but are not returned as IDs.
The node UUID in `id` is unchanged. Task props:

| Prop | Values |
|---|---|
| `state` | open: `todo` (default), `next`, `waiting`, `hold`, `someday`; closed: `done`, `cancelled` |
| `priority` | `A`, `B`, `C` |
| `due`, `scheduled` | a date `2026-10-20`, or a time `2026-10-20T10:00`; a time without an offset is local, as in Org |
| `recur` | an Org repeater: `+1w` (from the old date), `++1w` (past today), `.+1w` (from completion); units `h d w m y`. Or weekdays (`tue,thu`) or explicit dates (`dates:2026-12-04,2026-12-18`). |
| `waiting_on` | text |
| `closed` | set by brain when a task closes; removed when it reopens |
| `last_done` | stamped by brain on repeat completion; cannot be supplied on create or changed by hand |
| `date_list_exhausted_through` | the final date brain actually completed on a published list; service-owned |

A task's tags are the node's `tags` (§3), as for any record; before 0.9
they were a prop.

Other props are the writer's own and are kept (`source` from the importer,
`ical_extra` from CalDAV).

Closing a repeating task normally advances it: its dates move to the next
occurrence, it is `todo` again, and `last_done` records when. To stop
before the next occurrence, clear `recur` first, or delete the task.
An hourly repeater needs at least one timed field. With an interval shorter
than 24 hours, `+` and `++` leave a date-only `due` or `scheduled` unchanged.
`.+` sets it to the UTC day of completion, even if the next timed occurrence
falls on the next day. `++` advances a timed field strictly past completion;
`.+` counts hours from the completion time, not the old clock time.
brain knows no time zone of yours: past completion is measured in UTC, also
for a time written without an offset.

For weekdays, list one or more of `mon,tue,wed,thu,fri,sat,sun`, each at
most once, in any order. `scheduled` must be a listed day without a time.
Done, like `++`, skips missed occurrences: choose the first listed day
strictly after both `scheduled` and the UTC day on which brain processes
the completion, not the phone's `COMPLETED` time. Only `scheduled` moves;
an optional `due` is a fixed deadline for the work.

For a published schedule, write `dates:` followed by 1 to 366 ISO dates
in increasing order, with commas, no spaces and no duplicates. The same
rules for `scheduled` and `due` apply as for weekdays, but **no dates are
skipped**: closing consumes exactly the current scheduled entry, even when
late. At the final entry it stays `done` (or `cancelled` if requested),
with `closed`, `last_done`, the final date, list and ticks intact. The write
answer includes `"date_list_ended": true`; the CLI says `date list ended`.
Replace `recur` to add dates. Appending later dates to the exact old list
reopens it on the first new date **only if brain recorded its final completion**.
The marker is consumed; `last_done` stays put. Merely closing a task or
changing its schedule to a list's last date does not exhaust that list.
Changing the schedule or replacing the list clears the mark. An explicit
`state` or `scheduled` on extension overrides automatic reopening. Brain
does not infer exhaustion of pre-marker tasks from timestamps.

Org export keeps native repeaters on their timestamps. Weekday and date lists
use ordinary planning dates and a `:BRAIN_RECUR:` property in the heading's
own drawer, directly after the heading or its consecutive planning lines. A later
`:PROPERTIES:` example stays in the body. Brain reads the rule back; Org
does not advance it. Export carries neither the checklist source binding
nor the fact that a list was exhausted.

When a repeat advances, checked list items in the body (`- [x]` or
`- [X]`, for example) are unticked in the same revision as the new dates.
Code examples and other text are left alone. The previous revision keeps
the checklist as it stood; closing a non-repeating task leaves its body alone.

**Steps from a note.** On a task create or change, `checklist_source` takes
a reference (§3) to a live note whose text brain holds. Setting it copies
the steps immediately. On a change, `apply_checklist: true` copies again
without advancing the task. Every new occurrence uses the same operation.
An edit to the note between occurrences does not itself change any task.
Send `checklist_source: null` to detach; the current body stays. These are
top-level task fields (also on the generic HTTP node routes for tasks and
on MCP's `brain_task`), never entries in `props` or `set_props`.

Brain uses a line-based reading of CommonMark task lists. It copies checkbox
list items in reading order, including quoted and nested items, and flattens
them to unchecked `- [ ]` steps. Note prose, continuation lines, ordinary
bullets and examples inside fenced code, indented code, raw HTML blocks or
comments do not come along. The same rules protect non-checklist text in
the task during replacement. There are two known limits: after an indented
or lazy paragraph continuation, a numbered checkbox whose number is not 1 can
be mistaken for a step; a quoted HTML attribute spanning lines can also confuse
the recogniser. A readable note with no steps clears the checklist. Ticks
and copied text belong to the task and its history; copying never writes the note.

Copies use the **writer's** note access: even a private note can supply a
public task, so share only steps intended for that task's readers. The
binding is not an API field, edge or history entry. Changing or removing
it advances the task revision even when the steps are identical:
`expect_revision` from before the change is stale. Reads (including history),
feed entries and warnings do not return the source's identity. Copied text,
ordinary revision numbers and whether a write was a no-op are observable.
This guarantee applies to the API, not to direct SQL access.

Attaching an absent, deleted, hidden, wrong-kind or file-backed note fails
with 404. If an existing source is unavailable to the current writer, an
apply leaves the steps alone; a repeat advances and unticks them. Both
writes return `"warning": "checklist source unavailable"` (CalDAV:
`X-Brain-Warning` on the successful `PUT`). Applying with no binding gives
the same warning; advancing a task with no binding does not. **Anyone who
can complete the task, including a task-only token, can therefore learn
that it has or had a source.** A later refresh can use a restored note.

Links in a task's body become `links_to` edges on create or body edit,
under the same rules as links in a held note (§11). Unseen targets make
no edge. An edge has at most the writer's trust: an agent editing an
owner's task can add an agent-trust edge, not retract an owner-trust one.
Task-only tokens write text, not edges (§2). Existing task bodies are not
backfilled. New links are resolved on edit only if the caller can link and
the submitted body, after any `base_revision` merge, differs from the stored body.
The comparison comes before a repeat unticks the checklist. Unticking alone
touches no edges. A refresh from a note retracts a retractable body edge if
its last reference was removed; it never resolves the task's unchanged text
or creates edges for copied-only links. If the writer also changes the
body, new links must appear in both the submitted text and the final body.

`POST /v1/tasks` takes `title` (a required string), `body`, `tags`, the props above as top-level fields,
`props` for other props, `identifiers`, `links`, and `client_id`. For compatibility, single
creates accept `{}` for an empty `links` list, and task creates also accept it for `identifiers`.
Omit `client_id` for a create without a retry key. An explicit `""` gives 400.
A repeated create with `client_id` still checks the submitted fields, including link reference
syntax and numeric confidence (0 to 1 inclusive). It returns the first task with `"existing": true`
without resolving those links again.

`PATCH /v1/tasks/{ref}` takes any of `title`, `body`, `tags` or `add_tags`
and `remove_tags`, the props above (`null` clears one), `set_props` for
other props, `deleted`, and integer revision checks:

- omitted or `null`: no precondition; the write applies to the task as it is now;
- `expect_revision: N`: refused with 409 if the task is no longer at N;
- `base_revision: N`: the write was made against revision N, and is merged
  field by field with what changed since. A field the writer left as it was
  at N is not written, so a stale copy does not undo a newer change; a
  field it changed is written. Where both changed the same field, the write
  wins and the answer lists it under `clashes`
  (`{field, was, base, now}`); the old value stays in the history.
  `add_tags` and `remove_tags` apply to the tags of today. Closing a
  repeating task whose occurrence was completed or skipped since N does
  not close the next one: `state` is left out and the rest is written.

Answers are the task's node with `number`. In 0.15, `number` keeps its
field name but is now a string such as `"20261201-151207"`, without the
`task:` prefix. Clients that build `task:${number}` can keep doing so;
clients that decode it as an integer must switch to text. Node reads show
the canonical identifier, not the numeric alias.
Deleting one sets `deleted_at`. On success the CLI's `task set --delete`
prints `deleted task:20261201-151207  <title>`; its `--json` output adds `"deleted": true`
to the returned task.

### Task batches

`POST /v1/tasks/batch` takes up to 500 operations and two optional fields:

```json
{"client_id":"week49","dry_run":true,"operations":[
  {"op":"add","title":"Review the drawings","scheduled":"2026-12-01","tags":["week49"]},
  {"op":"set","ref":"task:20261201-151207","scheduled":"2026-12-03"},
  {"op":"done","ref":"task:20261201-160415"}
]}
```

`add` takes the task create fields and needs a nonblank title. Send lists, not empty
objects, for `identifiers` and `links`. `set` takes a `ref` and task patch fields.
On `add` and `set`, `recur` and `checklist_source` work as on a single task;
`set` also accepts `apply_checklist`. Copying steps uses the caller's note
access, including in a preview.
Omit unused revision checks: if supplied, each must be an integer, not `null` or a boolean.
`done` takes a `ref` and optional `"cancel": true`. References
resolve when the operation runs: a later operation can use `client:ID`
to change a task just added with that explicit id. Operations share one
transaction, with the caller's normal clearance and trust. An operation
refusal aborts it with the usual HTTP status and `line N: reason`. `line`
may be given as a positive integer on an operation; otherwise N counts
from 1. A failed or previewed batch consumes no task IDs or feed
sequence values. Request-wide errors have no line number. More than 500
operations gives HTTP 413 before the service takes the writer lock.
Read-only and projector tokens cannot use the route, even to preview.
Task-only tokens can batch changes and completions but cannot batch adds:
those require `client_id`, which these tokens may not write (§2).

An add's own nonempty `client_id` wins. Only **omitting the key** uses
the batch's nonempty `client_id` as a prefix. An explicit `null` or `""` on
the add is an error, even with a prefix. The service appends `:` and the
hex SHA-256 of the add fields in sorted-key, compact JSON (excluding `op` and `line`).
It hashes the parsed data, including the body text and list order, not
the source spelling or position. The resulting id must fit 200 characters
(a prefix of at most 135). Identical fields under one prefix reuse one
task; use different explicit ids for intentionally identical tasks.
The derived spelling is reserved on explicit writes: a nonempty prefix,
`:` and exactly 64 lowercase hex digits, within the 200-character limit.
Sending that as an explicit `client_id` or `client` identifier gives 400,
even on a retry. A batch prefix is not itself an explicit id.

**On upgrade:** If you created a task with an explicit id of this form
before the spelling was reserved, repeating that create now returns 400.
Find the existing task with `GET /v1/nodes/client:<id>` and use a different
spelling for new tasks. Older rows do not distinguish explicit from derived
ids, so an old explicit id can still match a derived retry.

Only creation is deduplicated: retrying a completion of a repeating task
can advance it twice.

The reply is `{"dry_run":false,"results":[...]}` in input order. Each result
has `line`, `status` (`created`, `existing`, `changed`, `deleted`, or
`unchanged`), `number`, `title`, `tags`, `revision`, `trust`,
`created_by_title`, and the task fields in `props` at that step. `clashes`
lists the names of fields changed by both writers in a `base_revision`
merge; otherwise it is empty. It does not include the conflicting values.
When a list ends or a checklist source is unavailable, that result includes
`date_list_ended` or `warning`, just as the single-task reply does.
No body is copied into the report. An empty list succeeds with no results.
`dry_run: true` runs the same checks and reports what would happen without
saving tasks, revisions, links or change-feed entries. Previewed task IDs
are not reserved.

The CLI sends one request. `brain task batch [FILE|-]` reads UTF-8, stdin
by default, with LF or CRLF endings (a bare CR is an error). It skips blank
and whole-line `#` comments and shell-splits each remaining line into the
usual task arguments. `--body-file -` is allowed once and only with a named
batch file. A multi-task `done` counts once per task toward the 500-operation
limit; each result carries the same physical line number. The CLI refuses
oversized batches before reading any task body from a file or stdin or sending the request.
`--dry-run` and `--client-id PREFIX` set
the corresponding request fields; `set --base-revision N` requests a merge.

### Tasks that wait for other tasks

An edge `waits_for` from one task to another says that the first may not
start before the second is done (design/task-dependencies.md). It is set with
`POST /v1/edges`, or in `links` when a task is made, takes no key, and its
`props` may hold `why` (one line) and `prepare: true` (it may be researched
and designed meanwhile, not built). A wait that would close a circle is a
409 that names the tasks on the way round.

Every full task in an answer carries `waits_for`, a list of `{edge_id, since, id,
number, title, state, deleted_at, part_of, prepare, why, finished, ahead, unread}`,
and `may`, computed as it is read: `go`, `prepare` or `wait`. `finished` is true
when the other task is `done` or, repeating, was completed since the wait was
set, and its `unread` is empty; cancelled or deleted it is not. Skipping one occurrence of a
repeating task counts as completing it, as it does for its dates. `part_of` is the title of the task that
contains it. `GET /v1/tasks/waits` returns `tasks`: every open task that waits
for another, with these fields.

`unread` (0.25), on the task and on each task it waits for, lists the closing
records about it that the owner has not acknowledged (§6, Catching up), each
`{id, title, since}` (`id` and `title` are `null` for a token for tasks, which reads no note). While the task's own is not empty, `may` is `wait`; no
`goes_ahead_of` passes that, only the owner's acknowledgement. It lists what
the caller may see: a hidden closing record neither shows in it nor holds the
task for a caller not cleared for it.

Making a task `next` while it may only `wait` is a 409 with `waits_for` and `unread`.
Any other change to it goes through. The answer to a change that completes a
task lists in `freed` the open tasks that may start because of it.

Any writer sets a wait. Retracting one needs owner trust, except for the session
(`X-Brain-Session`) that set it, for ten minutes. An edge `goes_ahead_of`
beside it, which takes owner trust and a `why`, lets the task start while the
wait stays; `ahead` is then that reason. It counts for the wait it was given
for, not for one set later. A wait for a deleted task is ended, not passed.
`last_done` and `wait` in the `props` of these edges are brain's.

Whoever sees a task sees what it waits for. So a wait for a task with a
hiding tag that the waiting task lacks is refused, and so is a change of tags
that would lead there: hide the waiting task first, or show it last.

`brain task gate` is a PreToolUse hook for Claude Code. While the task in
`BRAIN_TASK` waits, it refuses edits, helpers and shell commands other than
`brain` and saving with git; while it may be prepared, edits to anything but
documents (`.md`, `.org`, `.txt`, and `.html` and `.svg` in a `docs` folder or
the temporary one). Without an answer from brain it lets the call through and says so;
where `BRAIN_TASK` names no task, it lets it through in silence.
Claude Code asks it only for the tools that the hook's matcher names; it judges
`Edit|Write|NotebookEdit|Agent|Task|Workflow|Bash|Monitor`.

### Task ownership and listing

Who works on a task (0.8). A task is work for the owner or for an agent,
so trust does not decide who changes it: every token that sees it
changes its title, notes, dates, state and tags, and closes it, whoever
made it and whatever its trust. brain records who did (`updated_by`, and
each earlier version with its writer in `GET /v1/nodes/{ref}/history`).
There is no proposal and nothing to confirm: a task an agent adds is a
task. Three things stay with a caller trusted at least as much as the task
is: deleting it, bringing a deleted one back, and changing its `trust`. So
an agent deletes a task an agent made, not one the owner made, and cannot
lower a task's trust to delete it. A task's `trust` says how it was made
and nothing about what it holds now: in text (the command line, MCP) a
task has no `*` mark, and its line ends with `by NAME` when it was not
made with the owner's trust.

The generic node routes (`POST`/`PATCH /v1/nodes`, `brain_add`,
`brain_edit`) follow the same rules for a task: its fields in `props` or
`set_props` are applied as above, so closing one stamps or repeats it.
On update, `closed`, `last_done` and `date_list_exhausted_through` cannot be
set or unset by hand. A whole `props` replacement preserves service stamps
it omits. An import may supply `closed` on creation, but neither of the
other stamps. Clients cannot change a node into or out of the `task` kind.

`GET /v1/tasks` takes `state` (`open` by default, `closed`, `all`, or a
list), `tag`, `q` (a search, §4), `limit` and `offset`. It is
ordered open before closed, then by priority (none counts as `B`), then
by the earlier of `due` and `scheduled` (undated last), then by title, so
pages join into one ordered list.

`GET /v1/agenda` returns `overdue` (open tasks due before `from`, or only
scheduled before it), `dated` (by day: what is due or scheduled, with
`why`), `next` (open `next` tasks with no date), and `waiting` (blocked
tasks with no date in the window, whatever their open state). `from` defaults to
today in UTC; `days` defaults to 7 and is limited to 1–366. By default
only stored dates are returned. With `projections=1`, `dated` also shows
later occurrences of repeating tasks in the window, even when the stored
date is overdue. The CLI requests projections by default in text, not in
JSON. `--projections` and `--no-projections` override either default.
A projection contains only `id` (the original task's node UUID), `number`
(its time ID value), `title`, `occurs_at` (the projected date or time),
`why`, and `projected: true`. Stored dates still return the full task.

With projections on, equal due and scheduled occurrences on the same calendar
day share one row (`why: "due+scheduled"`). If a projection coincides with a
stored date, the row stays actionable: `why` names its stored reasons and
`projected_why` names the projected ones. Timed rows are ordered by time.
Only the first 64 distinct projected occurrences per task in the window are
shown. Reading them changes nothing.

For `+` and `++` the agenda follows each stored date's cadence. For `.+` it
assumes completion at each scheduled date or time, or the due date if there
is no moving scheduled date. Both fields restart from that one completion,
using the same rule as a write. A date without a time means midnight and a
time without an offset uses UTC for this prediction. For a subday `.+` rule,
the agenda shows the date-only field once per assumed UTC completion day.
Real completion can change the forecast.
For weekdays and explicit dates only the listed scheduled days are projected.
Explicit dates have no projections beyond the final entry.

## 6. Change feed

`GET /v1/changes?after=CURSOR` returns the writes after the cursor, oldest
first, each node once with its state now, and the cursor to ask from next:

```json
{"changes": [{"cursor": "41", "op": "changed", "at": "…",
              "node": {"id": "…", "kind": "task", "title": "…", "props": {…},
                       "tags": ["home"], "trust": "owner", "revision": 3,
                       "deleted_at": null, "updated_at": "…", "number": "20261201-151207"}},
             {"cursor": "42", "op": "linked", "at": "…",
              "edge": {"id": "…", "src": "…", "dst": "…", "type": "links_to", "key": "", "retracted_at": null}}],
 "cursor": "42"}
```

- `op` is `created`, `changed`, `deleted`, `restored` for nodes, `linked`,
  `unlinked` for edges.
- A deleted node still has a `deleted` entry with `deleted_at` set. Edges
  with a deleted endpoint are omitted, including earlier `linked` entries.
  Deletion hides those links without retracting them: restoring the node
  makes its still-live links visible again without new `linked` entries.
- `after=0` starts from the beginning; `after=now` returns only the cursor
  to start from.
- `kind=task,note` keeps those node kinds and drops edges.
- `wait=N` (at most 50): when there is nothing new, wait up to N seconds for
  the next write instead of answering at once (long poll).
- The cursor is safe: writers hold a lock from their first write to their
  commit, so changes become visible in cursor order and none is skipped. A
  long write (a big import) holds up other writers and the feed until it
  commits.
- A node that is hidden from the caller (it got a hiding tag the caller is
  not cleared for) drops out of the feed without a final entry. A client
  that caches nodes it may lose re-reads now and then.
- Cursors are global sequence numbers. Gaps can be private activity or
  rolled-back writes; they are not counts of hidden records.
- A node event also needs a visible revision at the time of the write.
  Link and unlink events require clearance for **both** endpoints now
  and at the time of the event. For edge events predating
  `011-change-clearance.sql`, only fully cleared readers can replay them:
  no old endpoint tags were saved.

### Catching up (0.25)

The feed above is for programs that keep a copy: oldest first, each node
once, links included. `GET /v1/catchup` is for a person: newest first, one
entry for each **write** to a record, each as that write left it, so that a
task shows as `created` and later as `done`. The command line (`brain
catchup`), MCP (`brain_changes`) and any page show this one answer:

```json
{"changes": [{"cursor": "19102", "at": "2026-12-24T14:21:51Z", "op": "changed", "done": true, "new": true,
              "by": {"actor": "agents@example", "owner": false},
              "node": {"id": "…", "number": "20261224-142151", "kind": "task", "title": "…",
                       "tags": ["home"], "state": "done", "excerpt": "…"}},
             {"cursor": "19100", "at": "…", "op": "created", "done": false, "new": true,
              "by": {"actor": "agents@example", "owner": false},
              "node": {"id": "…", "number": null, "kind": "note", "title": "…", "tags": ["closing-record"],
                       "state": null, "excerpt": "…", "acknowledged": null}}],
 "cursor": "19102", "more": true, "seen": {"cursor": "19000", "at": "2026-12-23T20:00:00Z"}}
```

- `new=1` lists only what is new to the owner; `kind=note,task` only those
  kinds; `tag=NAME` only records that carry this tag now; together, all of
  them hold. `limit` is 1 to 200, 50 without it. An answer stops at 64 KiB, so
  it can hold fewer entries than `limit`: go by `more`.
- `cursor` is the newest write the answer accounts for, never below the `after`
  you gave. Ask with `after` that
  cursor for what came since. For the next page back, repeat the request
  with `before` the last entry's cursor while `more` is true. The `cursor`
  to keep is the **first** page's.
- `op` is `created`, `changed`, `deleted` or `restored`. `done` is true for
  the write that moved a task to the state `done`. Cancelling is a change
  to the state `cancelled`; completing a repeating task moves its dates and
  leaves it open, so neither is `done`.
- `by.owner` is whether the write came with the owner's trust, stored with
  each write since 0.25. For an older write it is true where its trust
  follows from the record's (its creation, any change to a record other than
  a task) and false where it cannot be told. `by.actor` is `null` for an actor
  hidden from the caller.
- `title`, `tags`, `state` and `excerpt` (the first 300 characters of the
  body, `""` without one) are those of that write. A deleted record's entries
  give what the feed gives, its title and tags as they are now, and no
  excerpt; so do writes whose version was not kept (notes, 0.4 to 0.10).
  `tags` is `null` when they are too many to show.
- Session messages and the memory log are never listed, coding sessions
  (`brain import`) only with `kind=session`, and brain's own writes (an
  upgrade that retags records) not at all. An import of notes or tasks one
  by one looks like any other writing and is listed.

**What is new.** brain keeps one position for the owner: how far they have
caught up, and when they said so. It is `seen`, `null` until first set. A
write after it is `new`. Reading never moves it, in any interface.
`POST /v1/catchup/seen` with `{"cursor": "19102"}` does, and answers
`{"seen": {"cursor", "at"}}`. `at` is given only to a caller cleared for every
hiding tag, the memory log's included: for others the key is absent, as the time
would tell of writes they cannot see. Send only the `cursor` of a list
without `kind` or `tag`, its first page's, once the owner was shown every page of it.
brain cannot tell such a cursor from another, and a filtered or half-read
list's would pass over writes that nobody saw. The position never
moves back: an older cursor, from a page left open, changes nothing. A cursor
brain has not reached is refused (400). Moving it takes owner trust and
clearance for every hiding tag declared but the memory log's (403
otherwise), since it covers every write, those hidden from a lesser
token too.

**Pages and builds (0.28).** The first page of what is new (`new=1` without
`before`, and without a `kind` that leaves them out) has the key `artifacts`:
the entries of §15 that are new to the owner or wait for them, one for each
thing however often it was written to. `tag` holds for them too.
`more_artifacts` is true when they did not all fit; `GET /v1/artifacts?news=1`
has the rest. Their writes stay in `changes`, with the kind `artifact`: a
client that shows the group leaves them out of its days, but for `deleted`: a deleted one is in no group.

**Closing records.** An agent that finishes leaves a note tagged
`closing-record`. The owner acknowledges each by itself; the position does
not. On a live one `node.acknowledged` is `{"at": "…"}` or `null` (the key is
absent on every other record). While it is `null`, the record's newest write
is `new`, however old, and its earlier writes are not, so it is listed as new
once. `POST /v1/catchup/acknowledged` with `{"id": REF, "cursor": "19102"}` acknowledges it and
answers `{"id", "at"}`, nothing more; it takes owner trust (403
otherwise). Anything but a live closing record (or artifact, §15) within clearance answers 404.
`cursor` is that of the list the owner read it in. It is required, so that no
text is acknowledged unseen: a record written to since is refused (409) and
should be shown again.
An acknowledgement is of the text: when the title or body changes afterwards,
the record is new again until acknowledged once more; other changes
(tags, props) leave it acknowledged. Sending it again changes nothing.
The records there at the upgrade to 0.25 count as acknowledged (not deleted ones,
which are new when restored), and the
position begins at the newest write of that moment.

**A closing record holds its project's task.** An agent links its closing
record to the task with an edge `about`, from the note to the task, for
example `brain add note "Engine is built" -t closing-record --link
about:project:engine`. While a live note with the tag and the link is not
acknowledged, the task may only `wait` and the tasks that wait for it stay
held, though it be done (§5, Tasks that wait for other tasks). Acknowledging or
deleting the note frees them.

Neither the position nor an acknowledgement is a write to a record: they
appear in no list, feed or history. Everything follows the feed's clearance:
a write is listed only to a caller cleared for the record now and at that
write. `seen.cursor` is, for each caller, the last write it can see up to the
position, so it never tells of a hidden one.

## 7. MCP

`POST /mcp`, JSON-RPC over Streamable HTTP, JSON answers only. Tools:
`brain_wake`, `brain_search`, `brain_like`, `brain_show`, `brain_add`, `brain_edit`,
`brain_link`, `brain_tasks` (agenda or list), `brain_task` (add or change
one), `brain_task_batch` (the structured list of §5, not command lines),
`brain_item`, `brain_journal_add`, `brain_journal_list` (§12), `brain_read_field`,
`brain_changes` (`GET /v1/catchup` of §6, with `new` a boolean; it reads only, no tool moves the
owner's position or acknowledges), `brain_artifacts` and `brain_artifact` (§15: the list, and telling of one), and `brain_decks`,
`brain_due` and `brain_review` (§14); these six answer in JSON.
The single task tool declares `body`, `state`, `priority`, `due`, `scheduled`,
`recur` and `waiting_on` as strings. Only the batch tool also accepts `null`
in its schema for those fields. On a change, `brain_edit` and `brain_task` refuse `null` for what they
could only clear with it: leave out what should stay, and send an empty text to clear a field.
An argument of the wrong shape (a list for a text, a text for a boolean) is a tool error; a number may come as text.
The batch tool takes the task's own fields, tags, revision checks, deletion
and client ids, not arbitrary props, identifiers or links. The tools that
write take `tags`, and their descriptions name the hiding tags the caller
is cleared for, so a chatbot cleared for none is told of none.
`brain_edit` needs `expect_revision`; `PATCH /v1/nodes` checks it when given.
For `brain_task_batch`, a `set` with `deleted: true` or `remove_tags`
naming a hiding tag the caller is cleared for also needs the **current**
`expect_revision`. `base_revision` alone is not enough. Whole-list `tags`
preserves hiding tags; removing one still requires owner trust.
Read tools do not take the writer lock. Read replies have a 64 KiB budget
for their JSON-escaped text. When the display ends with `Next page: TOKEN`,
repeat the same tool and arguments with `page: TOKEN`. For item/journal row
limits use the separate `after` cursor. Page tokens expire on service restart.
To read a long `body`, `props` or `tags` field, or the source of an HTML
page (`html`, §11), call `brain_read_field` with
`id`, `field` and optionally `revision`. Its JSON text gives `revision`,
`text`, and `next_offset` (characters, null at end). On each call pass
that revision and the next offset; concatenate text and JSON-decode it for
props/tags. Each chunk checks current-record and revision clearance.
`brain_show` previews at most 60,000 characters per body (including revisions), and a body
given to `brain_edit`, `brain_task` or a batch `set` replaces the whole of it.
They refuse a body for a record whose body is longer than that; change it
with the `brain` command. A batch checks this at each operation's turn.
The public gateway (computer's `modules/yath-remote-mcp.nix`) offers them to
chatbots under the same names, with the `connectors` token.

## 8. Planned, not built yet

- **Workbench as a task client.** Edwin reads `/v1/tasks` and `/v1/agenda`
  and writes `PATCH /v1/tasks` with `base_revision` from the revision it
  showed (through edwind, with a read-only token and a task token, §2).
  edwind follows `/v1/changes` for the tasks (`kind=task`, `wait=50`,
  with the read-only token) while a frame shows the agenda, and tells the
  frame only that a task changed. Workbench has no task view and follows
  nothing.

## 9. CalDAV

brain serves its tasks to task apps (DAVx5 with Tasks.org or jtx Board,
Apple Reminders, Thunderbird) at `/dav/`, and their dates to calendar apps.

- Two calendar collections: `/dav/tasks/` (Tasks), and `/dav/calendar/`
  (Calendar), a read-only view of it for calendar apps (below). Tasks
  holds the tasks the token sees that are open or closed in the last 30
  days. A task's categories are its tags, so a category named after a
  hiding tag hides the task. Taking that category off in a task app does
  not open it (§3): the tag comes back with the next fetch, and is removed
  in brain.
- Discovery: `/.well-known/caldav` redirects to `/dav/`, which is the
  principal and the calendar home. The principal's user name is not used.
- Mapping:

  | VTODO | brain |
  |---|---|
  | `UID`, resource name | `ical-uid`, `ical-href` identifiers; for tasks made in brain, the node id |
  | `SUMMARY`, `DESCRIPTION` | title, body |
  | `STATUS` | `NEEDS-ACTION` an open state (kept as it was if open), `IN-PROCESS` next, `COMPLETED` done, `CANCELLED` cancelled |
  | `PRIORITY` | 1-4 A, 5 B, 6-9 C, 0 none |
  | `DUE`, `DTSTART` | due, scheduled; a `TZID` is dropped and the time read as local, unless it is the very moment that was served |
  | `RRULE` | plain `FREQ` and `INTERVAL` as `+N`; weekly `BYDAY` is output only |
  | `RDATE;VALUE=DATE` | remaining scheduled dates of a published list |
  | `CATEGORIES` | tags |
  | `COMPLETED` | closed, for a task that the `PUT` makes |
  | `X-BRAIN-STATE`, `X-BRAIN-RECUR`, `X-BRAIN-WAITING-ON`, `X-BRAIN-TASK` | the exact state, repeater, waiting_on, task ID |
  | anything else (a client's alarms, `RELATED-TO` subtasks, its X- lines) | kept as written in `ical_extra`, up to 20,000 characters |

- Create or change weekday and published-date series and their schedules in
  brain (CLI, HTTP task routes, MCP or batch). A phone may edit ordinary fields,
  not the series, `DTSTART` or `DUE`. `GET` projects brain's series only;
  `PUT` ignores recurrence properties and rejects detached instances (`RECURRENCE-ID`).
  To close an occurrence, send its current revision in `If-Match`, or a `DTSTART`
  whose written day matches the current occurrence (date, floating time or `TZID`).
  A `Z` instant alone cannot identify a local day. Without either proof, brain
  returns 412 with a stale revision or 409 without one. If your client sends
  only `Z` starts and no `If-Match`, it gets 409; complete the occurrence in brain.

- Alarms (0.7). An open task with a date and no alarm of its own is served
  with one `VALARM` for each date, so a phone reminds its owner whatever its
  task app does by default. The trigger is relative to the date, so brain
  needs no time zone: `TRIGGER;RELATED=START` for scheduled (`DTSTART`),
  `TRIGGER;RELATED=END` for due (`DUE`); `PT0S` when the date has a time,
  `PT9H` (09:00 on the day) when it has none; one alarm when the two dates
  are the same. A closed task has none. The alarm is marked
  `X-BRAIN-ALARM:default` and is made anew each time the task is read, so it
  follows the date. When a client writes it back, with the mark or as
  nothing more than `ACTION`, `DESCRIPTION` and the same trigger, brain does
  not keep it. Any other alarm is the client's: it is kept in `ical_extra`
  and brain then adds none. The ETag does not change when brain's alarm
  does, since both follow from the revision: a client that fetched a dated
  task from an older brain gets the alarm when the task next changes.

- ETags are the task's revision. A `PUT` with an older `If-Match` normally
  merges as a `base_revision` write (§5). What the client sends is compared
  with what it was served at that revision: what reads the same is not
  written, and an `X-BRAIN-` line that is missing changes nothing.
  A successful `PUT` carries no ETag, so fetch what brain stored.
- Refused: an `If-Match` for a task that was deleted since (412); a `UID`
  that a task under another name has (403); a moved single occurrence
  (`RECURRENCE-ID`) of a repeating task (403), which brain has no place for.
  A `DELETE` with an older `If-Match` is refused (412): fetch, then delete.
- The calendar (0.10). A calendar app shows events and no tasks, so
  `/dav/calendar/` holds an event for each date of each open task the token
  sees: `<node id>-scheduled.ics` and `<node id>-due.ics`, and only the
  first when the two dates are the same moment. A closed task has none.
  Nothing is stored: an event is its task, read another way, with the
  task's revision as its ETag and the tasks' `getctag` as the collection's.

  | VEVENT | from the task |
  |---|---|
  | `UID` | the resource name without `.ics` |
  | `SUMMARY` | the title; `Due: ` before it on the due date's event |
  | `DTSTART` | the date, written as in a VTODO |
  | `DURATION` | `PT30M` when the date has a time, since a task has no end; none when it has no time, which makes the event the whole day |
  | `DESCRIPTION` | the body |
  | `RRULE` | the interval from the task's present date, or weekly `BYDAY` for a weekday schedule (not for its fixed due date) |
  | `RDATE;VALUE=DATE` | remaining explicit dates, only on the scheduled event; its `DTSTART` is the current one |
  | `X-BRAIN-TASK` | the task ID |

  This rule gives calendar apps the interval, not brain's completion rules:
  it cannot express a restart from the day of completion (`.+`) or brain's
  clamping of a date such as January 31 to the end of February.

  It has no alarm: the task has one, and a phone with a task app and a
  calendar would ring twice. The calendar is read only. It grants `read`
  alone, which is how a client learns not to offer an edit, and a `PUT` or
  `DELETE` under it is refused (403): change the date on the task.
- Not supported: `sync-collection` (clients compare ETags when the
  collection's `getctag` changes), `MKCALENDAR`, `MOVE`, writing an event,
  and a `time-range` in a `calendar-query` (every member is returned).

The author's service listens on the server's private network address, and the
phone reaches it through a reverse proxy on the public gateway host. The
module's default is `127.0.0.1:7676`, which no phone reaches.

## 10. Changes from the 2026-10-15 proposal

The proposal is not part of this repository. Where this contract differs from it:

1. **Notes are projected by edwind, not mirrored by brain.** The proposal
   had brain read `~/work/roam` itself. edwind already parses those files;
   one parser, on the server, sends the structure (§11).
2. **No `inbox.org` drained by brain.** Capture goes straight to brain
   (`brain task add`, MCP, CalDAV), with `client_id` for retries. The old
   inbox files were archived at the cutover, not imported.
3. **CalDAV is served by brain**, two-way per field, instead of
   public-org staying the phone's path until a late step and becoming
   capture-only. There is still one store: CalDAV is a view with a merge,
   not a sync between stores.
4. **One collection, and tags instead of scopes** (0.9). The proposal had
   a tree of scopes with fixed roots and a collection for each side of
   it. Here records are open unless a tag hides them (§2), the hiding
   tags are configuration, and the one list holds what the token sees.
5. **Task IDs now**, not deferred: stable IDs come before anything that
   links to tasks. In 0.15 they are based on UTC creation time (§5).
6. **Hourly dumps**, not nightly, since brain holds the tasks.
7. **MCP tools** as built (§7), not the proposal's
   `search, show, add, link, recent, context, attention`; `recent`,
   `context` and `attention` are not built.
8. **Token files hold the token** (`file`), hashed by the service at
   startup, not a `hashFile`.
9. **Agents work on the owner's tasks** (0.8). The proposal listed a task
   an agent made as "proposed" and let no agent close an owner's task.
   Here a task is a task, whoever made it (§5, "Who works on a task").
10. **Journal entries are held notes** (§12). They have an authored date
    and zone and can have their own documents and attachments.

## 11. Notes

A `note` is one of two sorts:

- **Kept in a file**: projected from the files in `~/work/notes`, its
  structure and links, never its text. It has `props.sources` (a
  tombstoned one keeps `sources: []`) and no body, and only the
  projection below writes it. `brain cat` and `brain edit` name its
  file instead.
- **Held in brain**: a note with no `sources`, whose `body` is its text in
  Markdown, or which is an HTML page (below). Any writer cleared for it writes it, as any record, through
  `POST`/`PATCH /v1/nodes` and MCP. The command line reads it with
  `brain cat <id>` (the body, byte for byte), makes one with
  `brain new <title>` and changes it with `brain edit <id>`, both in
  `$VISUAL` or `$EDITOR`. `brain new` gives the note the tags named with
  `-t`, else those in `BRAIN_NOTE_TAGS` (computer's hosts set `prv` there),
  and sends with the command's token, as every command does: a token not
  cleared for such a tag is refused, and the text is kept in its file.

`note` is a versioned kind (since 0.11; 0.4 to 0.10 kept no versions): an
overwritten body is in the note's history, and a projected note gets
small revisions of its title, tags and props, without a body.

Only the projection gives a note an `org-id` identifier: it is how a file
note is found, and the projection takes over the note under an id it
sends. `POST /v1/nodes` of a note with an `org-id`, `PATCH` that adds one
to a note or to a record it makes a note, and `PATCH` that makes a note of
a record that has one answer 400 (since 0.11), so a note written through
brain carries none and is never taken over. A note that got one before
0.11 still is, when a file with that id is projected: it becomes the
file's note, its body kept only in its history and its body links
retracted. Other kinds keep theirs (a task imported from its heading),
and any writer may give a record of another kind an `org-id`: the
projection then leaves that record as it is and skips the id (`skipped`
in its answer, below). Once a record holds an id, no other can take it.

Links written in a held note's body become `links_to` edges, as a file's
do: inline Markdown links `[label](target)`, not images and nothing in
fenced code (three or more backticks or tildes, closed by at least as
many of the same character), with the target read as a link name below
(`id:<org id>`, `brain:<node id>`, or `scheme:value` such as
`task:20261201-151207` or `doi:…`; web addresses are not names). They are read when a
held note is created or its body changes, not when only its kind changes.
Reading uses the writer's clearance: a link to a hidden
record makes no edge and is answered as one to nothing. These edges carry
`method = "body"` and the note's trust. A write retracts those its body
no longer names, of those the writer may retract, and leaves every other
edge alone: an edge hidden from the writer, or trusted above it (made
while the note was trusted more), stays until a writer who may retract it
changes the body. A note does not link to itself. A write that processes
a body with more than 1,000 distinct link names answers 400 and changes
nothing. A held note keeps no `props.links`: a target created later can
be picked up on a later body edit, not by resending the same body or kind.

Over MCP, `brain_edit` refuses a new body for a note (or any record)
whose body is longer than `brain_show` shows (§7); `brain edit` changes it.

### HTML pages

An artifact (§15) may be an HTML page as a note may, and all of this holds for it.

A held note may be a whole HTML page with its scripts, as assistants make
them, instead of Markdown. A write gives `html` in place of `body`:

```json
{"kind": "note", "html": "<!doctype html>…",
 "source": {"url": "https://claude.ai/code/artifact/…", "provider": "claude.ai", "version": "3"}}
```

- The page is kept byte for byte, up to 10 MiB of UTF-8, and
  `GET /v1/nodes/{ref}/html` gives it back; with `revision=N`, as it was
  then. Read the note first and pass its `revision`, so that the page and
  what you know of it belong together.
- `body` is what brain reads of the page: its `<title>`, meta description
  (and claude.ai's own, `claude:search`) and text, with headings, lists, links and table cells as Markdown writes
  them, at most 500,000 characters. Scripts, styles, comments, `<template>` and
  `<noscript>` are left out; text that a style hides is in. Everything that
  reads a body (search, snippets, history, MCP, Edwin) so reads this text
  and needs to know nothing of HTML. Text that only the page's scripts write is
  not in it.
- `props.page` says that the note is a page and which: `{"format": "html",
  "sha256", "size", "source"}`, with `edited: true` in `source` once the
  page was changed in brain after its import. It is brain's: a write that changes it answers 400, one
  that replaces the other props leaves it. The change feed carries it, so a
  client sees from `sha256` that the page changed. A page stays a page: `body` cannot be
  written on it (400), and it cannot become another kind.
- Without a `title`, a new note takes the page's own (400 when it has
  none), and later pages rename it, until someone gives the note another title.
- `<a>`, `<area>` and `<link>` whose `href` is a link name (`brain:…`,
  `task:…`, `doi:…`, percent-encoded or not) become `links_to` edges, under
  the rules above. A page whose text is written by scripts can so still
  say what it belongs to: `<link rel="related" href="task:20261201-151207">`.
- `source` says where the page is kept elsewhere: `url` (its address
  without a `#fragment`), `provider` (the URL's host without one) and
  `version`. The note gets `url:<url>` as an identifier. `POST` with a
  `source` whose URL already names a page writes that note instead of a
  second one, and answers `imported`: `new`, `updated` or `unchanged` (the
  bytes the note has). On an existing note only the page and its
  source are written; `tags`, `title`, `links` and the rest of the request
  are for a new one. A page that was changed in brain since its last import,
  or that was last imported from another URL,
  is not written over (409) without `force: true`, nor is a deleted note
  brought back (409). Nor is a page sent with a hiding tag that the note lacks, or that it would take from an
  item it is sent as a part of (409, also with `force`): the note would open it. `PATCH` with `source` tells it later.
- Every write of a page answers with `warnings`: what of the page will not
  work, or not be found, away from where it was made. Known are the functions
  of claude.ai (`window.claude`, `window.storage`), ChatGPT
  (`window.openai`) and Gemini (`__firebase_config`), browser storage,
  requests of its own, files from other hosts or beside the page, and text
  written by scripts. They are found by pattern in the page's scripts, so
  one can be missed. brain does not imitate such functions.
- A page is refused as any record is when it looks as if it holds a secret. It cannot be a
  journal entry or a task's checklist source.

The command line: `brain add note --html FILE` (`-` for standard input),
with `--source URL`, `--provider` and `--source-version`; `brain edit ID
--html FILE`, or `brain edit ID` for the source in the editor; `brain cat
ID` prints the source and `brain cat --text ID` the text; `brain page ID
-o FILE` writes the page to a file, and `brain page ID` opens it in the
browser. MCP's `brain_add` and `brain_edit` take `html` (within a 2 MiB
request) and `source`; `brain_show` and the other tools give the text, and
`brain_read_field` with `field: html` the source.

**Showing a page.** A page is someone else's program. brain never sends one
in a form a browser would run: the answer above is `text/plain`, an attachment,
with `nosniff` and `Content-Security-Policy: sandbox; default-src 'none'`,
and brain sets no cookie. `brain page ID` writes a document that holds the page in an
`<iframe sandbox="allow-scripts allow-forms allow-modals allow-pointer-lock"
srcdoc="…">` under a policy that refuses it every request: the page has an opaque
origin, no storage, no access to files but those the reader picks for it, and cannot leave its frame or
open a window. Its web links therefore do nothing there. No policy stops
two ways out in every browser, WebRTC and looking up a name: by them a page can
still tell a stranger what it holds or what is typed into it, but it has nothing else of
brain's. So never type a password into one. A page saved with `-o` and opened by
hand has none of this protection. Another client that shows pages must:

1. fetch the source with its own token, on its server or in code the page
   cannot reach, and never hand the page an address of brain or a token;
2. put it in a frame as above, never with `allow-same-origin`,
   `allow-top-navigation` or `allow-popups`, under a policy without network,
   that is set outside the page, whose own markup may come before any policy
   added to it;
3. key whatever it grants a page to the note's id and `sha256`, so that a
   changed page asks again, and grant nothing because of the note's trust
   or `source`, which are its writer's words;
4. treat messages from the frame as hostile: open a record it names only on
   the reader's own click, and never answer with record text.

### Projection

The server's edwind parses the files and sends one record per file whenever the
saved file changes; brain makes the record true.

`POST /v1/projection`, with a projector token (§2):

```json
{"path": "areas/axon.org", "tags": ["prv"],
 "notes": [
   {"id": "0b9a…", "title": "Axon guidance", "aliases": ["Growth cones"], "tags": ["bio"],
    "links": ["id:77c1…", "task:20261201-151207"]},
   {"id": "5e21…", "title": "Netrin", "parent": "0b9a…"}]}
```

- `path` names the file, relative to the notes directory. The record is
  the whole truth about that file: a note the path listed before and does
  not list now loses the path, and is tombstoned when no path is left, so
  an empty `notes` removes the file's notes. A file that is renamed is sent
  under its new path and as an empty record under the old one, in either
  order; its notes keep their identity.
- Each note is an Org `:ID:`: the file's own, or a heading's. `parent` is
  the nearest id above it in the same file. A file without an id of its
  own has no note; its headings with ids still do.
- The node is `kind` `note`, found by `org-id:<id>`, with
  `props = {sources, aliases?, links?}`, the tags above, no body and the projector's
  trust (owner). `sources` are the paths whose latest record lists the id:
  one, unless a file was copied with its ids, and then the note lives while
  any of them holds it and shows what the last one sent said, also after
  that one is gone, until another is sent. A hiding tag stays while a
  second file holds the note, whatever tags that file is sent with. The
  files hold the text and its history.
- The record's `tags` go on every note of the file, beside each note's own
  (its Org tags, with what a tag cannot hold turned into `_`). edwind
  sends its configured ones: `prv` on the server, the hiding tag there, so only
  the tokens cleared for it see the notes, and the agents and the chatbots
  do not. A note's tags are node tags, not a prop.
- `links` are the names the note's text links to: `id:<org id>` (with or
  without a `::search` part) is read as `org-id:<org id>`;
  `brain:<node id>` names a node by its whole id, which is how a file
  links to a record that has no identifier (a memory, say); anything else
  is `scheme:value` as in §3. A name that resolves becomes a `links_to`
  edge; one that does not is kept in `props.links` and becomes an edge
  when a note with that id is first projected. Links to files and web
  addresses are not sent.
- `parent` becomes a `contains` edge from the parent to the note.
- Edges written here carry `method = "projection"`. A later record
  retracts the ones it no longer implies and leaves every other edge
  alone, so an agent's or the owner's links on a note survive.
- An id that already names a node of another kind (an imported task) is
  left as it is; its links and children count for the nearest note above.
- The projector is a projected note's one writer: `PATCH` on a note that
  has `sources` answers 409 for every caller, the owner included. Change
  the file. Links to and from the note are anyone's, as for any node.
  `sources` on a note is the projection's alone: `POST /v1/nodes` and
  `PATCH` answer 400 to a note given one any other way, as they do to an
  `org-id` (above).

The answer is `{"notes": {"<org id>": "<node id>"}, "created", "deleted",
"linked", "unlinked", "skipped"}`. Sending the same record again changes
nothing and adds nothing to the change feed. Limits: 2,000 notes a record,
ids of 200 characters, titles, aliases and tags of 1,000, links of 2,048;
a record outside them, with a repeated id, with parents that form a loop,
or with a secret-shaped title is refused whole (400).

edwind keeps a ledger of what brain has acknowledged (`projector.json` in
its state directory) and sends a file when its saved record differs from
it. It reports a file gone only when the file is in neither its index nor
the directory, and never while its index is empty, so a file it cannot
read or a directory that failed to mount removes nothing. Deleting the
ledger makes the next start send every file that exists again, which
repairs their notes; it does not remove the notes of a file that went
while the ledger was lost, since no path names them any more.

## 12. Items and journal entries

### Reading a collection

`GET /v1/items/{ref}` takes the same node references as show; percent-encode
an identifier as one path segment. `brain item REF` and `brain_item {id: REF}`
open the collection in one call. The JSON is `{parent, parts, next_cursor}`:
current node fields (including body, props, tags and revision); each part also
has `relation`, `key` and `edge_id`. Use `GET /v1/nodes/{ref}` for identifiers
and the wider graph. This view does not expand grandchildren.

Make a `note` or `reference` the parent. For a document use
`brain link PARENT contains NOTE --key doc:000010`. The `doc:` prefix is
reserved on `contains`: exactly six ASCII digits; both endpoints must be
live and distinct. Old unkeyed note children follow the ordered documents.
Other keys still serve ordinary graph links. For media use
`brain add file "Video" --prop filename=trip.mp4 --link attached:PARENT`:
the **file is the source** of the unkeyed `attached` edge. Over MCP the
same operations are `brain_add` and `brain_link` (including `key`).
Ordered documents sort by key, then come unkeyed documents, then files.
Ties sort by part UUID and edge UUID.

The default and maximum page size is 20. Use `limit` (1–20) and `after`
(CLI `--limit`, `--after`). Pass back `next_cursor` unchanged; null means
the end. Continuation starts after the last returned edge in reading order,
even if that edge was retracted. This is a live view, not a snapshot.
Deleted or hidden parents answer 404. Hidden/deleted parts and retracted
edges are omitted. Search, revisions and deletion still apply to each node.

When adding a new part directly under an item, omit `tags` to copy the
parent's tags (the union for several parents). The create reply includes
`inherited_tags`, even if the copied list is empty. Explicit `tags: []`
(CLI `--public`) means open; null or a blank string is not a public choice.
Later retags and linking an existing record do not change its tags. A
public file of a hidden parent remains searchable on its own.

`POST /v1/zotero/items` takes the reference `props` (CSL), base `citekey`,
`tags` and `parts` (notes with `body` and `position`, or files with metadata).
The reference and all parts commit or none do. A duplicate DOI/URL returns
the existing visible reference rather than writing another; for one that was
deleted the answer is 409, and the owner restores it. A note or other record
that holds the address keeps it, and the reference is saved without that
identifier. The result gives
`id`, `created` and a list of newly created `parts`, with their tags.
Retry does not repair pre-upgrade partial items: an absent part cannot be
distinguished from one the owner removed. Add any missing parts explicitly.
In connector input, use a child's `brainTags` list for an explicit override;
ordinary Zotero tags are bibliographic keywords, not a clearance choice.
One item is limited to 500 parts, with at most 2 MiB of copied tags across
the parts; exceeding either bound refuses the save, without a partial item.

`file` props can describe `filename` (nonblank display name, up to 4096
characters), `mime` (media type, up to 255 characters), `size` (bytes,
integer 0–2⁶³−1), `duration` (finite nonnegative seconds) and `sha256`
(64 lowercase hex digits). These are claims, not proof that brain holds
the bytes, unless `location` is `object` (below). A filename or URL is not
fetched, and knowing a hash does not give access to a file.
The historical `file` description in `/v1/kinds` mentions an identifier
for a stored file; it is not the storage contract.

**Where is the original?** New `file` records have a `props.location`
object. Use it with `POST /v1/nodes`, CLI `--prop`/`--props-json`, or MCP
`brain_add.props`. For example:

```json
{"kind":"file","title":"Flight video","tags":["field"],
 "props":{"location":{"kind":"path","host":"files.example.org","path":"/path/to/flight.mp4"}}}
```

| `location.kind` | Other fields | Meaning |
|---|---|---|
| `unknown` (default) | none | A description only. Neither a filename nor a URL locates bytes held by brain. |
| `body` | none | The original is the node's text `body` (a string, possibly empty). |
| `object` | none | brain keeps the file itself. Only an upload sets this (Files brain keeps, below). |
| `path` | `host`, `path`, optional `observed` | A file on the named host. The body may describe it; it does not contain its original bytes. |

`host` is a lowercase DNS-style name (maximum 253 characters, 63 per
label), not a connection address to follow. `path` is an absolute POSIX
file path of up to 4096 characters; no empty, `.` or `..` components or
control characters. Brain does not stat, hash or open it. With an
observation, send the complete snapshot, for example:

```json
{"at":"2026-12-10T12:15:03Z","mtime_ns":1796904903000000000,"size":42,
 "sha256":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}
```

`at` is when the host observed the file: `YYYY-MM-DDTHH:MM:SS`, optional
1–6 fractional digits, then `Z` or `±HH:MM`. `mtime_ns` is a signed
64-bit integer; `size` and `sha256` use the file-prop rules above. If
also present, top-level file size and hash must match that observation.
`set_props.location` replaces the whole location; pass `expect_revision`
when correcting it. Replacing the whole `props` object without mentioning
`location` keeps the existing pointer. Set `{"kind":"unknown"}` explicitly
to forget it. These writes change neither the external file nor the node's
ID or links.

Missing locations and old string labels in existing records mean unknown;
there is no bulk rewrite. A Zotero `storage:NAME` hint alone is **not**
an absolute path, and the importing machine is not necessarily the
file's host. For `brain import-nodes`, use `--source-host HOST` when the
export contains absolute paths on a known machine. Only unresolved input
needs a `source_path_hint`. Replacing a location clears the old import
hint with it: publishing the text does not publish the old path. Replay
does not replace a concrete primary or restore that path to a body-backed
record. File-kept **notes** retain
the projector's `props.sources` (§11), not `props.location`.

A caller cleared for a path-backed file sees the host and path. They
are hidden with the record, including from item reads, revisions and
the change feed. The tag `field` in the example hides nothing unless
configured as a hiding tag. Protect sensitive paths at capture time.
There is no remote-open endpoint; `directory` is not accepted. Use an item for an indexed
collection. See the [design](design/items-journal-media.md) for custody,
backup, adoption and eviction.

### Files brain keeps (0.27)

Off unless the service is given a folder (`services.brain.files`). Without
one, both routes answer 501 and nothing else is different. **The folder is
not in the database's dumps: it has to be in the backup before real files go
in. That backup is not built yet.**

`POST /v1/files` takes the file's bytes as the body, as they are, with a
`Content-Length`. The record is described in the header `X-Brain-File`: JSON
in one line, in ASCII with `\u` escapes or in UTF-8, with the fields of `POST /v1/nodes`
that fit a file: `title`, `body`, `props`, `tags`, `links`, `identifiers` and
`occurred_at`. It can be a little under 64 KiB long, so a long `body` goes in with a `PATCH` afterwards.

```sh
curl -H "Authorization: Bearer $TOKEN" --data-binary @owls.jpg -H 'Content-Type: application/octet-stream' \
  -H 'X-Brain-File: {"title":"Owls","props":{"filename":"owls.jpg"},"links":[{"type":"attached","to":"REF"}]}' \
  "$BRAIN_URL/v1/files"
```

The answer is the new `file` record, as `GET` shows it. brain sets `location`
to `{"kind":"object"}` and `sha256`, `size` and `mime` to what it received; an
upload that sends them is refused, and so is a later change of them or of the
kind. The `mime` is what the first bytes say, whatever the client says:
a picture (JPEG, PNG, GIF, WebP, AVIF, HEIC), sound (MP3, Ogg, FLAC, WAV, M4A)
or film (MP4, MOV, WebM), or `application/octet-stream` for all else.

- **Who sees it.** Without `tags`, a file takes the tags of the records it is
  `attached` to, as any part does. A file that is attached to nothing and
  comes without `tags` is refused (400): send tags, or `[]` for a file open
  to every client.
- **Which tokens.** Those that may use `POST /v1/nodes` for any kind may
  upload; those that may read a node may download. Tokens for notes, tasks,
  reviews, projections and acknowledging do neither, a read-only one downloads.
- **All or nothing.** The record is made last. After any error there is no
  record, and the folder is as it was; but if the database fails at the very
  commit, a file may stay that no record names. The connection is closed after
  an upload.
- **Once for each content.** The same bytes are stored once, for however many
  records. The answer does not say that they were there.

| Status | Why an upload was refused |
|---|---|
| 400 | the record is not in order; the file did not arrive whole, too slowly, or with more bytes than announced |
| 411 | no `Content-Length`, or none that is a number (a chunked body has none) |
| 413 | the file is larger than the limit for one file |
| 507 | the folder's limit would be passed, or the disk is full |

The limits are 200 MB a file and 20 GB in all, unless the service sets others.
Every record counts with its file's full size, and an upload needs room for a
file of the largest size, however small it is: so neither tells what others keep.

`GET /v1/nodes/{ref}/content` gives the file of a record. One byte range is
served (206, or 416 outside the file); several, or one that cannot be read,
get the whole file. `ETag` is the checksum, for `If-Range`. A picture, sound or film
comes with its type and `Content-Disposition: inline`, all else as an
attachment. A record that is hidden, deleted, unknown or not kept by brain
answers the same 404. A file that is missing from the folder answers 500.

A client that sends or takes nothing for a minute is cut off, and so is one
that stays below 50 kB a second on average after its first minute.

brain deletes no file: the file of a deleted record stays, and is there again
when the record is restored. To look for damage, on the service's machine:
`brain-server CONFIG check-files`, as the service's user and with its
configuration (`systemctl cat brain` shows both). It reads every file, names
the records without their file and the files with a wrong checksum, counts the
files that no record names, changes nothing, and fails (1) if it found damage.

### Writing and listing a journal

`POST /v1/journal`, for example:

```json
{"date":"2026-12-10","tz":"Europe/Paris","title":"Evening walk","body":"Saw **two** owls.","tags":["personal"]}
```

Give a nonblank Markdown body and explicit tags. Only a configured hiding
tag provides privacy; an empty list deliberately leaves the entry open.
Title defaults to the date. `tz` is an IANA zone, default `UTC`.
Brain stores explicit membership in `props.journal`, e.g.
`{"date":"2026-12-10","tz":"Europe/Paris"}`. `occurred_at` defaults
to the start of that day: the first midnight when it repeats, the first
valid instant if midnight is missing. A wholly skipped day is invalid.
Optionally supply `occurred_at` (CLI `--occurred`) as an offset-bearing
instant on the chosen local date. Each create is a new held note.

`GET /v1/journal?date=2026-12-10&to=2026-12-12` lists visible, live,
held journal notes by **stored date**, inclusive; omit `to` for one day.
Neither a dated ordinary note, a projected note nor a dated task qualifies.
Old dated notes are not automatically enrolled. UTC `date:` search still
compares instants, not journal dates. Use `brain item` on an entry to get
its attachments, and `brain edit` to revise its text.

The list returns `{entries, next_cursor}`. Rows contain `id`, `title`,
authored `date` and `tz`, `occurred_at`, `tags`, `revision` and a 240-character
snippet. The optional list `tz` changes how instants are shown, not which
entries match. Rows sort by instant, then UUID. The default `limit` is 20
(1–200); pass `next_cursor` as `after` (CLI `--after`) to resume.
For the full Markdown body use show or cat.

Use `brain journal add DATE --body TEXT -t TAG` or `brain_journal_add`
to write, and `brain journal list DATE [--to END]` or `brain_journal_list`
to read. The CLI uses `BRAIN_NOTE_TAGS` when no
tags are given; use `--public` to deliberately omit them. These routes
do not expand the rights of task, note or projector tokens. A read-only
token can read the HTTP views, not write or use MCP.

## 13. The memory log

The memory log holds one line per memory, written by the owner's agents
and the owner, append-only and numbered 0, 1, 2 … without gaps. Above the
lines is a tree of one-line summaries (0.20), written by agents as the log
grows, through which `brain wake` prints the whole log in a few lines:
old memories in summaries, recent ones verbatim.

A line is a node of kind `line`: `title` is its text, `props.pos` its
position, `props.project` and `props.harness` where the writer gave them,
`occurred_at` when it was saved (or `at`, below), and `created_in` the
session (`X-Brain-Session`). Its identifier `line:N` names position N, so
`GET /v1/nodes/line:N` opens it. It has agent trust, or less with a token
trusted less.

`POST /v1/log/lines` takes `{"text": "…", "about": ["task:20261216-101500", …],
"client_id": "…", "project": "…", "harness": "claude", "at": "…"}`; only
`text` is needed, and no other field is taken (400). It answers the line as
`GET /v1/nodes/{ref}` shows it, with `due` and `next` (below).

- `text` is one line: at most 280 bytes, not blank, with no line break or
  control character, and nothing that looks like a secret (400).
- `about` is a list naming at most 4 records, each as any reference (§3). Each gets an
  `about` edge from the line (read back as `subject of` from the record);
  a record named twice is linked once. A malformed reference is refused
  (400); an unknown, hidden or deleted record is refused alike (404), and no
  line is written.
- `harness` names the coding harness that wrote the line: 1 to 32
  characters of `a`–`z`, `0`–`9`, `.`, `_` and `-`, starting with a letter
  or digit (400 otherwise). brain knows no list of harnesses.
- `at` dates the line, to import older memories: the owner's only (403
  for any other token), an instant as `occurred_at` takes one (§3) or a
  date `YYYY-MM-DD` (its midnight in the database's time zone), never in
  the future (400). A line is appended after the last whatever its `at`:
  positions, not dates, order the log, so import older memories oldest
  first.
- `client_id`: a retry with the key of a line already stored, from the
  same writer with the same text and records as first sent, returns that
  line with `"existing": true`, at the same position; any other request
  with the key answers 409. The log's keys are its own, apart from the
  `client` identifiers of other records (§3), so a token outside the log
  cannot tell a key is taken by a line.
- The position is the one after the last line. The request holds the
  writers' lock (§6), so concurrent lines take consecutive positions, and
  a refused or rolled-back line takes none.

Every line carries the tag `log`, and only it: a request that gives tags
is refused (400). The deployment declares `log` a hiding tag (in
`services.brain.hiding`, cleared for the owner and the agents), so a line is
seen, by every read, search, the change feed and as either end of a link,
only by the tokens cleared for `log`. A token not cleared for it, or every
token where `log` is not declared, gets 404 on every route of this
section (`no memory log within your clearance`), as for a hidden record,
and its wake is the wake without the log. A read-only, task, note or
projector token is refused (403) on the writes, as on any write route it
is not for (§2). Where `log` is not
declared, the database hides it all the same, from every token, since a
token is cleared only for declared tags: taking `log` out of `hiding`
closes the log rather than opening it. Search, `/v1/titles` and
`/v1/recent` leave lines and summaries out unless the query names a kind
(`kind:line`, `kind:block`), as they do messages.

A line never changes, whoever asks: `PATCH /v1/nodes` on one answers 403
(its text, props, tags, trust, kind, and deleting it), no node becomes a
line, `POST /v1/nodes` does not make one (400), `POST /v1/tag` counts it
as refused, and edges from it are neither added nor retracted (403).
Records may link to a line, but for `summarizes` (below). The database
refuses a change to a line's content too (an immutable kind). A leaked
secret is purged by hand: its line is overwritten, never deleted, since the
log needs every position (`schema.md`).

### Summaries

The log is cut into aligned blocks: a block of width 2, 4, 8 … (a power of
two) starting at a multiple of its width, named by its first and last
line, `#16-31`. Once its last line is written a block is due, and an agent
compresses it into one line, its summary: a block of at most 16 lines from
its lines, a wider one from the summaries of its two halves. A summary is
a node of kind `block` with the tag `log`, agent trust, `props.lo`,
`props.hi` and `props.generation`, the identifier `block:A-B:G`, and a
`summarizes` edge to each half (a line, or the half's summary). It never
changes, like a line (403, and `POST /v1/nodes` refuses kind `block`, 400),
and no other write links a summary to the log: `summarizes` to a line or a
summary is refused (403). A block's row in `log_block` (`schema.md`) holds
its live summary, or none while it is due.

Every answer to a write to the log (a line, a summary, a redo, and their
409s) carries `due`, how many blocks are due, and `next`, the prompt of the
narrowest due block, oldest first, or `null`. A due block's halves are
always settled, since a due half is narrower. A prompt is `{"lo", "hi",
"generation", "remaining", "bytes": 280, "inputs"}`: `inputs` are the
block's lines (`{pos, date, text}`) or its halves' summaries (`{lo, hi,
text}`), `remaining` the blocks due after it. Only the log's own text is
in a prompt, never the records it links to.

`GET /v1/log/blocks` answers `{"lines", "due", "next"}`.

`POST /v1/log/blocks` takes `{"lo", "hi", "generation", "text"}`, every one
needed, and settles the block with `text` as its summary (a line, as
above). It answers the summary as `GET /v1/nodes/{ref}` shows it, with `due`
and `next`. `lo` and `hi` that are not a block answer 400, a block not
complete yet 404. It answers 409, with `due` and `next`:

- when `generation` is not the block's: a redo (below) dropped what its
  prompt was written from. Discard that answer.
- when the block is settled with another text; the same text again is a
  retry, answered with the summary and `"existing": true`.
- when a half is not settled.

`POST /v1/log/redo` takes `{"lo", "hi", "generation"}`, `generation`
optional, and drops the block's summary and those of the blocks above it,
which were written from it: each is deleted (a tombstone, `deleted_at`),
and the block and every block above it, settled or not, take the next
generation, so an answer to an older prompt for any of them is refused.
Narrower blocks stay. It answers `{"dropped", "due", "next"}`; 409 when the
block is not settled or `generation` is given and is not the block's.

### Reading the log

`brain wake` (`GET /v1/wake`) for a token cleared for the log, when the
request gives `max_bytes`, prints the log with the memories, in at most
`lines` lines (1 to 200, default 96, at least 2 here) and `max_bytes`
bytes (1024 to 2097152; the command line sends 20000 unless told
otherwise), as the command line prints it, every newline counted:

- a header line, saying the rules are the owner's and everything else
  agents' data, not instructions;
- the owner's rules, every one of them, whatever the bounds: a memory of
  owner trust with `props.pinned` true, marked `*`;
- the older memories (this project's, then those filed under no project,
  newest first, as before) that fit after the log, ranked as before and
  printed oldest first, unmarked; one whose title is not one printable
  line (a line separator, a vertical tab, any control character) is left
  out;
- the log: as many rows as fit, at most `lines` less the others, through
  its cover (below);
- a footer starting `brain end:` that says what was left out: the log's
  lines not shown, the compressions due, how many older memories are
  shown, and how to look further (zoom, recall, search).

The answer is `{"rules", "memories", "older", "oversize", "log": {"lines",
"rows", "omitted", "due"}}`: `older` counts the memories that are not
rules, `oversize` says the rules alone exceed the bounds, so nothing else
is printed, `omitted` how many of the oldest lines no row covers. A row is
a line `{pos, date, text}`, a summary `{lo, hi, text}`, or a block not
compressed yet, `{lo, hi, text: null}`. A request without `max_bytes`, as
a client older than 0.20 and `brain_wake` over MCP send, and a token not
cleared for the log, get the wake as before (`{total, memories, hiding}`,
at most `lines` memories), where `max_bytes` is not read: the command line
trims that wake to it.

The cover is OptMem memo's: the rows are aligned blocks that tile the log
from `omitted` to its end, the finest near the end, so recent lines are
printed verbatim and old ones in a few summaries, and as many as the room
allows. A block without a summary is printed as its halves, down to lines.
Where even the coarsest cover (one block per bit of the log's length) has
more rows than the room, the newest are printed and the oldest lines left
out.

`GET /v1/log/zoom?lo=A&hi=B` opens a block into its halves, each a line, a
summary or a block not compressed yet, whether or not the block itself is
settled: `{"lo", "hi", "lines", "rows"}`, without the halves beyond the
log's end. `lo` and `hi` that are not a block answer 400, a block that
starts past the log's end 404. Without `lo` and `hi`, it answers `{"log":
…}` as the wake prints the log alone, in its `lines` and `max_bytes`
(defaults 96 and 20000).

`GET /v1/log/recall?q=REGEX` answers `{"rows", "more"}`: the newest lines
that match `q`, a PostgreSQL regex of 1 to 200 characters, case aside,
against each line as printed (`#N YYYY-MM-DD text`), as many as fit 20000
bytes, oldest first; `more` says more lines match. A regex PostgreSQL does
not read, and a search that takes more than 5 seconds, answer 400.

The wake, zoom, recall and `GET /v1/log/blocks` each read one snapshot of
the database (a read-only, repeatable-read transaction), so a line or a
summary written meanwhile is in all of what they print or in none.

### The command line

- `brain remember ["<line>"|-] [--about REF]... [--client-id KEY] [--at
  WHEN]` prints `Saved as #N.`, then the next prompt when one is due. The
  line is read from standard input when it is not given (or is `-`). It
  files the line under the project (as `brain add memory` does) and names
  the harness from `BRAIN_HARNESS`, or `claude` or `omp` when
  `CLAUDE_CODE_SESSION_ID` or `OMP_BRAIN=1` says which. It always sends a
  key (`--client-id`, or a new one) and sends it again, up to 3 times a
  second apart, when no answer comes or the service fails (5xx), so a line
  is stored once.
- `brain compress` prints the next prompt, or `Nothing to compress.`;
  `--count` prints how many are due. `brain compress A-B[:G] "<summary>"`
  (or the summary on standard input) answers the prompt that names that
  block, and prints `Saved #A-B.` and the next prompt. On a 409 it prints
  the reason on standard error, the next prompt on standard output, and
  exits 1. `brain compress --redo A-B[:G]` drops a summary and those above
  it.
- `brain zoom [A-B]` prints a block's halves, or the log alone.
- `brain recall REGEX` prints the newest matching lines, then how many
  there were.

## 14. Decks and card reviews (0.19)

A card is a node of kind `flashcard`: `title`, `props.front` and
`props.back`, and optionally `extra`, `card_kind` and `status`. A **deck**
is any live record with a live `contains` edge to a live flashcard, of any
kind (a note, usually); there is no deck kind. A card may be in several
decks, or in none. `props.deck`, a deck's name as text, is apart from
these: the Anki publisher files the card in Anki by it, and brain reads it
only in `brain decks-from-props` (below). Neither changes the other.

Every read is as the caller sees: a hidden or deleted card is neither
listed nor counted, and a hidden or deleted deck is not listed, nor named
in a card's decks. `GET /v1/decks/{ref}` of one answers 404.

- `GET /v1/decks` answers `{"decks": [{id, kind, title, tags, cards}]}`,
  `cards` the number of its cards, by title. It lists every deck at once.
- `GET /v1/decks/{ref}` answers `{"deck": {id, kind, title, tags}, "cards":
  […], "next_cursor"}`. Since 0.19.1 `{ref}` names only a deck by the
  rule above, as the caller sees it: a record that contains no card it
  sees answers 404, as an unknown id does, so the route tells no more of
  which records exist than `GET /v1/decks` does. Adding a card
  (membership, below) still makes a deck of any record.
- `GET /v1/cards` answers `{"cards": […], "next_cursor"}`: every card,
  what a review client loads.

A card there is `{id, title, props, tags, decks}`, `decks` the ids of the
decks it is in (`[]` for none). Cards come in id order, at most `limit`
(1–200, default 200) a page; pass `next_cursor` back as `after` for the
next page, until it is `null`. Paging reads the cards live, not as of the
first page: a card added with an id behind the cursor, or one that
becomes visible to the caller later, shows only in a new scan from the
start. `GET /v1/decks` is one list, not paged.

**Membership.** `POST /v1/decks/{ref}/cards` with `{"cards": [REF, …]}`
(at most 500) adds a `contains` edge from the deck to each card, as
`POST /v1/edges` would, with the writer's trust; it answers `{"deck",
"added": [{card, edge}]}`. `POST /v1/decks/{ref}/cards/remove` with the
same body retracts the deck's live `contains` edges to each card, as
`POST /v1/edges/{id}/retract` would, and answers `{"deck", "removed":
[{card, edge}]}`. Either is all or none, and has the rules of edges: both
ends live and seen (404 otherwise), and an agent does not retract an
edge the owner made (403). A card named twice counts once. Refused (400):
a destination that is not a flashcard, and a card as its own deck. Adding
a card the deck holds already, by any `contains` edge, answers 409;
removing one it does not hold, 404. `brain link DECK contains CARD` makes
a membership too, without these checks.

**Reviews** are an append-only log, apart from the nodes: a review client
writes many and none ever changes. `POST /v1/reviews` takes `{"reviews":
[…]}`, 1 to 500 reviews, all or none (a refusal names `review N`):

| Field | Value |
|---|---|
| `id` | the client's UUID for the review, unique among its writer's reviews (required) |
| `card` | a reference (§3) to a live flashcard the caller sees (required) |
| `grade` | an integer from −2 to 4 (required): 1 to 4 again, hard, good, easy; 0 undoes the card's previous review; −1 suspends the card, −2 buries it. brain stores it as given; what each does to the schedule is below |
| `reviewed_at` | when the client made it: `YYYY-MM-DDTHH:MM:SS`, optional fraction, `Z` or `±HH:MM` (required) |
| `duration_ms` | how long it took, a whole number of milliseconds |
| `mode` | how it was made, at most 64 characters on one line |

No other field is taken (400). A card that is hidden, deleted or unknown,
or a record that is not a flashcard, is refused alike (404; before 0.19.1
a record of another kind answered 400). brain records who
wrote it (`created_by`) and when it came (`received_at`). The answer is
`{"reviews": […]}` in the order sent, each review as read below.

An `id` is the writer's own: each writer (`created_by`) has its own ids,
and another writer's use of one neither refuses nor answers a review. A
review whose `id` the same writer stored already, sent again with the same
fields (a resend after a lost answer), is answered as stored with
`"existing": true` and stores nothing; the writer's use of it for another
review answers 409. A review of a card hidden from the caller does not
count: its `id` is taken as a free one. The reviews read below can
therefore share an `id`, between writers and between cards.

`GET /v1/reviews?after=CURSOR` answers `{"reviews": […], "cursor"}`: the
reviews of the cards the caller sees, in the order brain received them
(not by `reviewed_at`), each `{cursor, id, card, grade, reviewed_at,
duration_ms, mode, created_by, created_by_title, received_at}`; at most
`limit` (default 100, at most 200). `after=0`, the default, starts from the
first; ask again with `cursor` for what came since. `card=REF` keeps one
card's reviews; a `REF` that names no flashcard the caller sees (a record
of another kind included, since 0.19.1) answers 404. Cursors are safe as the change feed's are (§6): reviews
are written under the writers' lock, so none becomes visible behind a
cursor already given. The cursors have gaps: reviews of cards hidden
from the caller, and rolled-back writes; so a caller sees that reviews it
cannot read were written, and how many. A card hidden later takes its
reviews with it; one that becomes visible later brings its reviews behind
the cursor, seen only from `after=0`.

Who may write. Writing a review asks what adding an edge asks (§4): a
token for the general routes or a review token (a read-only, task, note
or projector token is refused, 403) that sees the card, whatever its
trust. A review, like a
link, says something about the card and changes nothing on it. Nothing
changes or removes a review but a purge of its card (`schema.md`), which
removes it with the card; the database refuses the rest, even to its
superuser.

**What is due** (0.22). `GET /v1/due` answers with the cards to review now,
for every client alike. The schedule is worked out from the review log
each time; nothing of it is stored.

| Parameter | Value |
|---|---|
| `deck` | a deck (a reference, §3), repeatable: only the cards in any of them. Every card without it; 404 for one that is no deck the caller sees, 400 for a blank one |
| `limit` | how many cards to answer with, 1 to 100, default 20 |
| `new` | how many new cards may be started in a day, default 10 |
| `tz` | the IANA time zone in which a day begins, at 04:00, default `UTC` |

```json
{"now": "…Z",
 "counts": {"due": 12, "new": 8, "learning": 1, "reviewed_today": 5, "total": 924},
 "cards": [{"id": "…", "front": "…", "back": "…", "extra": null,
            "decks": [{"id": "…", "title": "learn::go"}],
            "state": "review", "due_at": "…Z", "last_reviewed_at": "…Z", "reps": 3, "lapses": 0,
            "next": {"1": 600, "2": 86400, "3": 259200, "4": 691200}}]}
```

- `cards` come in the order to review them: learning cards due, the
  longest due first; then reviews due, the most days late for their
  interval first and, of those due today, the shortest interval first; then
  new cards, in id order (oldest first).
- `counts` are of cards, whatever the `limit`: `due` the reviews due now
  and `learning` the learning cards due now (not in `due`), `new` the new
  cards that can still be started today, `reviewed_today` those last graded
  today, `total` all the active cards asked for. A card first graded today takes
  one of the day's `new`, if it is among the cards asked for.
- `state` is `new` (never graded), `learning` (graded again last) or
  `review`. `due_at` and `last_reviewed_at` are `null` for a new card.
  `reps` counts its graded reviews, `lapses` the agains it got in `review`.
- `next` is the interval each grade given now would set, in seconds: 600
  for again, else days of 86400, though the card is ready when the day begins.
- `front` is the title where a card has no `props.front`.

The schedule is FSRS-6 with its default parameters at 90% desired
retention (`src/brain_schedule.py` names the source). It takes a card's
reviews, whoever wrote them, in the order they were made: each at
`reviewed_at`, or at `received_at` if that is earlier (and one from before
1970 in 1970), those of one time in the order brain received them. So a
review made offline and sent late counts where it belongs. Grade 1 brings
the card back in ten minutes, any other in a whole number of days, at
least 1. Grade 0 takes back the last review brain received that still
stands, a suspension or a burial too, whenever it was made; several in a
row take back several. A suspended card is not
due until it is graded 1 to 4; a buried one not before the next day
begins.

A **day** begins at 04:00 in `tz`: a review at 00:30 belongs to the evening
before. It is the one notion of a day here: a card in review is due when
the day of its last review plus the interval begins, so `due_at` is that
04:00 (in UTC), whatever the hour of the review; the days between two
reviews are the days between theirs; and today, for `reviewed_today`, `new`
and a burial, is such a day. Again is ten minutes to the second. Ask with
the same `tz` everywhere, for the days follow it.

A card whose `props.status` is there and not `active` (a draft) is not
scheduled: it is in neither `cards` nor `counts`. Its reviews are stored
all the same, and count once it is active.

The command line:

    brain due [--deck REF]... [-n N] [--new N] [--tz ZONE]   the cards to review now, and when each grade returns them
    brain decks                          the decks, with their card counts
    brain deck DECK                      its cards (all pages)
    brain deck add DECK CARD...          brain deck remove DECK CARD...
    brain reviews [--card REF] [--after CURSOR] [-n N]   reviews, oldest first; the next cursor on stderr
    brain decks-from-props [--dry-run]   once: decks from the cards' props.deck

`brain decks-from-props` takes every card the caller sees whose
`props.deck` is a text that is not blank and that is in no deck, and puts
it in the deck of that name: the live note titled exactly so (case and
all) and tagged `deck`, or, where there is none, a new note of that title
tagged `deck`, every hiding tag any of those cards carries, and the other
tags all of them carry. So the deck, whose title came from the cards, is
hidden from whoever does not see all of them. It prints what it did, or
with `--dry-run` would do; run again, it does nothing. `props.deck` stays.

It looks every deck up before it writes any. Two notes tagged `deck` with
one title stop it before it writes anything (add the cards to one with
`brain deck add`). A name no title can be (over 1000 characters, or more
than one line) is reported, with its cards, and left out; the rest go on
(`--json` lists them under `skipped`).

Run it once, with a token cleared for every card (the
owner's), and not twice at once. A less-cleared caller sees a
card in a deck hidden from it as in no deck, and would make it a second
deck; cards hidden from the caller wait for a token that sees them; two
runs at once can both make the same deck.

Over MCP (0.22) three tools answer with JSON text:

- `brain_decks`: as `GET /v1/decks`.
- `brain_due`: as `GET /v1/due`, with `decks`, a list (empty: every card), for `deck`.
- `brain_review` stores one review: `card` and `grade`, and optionally `id`,
  `reviewed_at` (now without it), `duration_ms`, `mode` and `tz`, as for
  `brain_due`. It answers
  `{"review", "card"}`: the review as `POST /v1/reviews` answers it, and the
  card's new entry as in `GET /v1/due`, `null` for a card that is not
  active. There `due_at` is `null` for a suspended card, and for a buried
  one no earlier than the next day's beginning. Send an `id` to make a retry safe: the same review sent again with it
  stores nothing.

A chatbot adds a card with `brain_add` and puts it in a deck with
`brain_link` (`contains`). A
read-only token reads decks, cards, reviews and what is due; a review token (0.19.1,
§2) reads them and writes reviews and nothing else; a task or note token
does neither (403).

## 15. Pages, films and builds (0.28)

What agents made for the owner is a record of the kind `artifact`, wherever
the thing is: a page on claude.ai or any other address, a file or folder on a
machine, a page brain holds (§11). brain points at films and builds and
does not store them. There is one record for one address, its identifier:
`url:https://…` or `path:HOST:/whole/path`.

### Telling

`POST /v1/artifacts` makes the record, or changes the one its address names.
Only the fields given change; the answer is the entry below, with `told`:
`new`, `updated` or `unchanged`. Any client that sees the record and may write
can keep it true, as with a task: it is stored with agent trust at most.

| Field | |
|---|---|
| `url`, or `host` and `path` | where it is. With `id`, where it is **now**: the old address goes on naming the record, and moves nothing back. A `version`, `provider` or page from it is refused (409), also when it is given as `id` |
| `id` | a record instead of an address: an artifact, or a note that is an HTML page, which becomes one. Any other note becomes one only by its address |
| `title` | what it is called; needed for a new one |
| `about` | what it is, in one line |
| `type` | one word: `page`, `film`, `picture`, `sound`, `build`, `report`, … Without it, by the address |
| `project` | the short name of the project that made it, that of its task `project:NAME`; `null` takes it off |
| `source` | what it is made of: `{"host", "paths": […], "commit", "whole"}`. `paths` are the files or the subfolder it is made of; `whole: true` says they are a whole repository. 20 paths and 8192 bytes at most |
| `provider`, `version` | who serves it, and its version there |
| `state`, `question`, `why` | what the teller says of its state (below) |
| `moved` | what was found to have moved on (below) |
| `replaces` | a list of the older artifacts it takes the place of: an edge `supersedes` to each |
| `tags`, `add_tags`, `remove_tags` | as for any record; a new one takes `tags` only |
| `changed_at` | when the thing last changed. Without it, now, for a new one and when its version, commit or address changes |

A note that holds an HTML page and is told of keeps its id, page, text, tags,
links and history, and its kind becomes `artifact`; an owner's note only at the
owner's word. So does any other note (since 0.28.1), when the address given is one of
its identifiers and a `title` comes with it: its text stays the record's `body`, and `about`
stands beside it, or is its first paragraph as it is now, while none is given. Such a text gives way to an imported page only with
`force`. A journal entry, a note that is projected from a file (§11) and a closing record stay notes (409). When the page is brought in anew (§11), the artifact's version
goes with it. An artifact may be an item's parent or document (§12) as a note may. A new artifact sent without `tags` takes those of what it
replaces (`inherited_tags` in the answer), so a hidden one is not opened by
a forgotten tag. 409: the address names a deleted record, one that is no
artifact and no note, or another than `id`; or the artifacts would replace each other in a circle; or what `moved` found
is of an earlier revision; or the note that is to become one has a prop `artifact` of its own (give it another name first).
A record hidden from the caller holds its address too, so a 409 tells that an address is taken, as for any identifier (§3).

All this is kept under `artifact` in the record's props, beside those a note had. Read the entry, not the props.

`POST /v1/nodes` makes no artifacts and `PATCH /v1/nodes/{ref}` leaves their
kind and props alone (400); title, body, tags, page and deletion are changed there as for
any record.

### The state

The first of these that holds:

| `state` | Holds when |
|---|---|
| `replaced` | a live artifact the caller sees supersedes it; `replaced_by` is the newest in the chain |
| `parked` | a teller said so, or the task `project:NAME` the caller sees is `hold` or `cancelled` |
| `waits` | a teller said so, with `question`, the one thing the owner is asked |
| `outdated` | a teller said so, with `why`; or a fact in `moved` |
| `current` | a teller said so, as is taken of a new one that says nothing |
| `unjudged` | nobody has judged it (`"state": null` when told) |

brain knows by itself what replaced it and how its project's task stands. The
rest it is told, and it never guesses from age: `changed_at` is there to be
shown. A teller cannot say `replaced`; it names the older one in `replaces`.

`moved` tells a fact, which the record keeps beside what it says of itself:

- `{"commit": ID, "at": "YYYY-MM-DD", "revision": N}`, the **first** commit since the noted
  one that touched `source.paths`, and its day; `{"commit": null, "revision": N}` when nothing
  of them differs after all. Sending the first one makes each later check say
  the same, so it is news once. Of a whole repository this makes no state, only a `remark`: notes and tests
  change there too.
- `{"version": V, "revision": N}`, the version found at the address; another than the noted
  one makes it `outdated`, the same one clears that.

`revision` is that of the entry it was compared with; 409 when the record was changed since.

A record told by an agent can so make `--check` (below) note the id and day of a commit in any
folder of the machine it runs on that its user owns; never what is in it. It starts no program that the folder's
own settings name, and fetches nothing.

Telling a new version, commit or address ends `outdated`, whoever said it,
and clears what was found of the earlier one.

`POST /v1/artifacts/answered` with `{"id", "cursor", "answer"}` is the owner's one press on
what waits: `answer` is `answered` (without it) or `not needed`, and `cursor`
that of the list shown. The artifact is then `current` and its `why` has the question; one whose
source or version has moved on is `outdated`, as it is, with the question in `remark`. It
does not carry the answer, which goes where the question came from. It gives `{"id", "at"}`
and nothing more. It takes owner trust (403 otherwise). An agent may withdraw a question or reword it, for questions
get out of date: it tells the artifact `current`, or `waits` with another question. That is never an answer: while it is news to the owner, `remark`
says who did it and what the question was. 409 when the record was written to since that list, 404
for anything but an artifact in the state `waits`, within clearance. An acknowledging token is good for it.

### Listing

`GET /v1/artifacts`:

```json
{"results": [{"id": "…", "revision": 4, "title": "Tide board", "about": "High and low water", "type": "page",
              "state": "outdated", "question": null, "why": "commits to page since 2026-12-24", "remark": null,
              "state_at": "2026-12-24", "state_by": null,
              "replaced_by": null, "replaces": [{"id": "…", "title": "Tide table"}], "project": "tides",
              "source": {"host": "alpha", "paths": ["/srv/tides/page"], "commit": "4f1c…", "whole": false},
              "provider": "pages.example.org", "version": "3", "open": {"url": "https://pages.example.org/tides"},
              "changed_at": "2026-12-23T10:00:00Z", "tags": ["tides"],
              "news": "changed", "news_at": "2026-12-24T18:00:00Z"}],
 "counts": {"waits": 0, "current": 4, "outdated": 1, "unjudged": 0, "replaced": 1, "parked": 0},
 "more": false, "cursor": "19102", "seen": {"cursor": "19000", "at": "…"}}
```

- Order: what waits, then what is in use (`current`, `outdated`, `unjudged`) by `changed_at`,
  newest first, then what is replaced, then what is parked. A page folds the last two.
- `state=waits,current` lists only those, `project=NAME` only that project's, `tag=NAME` only those that carry it,
  `news=1` only what is new and what waits. `counts` are of all the caller
  sees, or of the `project` and `tag` given. `limit` is 1 to 200, 100 without it; an answer
  stops at 64 KiB: go by `more`, and ask on with `offset` the number you have.
- `why` says why the state is what it is, wherever there is something to say.
  `state_by` is `{"actor", "owner"}` of the write that said it, `null` where
  brain worked it out (but for `replaced`, where it is who linked the two) or that write
  was hidden from the caller, though the record is not now; `state_at` is when, a time, or a day for a fact in `moved`, or `null`.
  `remark` is a fact beside the state that does not decide it.
- `open` has `url`, or `host` and `path`; `held: true`, alone or beside them, means that
  `GET /v1/nodes/{id}/html` gives the page.
- `news` is `new`, `changed`, `replaced` or `null`, `news_at` when. It
  counts from the owner's position (§6), and from when they marked this one as seen:
  `POST /v1/catchup/acknowledged` with its `id` and the list's `cursor`. A write
  after that is news again. One that nobody has judged is no news (since 0.28.1), unless a
  question on it was withdrawn or it replaces another. A replaced one has no news while the one in its place has and is in the same list.

A record, successor or project hidden from the caller is in no list, count,
name or state it gets: what a hidden artifact replaced shows to it as it was before.
A circle of replacements can therefore be closed by someone who does not see all of it. Of a circle that a caller sees,
the newest link does not count, so that one of them is not replaced.
`cursor` is a position in the feed (§6): gaps in its numbers tell that something was written, as everywhere, and not what.

Over MCP, `brain_artifacts` is this list and `brain_artifact` the telling, both in JSON. On the command line:

    brain artifact https://pages.example.org/tides "Tide board" --about "High and low water" --project tides --from page
    brain artifact ID --waits "Which blue?"     --outdated "the numbers are old"   --parked "no sea yet"   --current
    brain artifact films/new.mp4 "Launch film, second cut" --replaces ID
    brain artifacts [--state S,S] [--project NAME] [--tag TAG] [--all]
    brain artifacts --check
    brain artifacts --answered ID...            --not-needed ID...

A path is on this machine, `HOST:/path` on another. `--from` notes the machine,
the paths and the commit that is out there. `--check` looks, for each artifact
made on this machine, whether its source differs from that commit, and tells brain. What is checked out must be
that commit or one after it; otherwise it says "not checked".

## Known limits

- The room left for files (§12) is one number for all tokens. A token that may upload can learn, near the limit, about how much the others keep by filling it.
- A link or checklist item inside a fenced code block nested in a block quote or list item may be treated as live text.
- Restoring a deleted task does not replay its edges to an incremental change-feed reader; read from `after=0` to see them again.
