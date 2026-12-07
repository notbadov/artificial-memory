# Antigravity adapter

Google Antigravity follows a computer's release like Kimi Code, OpenCode and Cursor. The agent
app (`Antigravity.app`, `com.google.antigravity`) and Antigravity IDE (`Antigravity IDE.app`,
`com.google.antigravity-ide`) are one app here: they keep separate homes
(`~/.gemini/antigravity`, `~/.gemini/antigravity-ide`) but read one customization root,
`~/.gemini/config/`. Either home on a computer is Antigravity found there; Gemini CLI alone
(`~/.gemini` without them) is not.

Nothing is written into Antigravity unless the computer's owner chose it. When it is no longer
chosen, or the computer disconnects, the platform's plugin goes as a whole.

## What Antigravity reads (from the installed app, not from blogs)

Read on 2026-10-21 from the documentation Antigravity builds into its language server
(`Antigravity.app/Contents/Resources/bin/language_server` 2.24.0 and
`Antigravity IDE.app/.../extensions/antigravity/bin/language_server_macos_arm` 2.5.5, both with
`strings`; the two say the same):

- **MCP servers**: `~/.gemini/config/mcp_config.json` (global) and `plugins/<name>/mcp_config.json`
  inside a plugin; `{"mcpServers": {name: {command, args, env} | {url}}}` (`serverUrl` is the legacy
  key). Not `~/.gemini/antigravity/mcp_config.json`.
- **Discovery**: workspace customizations in `.agents/` (or `.agent/`, `_agents/`, `_agent/`) from
  the working directory up to the repository root; global ones in `~/.gemini/config/`.
- **Skills**: `skills/<name>/SKILL.md` in a customization root or a plugin.
- **Rules**: `rules/` in a customization root or plugin, and standalone `GEMINI.md`/`AGENTS.md` in
  a directory. A plugin's `rules/AGENTS.md` is plain markdown, always on while the plugin is
  enabled. A rule file is capped at 24 000 bytes and cut on a line boundary when over; always-on
  rules share a 20 000-token budget, over which they are demoted to file pointers.
- **Plugins**: `plugins/<name>/` with a `plugin.json` (`{"name": ...}`, parsed as JSONC), carrying
  `mcp_config.json`, `rules/`, `skills/`, `hooks.json`. Enabled by default; switched off under
  `plugins.<directory name>.enabled` in `~/.gemini/config/config.json`, which the platform never
  writes.

## What the platform writes

| What | Where | Written by |
|---|---|---|
| The plugin's manifest and receipts | `~/.gemini/config/plugins/artificial-memory/plugin.json`, `install.json`, `agent-platform-skills.json` | `adapters/antigravity/install.py` |
| The platform's rules, then the organization's blocks | `.../artificial-memory/rules/AGENTS.md` | `adapters/antigravity/install.py`, then `sync_rules.py` |
| The platform's and the organization's skills | `.../artificial-memory/skills/<id>/` | `adapters/antigravity/install.py`, `tools/local_skills.py install-organization --provider antigravity` |
| Channels of Antigravity's own agent: `c` (collaboration), `m` (agentMemory), `p` (projectContext). The bridge gives long Agent Memory tools aliases so their full names fit Antigravity's 64-character limit. | `.../artificial-memory/mcp_config.json`, stdio entries that start `mcp_bridge.py --provider antigravity` with the client's interpreter | `tools/install_app_agent_channels.py --antigravity-config` |
| Catalog MCP tools chosen for Antigravity | The same `mcp_config.json`, as remote Streamable HTTP or approved local stdio packages | `tools/install_managed_mcp_servers.py` |
| Conversation presence | `hooks.json` and `scripts/work_session_hook.py`, using the managed interpreter | `adapters/antigravity/install.py` |

In the scope of selected projects the same plugin is made in the private home and copied into each
selected folder as `<project>/.agents/plugins/artificial-memory/` (listed in `.git/info/exclude`).

Remote tools can use the app's OAuth flow if the server supports automatic registration, or use
no authentication. A bearer token is written only to the user's private plugin when activation
covers all projects. Selected projects receive credential-free entries. Companion reports the
scope restriction for a bearer server instead of copying its header into a working copy.

The owner enables thread tracking for the computer and project in Console, and enables transcript
sync separately. For conversations with one mapped Git workspace the hooks register the thread
and record the transcript boundary after a turn. Companion reads the approved bytes from the
Antigravity data home, sending only explicit human text and visible model text steps. Background
polls do not import earlier transcript bytes or continue after the conversation changes workspace.
The feature uses the Google hook payload and the transcript shape observed on Antigravity App
2.34.0. Archived conversations do not import automatically.

## What belongs to the person

- `~/.gemini/config/mcp_config.json`, `config.json`, their own skills, rules and plugins, and
  everything else under `~/.gemini` are never read or written.
- A folder `plugins/artificial-memory/` without the platform's receipt (`install.json` with
  `installedBy: agent-platform`) is the person's: it stays, and Antigravity alone fails.
- Rules that would not fit into 24 000 bytes are refused, never cut: the adapter refuses the
  platform's, the client leaves the organization's out and says so on Antigravity's receipt.

## Not yet

- The defect-learning gate in Antigravity.
- Starting tasks by the dispatcher. Google documents a headless mode for Antigravity CLI
  (`agy`). A launch must also isolate the task's permissions from the person's CLI settings
  and enforce worktree, command and MCP limits for the duration of the run. Its sandbox flag
  alone does not establish these guarantees, so automatic task pickup remains unavailable.
- Gemini CLI: it reads `~/.gemini/settings.json` (`mcpServers`), `~/.gemini/GEMINI.md` and its
  own extensions, not `~/.gemini/config/`, so it needs an adapter of its own.

## Running it by hand

```sh
python adapters/antigravity/install.py --platform-root <release>
python adapters/antigravity/install.py --uninstall
```
