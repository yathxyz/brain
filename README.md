# brain

One graph for notes, tasks, references and agent memory, shared by the
owner and every agent, whatever harness or vendor runs it. It replaces
org-roam, org-agenda, CalDAV and agent memory; Edwin and Workbench are its
clients.

- [`docs/API.md`](docs/API.md): the contract with clients (HTTP, tasks,
  change feed, MCP, CalDAV), and where it departs from the proposal.
- [`docs/schema.md`](docs/schema.md): the data model and what the database
  guarantees.
- [`docs/design/items-journal-media.md`](docs/design/items-journal-media.md):
  item parts, journal days and the plan for private media storage.
- `brain guide` ([`src/guide.md`](src/guide.md)): the manual agents read.

`brain --version` prints the installed client's package version. It works
offline and needs no token.

## Layout

| Path | What |
|---|---|
| `src/brain_server.py` | the service: HTTP API, MCP, the only writer of the database |
| `src/brain_caldav.py` | its CalDAV face |
| `src/brain_tasks.py`, `brain_ical.py`, `brain_org.py` | task rules, VTODOs, Org (shared) |
| `src/brain_cli.py` | the `brain` command (standard library only) |
| `src/brain_import.py`, `brain_task_import.py` | the session importer, the one-time task importer |
| `src/migrations/` | the schema, applied by the service at startup |
| `package.nix` | the package |
| `nix/server.nix` | NixOS module `services.brain` |
| `nix/client.nix` | NixOS module `programs.brain` |
| `nix/tests.nix`, `tests/` | tests against a throwaway PostgreSQL |
| `flake.nix` | all of the above, for use outside computer |

computer deploys brain on its server with `modules/brain.nix` and sets up the
command line on its hosts with `modules/brain-client.nix`; both import this
folder's modules and add only computer's wiring.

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

`nix build .#checks.x86_64-linux.brain-tests` in computer, or
`nix flake check` here. By hand, from the dev shell (`nix develop`) and as
a user other than root, since initdb refuses root:

    python -m pytest tests
