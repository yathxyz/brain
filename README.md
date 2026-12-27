# brain

One graph for notes, tasks, references and agent memory, shared by the
owner and every agent, whatever harness or vendor runs it. For its author it
replaces org-roam, org-agenda, a CalDAV server and separate agent memories.

It is a service over PostgreSQL, a command line, and an MCP and a CalDAV
endpoint on the service. To set it up, go to [Install](#install).

- [`docs/API.md`](docs/API.md): the contract with clients (HTTP, tasks,
  change feed, MCP, CalDAV), and where it departs from the proposal.
- [`docs/schema.md`](docs/schema.md): the data model and what the database
  guarantees.
- [`docs/design/items-journal-media.md`](docs/design/items-journal-media.md):
  item parts, journal days and the plan for private media storage.
- [`docs/wiki.md`](docs/wiki.md): the records in a browser, to read.
- `brain guide` ([`src/guide.md`](src/guide.md)): the manual of the command
  line, written for agents and good for people.

These texts name parts of the author's own set-up, which you do not need:
Edwin (an editor, with its server edwind), Workbench (its desktop), omp (an
agent harness), Lemonguard (another service on the same PostgreSQL) and
"computer" (the repository that configures the author's machines).

`brain --version` prints the installed client's package version. It works
offline and needs no token.

## Install

brain's server runs on NixOS, x86_64 or aarch64, with flakes switched on
(`nix.settings.experimental-features = [ "nix-command" "flakes" ];`). The
module sets up PostgreSQL, the database, the user and the service. brain
needs PostgreSQL 18, which NixOS chooses by itself only where
`system.stateVersion` is 26.11 or later. On an older system without a
PostgreSQL database of its own, add `services.postgresql.package =
pkgs.postgresql_18;` to `configuration.nix`; with one, upgrade that first
(NixOS manual, "PostgreSQL"). The build stops and says so if this is missing.

1. In your system's flake (often `/etc/nixos/flake.nix`), add the input and
   three modules. `nixos` is the machine's host name here:

   ```nix
   {
     inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
     inputs.brain.url = "github:yathxyz/brain";
     inputs.brain.inputs.nixpkgs.follows = "nixpkgs";

     outputs = { nixpkgs, brain, ... }: {
       nixosConfigurations.nixos = nixpkgs.lib.nixosSystem {
         system = "x86_64-linux";
         modules = [
           ./configuration.nix
           ./brain.nix
           brain.nixosModules.server
           brain.nixosModules.client
         ];
       };
     };
   }
   ```

2. Next to it, write `brain.nix`. Put your name in place of `Ada`. If the
   folder is a git repository, `git add brain.nix`, or Nix does not see it.

   ```nix
   {
     services.brain = {
       enable = true;
       # The tags that hide a record, each with who sees one, in words.
       hiding = {
         private = "me";
         log = "me and my agents"; # the memory log
       };
       tokens = {
         # You.
         me = {
           file = "/var/lib/brain-tokens/me";
           actor = { kind = "person"; name = "Ada"; };
           trust = "owner";
           clearance = [ "private" "log" ];
         };
         # Every agent on this machine.
         agents = {
           file = "/var/lib/brain-tokens/agents";
           actor = { kind = "agent"; name = "agents"; };
           trust = "agent";
           clearance = [ "log" ];
         };
       };
     };

     programs.brain = {
       enable = true;
       tokenFile = "/var/lib/brain-tokens/agents"; # where BRAIN_AGENT is set
       ownerTokenFile = "/var/lib/brain-tokens/me"; # everywhere else
     };
   }
   ```

3. Switch. The service cannot start yet: it restarts every few seconds until
   the next step gives it its tokens.

   ```sh
   sudo nixos-rebuild switch --flake /etc/nixos
   ```

4. Make the two tokens, each readable by you and by the service, and start it:

   ```sh
   sudo install -d /var/lib/brain-tokens
   for name in me agents; do
     head -c 32 /dev/urandom | base64 | sudo install -o "$USER" -g brain -m 0440 /dev/stdin /var/lib/brain-tokens/$name
   done
   sudo systemctl restart brain
   ```

5. Check it, after a few seconds (the first start makes the tables). At your
   own terminal `brain` acts as you, and where `BRAIN_AGENT` is set as your agents:

   ```sh
   brain whoami
   BRAIN_AGENT=1 brain whoami
   ```

   If it cannot reach the service, `journalctl -u brain -n 20` says why.

**Set `BRAIN_AGENT=1` for every agent**, in the profile that starts it: for
Claude Code in `env` in its `settings.json`, for others in the script or the
service that starts them. That variable alone decides who acts, and no option
changes it. Under Claude Code, Codex or omp without it, `brain` refuses.

It prevents mistakes and is no lock: an agent that runs as you can unset it, and
can read both files.

The service listens on `127.0.0.1:7676` only. To use it from other machines,
set `services.brain.listen.address` to an address in a private network and
open the port there yourself (it speaks plain HTTP, tokens included, so not
on the open internet without a proxy that adds TLS). On those machines, import only
`nixosModules.client` and set `programs.brain.url`.

**Without NixOS** there is no package of the server and no module, only its
parts: Python with psycopg, PostgreSQL 18 with the extensions `ltree`, `vector`
(pgvector) and `pg_trgm`, and one JSON file, which `nix/server.nix` writes on
NixOS. By hand it has run on Debian 13 with PostgreSQL's own packages. The
command line runs on any Linux and needs only a server to talk to: with Nix,
`nix --extra-experimental-features "nix-command flakes" run
github:yathxyz/brain -- whoami`; without, a clone of this repository and
Python (tried with 3.13), `python3 src/brain_cli.py whoami`. Both read the
server's address from `BRAIN_URL` and the path of a token file from
`BRAIN_OWNER_TOKEN_FILE`, or where `BRAIN_AGENT` is set from `BRAIN_TOKEN_FILE`.
Instead of a token file the owner can sign in with `brain login`
([docs/API.md](docs/API.md)).

## First steps

```sh
brain add note "Pump house: the valve order" --body "Close the inlet first, then the outlet." -t pump
brain task add "Oil the pump" --due 2027-01-15 -t pump
brain add note "What the pump cost" --body "Too much." -t private
brain search valve
brain search tag:private
brain agenda --days 60
export BRAIN_AGENT=1 # from here on as an agent
brain search tag:private
brain add memory "The pump house key hangs behind the blue door" --prop project=null
brain remember "Oiled the pump; it squeaks less."
brain wake
```

The two searches for `private` differ: the agents' token is not cleared for
that tag, so it does not see the note. `brain wake` prints what an agent
should know at the start of a session. `brain guide` explains the rest.

**An agent over MCP.** The endpoint is `/mcp`, with a token as bearer. For
Claude Code:

```sh
claude mcp add --transport http brain http://127.0.0.1:7676/mcp --header "Authorization: Bearer $(cat /var/lib/brain-tokens/agents)"
```

**The memory log** (`brain remember`, `brain recall`, `brain zoom`) needs the
tag `log` under `hiding` and in the clearance of the tokens that use it, as in
the example. A token without it gets `no memory log within your clearance`.

**Search by meaning** finds records that say the same in other words. It is
off; `services.brain.meaning.enable = true;` switches it on. Nix then
downloads a model of 310 MB and compiles llama.cpp, which needs more than 4 GB
of memory (with less, the build fails at `npm run build`) and takes a long
time on a small machine. The model runs on your machine, takes up to 1.5 GB of
memory, and no text leaves it.

## Backup and restore

Everything is in the PostgreSQL database `brain`, except the tokens and the
files brain keeps. Those files are in `/var/lib/brain-files`, once
`services.brain.files.enable` is set (off by default), and no dump holds them.
Have that folder in the backup before real files go in: brain has no backup
for it yet.
Dump it as `postgres`, because the role `brain` itself cannot read past the
hiding tags:

```sh
(umask 077; sudo -u postgres pg_dump -Fc brain > brain.dump)
```

To restore, on this machine or on a new one after the steps of Install (this
deletes what the database there holds):

```sh
sudo systemctl stop brain
sudo -u postgres dropdb brain
sudo -u postgres pg_restore --create --exit-on-error -d postgres < brain.dump
sudo systemctl start brain
```

For a dump every night in `/var/backup/postgresql`, NixOS has
`services.postgresqlBackup = { enable = true; databases = [ "brain" ]; };`.
Those are SQL: in place of the `pg_restore` line, use `sudo zcat
/var/backup/postgresql/brain.sql.gz | sudo -u postgres psql -v ON_ERROR_STOP=1`.
Copy the dumps to another machine.

## Layout

| Path | What |
|---|---|
| `src/brain_server.py` | the service: HTTP API, MCP, the only writer of the database |
| `src/brain_caldav.py` | its CalDAV face |
| `src/brain_tasks.py`, `brain_ical.py`, `brain_org.py` | task rules, VTODOs, Org (shared) |
| `src/brain_schedule.py` | when a flashcard is due: FSRS-6 over its reviews |
| `src/brain_meaning.py` | search by meaning: what is embedded, the model's client, the worker |
| `src/brain_files.py` | the folder of the files it keeps, and the check of it |
| `src/brain_artifacts.py` | what the record of a page, film or build says of it, and the state that follows |
| `src/brain_page.py` | an HTML page kept as a note: its text, links and warnings, and the sandbox it is shown in (shared) |
| `src/brain_cli.py` | the `brain` command (standard library only) |
| `src/brain_import.py`, `brain_task_import.py` | the session importer, the one-time task importer |
| `src/migrations/` | the schema, applied by the service at startup |
| `clients/claude-code/` | the Claude Code mod, in the package at `share/brain/claude-code` |
| `clients/omp/brain.ts` | the omp extension, in the package at `share/brain/omp/brain.ts` |
| `clients/anki/` | `brain-anki-publish`, flashcards into Anki |
| `package.nix` | the package |
| `nix/anki-publish.nix` | the package `brain-anki-publish` |
| `nix/server.nix` | NixOS module `services.brain` |
| `nix/client.nix` | NixOS module `programs.brain` |
| `nix/example.nix` | the `brain.nix` of Install |
| `nix/tests.nix`, `tests/` | tests against a throwaway PostgreSQL |
| `nix/client-checks.nix` | the clients' tests |
| `nix/model.nix` | the model of search by meaning, and how it is run |
| `nix/meaning-check.nix`, `tests/meaning/` | search quality with the real model: `nix build .#meaning-check -L` |
| `flake.nix` | what this repository gives to others: the packages, `nixosModules.server` and `nixosModules.client`, the checks |

## Clients

The two harness clients put the output of `brain wake` in a session's
context at its start and after a compaction; a failed wake is said there, not
left as silence. Both need `BRAIN_AGENT=1` in the harness's environment.

- The Claude Code mod (`plugin.json` name `brain`): name its folder in
  `CLAUDE_CODE_PLUGIN_DIRS`; on NixOS that is
  `${config.programs.brain.package}/share/brain/claude-code`. The wake is a section of the system prompt;
  `/brain` opens the agenda or a search in a pane, and a toast says when a
  `brain add` or `brain task add` saved something. Where `brain` is not
  installed it does nothing.
- The omp extension: link it into omp's `extensions` folder. It does nothing
  unless `OMP_BRAIN=1`; then `BRAIN_INSTRUCTIONS` must name a file of
  instructions for the main agent. A subagent is told not to wake.
- `brain-anki-publish` reads the flashcards from the change feed with a
  token that sees them, and syncs them into its own replica collection
  against an Anki sync server; it never uploads a whole collection and writes
  nothing back to brain. `brain-anki-publish --help` lists its options;
  `--dry-run` counts what it would change in an existing collection.

## Working with tasks

`brain agenda --days 14` shows the current due and scheduled dates and marks
a repeating task's later dates as projections. They refer to the same task;
completing it advances the stored series, not a separate copy.
Its checklist starts unticked; the previous revision keeps the ticks.
For Tuesday and Thursday rounds, use `--scheduled 2026-12-29 --recur tue,thu`.
Finishing picks the next listed weekday after both the scheduled day and the UTC day brain processes the completion.
For published dates, use `--scheduled 2026-12-04 --recur dates:2026-12-04,2026-12-18`.
List up to 366 dates. Done advances one entry even when late, then closes the task on the last entry.
Append later dates with `task set --recur` to resume the same task.
For phone edits and completions, see [CalDAV in the API contract](docs/API.md#9-caldav).
`brain --json agenda` omits projections by default; `--projections` and
`--no-projections` override either output mode.
Markdown links in a task body connect it to visible records just as in a note.
Tasks have UTC creation-time IDs such as `task:20261201-151207`.
Old numeric IDs still work as aliases. `brain task set task:20261201-151207
--delete` confirms deletion with the time ID and title.

Use `--checklist-source REF` on `brain task add` or `task set` to take the
steps from a note you can read. The task receives unchecked copies now and
at each new occurrence; the note keeps its own text. `brain task set task:20261201-151207
--apply-checklist` picks up a correction without moving the date. Attaching
a missing or hidden note fails. If an attached note later becomes unavailable,
brain warns on refresh or advance and keeps the task's steps.

To plan a week in one transaction, put ordinary task commands in a file:

```text
add "Write the handover" --scheduled 2026-12-01 --tag week49
set task:20261201-151207 --scheduled 2026-12-03
done task:20261201-160415
```

Preview it with `brain task batch week.txt --client-id week49 --dry-run`;
remove `--dry-run` to apply it. Omit the file or use `-` to read stdin.
A batch takes at most 500 operations; `done` counts once per task. The CLI
checks that limit before reading task bodies. If an operation fails, its line
is reported, nothing is saved, and no task ID or change-feed cursor is
consumed. Batch-wide errors such as an oversized plan have no line number.

Omit an add's `--client-id` to use the batch prefix: the same fields then
identify the same task even if lines move. Updates and completions still
run each time. Chat clients use `brain_task_batch` with a list of operations.
Its schema allows `null` to clear a date; the single `brain_task` schema uses strings.
Over MCP, deleting a task or removing a hiding tag needs the current
`expect_revision` ([API §5](docs/API.md#5-tasks)).

## Tests

`nix flake check` runs them all: `tests` (the service and the command
line), `install` (the shell blocks above, from Install to Backup and restore,
in a virtual machine; it needs KVM), `claude-code-mod`, `omp-extension` and
`anki-publish`. By hand, from
the dev shell (`nix develop`) and as a user other than root, since initdb
refuses root:

    python -m pytest tests

The clients' checks run without a brain service: `nix build
.#checks.x86_64-linux.omp-extension`, and so on.
