#!/usr/bin/env python3
"""Verify modules/base/homebrew.nix conditional re-pinning under bash -eo pipefail.

Extracts the generated `# === re-pin brew-backed launchd agents ===` block from
the studio darwinConfiguration and executes it against stub system tools in a
temporary directory to verify:
1. Unchanged binary + running launchd agent skips bootout/bootstrap.
2. Changed CDHash/stat triggers bootout + bootstrap and updates the pin file.
3. Stopped/exited agent triggers re-pin even when binary fingerprint matches.
4. Failed bootstrap preserves the previous pin file so recovery retries.
5. Unsigned Homebrew script (`codesign` exits 1) does not abort activation.
6. Non-/opt/homebrew/* ProgramArguments:0 falls back to unconditional re-pin
   and removes any stale pin file.
"""

import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def extract_repin_block() -> str:
    expr = f'(builtins.getFlake "path:{REPO}").darwinConfigurations.studio.config.system.activationScripts.postActivation.text'
    out = subprocess.check_output(
        ["nix", "eval", "--json", "--impure", "--expr", expr],
        cwd=REPO,
        text=True,
    )
    text = json.loads(out)
    marker = "# === re-pin brew-backed launchd agents ==="
    start = text.index(marker)
    end_match = re.search(r"(?m)^done\s*$", text[start:])
    assert end_match is not None, "could not find closing `done` of re-pin loop"
    return text[start : start + end_match.end()] + "\n"


