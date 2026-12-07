# Agent work dispatcher

This outbound-only adapter turns governed Agent Connection launch offers into
real local provider processes: as many at once as the agent's connection
allows (its concurrency limit, at most 32), each in a git worktree of its own.

## Where a task runs

Never in the person's checkout. For every task the dispatcher fetches the
project's remote and makes a worktree on a new branch `agent-work/<task>-<launch>`
from the remote's current default branch (or the branch set for the project),
under `<state-dir>/worktrees/`. The person's files, index and uncommitted
changes are not touched. When the run ends, what the provider left uncommitted
is saved as one commit on that branch, the worktree is removed, and the run's
summary says where the work is (how many commits, whether the branch was
pushed). A branch with nothing on it is removed as well. A dispatcher that was
killed leaves a record next to each worktree; the next start closes them the
same way. Git is required (`git_missing` otherwise).

## Starting a provider

A provider is waited for until it says its session started: Codex with
`thread.started`, Claude Code with the first event of the session id the
dispatcher gave it, OpenCode with the first event that carries the id of the
session it made (`sessionID`). There is no fixed wait for that; a start that has not come
after ten minutes (well under the 900 seconds of the lease) ends the process. A
provider that ends or is ended before its session started did no work and was
given no run, so it is started again, three times at most, ten seconds apart,
while the lease leaves time; when it never starts, the task goes back to its
queue and its lease is released. A step that fails after the start ends the
provider (killed when it does not end within ten seconds) and is what the log
says. 2026-10-20: on a Mac at load 50 to 120 the wait for an ending Claude Code
timed out, the timeout was logged in place of the failure, and the process ran on.

## What a launched agent may do

One model, `LaunchPolicy`, rendered into each provider's own controls. In its
worktree the agent develops: it runs the project's tests, linters and build,
installs its dependencies, and adds and commits on its own branch (which it may
push, without force). It calls the platform tools its agent is granted: the
grants in force on its connection (`GET /v1/agent-session/grants`, what the
computer's owner gave the app), read for every launch; where a person confirms
every action (`approvalPolicy: always`) only the reads. Refused whatever is
granted: what is a person's (approving, rejecting, applying a review, setting
policies, paid integrations) and what is the dispatcher's (taking, starting and
closing the task it runs). Never: a push with force, to the base branch or to
main; switching branches or touching other worktrees; deploying, releasing,
`ssh`/`rsync`; writing outside the worktree, the git directory it commits to
and the package caches; any network but the project's git host and the package
registries. Every tool the platform's servers publish is classified in
`PLATFORM_TOOLS`, and a test fails on one that is not.

