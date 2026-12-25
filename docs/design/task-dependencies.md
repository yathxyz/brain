# Tasks that wait for other tasks

One task can wait for another. Whether a task is blocked is computed from
the graph each time it is asked, never stored and never remembered by an
agent.

## What exists, and what we take

- **Org.** `org-enforce-todo-dependencies` and `ORDERED` stop a heading
  from becoming DONE while children or earlier siblings are open;
  org-depend and org-edna add blockers and triggers between any headings.
  Org guards the *end* of a task. We guard the *start*. Left: triggers that
  change other tasks, a small language of their own.
- **Taskwarrior.** `depends`, with `BLOCKED` and `BLOCKING` computed, and
  cycles refused. Taken whole. Left: a deleted blocker frees its waiters.
- **systemd.** Need (`Requires`) and order (`After`) are separate; a failed
  need fails the waiter. Taken: a cancelled blocker does not free anyone.
- **make, ninja.** No stored "ready"; it follows from the state of the
  inputs. Taken.
- **GitHub issue dependencies.** Blocked by / blocking, shown as a badge.
  Its documentation describes no enforcement. Taken: the badge.
- **Beads.** A task graph for agents: `ready` lists what has no open
  blocker, `dep tree`, `dep cycles`. Taken: `ready` as the question a
  program asks. Left: a second task store.

None of them stops a worker that is already running. That part is ours.

## The model

- **One relation**, `waits_for`: SRC waits for DST, both tasks. It is an
  edge like any other, so who set it, when, and who ended it are recorded.
- **Finished** means the blocker is `done`. A repeating task never stays
  done, so for one it means completed since the wait was set.
- **A milestone is a task.** A project is seldom done, so one waits for a
  part of it: `--until "first scene runs"` makes that a task of its own,
  contained in the project's, and waits for it. No second notion of done.
- **Several blockers**: all of them must be finished.
- **Cycles** are refused, naming the tasks on the way round.
- **Cancelled or deleted blocker**: still blocked, and shown as such. The
  thing waited for will not come; what then is the owner's decision.
- **Reopened blocker**: its waiters are blocked again at once.
- **Becoming free** needs no action. Finishing a blocker answers with the
  tasks that this freed.
- **Only direct waits count.** If A waits for B and B for C, A is blocked
  because B is not finished; C needs no mention.
- **The soft form**, `--may-prepare`: reading, research and writing
  documents may go on; building may not.

- **Whoever sees a task sees what it waits for.** A wait for a task that is
  hidden from some who see the waiting one is refused, and so is a change
  of tags that would make one. No reader then meets a block that cannot be
  explained, or learns from one that a hidden task exists. Were tasks ever
  hidden by two different tags, a writer cleared for one could break this
  for a task hidden by the other, and brain could not say so without telling.

## Finished, but not read yet

An agent that finishes leaves a closing record: a note tagged
`closing-record`, linked `about` its project's task. Until the owner has
acknowledged it (`brain catchup --ack ID`), that task is blocked, and what waits
for it is not free, though the task be done. So the next agent does not build
on work whose outcome the owner has not seen. Any live note with the tag
and the link does this; one command, or deleting the note, ends it.
An agent can take the tag or the link off its note too; brain records who did,
as when it marks a blocker done. The records
there when this came (0.25) count as acknowledged.

A caller who may not see the record is not blocked by it and not told. Waits
never meet this case, as one that would is refused; a note may be hidden
where its task is open.

## Who may do what

Anyone who works on tasks may set a wait. Taking one away, or letting a
task go ahead of it, needs the owner's trust, which the database checks.
Going ahead is an edge of its own, `goes_ahead_of`, with the reason in it:
the wait stays visible beside it, and retracting the edge blocks again. The
session that set a wait may take it back for ten minutes, for slips.

## How it is said

    brain task wait project:game --for project:engine
    brain task wait project:level --for project:engine --until "first scene runs" --may-prepare
    brain task unwait project:game --for project:engine
    brain task go-ahead project:game --why "the engine can come later"     the owner only
    brain task tree [REF]
    brain task ready REF [--prepare]     exit 0 free, 3 blocked

`project:NAME` is an identifier on the project's task, so it resolves like
`doi:` and `task:` do. A session number is Workbench's: whoever hears
a number looks up the session's name first.

## What makes it binding

| Where | What it stops | What it does not |
|---|---|---|
| brain | A blocked task becoming `next`; it leaves the next actions | Work nobody recorded |
| The starter | A session for a blocked task; it says why | A session started by hand, or without a task |
| The build queue (`heavy`) | Every build, test and render of a blocked task | A build outside the queue |
| A hook in the session | Edits, new helpers and shell commands, also in helpers, from the next call on | A call already running |

- The session names its task in `BRAIN_TASK`, set by the starter. Without it
  nothing is checked.
- In the soft form the hook lets the shell and helpers through and allows
  edits to documents only. A shell can write any file, so there the queue
  is the real stop and the hook a reminder.
- An agent can still mark the blocker done to free itself. brain records
  who did; that is a trace, not a lock.
- **No answer lets through.** Only a clear "blocked" stops. If brain is
  down, the starter, the queue and the hook warn and go on: otherwise an
  outage would freeze every project, the one repairing brain included.

These are guards against mistakes and forgetting, not against an agent that
means to get round them.
