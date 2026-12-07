// Used by both the npm client and Console. Descriptions contain no credentials.
export const resources = { tasks: "/mcp", memory: "/agent-memory/mcp", context: "/project-context/mcp" };
export const unifiedMcpPath = "/unified/mcp";

export function setupFor(app, resource, origin) {
  if ((!Object.hasOwn(resources, resource) && resource !== "unified") || (app.private && resource !== "tasks")) {
    throw new Error("Unsupported resource");
  }
  const url = new URL(resource === "unified" ? unifiedMcpPath : resources[resource], origin).href;
  const name = "artificial-memory-" + resource;
  const entry = (settings) => ({ mcpServers: { [name]: settings } });
  let config;
  let add;
  let login;
  let manifest;
  switch (app.key) {
    case "codex":
      add = ["codex", "mcp", "add", name, "--url", url];
      login = ["codex", "mcp", "login", name];
      break;
    case "claude-code":
      add = ["claude", "mcp", "add", "--transport", "http", name, url];
      login = ["claude", "mcp", "login", name];
      break;
    case "opencode":
      add = ["opencode", "mcp", "add", name, "--url", url];
      login = ["opencode", "mcp", "auth", name];
      break;
    case "kiro":
      add = ["kiro-cli", "mcp", "add", "--name", name, "--url", url, "--scope", "workspace"];
      config = entry({ url });
      break;
    case "kiro-cloud":
      manifest = JSON.stringify({$schema: "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json", name, version: "1.0.0", description: "Connect Kiro to Artificial Memory"}, null, 2);
      config = {$schema: "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json", ...entry({ type: "streamable-http", url })};
      break;
    case "grok-build":
    case "hermes":
      add = app.desktopCommand.map(word => word === "{name}" ? name : word === "{url}" ? url : word);
      break;
    case "antigravity": config = entry({ serverUrl: url }); break;
    case "cursor": config = entry({ url }); break;
    case "zcode": config = entry({ type: "http", url }); break;
    case "kimi":
      config = entry({ url, auth: "oauth" });
      break;
    case "kimi-desktop":
      config = { name, version: "1.0.0", description: "Artificial Memory", ...entry({ url, auth: "oauth" }) };
      break;
    case "kiro-crew":
      config = entry({ command: "npx", args: ["-y", "mcp-remote@0.17.1", url, "--transport", "http-only"] });
      break;
    case "deepseek":
      config = ['- insert:', '    - id: ' + name, "      name: '@deepseek-ai/dsh-mcp-client'",
        '      config:', '        serverName: ' + name, '        transport: streamable-http', '        url: ' + JSON.stringify(url), '        oauth:',
        '          credentialKey: ' + JSON.stringify('mcp-client/' + name + '-' + new URL(origin).host)].join('\n');
      break;
  }
  return { url, add, login, manifest, chatCommand: app.key === "kimi" ? "/mcp-config login " + name : undefined,
    config: typeof config === "string" ? config : config && JSON.stringify(config, null, 2) };
}