- **Claude Code**: `--settings` with permission rules (a deny wins over every
  allow, the person's own included) and, on macOS and on Linux with bubblewrap,
  its sandbox of the operating system (`allowUnsandboxedCommands: false`,
  `failIfUnavailable: true`), which holds what a program the agent runs writes
  and reaches. On Windows Claude Code has no such sandbox: the rules alone hold,
  and the log says so at start.
  On hosts with its native sandbox, startup first proves that a disposable child can write
  in its test workspace and cannot write a sibling file. An unsuccessful check stops dispatch.
- **Codex**: its `workspace-write` sandbox (no network) with the git directory
  writable (`--add-dir`); the granted platform tools are approved one by one and
  the refused ones disabled, on the servers its config has.
  Startup exercises the installed Codex sandbox with the same disposable filesystem check.
- **OpenCode** (`opencode run --format json`, the task on stdin; checked against
  1.18.10): permission rules in `OPENCODE_PERMISSION`, merged over the person's
  own. Of the rules that match, the last wins, so the catch-all that refuses
  every command comes first, the development commands and the read-only ones
  (`READ_COMMANDS`, what Claude Code allows on its own) next, and the forbidden
  commands last; outside the worktree only the git directory and the package
  caches (`external_directory`); `webfetch`, `websearch` and `question` denied;
  the platform tools by OpenCode's names `<server>_<tool>`, granted ones allowed
  and refused ones denied. `run` rejects whatever would ask a person, and
  `--auto` (approve everything not denied) is never given. OpenCode has no sandbox
  of the operating system: the rules alone hold, and the log says so at start.
  The thread's id is OpenCode's session id (`opencode run --session <id>`
  continues it); the model is the person's default and stays in OpenCode's own
  record of the session (`session.model` in its database). OpenCode works where
  the `PWD` variable says, not where its process was started (2026-10-26: the
  first live run committed in the dispatcher's own checkout), so the worktree
  is given as `--dir` and as `PWD`.
- **Kimi Code**: not driven. Its non-interactive mode exists (`kimi -p …
  --output-format stream-json`), but it runs in Kimi's `auto` permission mode
  that nothing per launch can narrow, and it names the session only after the
  turn: adapters/kimi/README.md has the evidence.

The agent's prompt says what it may do. 2026-10-20: started with
`--permission-mode acceptEdits --permission-prompts none` and nothing else,
the agents could edit files and nothing more: no `python3`, no `git commit`, no
Agent Memory, so no run could test, commit or propose what it learned.

## The dispatcher and the sessions of the same agent

An app's agent is one participant with one connection on its computer: the
dispatcher there and the sessions a person works in speak for the same agent.
The dispatcher names itself on every step of a launch (`executor: "dispatcher"`),
a session names its own thread (`start_collaboration_work`), and Runtime gives
each launch to the executor that took it: the others are refused with
`work_launch_held`, which says who holds it. An offer a session took is left to
it. The task's page in Console says who runs the task: the computer's dispatcher
or a session. 2026-10-20: a Claude Code session started a task the dispatcher had
just accepted, and the dispatcher, refused its next step, dropped the task.

## A task taken back while it runs

Every poll, also while the computer drains, asks Runtime about the tasks running
here. A task whose launch Runtime ended (a person freed its place in Console:
the lease is released and the run cancelled), that a person assigned to someone
else, that was cancelled, or that this agent can no longer read, has its own
provider process ended (asked to stop, killed ten seconds later), its worktree
closed with the work kept on its branch, and its run completed as cancelled with
where the work is. The other tasks go on. A missing answer, or one that says
"later", stops nothing (2026-10-20: a freed task's Codex ran on for 16 minutes).

A cancel does not wait for the next poll: Runtime publishes it as its own wake
event (`work_cancelled`), and the dispatcher asks about that task at once, in a
thread of its own; any other wake that names a task running here is asked about
the same way. The run is completed as cancelled first and the worktree closed
after, so a git lock other launches hold cannot keep the run "running". A launch
whose run has not started yet is watched too; taken back, it gives its lease back
and starts nothing. Before every start of a provider, a retry after a start that
failed included, Runtime is asked whether the task is still in progress and this
agent's; an answer that does not come starts nothing, and Runtime itself refuses
the run of a task its agent no longer holds (`work_not_held`). 2026-10-27, the
owner's MacBook: seven tasks cancelled while their worktrees were being made were
woken as `work_available`, Claude Code was started in the worktree of one of
them, a run was created for another, and the one task taken back never had its
run closed.

Each provider is the leader of a process group of its own, so ending a task ends
what its provider started too (tools, shells, MCP servers). A stopping dispatcher
asks every group to end, kills what is left after the grace, and closes from its
own thread the launches it could not wait for; nothing it started outlives it
(2026-10-27: a Claude Code survived its dispatcher as an orphan with ppid 1).

## After a stop or a restart

A dispatcher the system stops completes the run of every running task first
(failed, saying which branch keeps the work) and closes its worktree after, so a
slow close cannot leave a run "running"; the receipt records the launch as
interrupted. At the next start the worktrees an earlier start left are closed,
the work kept on their branches, and every run a receipt says was started and
never completed is completed as failed (`recover_runs`; one waiting for an
approval is left to the person). Then each interrupted task, still this agent's
and blocked by that run's end, is put back to ready, and its next launch makes
the worktree from the kept branch (`<state-dir>/continuations.json`) with a run
of its own: the old run belonged to a process that no longer exists. A task a
person moved, reassigned or cancelled meanwhile is left as it is. Each step is
recorded in the receipt and retried at the next poll while it fails for now, so
another restart closes nothing twice and starts nothing twice (2026-10-20:
twelve tasks stayed active with dead runs after a reboot; four runs of a stopped
dispatcher stayed "running" for hours).

## Several tasks at once

Each poll reads the connection's limit from the task channel
(`get_collaboration_work_dispatches`, field `concurrency.limit`; a channel that
does not report it counts as one place) and takes tasks until the places are
full. Every task has its own thread, provider process, worktree and run; one
that fails does not stop the others, and a task that ends wakes the dispatcher
to fill its place. Runtime enforces the limit as well: a claim refused because
the places are taken (a person's session of the same agent holds one) ends the
poll without blaming any task.

## Started by the synchronization client

On a connected computer the owner switches «Брать готовые задачи» on in Console
for an app (Control Plane `PUT clients/<id>/agent-work`). The computer's
synchronization client then installs this file next to itself and keeps one
background job per app that starts it as that app's own agent
(`--app-agent codex`, `adapters/client/scripts/sync_agent_work.py`): no
enrollment code, no connection of its own, the key the client registered for the
app. In that mode the dispatcher

- writes what it does to `status.json` in its state directory
  (`~/.agent-platform/client/agent-work/<app>/`), codes and ids only, which the
  client reports to Console;
- stops taking tasks and ends with exit code 0 when the client writes
  `control.json` `{"mode": "drain"}` (the mode was switched off), after the tasks
  in progress (`draining` meanwhile);
- on SIGTERM, or `control.json` `{"mode": "stop"}`, ends every provider process,
  closes their worktrees and completes every started run as failed;
- reads the projects of the computer from the file the client writes
  (`~/.agent-platform/client/agent-work/projects.json`): the folder the person set
  in Console, or the checkout the client found whose remote is the project's
  repository. With no project folder yet it waits and says so
  (`idle`/`no_project_paths`) instead of failing;
- ends with exit code 0 when the platform refuses its agent (revoked, or the
  computer was disconnected), so the job does not start it again.

The client runs it for Codex, Claude Code and OpenCode: on macOS as a LaunchAgent, on Windows as a
Scheduled Task that starts `pythonw.exe`. A computer that leaves asks it to stop through
`control.json` `{"mode": "stop"}` (Windows ends a task without a signal).

## Started by hand The provider-neutral queue, lease, offer, run,
and task-board/native-work lifecycle remains in Platform Runtime; this adapter
owns only local project resolution and provider process translation.

The first provider implementation is Codex. It launches `codex exec` without a
shell, passes task content over stdin, uses `workspace-write`, and records only
bounded ids/outcomes in `~/.agent-platform/agent-work`. Provider transcripts are
not copied into Runtime or local receipts.

Prerequisites:

1. Create an Agent Connection enrollment for the agent participant, provider
   `codex`, and this host.
2. Grant it `collaboration:read`, `collaboration:write`, and `work:execute` for
   the exact workspace and projects.
3. Keep `~/.agent-platform/project-mappings.json` in the version-1 format
   (`{"version": 1, "projects": [{"projectId", "localPath"}]}`; an entry may add
   `baseBranch` and `remote`, `origin` by default). The folder is the person's
   checkout; tasks run in worktrees made from it.
4. Redeem the enrollment locally with `--enroll-only`. This creates the
   connection and local key but deliberately stops before requesting MCP access.
5. Grant the new connection `collaboration:read`, `collaboration:write`, and
   `work:execute` for the exact workspace and projects.
6. Start the dispatcher without the enrollment code. The private key and
   connection metadata stay local.

Example:

```powershell
python adapters/agent-work/agent_work_dispatcher.py `
  --agent-platform-sha (git rev-parse HEAD) `
  --enrollment-code 'ape_…' `
  --enroll-only

# After the owner grants the exact authority:
python adapters/agent-work/agent_work_dispatcher.py `
  --agent-platform-sha (git rev-parse HEAD) `
  --once
```

Without `--once`, the adapter polls continuously. It claims only work enabled
by each task's agent-claim policy and the connection's exact authority grant.
Native tasks and task-board-backed tasks use the same queue and launch path.
`--agent-platform-sha` defaults to the revision of the checkout the adapter
runs from.

## The wake channel

Between polls the adapter holds one long-poll open at the Console
(`GET /api/agent/wake`, `wake_channel.py`), with the same agent session it
speaks to `/mcp` with. Runtime answers it within seconds of a change in the
organization: a task became available or came back (`work_available`), a task
was cancelled (`work_cancelled`), a command waits for one of the computer's threads (`thread_command`, Runtime 74),
«Синхронизировать сейчас» was pressed (`sync_requested`). The channel only
wakes: `work_available` begins the next poll at once, the way a freed place
does; `work_cancelled` of a task running here ends it at once (above); `sync_requested` starts the computer's own synchronization job when
launchd or the Scheduled Task runs it (Desktop Companion asks for the command
itself). A lost connection loses nothing: the adapter comes back with its
cursor, and a cursor Runtime no longer knows is answered `resync`, which is a
wake. `--no-wake-channel` switches the channel off; polling goes on as before
either way, and the log says `wake channel connected` and `woken by wake
channel: …` (adapters/client/scripts/wake_channel.py).

## What a poll does with a refusal

A task or an offer the service refuses is parked and the next one is tried; a
refusal never ends the poll for the work behind it. A parked candidate is tried
again after one minute, then two, four, up to an hour
(`<state-dir>/parked.json`). A task the adapter took and could not start (the
provider died before it had a thread) is given back to its queue at once. Only a
failure that says nothing about a candidate (the network, the service) fails
the poll, and failing polls are repeated more slowly, up to every 15 minutes.

Every mutating call gets its idempotency key from `mutation_key`: the action,
the entity and a digest of everything sent, plus what the adapter saw of the
entity when the service reads the rest itself (the task's revision at a claim).
The same attempt repeats its key; another attempt, on the same task or offer,
has another. Keys that named only the entity are what made the adapter repeat
one refusal for a week (2026-10-13).

## Log

Everything the adapter says goes to `<state-dir>/logs/agent-work.log`, by
default `~/.agent-platform/agent-work/logs/agent-work.log`: the current file and
three earlier ones of at most 1 MB each. A poll that finds nothing is written
once, not every poll; a repeated failure is written when it starts and then
every 15 minutes with its count.

## Running in the background on Windows

`agent_work_task.py install [-- <adapter arguments>]` registers the task
«Artificial Memory Agent Work» for the person who runs it: at sign-in, with
`pythonw.exe`, which has no console and therefore no window. `show` prints the
definition, `remove` deletes the task; the log is described above. A connected
computer does not need it: the mode «Брать готовые задачи» above registers its own
task, and the hand-made one is removed after the mode is on.
