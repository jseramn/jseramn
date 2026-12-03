"""Integration checks for the publisher using a disposable local Git remote."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

PUBLISHER = Path(__file__).with_name("publish_telemetry.py")
RENDERER = '''import json, os
from pathlib import Path
root = Path(__file__).resolve().parents[1]
data = json.loads(Path(os.environ["TOKEN_MONITOR_EXPORT"]).read_text(encoding="utf-8"))
tokens = data["monthly"][-1]["tokens"]
(root / "assets").mkdir(exist_ok=True)
(root / "assets" / "daily-tokens.svg").write_text(
    f'<svg xmlns="http://www.w3.org/2000/svg"><text>{tokens}</text></svg>', encoding="utf-8")
(root / "README.md").write_text(
    '<img src="assets/daily-tokens.svg" alt="Token usage" />', encoding="utf-8")
'''


def command(*args, cwd=None, env=None, expected=0):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", check=False)
    if result.returncode != expected:
        raise AssertionError(f"Unexpected exit {result.returncode}: {result.stdout[-300:]} {result.stderr[-300:]}")
    return result.stdout


class PublisherIntegrationTest(unittest.TestCase):
    def test_new_unchanged_missing_push_failure_and_logon_recovery(self):
        with tempfile.TemporaryDirectory(prefix="telemetry-test-") as temporary:
            root = Path(temporary)
            bare, seed, state, export = (root / name for name in ("remote.git", "seed", "state", "export.json"))
            command("git", "init", "--bare", "--initial-branch=main", str(bare))
            seed.mkdir()
            command("git", "init", "--initial-branch=main", cwd=seed)
            (seed / "scripts").mkdir()
            (seed / "scripts" / "render_profile.py").write_text(RENDERER, encoding="utf-8")
            (seed / "README.md").write_text("Profile before telemetry", encoding="utf-8")
            command("git", "add", ".", cwd=seed)
            command("git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "-m", "seed", cwd=seed)
            command("git", "remote", "add", "origin", str(bare), cwd=seed)
            command("git", "push", "origin", "main", cwd=seed)

            def write_export(tokens):
                generated = datetime.now(timezone.utc).isoformat()
                export.write_text(json.dumps({"generatedAt": generated,
                    "app": {"name": "token-monitor"}, "daily": [],
                    "monthly": [{"month": generated[:7], "tokens": tokens}]}), encoding="utf-8")

            def publish(*args, expected=0, overrides=None):
                env = os.environ.copy()
                env.update({"TELEMETRY_REMOTE": str(bare), "TELEMETRY_STATE_DIR": str(state),
                            "TOKEN_MONITOR_EXPORT": str(export)})
                if overrides:
                    env.update(overrides)
                return command(sys.executable, str(PUBLISHER), *args, env=env, expected=expected)

            def commits():
                return int(command("git", "--git-dir", str(bare), "rev-list", "--count", "main").strip())

            write_export(7)
            self.assertIn("telemetry published", publish("--force"))
            self.assertEqual(commits(), 2)
            self.assertIn("telemetry no_change", publish("--force"))
            self.assertEqual(commits(), 2)
            self.assertIn("checked recently", publish())

            missing = root / "missing.json"
            publish("--force", expected=1, overrides={"TOKEN_MONITOR_EXPORT": str(missing)})
            self.assertEqual(json.loads((state / "status.json").read_text())["error_code"],
                             "export_invalid_or_missing")
            self.assertEqual(commits(), 2)

            write_export(8)
            status = json.loads((state / "status.json").read_text())
            status["last_success_check_at"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
            status["result"] = "no_change"
            (state / "status.json").write_text(json.dumps(status), encoding="utf-8")
            self.assertIn("telemetry published", publish())
            self.assertEqual(commits(), 3)

            hook = bare / "hooks" / "pre-receive"
            hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)
            write_export(9)
            publish("--force", expected=1)
            self.assertEqual(commits(), 3)
            self.assertEqual(json.loads((state / "status.json").read_text())["error_code"],
                             "push_failed")


if __name__ == "__main__":
    unittest.main()
