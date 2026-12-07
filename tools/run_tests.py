"""Run the requested real test runner with isolated computer-client state, in a disposable home.

Every run gets a home of its own (HOME, USERPROFILE, APPDATA, LOCALAPPDATA: `sandboxed_home`),
which is removed when the runner ends. Client code looks the home up wherever a caller gives it
no directory (`Path.home()`, `os.path.expanduser`), and a test that forgets one would otherwise
write into the home of the person who runs the suite: on 2026-10-19 a run of the gate left the
values of a test in ~/.agent-platform/client/schedule-owner.json of a real Mac, where the
command-line client reads who owns the connection.

`--real-home` runs in the person's own home instead, and says so; nothing in the gate passes it.
"""

import argparse
import contextlib
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.test_isolation import isolated_client_state, sandboxed_home  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    home = parser.add_mutually_exclusive_group()
    home.add_argument(
        "--real-home", action="store_true",
        help="run in the home of the person who runs the tests, not in a disposable one")
    home.add_argument(
        "--sandbox-home", action="store_true",
        help="a disposable home; the default, accepted for the commands written down before it was")
    parser.add_argument("runner", choices=("unittest", "pytest"))
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    arguments = parser.parse_args(argv)
    with contextlib.ExitStack() as stack:
        if arguments.real_home:
            print(f"run_tests.py: --real-home: the tests run in {Path.home()} and can change it", file=sys.stderr)
        else:
            stack.enter_context(sandboxed_home())
        stack.enter_context(isolated_client_state())
        return subprocess.call([sys.executable, "-m", arguments.runner, *arguments.arguments], cwd=ROOT,
                               env=dict(os.environ))


if __name__ == "__main__":
    raise SystemExit(main())
