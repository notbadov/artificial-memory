import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import { main } from "./launcher.mjs";
import { resources, setupFor, unifiedMcpPath } from "./mcp-setup.mjs";

const apps = JSON.parse(fs.readFileSync(new URL("./mcp-public-apps.json", import.meta.url)));
const origin = "https://console.example";

test("the CLI and per-client recipes use only the selected resource and issuer", async () => {
  assert.equal(new Set(apps.map(app => app.key)).size, apps.length);
  for (const app of apps) for (const [key, path] of Object.entries({ ...resources, unified: unifiedMcpPath })) {
    const output = [];
    const status = await main(["mcp", app.key, key, "--config"], {
      environment: { AGENT_PLATFORM_CONSOLE_ORIGIN: origin }, out: line => output.push(line), log() {},
      fetcher: () => assert.fail("config is generated offline"), spawn: () => assert.fail("no implicit installation"),
    });
    assert.equal(status, 0);
    assert.ok(output[0].includes(origin + path), app.key);
  }
});

test("DeepSeek declares its OAuth credential identity, and Crew uses its OAuth bridge", () => {
  const deepseek = apps.find(app => app.key === "deepseek");
  const tasks = setupFor(deepseek, "tasks", origin);
  assert.match(tasks.config, /credentialKey: "mcp-client\/artificial-memory-tasks-console.example"/);
  const crew = setupFor(apps.find(app => app.key === "kiro-crew"), "tasks", origin);
  assert.equal(JSON.parse(crew.config).mcpServers["artificial-memory-tasks"].args[2], origin + "/mcp");
  const power = setupFor(apps.find(app => app.key === "kiro-cloud"), "tasks", origin);
  assert.ok(JSON.parse(power.manifest).$schema);
  assert.equal(JSON.parse(power.config).mcpServers["artificial-memory-tasks"].type, "streamable-http");
});

test("native add is explicit, uses argv, and preserves a client failure", async () => {
  let observed;
  const options = { environment: {AGENT_PLATFORM_CONSOLE_ORIGIN: origin}, out() {}, log() {},
    spawn(program, args, options) { observed = {program, args, options}; return {status: 17}; } };
  assert.equal(await main(["mcp", "opencode", "tasks"], options), 0);
  assert.equal(observed, undefined);
  assert.equal(await main(["mcp", "opencode", "tasks", "--apply"], options), 17);
  assert.deepEqual(observed.args, ["mcp", "add", "artificial-memory-tasks", "--url", origin + "/mcp"]);
  assert.equal(observed.options.shell, false);
});

test("exporting an OAuth Power is repeatable and preserves existing user files", async () => {
  const os = await import("node:os");
  const path = await import("node:path");
  const parent = fs.mkdtempSync(path.join(os.tmpdir(), "mcp-power-test-"));
  try {
    const destination = path.join(parent, "power");
    const args = ["mcp", "kiro-cloud", "memory", "--save", destination];
    const options = {environment: {AGENT_PLATFORM_CONSOLE_ORIGIN: origin}, out() {}, log() {}};
    assert.equal(await main(args, options), 0);
    assert.equal(await main(args, options), 0);
    assert.deepEqual(fs.readdirSync(destination).sort(), ["mcp.json", "plugin.json"]);
    const file = path.join(destination, "mcp.json");
    fs.writeFileSync(file, "user content");
    assert.equal(await main(args, options), 1);
    assert.equal(fs.readFileSync(file, "utf8"), "user content");
  } finally {
    fs.rmSync(parent, {recursive: true, force: true});
  }
});

test("Claude Code prints the native login command after a successful add", async () => {
  const output = [];
  const status = await main(["mcp", "claude-code", "tasks", "--apply"], {
    environment: { AGENT_PLATFORM_CONSOLE_ORIGIN: origin },
    spawn(program, args) {
      assert.equal(program, "claude");
      assert.deepEqual(args, ["mcp", "add", "--transport", "http", "artificial-memory-tasks", origin + "/mcp"]);
      return { status: 0 };
    },
    out: line => output.push(line),
    log() {},
  });
  assert.equal(status, 0);
  assert.ok(output.includes("claude mcp login artificial-memory-tasks"));
});
