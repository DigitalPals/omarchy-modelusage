"""Check the read-only desktop guard without starting or restarting a real shell."""

from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class DesktopCheck(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.plugin = home / "config/omarchy/plugins/digitalpals.model-usage"
        self.plugin.parent.mkdir(parents=True)
        self.plugin.symlink_to(ROOT)
        self.env = {
            "PATH": f"{home}:/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(home / "config"),
            "WAYLAND_DISPLAY": "fake",
        }
        for tool, command in {
            "omarchy": "exit 1",
            "pgrep": 'echo "${PID:-101}"',
            "omarchy-shell": 'echo "${PING:-ok}"',
            "quickshell": 'echo "${IPC:-digitalpals.model-usage}"',
        }.items():
            script = home / tool
            script.write_text("#!/bin/sh\n" + command + "\n")
            script.chmod(0o700)

    def check(self, *args, **env):
        return subprocess.run(
            [ROOT / "scripts/check-desktop.sh", *args],
            env={**self.env, **env}, capture_output=True, text=True,
        )

    def test_requires_desktop_and_exact_checkout(self):
        self.assertNotEqual(self.check(WAYLAND_DISPLAY="").returncode, 0)
        self.plugin.unlink()
        self.plugin.symlink_to(self.plugin.parent)
        self.assertNotEqual(self.check().returncode, 0)

    def test_requires_one_new_pid_and_responsive_widget(self):
        before = self.check()
        self.assertEqual(before.returncode, 0, before.stderr)
        previous = before.stdout.strip()
        self.assertEqual(previous, "101")
        for changes in ({}, {"PID": "102\n103"}, {"PID": "102", "PING": "failed"},
                        {"PID": "102", "IPC": "other-widget"}):
            with self.subTest(changes=changes):
                self.assertNotEqual(self.check(previous, **changes).returncode, 0)
        after = self.check(previous, PID="102")
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(after.stdout.strip(), "102")
