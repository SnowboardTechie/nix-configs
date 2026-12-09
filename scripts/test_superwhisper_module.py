#!/usr/bin/env python3
"""services.superwhisper: the cask, the app folder and the meeting-audio prune.

The prune script runs against a throwaway recordings folder; it never looks at
the real one. The module is evaluated through a `path:` flake reference so an
uncommitted module is evaluated as it is on disk. Nothing is activated.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "superwhisper-audio-prune.sh"
DAY = 86400


def nix(*args):
    result = subprocess.run(["nix", *args], cwd=REPO, text=True, capture_output=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr[-4000:])
    return result.stdout


@cache
def host(name, expr, extra="{ }"):
    return json.loads(nix("eval", "--json", "--impure", "--expr", f"""
      let
        flake = builtins.getFlake "path:{REPO}";
        config = (flake.darwinConfigurations.{name}.extendModules {{ modules = [ {extra} ]; }}).config;
        agent = config.launchd.user.agents.superwhisper-audio-prune.serviceConfig;
      in {expr}
    """))


class Prune(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.now = int(time.time())

    def recording(self, age_days, kind, audio=True):
        folder = self.root / str(self.now - int(age_days * DAY))
        folder.mkdir()
        # A transcript that mentions the other kind must not fool the check.
        other = "dictation" if kind == "meeting" else "meeting"
        (folder / "meta.json").write_text(json.dumps(
            {"kind": kind, "result": f'he said "kind": "{other}" out loud'}))
        if audio:
            (folder / "output.ogg").write_bytes(b"OggS")
            (folder / "waveform.json").write_text("[0.5]")
        return folder

    def run_prune(self, *extra, days="7", recordings=None):
        return subprocess.run(["bash", str(SCRIPT), str(recordings or self.root), days, *extra],
                              text=True, capture_output=True)

    def test_removes_only_old_meeting_audio_and_keeps_every_transcript(self):
        old_meeting = self.recording(8, "meeting")
        new_meeting = self.recording(6, "meeting")
        old_dictation = self.recording(30, "dictation")
        result = self.run_prune()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((old_meeting / "output.ogg").exists())
        self.assertFalse((old_meeting / "waveform.json").exists())
        self.assertTrue((new_meeting / "output.ogg").exists())
        self.assertTrue((old_dictation / "output.ogg").exists())
        for folder in (old_meeting, new_meeting, old_dictation):
            self.assertTrue((folder / "meta.json").exists())
        self.assertIn("meetings with audio removed: 1", result.stdout)

    def test_dry_run_removes_nothing(self):
        old_meeting = self.recording(8, "meeting")
        result = self.run_prune("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would remove audio of", result.stdout)
        self.assertTrue((old_meeting / "output.ogg").exists())

    def test_skips_folders_that_are_not_recordings(self):
        stray = self.root / "notes"
        stray.mkdir()
        (stray / "output.ogg").write_bytes(b"x")
        no_meta = self.root / str(self.now - 30 * DAY)
        no_meta.mkdir()
        (no_meta / "output.ogg").write_bytes(b"x")
        result = self.run_prune()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((stray / "output.ogg").exists())
        self.assertTrue((no_meta / "output.ogg").exists())

    def test_missing_folder_is_not_an_error(self):
        result = self.run_prune(recordings=self.root / "absent")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_a_non_numeric_age(self):
        self.assertEqual(self.run_prune(days="a week").returncode, 2)


class Module(unittest.TestCase):
    def test_every_mac_installs_superwhisper_and_not_hex(self):
        for name in ("studio", "mbp", "a6mbp"):
            casks = host(name, "map (c: c.name) config.homebrew.casks")
            taps = host(name, "map (t: t.name) config.homebrew.taps")
            self.assertIn("superwhisper", casks, name)
            self.assertNotIn("anomalyco/tap/hex", casks, name)
            self.assertNotIn("anomalyco/tap", taps, name)

    def test_agent_prunes_the_app_folder_after_seven_days(self):
        args = host("studio", "agent.ProgramArguments")
        self.assertEqual(args[1:], ["/Users/bryan/Library/Superwhisper/superwhisper/recordings", "7"])
        self.assertTrue(args[0].endswith("/bin/superwhisper-audio-prune"))
        interval = host("studio", "agent.StartCalendarInterval")[0]
        self.assertEqual((interval["Hour"], interval["Minute"]), (4, 15))

    def test_app_folder_preference_matches_the_agent(self):
        prefs = host("studio", 'config.system.defaults.CustomUserPreferences."com.superduper.superwhisper"')
        self.assertEqual(prefs, {"appFolderDirectory": "/Users/bryan/Library/Superwhisper"})

    def test_activation_uninstalls_hex_without_zap_before_homebrew(self):
        script = host("studio", "config.system.activationScripts.extraActivation.text")
        self.assertIn("brew uninstall --cask hex'", script)
        self.assertNotIn("--zap", script)
        full = host("studio", "config.system.activationScripts.script.text")
        self.assertLess(full.index("retire Hex without zap"), full.index("brew bundle"))

    def test_refuses_an_app_folder_under_documents(self):
        failed = host("studio", """
          map (a: a.message) (builtins.filter (a: !a.assertion) config.assertions)
        """, '{ services.superwhisper.appFolder = "/Users/bryan/Documents"; }')
        self.assertTrue(any("outside ~/Documents" in m for m in failed), failed)


if __name__ == "__main__":
    unittest.main()
