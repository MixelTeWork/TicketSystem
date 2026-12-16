"""Exercise the actual Bash cleanup functions using fake Docker IO, never a daemon."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import TypedDict
import unittest

_RUNNER = Path(__file__).resolve().parents[1] / "run.sh"
_FAKE_DOCKER = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

path = Path(os.environ["FAKE_DOCKER_STATE"])
state = json.loads(path.read_text(encoding="utf-8"))
arguments = sys.argv[1:]
state["calls"].append(arguments)
output = ""
if arguments[:2] == ["ps", "-aq"]:
    output = "owned-id" if state["present"] else ""
elif arguments[:2] == ["volume", "ls"]:
    pass
elif arguments[0] == "inspect":
    template = arguments[arguments.index("--format") + 1]
    if "codex.task" in template:
        output = "foreign-task" if state["foreign"] else "ticketsystem-browser-e2e"
    elif "com.docker.compose.project" in template:
        output = "cleanup-test-only"
    else:
        raise RuntimeError("Unexpected inspect template")
elif arguments[0] == "compose":
    # A partial down deliberately leaves one container, exercising the real fallback.
    if not any(command in arguments for command in ("logs", "ps", "down")):
        raise RuntimeError("Unexpected compose command")
elif arguments[0] == "stop":
    state["stopped"] = True
elif arguments[0] == "rm":
    state["present"] = False
else:
    raise RuntimeError("Unexpected Docker command")
path.write_text(json.dumps(state), encoding="utf-8")
if output:
    print(output)
'''


class _DockerState(TypedDict):
    calls: list[list[str]]
    present: bool
    foreign: bool
    stopped: bool


class RunnerCleanupChecks(unittest.TestCase):
    def run_cleanup(self, *, broken_log: bool, foreign: bool = False) -> tuple[subprocess.CompletedProcess[str], _DockerState]:
        with tempfile.TemporaryDirectory(prefix="ticketsystem-cleanup-check-", dir=os.environ.get("E2E_TEST_TEMP_DIR")) as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            (root / "results").mkdir()
            docker = root / "bin/docker"
            docker.write_text(_FAKE_DOCKER, encoding="utf-8")
            docker.chmod(0o700)
            state = root / "fake-docker.json"
            state.write_text(json.dumps({"calls": [], "present": True, "foreign": foreign, "stopped": False}), encoding="utf-8")
            if broken_log:
                (root / "results/cleanup.log").mkdir()
            source = _RUNNER.read_text(encoding="utf-8")
            start = source.index("owned_resources() {\n")
            end = source.index("\ntrap cleanup EXIT\n", start)
            # Import actual functions, without executing runner startup/build operations.
            script = root / "cleanup-check.sh"
            script.write_text(
                "set -euo pipefail\n" + source[start:end] + '\nproject=cleanup-test-only\nwork="$1"\n'
                'compose=(docker compose --project-name "$project")\nresources_started=1\ntrap cleanup EXIT\nexit 0\n',
                encoding="utf-8",
            )
            environment = {**os.environ, "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"], "FAKE_DOCKER_STATE": str(state)}
            environment.pop("BASH_ENV", None)
            result = subprocess.run(["bash", str(script), str(root)], env=environment, capture_output=True, text=True, timeout=15, check=False)
            return result, json.loads(state.read_text(encoding="utf-8"))

    def test_partial_down_stops_only_the_owned_remaining_container(self) -> None:
        result, state = self.run_cleanup(broken_log=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(state["stopped"])
        self.assertFalse(state["present"])
        self.assertEqual([call[0] for call in state["calls"]].count("stop"), 1)
        self.assertEqual([call[0] for call in state["calls"]].count("rm"), 1)

    def test_unopenable_cleanup_log_does_not_suppress_stop_or_rm(self) -> None:
        result, state = self.run_cleanup(broken_log=True)

        self.assertEqual(result.returncode, 1)
        self.assertIn("Cleanup log is unavailable", result.stderr)
        self.assertTrue(state["stopped"])
        self.assertFalse(state["present"])

    def test_foreign_labels_still_prevent_all_destructive_calls_when_log_is_broken(self) -> None:
        result, state = self.run_cleanup(broken_log=True, foreign=True)

        self.assertEqual(result.returncode, 1)
        self.assertTrue(state["present"])
        self.assertFalse(state["stopped"])
        self.assertFalse(any(call[0] in ("stop", "rm") or "down" in call for call in state["calls"]))


if __name__ == "__main__":
    unittest.main()
