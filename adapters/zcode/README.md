# ZCode adapter

ZCode follows a computer's release like Cursor and Antigravity. The managed client writes and
removes everything the platform keeps in ZCode; nothing else in `~/.zcode` is touched. ZCode
keeps its user configuration in `~/.zcode` on macOS, Linux and Windows alike.

Nothing is written into ZCode unless the computer's owner chose it (when connecting, or later
in the web application): ZCode found on a computer is no choice. When it is no longer chosen,
its channels, the skills and rules the platform recorded, and the hooks are taken out again —
only what the platform's receipts (`~/.zcode/agent-platform/install.json`,
`~/.zcode/agent-platform-skills.json`) say it installed, and a file with nothing of the
platform's in it is not even rewritten. The client checks this on every sync while ZCode is
not chosen, so a ZCode the platform never installed into is never touched.

| What | Where | Written by |
|---|---|---|
| Channels of ZCode's own agent: `agent-platform-collaboration`, `agentMemory`, `projectContext` | `~/.zcode/cli/config.json` → `mcp.servers`, stdio entries `{type, command, args}` that start `mcp_bridge.py --provider zcode` with the client's interpreter | `tools/install_app_agent_channels.py --provider zcode --zcode-config ~/.zcode/cli/config.json` |
| Work-session hooks | `~/.zcode/cli/config.json` → `hooks.events`, events `SessionStart`, `UserPromptSubmit`, `Stop`, one `type: "process"` entry each | `adapters/zcode/install.py` |
| The hook scripts and the receipt | `~/.zcode/agent-platform/scripts/work_session_hook.py` and `learning_gate_hook.py`, `~/.zcode/agent-platform/install.json` | `adapters/zcode/install.py` |
| The platform's rules | `~/.zcode/AGENTS.md`, between `<!-- agent-platform:...:start/end -->` markers | `adapters/zcode/install.py` |
| The platform's and the organization's skills | `~/.zcode/skills/`, tracked by `~/.zcode/agent-platform-skills.json` | `adapters/zcode/install.py` |

Formats: skills are Claude-compatible `SKILL.md` folders; `AGENTS.md` is ZCode's user default
instruction file, loaded in every workspace; MCP servers and hooks live in
`~/.zcode/cli/config.json` under `mcp.servers.<name>` and `hooks.events.<Event>`. The server
schema is strict — an unknown key drops the entry — so the platform writes only `type`,
`command` and `args` into a channel entry. ZCode reads config.json when a session starts, so
a changed config asks for a restart (`restartRequired` in the receipt).

## What belongs to the person

- An MCP server in config.json is the platform's only when the client wrote it: a channel is a
  bridge entry started as `zcode`. A server the person added under a name the organization
  delivers is a conflict: it stays as it is and is reported.
- A hook entry is the platform's only when its argument vector names a script under
  `~/.zcode/agent-platform/scripts/` (the work-session hook or the learning gate). Every other
  entry, every group (an empty one too) and every other key of config.json stays, in its place
  and order; a group or an event goes only when taking the platform's entries out emptied it.
- The hook runner is off until `hooks.enabled` is true, and the switch is global: turning it
  on runs every hook in the file. The platform turns it on only when that starts nothing but
  its own hooks — the key is absent and the file has no hook of the person's — and records it
  (`hooksRunner: "switched_on"` in the receipt); leaving takes the key out again if it is still
  on. A `false` the person set, any other value of theirs, or an absent key beside hooks of
  theirs that have never run stays as it is (`hooksRunner: "left"`): the platform's entries are
  placed and wait for the person's switch, the installation answers `"hooksRunner": "off"`,
  and the computer's hook inventory reports ZCode's hooks as off, which the web application
  shows as «Хуки отключены в настройках приложения». Turning the person's hooks on is their
  decision, never a side effect of choosing ZCode.
- The rules are placed between managed markers in the person's `~/.zcode/AGENTS.md`: their own
  instructions and the organization's blocks stay, and an emptied file goes only when the
  platform's blocks were everything in it.
- A skill in `~/.zcode/skills` is the platform's only when the receipt records it; a skill of
  the person's with the same name stays and is reported, and a platform copy they edited is
  backed up, never deleted for having a platform skill's name.
- A config.json that is not a JSON object, or whose `hooks` the platform does not understand,
  is left alone and the run fails for ZCode only: Codex, Claude Code and the other apps are
  configured and recorded as on any other run.

## How ZCode runs a hook

A `type: "process"` hook is an argument vector without a shell — the same words on every
system — with `timeoutMs` in milliseconds. The work-session hook reads the event from standard
input as every Claude-compatible hook does (`session_id`, `hook_event_name`, `cwd`), reports
the thread to Agent Memory, and always exits 0: a hook never gets in the way of the person's
work. Beside it the learning gate (`learning_gate_hook.py`) keeps the defect-learning
completion gate of `learn-from-defect`: while the session's gate is pending it answers `Stop`
with exit code 2 and says what is missing. ZCode has no session-end event; Runtime closes a silent session itself when its lease
runs out.

## Running it by hand

```sh
python adapters/zcode/install.py --platform-root <release> [--python <the client's python>]
python adapters/zcode/install.py --uninstall   # removes the hooks, skills, rules and ~/.zcode/agent-platform
```

## Not yet

The agent team catalog, semantic modes (the model is chosen in the app), managed MCP
servers and the per-project activation folders are not installed into ZCode. ZCode reads `~/.zcode/AGENTS.md` as its user default instructions and discovers
`~/.zcode/skills/` on its own; workspace-scoped rules and skills are the person's to keep.
