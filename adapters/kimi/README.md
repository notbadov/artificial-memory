# Kimi adapter

This adapter installs the provider-neutral agent platform into Kimi Code CLI
and Kimi Desktop/Kimi Work. It installs shared Agent Skills, global
instructions, lifecycle hooks, semantic modes, and the shared `agentMemory`
HTTP MCP connection without replacing unrelated local settings.

Supported homes:

- Kimi Code CLI: `$KIMI_CODE_HOME` or `~/.kimi-code` on macOS, Linux, and Windows;
- Kimi Desktop on macOS: embedded `kimi-code/home` below
  `~/Library/Application Support/kimi-desktop`;
- Kimi Desktop on Windows: embedded `kimi-code/home` below
  `%APPDATA%\kimi-desktop` or `%LOCALAPPDATA%\kimi-desktop`.

Desktop discovery is bounded to those application-owned roots and ignores
caches and dependency trees. The existing embedded home is found
before Kimi is closed because Kimi may rebuild that runtime during shutdown. If
Desktop data exists but no runtime can be found, the installation fails explicitly
instead of reporting a CLI-only install as complete. The CLI home is always
installed.
Credentials stay machine-local and are never included in Git or a release. The CLI stores Agent Memory in `~/.kimi-code/mcp.json`. Kimi Desktop is
installed as a local managed `agent-platform` plugin because Desktop owns and
regenerates its embedded `mcp.json`; the generated plugin manifest therefore
holds the machine-local credential and remains outside the canonical repository.

The synchronization client runs `install.py` from the release it has verified. The
skills, policies and modes themselves are not in this repository: they arrive in the
signed release.

The installer reads `AGENT_MEMORY_TOKEN` first. It can also reuse the existing
machine-local bearer token from Codex or Claude configuration. Kimi Desktop has to be
closed while its plugin registry is changed. Start a new Kimi Code session after
installation.

Kimi Desktop receives one generated provider adapter plugin containing the
shared MCP declaration, skills, instructions, modes, and lifecycle hooks. Kimi's
own plugins and model/provider settings are preserved. Installing again
atomically refreshes only the managed `agent-platform` plugin.

The synchronization client keeps that plugin by what is on disk, not by its own
record (`install.py --check-desktop-plugin`, `desktop_plugin_state`): the entry in
`plugins/installed.json`, the files under `plugins/managed/agent-platform`, and
whether they are the package in `plugin-packages/agent-platform`. When any of them
is wrong (24.10.2026: Kimi Desktop rebuilt its runtime home and kept the entry
without the files) it installs the plugin again at the first synchronization
while Kimi Desktop is closed; while it is open, Kimi's receipt fails and says what
is wrong. An installation that does not leave the plugin in place fails.

Managed MCP servers reach Kimi through `managed-mcp-mirror.json` when the owner
chose Kimi or "Во всех приложениях" for the tool in Console
(the platform's contract `managed-mcp-targets.json`). An OAuth server is
written with `"auth": "oauth"`, and Kimi signs in to it itself.

Kimi Code CLI semantic modes preserve the currently selected model:

```bash
kimi-mode economy
kimi-mode balanced-economy
kimi-mode optimal
```

`economy` disables Thinking where the selected model allows it;
`balanced-economy` requests low-effort Thinking; `optimal` requests high-effort
Thinking. Models that always think may enforce their own supported effort.

## Why the work dispatcher does not launch Kimi Code (26.10.2026)

The dispatcher (`adapters/agent-work/agent_work_dispatcher.py`) launches a
provider without a person only with the guarantees of its `LaunchPolicy`: the
agent is kept inside its worktree and its branch, and the thread is reported with
the provider's session id when the session starts. Kimi Code 0.31.1 has a
non-interactive mode with machine-readable output, but not those guarantees.

What was checked on the owner's Mac (Kimi not signed in; no account was entered):

```
$ kimi --version
0.31.1
$ kimi --help
  -y, --yolo                    Auto-approve regular tool calls; the agent may still ask questions.
  --auto                        Start in auto permission mode: fully autonomous, the agent will not
                                ask questions.
  -p, --prompt <prompt>         Run one prompt non-interactively and print the response.
  --output-format <format>      Output format for prompt mode. Defaults to text. (choices: "text",
                                "stream-json")
$ kimi -p "Reply with the single word OK." --output-format stream-json
error: failed to run prompt: No model configured. Run `kimi` and use /login to sign in, then retry; or set default_model in config.toml.
exit=1
```

What the program itself does in prompt mode (read from the `kimi` binary of
0.31.1, `src/cli/options.ts` and the print runner), and what the official
documentation (moonshotai.github.io/kimi-code, «Non-Interactive Execution» and
«Flag Conflict Rules») says:

1. **The permission mode is `auto` and cannot be narrowed per launch.**
   `-p` sets the agent's permission mode to `auto` («fully autonomous, the agent
   will not ask questions»); `--prompt` with `--yolo`, `--auto` or `--plan` is
   refused («non-interactive mode uses `auto` permission by default»). What holds
   an agent back are the static deny rules of `[permission]` in
   `<KIMI_CODE_HOME>/config.toml`: the person's own file, shared by every Kimi
   session on the computer. The project-local `.kimi-code/local.toml` holds only
   `workspace.additional_dir` (its schema rejects anything else), and no option
   or environment variable takes a config file or permission rules for one run
   (`KIMI_CODE_HOME` moves the whole home, with the sign-in). So the launch's
   policy — what the agent may run, what it never does, which platform tools it
   has — cannot be rendered into Kimi's controls, and a launched Kimi would run
   everything its model asks for.
2. **The session id is known only after the turn.** In `stream-json` the lines
   are `{"role":"assistant",…}` and `{"role":"tool",…}` messages; the only line
   that names the session, `{"role":"meta","type":"session.resume_hint",
   "session_id":…}`, is written after the turn ends. The dispatcher reports the
   thread (`report_collaboration_launch_started`, `providerExecutionId`) when the
   session starts; with Kimi it could do so only when the work is already done,
   and a Kimi ended early would leave a run that never had a thread.
3. **The prompt is an argument.** `-p` takes the task text on the command line
   (an empty prompt is refused; stdin is not read), so the task would travel in
   the process list.

Codex, Claude Code and OpenCode offer what the dispatcher needs (a sandbox or
per-launch permission rules, and a session id at the start). Kimi can be added
when a version offers per-launch permission rules (a config path or an
environment variable for one run, or a project-local file that takes
`[permission]`) and names the session before or with its first message. Until
then the Console does not offer «Брать готовые задачи» for Kimi, and the
client's `AGENT_WORK_APPS` does not name it.
