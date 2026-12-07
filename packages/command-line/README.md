# artificial-memory

Artificial Memory in the terminal: connect a computer, synchronize it and disconnect it without
a desktop application.

```
npx artificial-memory connect       # shows a 6-digit code; you confirm it in the browser
npx artificial-memory check         # checks access to tasks, memory and context for each app
npx artificial-memory status
npx artificial-memory sync
npx artificial-memory sync --repair # also retry a release whose client did not start here
npx artificial-memory consents      # skills with programs that wait for your approval
npx artificial-memory schedule off  # or: on
npx artificial-memory disconnect
npx artificial-memory uninstall
```

Needs Node.js 18 or newer on macOS (Apple silicon or Intel) or 64-bit Windows. Nothing else
has to be installed.

## What this package is

The package has no dependencies or install scripts. For computer commands such as `connect` and `check`, it launches the signed runtime:

1. It reads `https://app.artificial-memory.com/downloads/client-runtime/latest.json`, the same
   index Companion β reads.
2. It verifies the runtime's signed description with the release key built into
   `src/trust.mjs` (ed25519, key id `home-server-2026-09`), downloads the archive, checks its
   size and SHA-256 against the signed description, unpacks it, and starts the interpreter once
   to see that it works. Unpacking creates every directory itself and follows no link out of
   `~/.agent-platform/runtime/`: a link is accepted only when the place it really leads to,
   through the links unpacked before it, is inside. A runtime that fails any of these is not
   installed and nothing is run. A runtime built before the installed one is not installed
   either, however validly it is signed.
3. It runs `bootstrap/command_line.py` from that runtime with the runtime's own Python and
   passes the command on.

Computer enrollment and synchronization live in the signed runtime and the client it installs
(`command_line.py`, `sync_client.py`). The separate `mcp` command is included in the npm
package and can show or apply an app's connector settings without enrolling the computer.
Source: https://github.com/notbadov/artificial-memory

The runtime directory `~/.agent-platform/runtime/` is shared with the desktop application: when
both are installed they use one runtime and one copy of everything.

## What it changes on your computer

- `~/.agent-platform/`: the runtime, the synchronization client, the release cache and the
  record of this connection.
- The access key of the connection: in the macOS Keychain, or in a file protected for your
  Windows account (DPAPI). It is never printed and never passed on a command line.
- The settings of the AI apps you chose (for example Claude Code, Codex, Cursor, Antigravity, Kimi,
  OpenCode): the connection to memory, tasks and project context, and the skills and rules of
  your space.
- One background job that synchronizes once an hour: a launchd job on macOS, a Scheduled Task
  on Windows. `schedule off` removes it, `schedule on` puts it back.

On Windows the task is registered as "Interactive only": it runs only while you are signed in
to Windows, and after you sign out synchronization waits until you sign in again. The command
never asks for your Windows password and does not store it.

`disconnect` ends the connection at the service and removes the key and the job. `uninstall`
also removes what this client keeps in `~/.agent-platform/`.

## With the desktop application

The command and the application can be installed on one computer. One of them holds the
connection: when the application is connected it keeps its own connection, ends the one made
in the terminal and says so in its window; the command says the same at its next start.

## Checking what you downloaded

The launcher refuses a runtime that is not signed with the release key in `src/trust.mjs`
(ed25519, key id `home-server-2026-09`, public key
`0j9MtkDqgSW5Z+tjC6aSv/5X2qGDZA9nYoJyqJbhZP8=`). The signed description names the archive, its
size and its SHA-256, so a changed or replaced archive is not installed and nothing from it is
run.

## More

- What the command does, step by step: https://app.artificial-memory.com/cli
- Source and issues: https://github.com/notbadov/artificial-memory
- The Companion β desktop application: https://app.artificial-memory.com/download

## Connect an AI application over MCP

Run `npx artificial-memory mcp --help` to list application IDs. For example,
`npx artificial-memory mcp opencode tasks` shows OpenCode's setup and login commands.
Use `memory` or `context` to connect a different resource. `--config` prints just the
configuration or endpoint. If your workspace offers a combined MCP address, choose
`unified` for one sign-in with separate permissions for the three services. `--apply` runs the native add command for supported CLIs.
Use `--open` to open the same app-specific setup in your browser. Use `--save DIRECTORY`
to export files for Kimi Desktop, Kiro Power, DeepSeek Harness or a JSON-based client.
For example, `npx artificial-memory mcp kiro-cloud tasks --save ./am-kiro-power` creates
both Power files. For Kimi Desktop, install the exported directory with `/plugins install`.
Web applications ask you to authorize the connector in your account. To end access,
revoke the connection in Artificial Memory.
