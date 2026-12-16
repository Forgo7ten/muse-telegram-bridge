"""Run the real hook with an offline transport and controlled clock."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "hook" / "telegram-queue.sh"

RUNTIME = """
log() { :; }
silent() { printf 'silent:%s\\n' "$1"; }
wake() { printf 'wake:%s\\n' "$1"; }
curl() {
  [ "${!#}" = "https://offline.invalid/peek" ] || return 42
  printf 'peek\\n' >> "$HOME/requests"
  printf '%s' "$FIXTURE_PEEK"
}
date() { printf '%s\\n' "$FIXTURE_NOW"; }
"""


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "requires bash and jq")
class HookTest(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.home = Path(sandbox.name)
        (self.home / "runtime.sh").write_text(RUNTIME, encoding="utf-8")
        (self.home / "config.json").write_text(
            json.dumps({"worker_base_url": "https://offline.invalid/"}), encoding="utf-8")
        self.env = {**os.environ, "HOME": str(self.home), "TELEGRAM_BRIDGE_NAME": "fixture",
                    "HATCH_HOOK_RUNTIME": str(self.home / "runtime.sh"),
                    "TELEGRAM_BRIDGE_CONFIG": "~/config.json"}
        self.state = self.home / "hooks" / "state" / "telegram-queue-fixture.json"

    def poll(self, now, body, dry=False):
        return subprocess.run(["bash", str(HOOK)], check=True, capture_output=True, text=True,
                              env={**self.env, "FIXTURE_NOW": str(now), "FIXTURE_PEEK": body,
                                   "HATCH_HOOK_DRY_RUN": str(int(dry))}).stdout.strip()

    def test_backlog_wakes_again_after_cooldown_without_new_update(self):
        peek = json.dumps({"ok": True, "ready": 6, "pending": 6, "max_update_id": 11})
        self.assertTrue(self.poll(1000, peek).startswith("wake:"))
        self.assertTrue(self.poll(1005, peek).startswith("silent:"))
        self.assertTrue(self.poll(1015, peek).startswith("wake:"))
        self.assertEqual(json.loads(self.state.read_text())["last_wake_at"], 1015)
        self.assertEqual((self.home / "requests").read_text().splitlines(), ["peek"] * 3)

    def test_dry_run_does_not_create_state(self):
        self.assertTrue(self.poll(1000, '{"ok":true,"ready":1}', dry=True)
                        .startswith("wake:"))
        self.assertFalse(self.state.parent.exists())

    def test_busy_and_inconclusive_states_stay_silent(self):
        for peek in ('{"ok":true,"ready":0,"pending":1}', '{"ok":true,"ready":"undefined"}',
                     '{"ok":false}', 'not-json'):
            self.assertTrue(self.poll(1000, peek).startswith("silent:"))
        self.assertFalse(self.state.exists())
