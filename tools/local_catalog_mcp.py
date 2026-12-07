"""Install signed-catalog choices in a private directory and verify them over MCP stdio."""
from __future__ import annotations

import json
import os
from pathlib import Path
from queue import Empty, Queue
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from contextlib import contextmanager

MARKITDOWN = "catalog:markitdown@0.0.1a8"
PLAYWRIGHT = "catalog:playwright@0.0.86"
PACKAGES = {MARKITDOWN: "markitdown", PLAYWRIGHT: "playwright"}


def provision(source: str, root: Path) -> list[str]:
    package = PACKAGES[source]
    version = source.split("@")[1]
    directory = root / f"{package}-{version}"
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / ".installed"
    if source == MARKITDOWN:
        python = directory / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        program = python.with_name("markitdown-mcp.exe" if os.name == "nt" else "markitdown-mcp")
        if not marker.is_file() or not program.is_file():
            run([sys.executable, "-m", "venv", str(directory)])
            run([str(python), "-m", "pip", "--disable-pip-version-check", "install", "markitdown-mcp==" + version])
        command = [str(program)]
    else:
        npm, node = shutil.which("npm"), shutil.which("node")
        if not npm or not node:
            raise RuntimeError("node_required")
        program = directory / "node_modules/@playwright/mcp/cli.js"
        if not marker.is_file() or not program.is_file():
            run([npm, "install", "--ignore-scripts", "--no-audit", "--no-fund", "--prefix", str(directory), "@playwright/mcp@" + version])
        command = [node, str(program), "--isolated", "--headless", "--browser", "chrome"]
    if not marker.exists():
        marker.touch()
    return command


def run(command: list[str]) -> None:
    subprocess.run(command, check=True, timeout=300, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@contextmanager
def test_page(title: str):
    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"<title>{title}</title><h1>Local test page</h1>".encode())

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Page) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/"
        finally:
            server.shutdown()
            thread.join()


def probe(command: list[str], source: str) -> None:
    """Only accept output containing the challenge produced for this invocation."""
    token = "Memory-" + secrets.token_hex(10)
    with TemporaryDirectory() as work, subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd=work, env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}, encoding="utf-8", errors="replace",
    ) as proc:
        lines = Queue()

        def read():
            for line in proc.stdout:
                lines.put(line)
            lines.put(None)

        Thread(target=read, daemon=True).start()
        deadline = time.monotonic() + 60

        def rpc(method, params, request_id=None):
            msg = {"jsonrpc": "2.0", "method": method, "params": params}
            if request_id is not None:
                msg["id"] = request_id
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            while request_id is not None and time.monotonic() < deadline:
                line = lines.get(timeout=max(0.01, deadline - time.monotonic()))
                if not line:
                    raise RuntimeError("probe_failed")
                response = json.loads(line)
                if response.get("id") == request_id:
                    if "error" in response:
                        raise RuntimeError("probe_failed")
                    return response["result"]
            if request_id is not None:
                raise RuntimeError("probe_failed")

        try:
            rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "Artificial Memory Companion", "version": "1"}}, 1)
            rpc("notifications/initialized", {})
            if source == MARKITDOWN:
                document = Path(work) / "example.html"
                document.write_text(f"<html><body><h1>{token}</h1></body></html>", encoding="utf-8")
                result = rpc("tools/call", {"name": "convert_to_markdown", "arguments": {"uri": document.as_uri()}}, 2)
                expected = "# " + token
            else:
                with test_page(token) as url:
                    result = rpc("tools/call", {"name": "browser_navigate", "arguments": {"url": url}}, 2)
                expected = "Page Title: " + token
            if result.get("isError") or not any(expected in block.get("text", "") for block in result.get("content", [])):
                raise RuntimeError("probe_failed")
        except Empty as exc:
            raise RuntimeError("probe_failed") from exc
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
