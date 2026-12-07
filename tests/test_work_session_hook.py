from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from test_isolation import sandboxed_environment  # noqa: E402

SOURCE = ROOT / "adapters/common/work_session_hook.py"
SPEC = importlib.util.spec_from_file_location("work_session_hook", SOURCE)
HOOK = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(HOOK)

URL = "https://app.example.test/api/agent/work-sessions"


class Identity:
    def __init__(self, url: str = URL) -> None:
        self.url, self.refreshed = url, 0

    def identity(self) -> dict:
        return {"workSessionUrl": self.url} if self.url else {}

    def access_token(self, *, force_refresh: bool = False) -> str:
        self.refreshed += int(force_refresh)
        return "aas_fresh" if force_refresh else "aas_cached"


class WorkSessionHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name)
        self.repository = self.home / "repo"
        self.repository.mkdir()
        for arguments in (
            ("init", "-q", "-b", "main"), ("config", "user.email", "t@example.test"), ("config", "user.name", "t"),
            ("commit", "-q", "--allow-empty", "-m", "first"),
            ("remote", "add", "origin", "https://person:secret-token@git.example.test/org/repo.git"),
        ):
            subprocess.run(["git", "-C", str(self.repository), *arguments], check=True, capture_output=True)
        self.calls: list[tuple[str, str, dict]] = []
        self.answers: list[tuple[int, dict]] = []
        self.identity = Identity()
        self.reporter = HOOK.Reporter("claude", self.home, self.identity)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def post(self, url: str, token: str, payload: dict) -> tuple[int, dict]:
        self.calls.append((url, token, payload))
        return self.answers.pop(0) if self.answers else (200, {"session": {"id": "ws-1", "state": "active"}})

    def report(self, event: str, now: float, thread: str = "thread-1") -> None:
        with mock.patch.object(HOOK, "post", self.post):
            self.reporter.report(event, thread, str(self.repository), now)

    def test_a_thread_starts_once_beats_at_most_once_a_minute_and_ends(self) -> None:
        self.report("UserPromptSubmit", 1_000)
        self.report("UserPromptSubmit", 1_010)
        self.report("UserPromptSubmit", 1_030)
        self.report("UserPromptSubmit", 1_070)
        self.report("SessionEnd", 1_080)
        self.assertEqual([call[2]["action"] for call in self.calls], ["start", "heartbeat", "end"])
        start = self.calls[0][2]
        self.assertEqual(start["threadId"], "thread-1")
        self.assertEqual(start["branch"], "main")
        self.assertRegex(start["headSha"], r"^[0-9a-f]{40}$")
        self.assertEqual(self.calls[1][2]["sessionId"], "ws-1")
        self.assertEqual(self.calls[0][:2], (URL, "aas_cached"))
        # After the end the thread is forgotten here.
        self.assertEqual(list((self.home / ".agent-platform/work-sessions/claude").glob("*.json")), [])

    def test_failed_session_end_is_saved_and_retried_before_a_resumed_thread_starts(self) -> None:
        self.report("UserPromptSubmit", 1_000)
        self.answers = [(503, {})]
        with self.assertRaises(HOOK.HookFailure):
            self.report("SessionEnd", 1_010)
        self.assertTrue(self.reporter.load("thread-1")["endPending"])
        self.answers = [(200, {}), (200, {"session": {"id": "ws-2"}})]
        self.report("UserPromptSubmit", 1_020)
        self.assertEqual([call[2]["action"] for call in self.calls], ["start", "end", "end", "start"])
        self.assertEqual(self.reporter.load("thread-1")["sessionId"], "ws-2")

    def test_session_end_conflict_is_not_treated_as_proof_of_delivery(self) -> None:
        self.report("UserPromptSubmit", 1_000)
        self.answers = [(409, {})]
        with self.assertRaisesRegex(HOOK.HookFailure, "session_end_unconfirmed"):
            self.report("SessionEnd", 1_010)
        self.assertTrue(self.reporter.load("thread-1")["endPending"])

    def test_simultaneous_hook_state_writes_use_independent_staging_files(self) -> None:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda n: self.reporter.save("thread-1", {"sessionId": f"ws-{n}"}), range(32)))
        self.assertTrue(self.reporter.load("thread-1")["sessionId"].startswith("ws-"))
        self.assertEqual(list(self.reporter.root.glob("*.tmp")), [])

    def test_a_turn_that_starts_or_ends_is_reported_at_once(self) -> None:
        # 2026-10-21, agent threads: whether a thread works or waits for its person is told when
        # it changes, whatever the minute between heartbeats says.
        self.report("SessionStart", 1_000)
        self.report("UserPromptSubmit", 1_005)
        self.report("Stop", 1_020)
        self.report("Stop", 1_025)
        self.assertEqual(
            [(call[2]["action"], call[2]["activity"]) for call in self.calls],
            [("start", "waiting"), ("heartbeat", "working"), ("heartbeat", "waiting")],
        )

    def test_only_the_repository_position_leaves_the_computer(self) -> None:
        self.report("UserPromptSubmit", 1_000)
        sent = json.dumps(self.calls[0][2])
        self.assertEqual(self.calls[0][2]["repositoryUrl"], "https://git.example.test/org/repo.git")
        self.assertNotIn("secret-token", sent)
        self.assertNotIn(str(self.home), sent)
        self.assertEqual(set(self.calls[0][2]), {"action", "threadId", "activity", "repositoryUrl", "branch", "headSha"})

    def test_antigravity_only_approves_completed_bytes_in_the_original_workspace(self) -> None:
        thread_id = "a1234567-1234-1234-1234-123456789abc"
        path = self.home.resolve() / ".gemini/antigravity/brain" / thread_id / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"preexisting\n")
        event = {"workspacePaths": [str(self.repository)], "transcriptPath": str(path), "lastUserInput": "private"}
        context = HOOK.antigravity_context(event, thread_id, self.home)
        self.assertIsNotNone(context)
        anti = HOOK.Reporter("antigravity", self.home, self.identity)

        def report(name, now, value=context):
            with mock.patch.object(HOOK, "post", self.post):
                anti.report(name, thread_id, str(self.repository), now, antigravity=value)

        report("SessionStart", 1_000)
        first = anti.load(thread_id)["antigravitySnapshot"]
        self.assertEqual((first["start"], first["size"]), (len(b"preexisting\n"),) * 2)
        path.write_bytes(b"preexisting\ncompleted\n")
        report("UserPromptSubmit", 1_010)
        self.assertEqual(anti.load(thread_id)["antigravitySnapshot"], first)
        report("Stop", 1_020)
        self.assertEqual(anti.load(thread_id)["antigravitySnapshot"]["size"], path.stat().st_size)
        sent = json.dumps(self.calls)
        self.assertNotIn(str(self.home), sent)
        self.assertNotIn("private", sent)
        self.assertIsNone(HOOK.antigravity_context({**event, "workspacePaths": [str(self.repository), "/second"]},
                                                  thread_id, self.home))
        report("Stop", 1_030, {**context, "workspace": "/other-workspace"})
        self.assertTrue(anti.load(thread_id)["antigravityBlocked"])
        self.assertEqual(len(self.calls), 3)

    def test_a_new_commit_is_reported_at_once(self) -> None:
        self.report("SessionStart", 1_000)
        subprocess.run(["git", "-C", str(self.repository), "commit", "-q", "--allow-empty", "-m", "second"],
                       check=True, capture_output=True)
        self.report("Stop", 1_005)
        self.assertEqual([call[2]["action"] for call in self.calls], ["start", "heartbeat"])
        self.assertNotEqual(self.calls[1][2]["headSha"], self.calls[0][2]["headSha"])

    def test_a_session_the_server_closed_is_started_again(self) -> None:
        self.report("SessionStart", 1_000)
        self.answers = [(409, {}), (200, {"session": {"id": "ws-2"}})]
        self.report("UserPromptSubmit", 2_000)
        self.assertEqual([call[2]["action"] for call in self.calls], ["start", "heartbeat", "start"])
        self.report("UserPromptSubmit", 2_100)
        self.assertEqual(self.calls[-1][2], {**self.calls[-1][2], "action": "heartbeat", "sessionId": "ws-2"})

    def test_switching_off_tracking_forgets_the_lease_without_recording_a_failure(self) -> None:
        self.report("UserPromptSubmit", 1_000)
        self.answers = [(200, {"tracking": "off"})]
        self.report("Stop", 1_020)
        self.assertEqual([call[2]["action"] for call in self.calls], ["start", "heartbeat"])
        self.assertIsNone(self.reporter.load("thread-1"))
        self.assertFalse((self.reporter.root / "last-error.json").exists())

    def test_an_expired_agent_session_is_refreshed_once(self) -> None:
        self.answers = [(401, {}), (200, {"session": {"id": "ws-1"}})]
        self.report("SessionStart", 1_000)
        self.assertEqual([call[1] for call in self.calls], ["aas_cached", "aas_fresh"])

    def test_nothing_is_sent_without_an_https_endpoint_or_outside_a_repository(self) -> None:
        for url in ("", "http://insecure.example.test/api/agent/work-sessions"):
            self.reporter = HOOK.Reporter("claude", self.home, Identity(url))
            self.report("SessionStart", 1_000)
        self.assertEqual(self.calls, [])
        self.reporter = HOOK.Reporter("claude", self.home, self.identity)
        outside = self.home / "plain"
        outside.mkdir()
        with mock.patch.object(HOOK, "post", self.post):
            self.reporter.report("SessionStart", "thread-9", str(outside), 1_000)
        self.assertEqual(self.calls[0][2], {"action": "start", "threadId": "thread-9", "activity": "waiting"})

    def transcript(self, *lines: object, prefix: bytes = b"") -> Path:
        path = self.home / "transcript.jsonl"
        with path.open("wb") as handle:
            handle.write(prefix)
            for line in lines:
                handle.write((line if isinstance(line, str) else json.dumps(line, ensure_ascii=False)).encode("utf-8") + b"\n")
        return path

    def test_the_last_custom_title_of_a_claude_transcript_names_the_thread(self) -> None:
        # 2026-10-28 (work-152282fd): a rename appends a new custom-title line; the last one is it.
        path = self.transcript(
            {"type": "user", "message": {"content": "a secret prompt"}},
            {"type": "custom-title", "customTitle": "Первое имя", "sessionId": "thread-1"},
            {"type": "agent-name", "agentName": "agent-platform-1", "sessionId": "thread-1"},
            {"type": "custom-title", "customTitle": "Второе имя", "sessionId": "thread-1"},
            '{"type":"custom-title","customTitle": broken',
            {"type": "custom-title", "customTitle": "  Третье\n\tимя  ", "sessionId": "thread-1"},
            {"type": "assistant", "message": {"content": "an answer, mentioning \"custom-title\""}},
        )
        self.assertEqual(HOOK.thread_title("claude", {"transcript_path": str(path)}, "thread-1", self.home), "Третье имя")
        self.assertIsNone(HOOK.thread_title("claude", {"transcript_path": str(self.transcript({"type": "user"}))},
                                            "thread-1", self.home))
        for event in ({}, {"transcript_path": str(self.home / "missing.jsonl")}, {"transcript_path": 7}):
            self.assertIsNone(HOOK.thread_title("claude", event, "thread-1", self.home))
        self.assertIsNone(HOOK.thread_title("cursor", {"transcript_path": str(path)}, "thread-1", self.home))

    def test_only_the_tail_of_a_huge_transcript_is_read(self) -> None:
        # A title beyond the tail is not looked for; the line cut by the tail's start is dropped.
        early = json.dumps({"type": "custom-title", "customTitle": "Старое имя"}).encode("utf-8") + b"\n"
        filler = b"x" * (HOOK.TITLE_TAIL_BYTES + 10) + b"\n"
        path = self.transcript({"type": "custom-title", "customTitle": "Новое имя"}, prefix=early + filler)
        reads: list[int] = []
        opened = Path.open

        def counting(self_path, *args, **kwargs):
            handle = opened(self_path, *args, **kwargs)
            original = handle.read
            handle.read = lambda size=-1: (reads.append(size), original(size))[1]
            return handle

        with mock.patch.object(HOOK.Path, "open", counting):
            self.assertEqual(HOOK.thread_title("claude", {"transcript_path": str(path)}, "thread-1", self.home), "Новое имя")
        self.assertEqual(reads, [HOOK.TITLE_TAIL_BYTES])
        path = self.transcript(prefix=early + filler)
        self.assertIsNone(HOOK.thread_title("claude", {"transcript_path": str(path)}, "thread-1", self.home))

    def test_codex_names_its_thread_in_the_session_index(self) -> None:
        index = self.home / ".codex/session_index.jsonl"
        index.parent.mkdir()
        index.write_text("\n".join([
            json.dumps({"id": "thread-1", "thread_name": "Проверь тест", "updated_at": "2026-10-26T22:41:35Z"}),
            json.dumps({"id": "thread-2", "thread_name": "Чужой тред", "updated_at": "2026-10-27T01:00:00Z"}),
            "not json thread-1",
            json.dumps({"id": "thread-1", "thread_name": "Проверь тест ещё раз", "updated_at": "2026-10-27T02:00:00Z"}),
            json.dumps({"id": "thread-10", "thread_name": "Похожий id", "updated_at": "2026-10-27T03:00:00Z"}),
        ]) + "\n", encoding="utf-8")
        with mock.patch.dict(HOOK.os.environ, {}, clear=False) as environment:
            environment.pop("CODEX_HOME", None)
            self.assertEqual(HOOK.thread_title("codex", {}, "thread-1", self.home), "Проверь тест ещё раз")
            self.assertIsNone(HOOK.thread_title("codex", {}, "thread-3", self.home))
        elsewhere = self.home / "codex-home"
        elsewhere.mkdir()
        (elsewhere / "session_index.jsonl").write_text(
            json.dumps({"id": "thread-1", "thread_name": "x" * 300}) + "\n", encoding="utf-8")
        with mock.patch.dict(HOOK.os.environ, {"CODEX_HOME": str(elsewhere)}):
            self.assertEqual(HOOK.thread_title("codex", {}, "thread-1", self.home), "x" * HOOK.TITLE_CHARACTERS)

    def test_titles_are_one_bounded_line(self) -> None:
        self.assertEqual(HOOK.normalized_title(" a\x00b\x1fc d  e "), "a b c d e")
        self.assertEqual(HOOK.normalized_title("я" * 250), "я" * 200)
        for value in (None, "", " \n\t ", 42, ["x"]):
            self.assertIsNone(HOOK.normalized_title(value))

    def test_a_title_is_sent_on_start_and_a_rename_at_once(self) -> None:
        with mock.patch.object(HOOK, "post", self.post):
            self.reporter.report("SessionStart", "thread-1", str(self.repository), 1_000, "Имя")
            self.reporter.report("Stop", "thread-1", str(self.repository), 1_005, "Имя")
            self.reporter.report("Stop", "thread-1", str(self.repository), 1_010, "Новое имя")
            # A title not found this time is not a removed one: the last sent stays and is not resent.
            self.reporter.report("Stop", "thread-1", str(self.repository), 1_015, None)
            self.reporter.report("UserPromptSubmit", "thread-1", str(self.repository), 1_020, None)
        self.assertEqual([(call[2]["action"], call[2].get("title")) for call in self.calls],
                         [("start", "Имя"), ("heartbeat", "Новое имя"), ("heartbeat", "Новое имя")])
        self.assertEqual(self.reporter.load("thread-1")["title"], "Новое имя")

    def test_main_reads_the_title_from_the_apps_own_files_only(self) -> None:
        path = self.transcript({"type": "user", "message": {"content": "a secret prompt"}},
                               {"type": "custom-title", "customTitle": "Тред с именем"})
        event = json.dumps({"session_id": "thread-1", "hook_event_name": "SessionStart", "cwd": str(self.repository),
                            "transcript_path": str(path)})
        with mock.patch.object(HOOK, "post", self.post):
            self.run_main("claude", event, self.identity)
        self.assertEqual(self.calls[0][2]["title"], "Тред с именем")
        self.assertNotIn("secret prompt", json.dumps(self.calls[0][2], ensure_ascii=False))
        self.assertNotIn(str(path), json.dumps(self.calls[0][2]))
        # An unreadable transcript sends no title and fails nothing.
        with mock.patch.object(HOOK, "post", self.post), \
                mock.patch.object(HOOK, "tail_lines", side_effect=PermissionError("denied")):
            self.run_main("claude", event.replace("thread-1", "thread-2"), self.identity)
        self.assertNotIn("title", self.calls[-1][2])
        self.assertIsNone(self.last_error())

    def run_main(self, provider: str, stdin: str, identity=None) -> str:
        output = io.StringIO()
        loader = (lambda *_: identity) if identity is not None else mock.Mock(side_effect=ImportError("no client"))
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), redirect_stdout(output), \
                mock.patch.object(HOOK, "load_identity", loader), \
                mock.patch.object(HOOK.Path, "home", return_value=self.home):
            self.assertEqual(HOOK.main(["--provider", provider]), 0)
        return output.getvalue().strip()

    def test_the_hook_never_fails_the_persons_work(self) -> None:
        event = json.dumps({"session_id": "t", "hook_event_name": "SessionStart", "cwd": str(self.repository)})
        # A computer that is not connected, a broken event, and a platform that is down.
        self.assertEqual(self.run_main("claude", event), "{}")
        self.assertEqual(self.run_main("codex", event), '{"continue": true}')
        self.assertEqual(self.run_main("claude", "not json"), "{}")
        with mock.patch.object(HOOK, "post", side_effect=TimeoutError("down")):
            self.assertEqual(self.run_main("codex", event, self.identity), '{"continue": true}')

    def last_error(self, provider: str = "claude") -> dict | None:
        path = self.home / ".agent-platform/work-sessions" / provider / "last-error.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def test_an_interpreter_without_the_clients_packages_leaves_a_trace(self) -> None:
        # 26.10.2026 (work-ff811520), as it happened: the hook ran with an interpreter that cannot
        # import the client's packages; agent_identity's ImportError was swallowed and nothing
        # said why no thread of Claude Code or Codex arrived. `-S` leaves out site-packages, the
        # place of `cryptography`, as the system python3 of that Mac did not have it.
        client = self.home / ".agent-platform/client"
        client.mkdir(parents=True)
        (client / "agent_identity.py").write_text(
            "from cryptography.hazmat.primitives import serialization\n", encoding="utf-8")
        event = json.dumps({"session_id": "t", "hook_event_name": "SessionStart", "cwd": str(self.repository),
                            "prompt": "a secret prompt"})
        for provider, answer in (("claude", "{}"), ("codex", '{"continue": true}')):
            completed = subprocess.run([sys.executable, "-S", str(SOURCE), "--provider", provider], input=event,
                                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                                       env=sandboxed_environment(self.home),
                                       check=False)
            self.assertEqual((completed.returncode, completed.stdout.strip()), (0, answer), completed.stderr)
            trace = self.last_error(provider)
            self.assertEqual((trace["code"], trace["event"], trace["provider"]),
                             ("import_failed:cryptography", "SessionStart", provider))
            text = json.dumps(trace)
            self.assertNotIn("secret prompt", text)
            self.assertNotIn(str(self.home), text)
            path = self.home / ".agent-platform/work-sessions" / provider / "last-error.json"
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_refused_event_leaves_a_trace_and_an_accepted_one_takes_it_away(self) -> None:
        event = json.dumps({"session_id": "t", "hook_event_name": "UserPromptSubmit", "cwd": str(self.repository)})
        with mock.patch.object(HOOK, "post", return_value=(503, {})):
            self.assertEqual(self.run_main("claude", event, self.identity), "{}")
        self.assertEqual(self.last_error()["code"], "http_503")
        with mock.patch.object(HOOK, "post", side_effect=TimeoutError("down")):
            self.run_main("claude", event, self.identity)
        self.assertEqual(self.last_error()["code"], "network_unreachable")
        with mock.patch.object(HOOK, "post", return_value=(200, {"session": {"id": "ws-1"}})):
            self.run_main("claude", event, self.identity)
        self.assertIsNone(self.last_error())

    def test_a_computer_without_the_client_is_not_a_failure(self) -> None:
        event = json.dumps({"session_id": "t", "hook_event_name": "SessionStart", "cwd": str(self.repository)})
        missing = ModuleNotFoundError("No module named 'agent_identity'", name="agent_identity")
        with mock.patch.object(sys, "stdin", io.StringIO(event)), redirect_stdout(io.StringIO()), \
                mock.patch.object(HOOK, "load_identity", mock.Mock(side_effect=missing)), \
                mock.patch.object(HOOK.Path, "home", return_value=self.home):
            self.assertEqual(HOOK.main(["--provider", "claude"]), 0)
        self.assertIsNone(self.last_error())

    def test_the_script_is_kept_once_and_each_installer_copies_it_from_there(self) -> None:
        # Two tracked copies drift apart; each app's installer takes adapters/common's at install.
        self.assertFalse((ROOT / "adapters/claude/scripts" / SOURCE.name).exists(),
                         "the Claude installer copies adapters/common/work_session_hook.py; keep no second copy")
        for installer in ("adapters/claude/install.py", "adapters/codex/scripts/install_codex_release.py"):
            self.assertIn('"adapters" / "common" / "work_session_hook.py"',
                          (ROOT / installer).read_text(encoding="utf-8"), installer)

    def test_the_claude_scripts_are_replaced_at_once_with_the_shared_hook_among_them(self) -> None:
        installer = load("claude_install", "adapters/claude/install.py")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / ".claude" / "agent-platform" / "scripts"
            destination.mkdir(parents=True)
            (destination / "work_session_hook.py").write_text("old\n", encoding="utf-8")
            installer.install_directory(ROOT / "adapters/claude/scripts", destination, root / ".claude",
                                        extra={"work_session_hook.py": SOURCE})
            self.assertEqual((destination / "work_session_hook.py").read_bytes(), SOURCE.read_bytes())
            self.assertTrue((destination / "learning_gate_hook.py").is_file())
            self.assertEqual([path.name for path in destination.parent.iterdir()], ["scripts"], "no staging is left")


