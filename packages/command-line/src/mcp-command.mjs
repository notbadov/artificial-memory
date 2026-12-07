import fs from "node:fs";
import path from "node:path";
import { resources, setupFor } from "./mcp-setup.mjs";

const apps = JSON.parse(fs.readFileSync(new URL("./mcp-public-apps.json", import.meta.url), "utf8"));

function saveBundle(directory, files) {
  const target = path.resolve(directory);
  // Stage beside the destination. A partial write never leaves an installable plugin or Power.
  if (fs.existsSync(target)) {
    if (Object.entries(files).every(([name, value]) => {
      const file = path.join(target, name);
      return fs.existsSync(file) && fs.readFileSync(file, "utf8") === value;
    })) return target;
    throw new Error("Choose a new directory; the destination already exists.");
  }
  const staging = fs.mkdtempSync(path.join(path.dirname(target), ".artificial-memory-"));
  try {
    for (const [name, value] of Object.entries(files)) fs.writeFileSync(path.join(staging, name), value, {flag: "wx"});
    fs.renameSync(staging, target);
  } finally {
    fs.rmSync(staging, {force: true, recursive: true});
  }
  return target;
}

export function runMcp(args, {origin, platform, spawn, out, log}) {
  if (!args.length || (args.length === 1 && ["--help", "-h"].includes(args[0]))) {
    out("usage: artificial-memory mcp <app> [tasks|memory|context|unified] [--config|--open|--apply|--save DIRECTORY]");
    out("Show setup, open it in the browser, run a native add command, or export a client configuration.");
    for (const app of apps) out("  " + app.key.padEnd(17) + app.name);
    return 0;
  }
  const [id, ...rest] = args;
  const app = apps.find(item => item.key === id);
  const resource = rest.length && !rest[0].startsWith("--") ? rest.shift() : "tasks";
  const [mode, directory] = rest;
  if (!app || (resource !== "unified" && !Object.hasOwn(resources, resource)) ||
      (mode === "--save" ? rest.length !== 2 || !directory : rest.length > 1 || (mode && !["--config", "--apply", "--open"].includes(mode)))) {
    log("Unknown app, resource or option. See artificial-memory mcp --help.");
    return 2;
  }
  const setup = setupFor(app, resource, origin);
  const guide = new URL("/agents", origin);
  guide.search = new URLSearchParams({connect: "mcp", app: app.key, resource}).toString();
  if (mode === "--open") {
    const opener = platform === "win32" ? ["rundll32.exe", "url.dll,FileProtocolHandler"] : ["open"];
    const result = spawn(opener[0], [...opener.slice(1), guide.href], {shell: false});
    out(guide.href);
    return result.error || result.status !== 0 ? 1 : 0;
  }
  if (mode === "--config") {
    out(setup.config ?? setup.url);
    return 0;
  }
  if (mode === "--save") {
    if (!setup.config) { log("This app accepts its endpoint in its own settings. Run without --save for the steps."); return 2; }
    const filename = app.power ? "mcp.json" : app.key === "kimi-desktop" ? "kimi.plugin.json" : app.key === "deepseek" ? "artificial-memory.yml" : "mcp.json";
    const files = { [filename]: setup.config + "\n" };
    if (setup.manifest) files["plugin.json"] = setup.manifest + "\n";
    try { out(saveBundle(directory, files)); return 0; }
    catch (error) { log("Could not save the configuration: " + error.message); return 1; }
  }
  if (mode === "--apply") {
    if (!setup.add) { log("This app uses its own settings. Use --open to configure it in your browser."); return 2; }
    const [program, ...options] = setup.add;
    const result = spawn(program, options, {stdio: "inherit", shell: false});
    if (result.error) log("Could not start " + program + ". Install its CLI or use --open for setup.");
    if (result.error || result.status !== 0) return result.status || 1;
  }
  out(app.name + " — " + app.en);
  if (setup.add && !mode) out(setup.add.join(" "));
  if (setup.login) out(setup.login.join(" "));
  if (setup.manifest) out("plugin.json\n" + setup.manifest + "\n\nmcp.json");
  if (setup.config) out(setup.config);
  if (setup.chatCommand) out(setup.chatCommand);
  if (!setup.config) out(setup.url);
  if (app.settings) out(app.settings);
  out(guide.href);
  return 0;
}
