# Claude Code adapter

This adapter renders the platform's shared policy into Claude Code's user-level
configuration. It installs the skills and `CLAUDE.md` of a release, merges the platform's
hooks without removing the person's own, configures the memory service under the
provider-neutral `agentMemory` alias, and installs semantic mode launchers.

Claude Code supports user skills under `~/.claude/skills`, user instructions in
`~/.claude/CLAUDE.md`, hooks in `~/.claude/settings.json`, and user-scoped MCP
servers. Secrets remain machine-local.

The synchronization client starts `scripts/bootstrap_claude.py` with the release it has
verified; that script checks every checksum of the release again and runs `install.py` from
it. The skills, policies and modes themselves are not in this repository: they arrive in the
signed release.

The installer reads `AGENT_MEMORY_TOKEN` first. On a Mac already configured for
Codex, it may migrate the existing agentMemory bearer token from
`~/.codex/config.toml` into the machine-local `~/.claude.json`; the value is
never written to a repository or a release.

Start Claude with a shared semantic mode:

```bash
claude-mode balanced-economy
claude-mode economy
claude-mode optimal
```

The mappings are generated from the modes of a release into `modes/`:

- `optimal` -> Claude Opus, high effort;
- `balanced-economy` -> Claude Sonnet, medium effort;
- `economy` -> Claude Haiku with its default reasoning behavior (Haiku does not expose adaptive effort control).

The release and defect-learning quality gates are unchanged by a cheaper model.

## Usage: what Claude Code's threads consumed

Two sources, both read on the computer and sent with the app's own agent session by the
usage contract (`shared/schemas/agent-usage.schema.json`).

**The usage windows: the status line.** Claude Code shows the five-hour and seven-day
windows (`rate_limits.five_hour`, `rate_limits.seven_day`) only to its status line command,
and only for a Pro or Max subscription. The installer puts `scripts/usage_statusline.py`
there. It keeps what it is shown in `~/.agent-platform/usage/claude/statusline.json` and
then runs the person's own status line, if there was one: the installer moves that one to
`~/.claude/agent-platform/statusline-wrapped.json`, the platform's command runs it with the
same input and prints what it printed, and ending the connection puts it back in
`settings.json`. A status line that is not a command is left alone. With an API key Claude
Code shows no windows: the platform records "no data" and never a window used at zero.

**The turns: the transcript reader, not OpenTelemetry.** Chosen on 2026-10-27:

- the transcript (`~/.claude/projects/<slug>/<session>.jsonl`) is on every computer that
  runs Claude Code, needs no setting and no process listening, and already holds per message
  `message.usage` (input, cache read, cache write, output and thinking tokens), the model and
  the effort, with the session id the work sessions use;
- OpenTelemetry would need `CLAUDE_CODE_ENABLE_TELEMETRY` and an OTLP collector running on
  every computer (or the service as one), which changes the person's environment and is lost
  while the collector is down; its token counts come per API request and carry no turn, so
  the turns would have to be rebuilt from them anyway, and the session id would have to be
  matched by hand to the thread.

The reader is `adapters/client/scripts/sync_usage.py`, run by the synchronization client. It
reads each transcript from where it stopped (by byte offset), is pinned to Claude Code 2.1
(another version is reported as `claude_code_unverified` in
`~/.agent-platform/usage/claude/status.json` and its thread is not read further), and sends
only numbers and identifiers. A turn begins at a person's prompt and ends at the Stop hook's
summary or the next prompt. What is not counted yet: the subagents' own transcripts
(`<session>/subagents/`), and a cost (Claude Code writes none into the transcript; a
dispatched run's cost comes from the `result` event of its stream, as an estimate).