def make_executable(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class HomebrewRepinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.block = extract_repin_block()

    def run_block(
        self,
        *,
        agents: list[str],
        plists: dict[str, str],
        existing_pins: dict[str, str] | None = None,
        launchctl_states: dict[str, str] | None = None,
        bootstrap_fail: set[str] | None = None,
        codesign_map: dict[str, tuple[int, str]] | None = None,
        stat_map: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], list[str], dict[str, str]]:
        with tempfile.TemporaryDirectory(prefix="brew-repin-test-") as tmp:
            root = Path(tmp)
            stub = root / "bin"
            stub.mkdir()
            home = root / "home"
            launch_agents = home / "Library" / "LaunchAgents"
            launch_agents.mkdir(parents=True)
            pin_dir = root / "pins"
            pin_dir.mkdir()
            brew_root = root / "opt" / "homebrew"
            brew_root.mkdir(parents=True)
            log_file = root / "calls.log"
            state_dir = root / "launchctl-state"
            state_dir.mkdir()

            for agent, prog0 in plists.items():
                plist = launch_agents / f"org.nixos.{agent}.plist"
                plist.write_text(prog0)
                if prog0.startswith("/opt/homebrew/"):
                    real_bin = brew_root / prog0.removeprefix("/opt/homebrew/")
                    real_bin.parent.mkdir(parents=True, exist_ok=True)
                    real_bin.write_text("#!/bin/sh\n")

            for agent, content in (existing_pins or {}).items():
                (pin_dir / f"org.nixos.{agent}").write_text(content + "\n")

            for agent, state in (launchctl_states or {}).items():
                (state_dir / f"org.nixos.{agent}").write_text(state)

            (root / "codesign.json").write_text(
                json.dumps(codesign_map or {})
            )
            (root / "stat.json").write_text(json.dumps(stat_map or {}))
            (root / "bootstrap_fail.json").write_text(
                json.dumps(sorted(bootstrap_fail or set()))
            )

            make_executable(stub / "id", "#!/bin/sh\necho 501\n")
            make_executable(stub / "sleep", "#!/bin/sh\nexit 0\n")
            make_executable(
                stub / "PlistBuddy",
                "#!/bin/sh\n/bin/cat \"$3\"\n",
            )
            make_executable(
                stub / "codesign",
                f"""#!/usr/bin/env python3
import json, sys
bin_path = sys.argv[-1]
data = json.load(open({str(root / 'codesign.json')!r}))
rc, out = data.get(bin_path, [0, "CDHash=abc123\\nCDHash=ignored\\n"])
sys.stdout.write(out)
raise SystemExit(rc)
""",
            )
            make_executable(
                stub / "stat",
                f"""#!/usr/bin/env python3
import json, sys
bin_path = sys.argv[-1]
data = json.load(open({str(root / 'stat.json')!r}))
if bin_path in data:
    print(data[bin_path])
else:
    print("1:100:1700000000:4096")
""",
            )
            make_executable(
                stub / "launchctl",
                f"""#!/usr/bin/env python3
import json, pathlib, sys
log = pathlib.Path({str(log_file)!r})
state_dir = pathlib.Path({str(state_dir)!r})
fail_set = set(json.load(open({str(root / 'bootstrap_fail.json')!r})))
cmd = sys.argv[1]
with log.open("a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
if cmd == "print":
    label = sys.argv[2].split("/")[-1]
    sf = state_dir / label
    if not sf.exists():
        raise SystemExit(113)
    state = sf.read_text()
    print(f"\\tjob state = {{state}}")
    # Pad output AFTER the matched line past a typical pipe buffer so pipefail + grep -q would SIGPIPE.
    print("padding " * 12000)
    raise SystemExit(0)
if cmd == "bootout":
    label = sys.argv[2].split("/")[-1]
    sf = state_dir / label
    if sf.exists():
        sf.unlink()
    raise SystemExit(0)
if cmd == "bootstrap":
    plist = pathlib.Path(sys.argv[3])
    label = plist.stem
    if label in fail_set:
        raise SystemExit(5)
    (state_dir / label).write_text("running")
    raise SystemExit(0)
raise SystemExit(1)
""",
            )

            script = self.block
            script = re.sub(
                r"(?m)^for brew_agent in .*; do$",
                "for brew_agent in " + " ".join(agents) + "; do",
                script,
            )
            script = script.replace(
                'brew_pin_dir="/var/db/nix-darwin-homebrew-pins"',
                f'brew_pin_dir="{pin_dir}"',
            )
            script = script.replace(
                "/Users/bryan/Library/LaunchAgents",
                str(launch_agents),
            )
            script = script.replace("/usr/bin/id", str(stub / "id"))
            script = script.replace("/usr/libexec/PlistBuddy", str(stub / "PlistBuddy"))
            script = script.replace("/usr/bin/codesign", str(stub / "codesign"))
            script = script.replace("/usr/bin/stat", str(stub / "stat"))
            script = script.replace("/bin/launchctl", str(stub / "launchctl"))
            script = script.replace("/bin/sleep", str(stub / "sleep"))
            # Resolve `[ -e "$brew_agent_bin" ]` against our temp brew_root.
            script = script.replace(
                'if [ -e "$brew_agent_bin" ]; then',
                f'if [ -e "{root}$brew_agent_bin" ]; then',
            )

            proc = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", script],
                text=True,
                capture_output=True,
            )
            calls = log_file.read_text().splitlines() if log_file.exists() else []
            pins = {
                p.name.removeprefix("org.nixos."): p.read_text().strip()
                for p in pin_dir.iterdir()
                if p.is_file()
            }
            return proc, calls, pins

    def test_unchanged_running_agent_is_skipped(self):
        fp = "/opt/homebrew/bin/loki|abc123|1:100:1700000000:4096"
        proc, calls, pins = self.run_block(
            agents=["loki"],
            plists={"loki": "/opt/homebrew/bin/loki"},
            existing_pins={"loki": fp},
            launchctl_states={"loki": "running"},
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("skipping re-pin", proc.stdout)
        self.assertFalse(any(c.startswith(("bootout", "bootstrap")) for c in calls), calls)
        self.assertEqual(pins["loki"], fp)

    def test_changed_binary_repins_and_updates_pin(self):
        proc, calls, pins = self.run_block(
            agents=["loki"],
            plists={"loki": "/opt/homebrew/bin/loki"},
            existing_pins={"loki": "/opt/homebrew/bin/loki|oldhash|1:100:1700000000:4096"},
            launchctl_states={"loki": "running"},
            codesign_map={"/opt/homebrew/bin/loki": (0, "CDHash=newhash\n")},
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertTrue(any(c.startswith("bootout ") for c in calls), calls)
        self.assertTrue(any(c.startswith("bootstrap ") for c in calls), calls)
        self.assertEqual(pins["loki"], "/opt/homebrew/bin/loki|newhash|1:100:1700000000:4096")

    def test_stopped_agent_repins_even_when_binary_unchanged(self):
        fp = "/opt/homebrew/bin/loki|abc123|1:100:1700000000:4096"
        proc, calls, pins = self.run_block(
            agents=["loki"],
            plists={"loki": "/opt/homebrew/bin/loki"},
            existing_pins={"loki": fp},
            launchctl_states={"loki": "exited"},
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertTrue(any(c.startswith("bootstrap ") for c in calls), calls)
        self.assertEqual(pins["loki"], fp)

    def test_failed_bootstrap_does_not_overwrite_pin(self):
        old_fp = "/opt/homebrew/bin/loki|oldhash|1:100:1700000000:4096"
        proc, calls, pins = self.run_block(
            agents=["loki"],
            plists={"loki": "/opt/homebrew/bin/loki"},
            existing_pins={"loki": old_fp},
            launchctl_states={"loki": "running"},
            codesign_map={"/opt/homebrew/bin/loki": (0, "CDHash=newhash\n")},
            bootstrap_fail={"org.nixos.loki"},
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("WARNING: could not bootstrap org.nixos.loki", proc.stderr)
        self.assertEqual(pins["loki"], old_fp)

    def test_unsigned_homebrew_script_does_not_abort_activation(self):
        proc, calls, pins = self.run_block(
            agents=["wrapper"],
            plists={"wrapper": "/opt/homebrew/bin/wrapper"},
            launchctl_states={"wrapper": "running"},
            codesign_map={"/opt/homebrew/bin/wrapper": (1, "code object is not signed at all\n")},
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertTrue(any(c.startswith("bootstrap ") for c in calls), calls)
        self.assertEqual(pins["wrapper"], "/opt/homebrew/bin/wrapper||1:100:1700000000:4096")

    def test_non_homebrew_program_arg0_falls_back_to_repin_and_clears_stale_pin(self):
        proc, calls, pins = self.run_block(
            agents=["wrapped"],
            plists={"wrapped": "/nix/store/abc-wrapper/bin/run"},
            existing_pins={"wrapped": "stale-fp"},
            launchctl_states={"wrapped": "running"},
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertTrue(any(c.startswith("bootstrap ") for c in calls), calls)
        self.assertNotIn("wrapped", pins)


if __name__ == "__main__":
    unittest.main()
