# Artificial Memory in ZCode

Use Agent Memory (`agentMemory`) for durable global and project context: search first, then
read the exact note before relying on it. Use `agent-platform-collaboration` for the
organization's tasks and `projectContext` for what happened in a project, where it is
implemented and how it was verified.

These rules, the installed skills and the MCP channels of this agent are installed by the
managed client from the canonical agent-platform repository. Do not edit these generated
copies as a source of truth; the rules live between managed markers the client replaces.

Apply the same quality gates whatever model is selected. Never silently select or replace
the user's model.