def load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.path.insert(0, str((ROOT / relative).parent))
    spec.loader.exec_module(module)
    return module


# The managed client's interpreter, as the client passes it to the installers.
MANAGED_PYTHON = "/opt/client/.agent-platform/runtime/20261026-abc-py3.12.14/python/bin/python3"
# What the hooks of Claude Code and Codex said before 26.10.2026 (work-ff811520).
OLD_CLAUDE = 'python3 "$HOME/.claude/agent-platform/scripts/work_session_hook.py" --provider claude'
OLD_CLAUDE_GATE = 'python3 "$HOME/.claude/agent-platform/scripts/learning_gate_hook.py"'
OLD_CODEX = 'python3 "$HOME/.codex/agent-platform/scripts/work_session_hook.py" --provider codex'


class WorkSessionHookInstallTests(unittest.TestCase):
    def commands(self, settings: dict, event: str) -> list[str]:
        return [hook["command"] for entry in settings["hooks"].get(event, []) for hook in entry["hooks"]]

    def test_claude_gets_every_platform_hook_once_and_keeps_the_persons_own(self) -> None:
        installer = load("claude_install", "adapters/claude/install.py")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / ".claude" / "settings.json"
            target.parent.mkdir()
            own = {"hooks": [{"type": "command", "command": "say done"}]}
            # A computer of before 26.10.2026: the platform's hooks run `python3` from PATH.
            old = [{"hooks": [{"type": "command", "command": OLD_CLAUDE_GATE}]},
                   {"hooks": [{"type": "command", "command": OLD_CLAUDE}]}]
            target.write_text(json.dumps({"hooks": {"Stop": [own, *old], "SessionEnd": old[1:]}}), encoding="utf-8")
            # Twice: a sync runs the installer on every release.
            installer.install_settings(ROOT, target, MANAGED_PYTHON)
            installer.install_settings(ROOT, target, MANAGED_PYTHON)
            settings = json.loads(target.read_text(encoding="utf-8"))
        stop = self.commands(settings, "Stop")
        self.assertEqual(stop[0], "say done")
        self.assertEqual(len(stop), len(set(stop)), stop)
        for event in ("SessionStart", "UserPromptSubmit", "Stop", "SessionEnd"):
            reported = [item for item in self.commands(settings, event) if "work_session_hook.py" in item]
            self.assertEqual(
                reported, [MANAGED_PYTHON + ' "$HOME/.claude/agent-platform/scripts/work_session_hook.py" --provider claude'],
                event,
            )
            # No platform hook is left to `python3` from PATH, the learning gate's neither.
            self.assertFalse([item for item in self.commands(settings, event) if item.startswith("python3 ")], event)
        # The hooks that were there before this one are still installed.
        self.assertTrue(any("learning_gate_hook.py" in item for item in self.commands(settings, "Stop")))

    def test_codex_replaces_the_hooks_of_earlier_releases_and_keeps_the_persons_own(self) -> None:
        installer = load("_codex_install", "adapters/codex/scripts/_codex_install.py")
        fragment = ROOT / "adapters/codex/hooks/work-sessions.json"
        with tempfile.TemporaryDirectory() as directory:
            hooks = Path(directory) / "hooks.json"
            own = {"hooks": [{"type": "command", "command": "say done"}]}
            hooks.write_text(json.dumps({"hooks": {"Stop": [own, {"hooks": [{"type": "command", "command": OLD_CODEX}]}]}}),
                             encoding="utf-8")
            installer.install_hooks(fragment, hooks, MANAGED_PYTHON)
            installed = json.loads(hooks.read_text(encoding="utf-8"))
            new = MANAGED_PYTHON + ' "$HOME/.codex/agent-platform/scripts/work_session_hook.py" --provider codex'
            self.assertEqual(self.commands(installed, "Stop"), ["say done", new])
            self.assertEqual(self.commands(installed, "UserPromptSubmit"), [new])
            # A computer whose client moved to another runtime: the entry follows it, once.
            installer.install_hooks(fragment, hooks, "/opt/other/python3")
            moved = json.loads(hooks.read_text(encoding="utf-8"))
            self.assertEqual(self.commands(moved, "Stop"),
                             ["say done", '/opt/other/python3 "$HOME/.codex/agent-platform/scripts/work_session_hook.py" --provider codex'])
            # Taking the fragment out finds the platform's entry whatever interpreter it names.
            installer.remove_hooks(fragment, hooks)
            self.assertEqual(json.loads(hooks.read_text(encoding="utf-8"))["hooks"], {"Stop": [own]})

    def test_codex_hooks_name_a_script_its_installer_puts_in_place(self) -> None:
        fragment = json.loads((ROOT / "adapters/codex/hooks/work-sessions.json").read_text(encoding="utf-8"))
        commands = {hook["command"] for entries in fragment["hooks"].values() for entry in entries for hook in entry["hooks"]}
        # The installer puts the managed client's interpreter in the place of @python@.
        self.assertEqual(commands, {'@python@ "$HOME/.codex/agent-platform/scripts/work_session_hook.py" --provider codex'})
        self.assertEqual(set(fragment["hooks"]), {"UserPromptSubmit", "Stop"})
        installer = (ROOT / "adapters/codex/scripts/install_codex_release.py").read_text(encoding="utf-8")
        copy = installer.index('scripts / "work_session_hook.py"')
        self.assertLess(copy, installer.index('install_hooks(hook_file, codex_root / "hooks.json", python)'))
        self.assertIn('"adapters" / "common" / "work_session_hook.py"', installer)

    def test_codex_hooks_are_not_duplicated_by_a_second_install(self) -> None:
        installer = load("_codex_install", "adapters/codex/scripts/_codex_install.py")
        with tempfile.TemporaryDirectory() as directory:
            hooks = Path(directory) / "hooks.json"
            for _ in range(2):
                installer.install_hooks(ROOT / "adapters/codex/hooks/work-sessions.json", hooks, MANAGED_PYTHON)
            installed = json.loads(hooks.read_text(encoding="utf-8"))
        self.assertEqual([len(entries) for entries in installed["hooks"].values()], [1, 1])


if __name__ == "__main__":
    unittest.main()
