#!/usr/bin/env python3
"""services.planning-rex: the dedicated Planning Rex host launchd user agent.

Evaluated through a `path:` flake reference so uncommitted changes are tested
directly on disk. Nothing is activated or started.
"""
import json
import re
import subprocess
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CHECKOUT = "/Users/bryan/code/durable-pi-workspace"
STATE_DIR = "/Users/bryan/.local/state/pi-durable/planning-rex"


def nix(*args):
    result = subprocess.run(["nix", *args], cwd=REPO, text=True, capture_output=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr[-4000:])
    return result.stdout


def studio_expr(expr, extra="{ }"):
    return f"""
      let
        flake = builtins.getFlake "path:{REPO}";
        studio = flake.darwinConfigurations.studio;
        inherit (studio) pkgs;
        inherit (pkgs) lib;
        config = (studio.extendModules {{ modules = [ {extra} ]; }}).config;
        agent = config.launchd.user.agents.planning-rex.serviceConfig;
      in {expr}
    """


@cache
def studio(expr, extra="{ }"):
    return json.loads(nix("eval", "--json", "--impure", "--expr", studio_expr(expr, extra)))


def refused(extra):
    return subprocess.run(
        ["nix", "eval", "--json", "--impure", "--expr", studio_expr("config.launchd.user.agents.planning-rex.serviceConfig", extra)],
        cwd=REPO,
        text=True,
        capture_output=True,
    )


class PlanningRexAgent(unittest.TestCase):
    def test_studio_enables_planning_rex_foreground_agent(self):
        self.assertTrue(studio("config.services.planning-rex.enable"))
        agent = studio("agent")
        self.assertEqual("org.nixos.planning-rex", agent["Label"])
        self.assertEqual(
            ["/bin/bash", f"{CHECKOUT}/rex-tui/scripts/planning-rex-host.sh", "run"],
            agent["ProgramArguments"],
        )
        self.assertEqual(CHECKOUT, agent["WorkingDirectory"])
        self.assertTrue(agent["RunAtLoad"])
        self.assertTrue(agent["KeepAlive"])
        self.assertEqual(30, agent["ThrottleInterval"])
        self.assertEqual(15, agent["ExitTimeOut"])
        self.assertEqual("/tmp/planning-rex.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/planning-rex.error.log", agent["StandardErrorPath"])

    def test_environment_passes_host_settings_without_secrets(self):
        env = studio("agent")["EnvironmentVariables"]
        self.assertEqual({"HOME", "PATH", "STATE_DIR", "TAILSCALE_HOSTNAME", "PLANNING_WORK_DIR"}, set(env))
        self.assertEqual("/Users/bryan", env["HOME"])
        self.assertEqual(STATE_DIR, env["STATE_DIR"])
        self.assertEqual("planning-rex", env["TAILSCALE_HOSTNAME"])
        self.assertEqual(CHECKOUT, env["PLANNING_WORK_DIR"])
        path_parts = env["PATH"].split(":")
        self.assertIn("/Users/bryan/.local/bin", path_parts)
        self.assertIn("/run/current-system/sw/bin", path_parts)
        self.assertIn("/opt/homebrew/bin", path_parts)

    def test_not_in_homebrew_repin_list(self):
        post = studio("config.system.activationScripts.postActivation.text")
        match = re.search(r"^for brew_agent in (.*); do$", post, re.M)
        self.assertIsNotNone(match)
        self.assertNotIn("planning-rex", match.group(1).split())

    def test_options_customize_command_and_environment(self):
        agent = studio(
            "agent",
            """{
              services.planning-rex = {
                checkout = lib.mkForce "/tmp/alt-ws";
                stateDir = lib.mkForce "/tmp/alt-state";
                tailscaleHostname = lib.mkForce "planning-rex-dev";
                localOnly = lib.mkForce true;
                workDir = lib.mkForce "/tmp/alt-work";
                planningApiUrl = lib.mkForce "https://alt.example.ts.net:8792";
              };
            }""",
        )
        self.assertEqual(
            ["/bin/bash", "/tmp/alt-ws/rex-tui/scripts/planning-rex-host.sh", "run", "--local-only"],
            agent["ProgramArguments"],
        )
        self.assertEqual("/tmp/alt-ws", agent["WorkingDirectory"])
        env = agent["EnvironmentVariables"]
        self.assertEqual("/tmp/alt-state", env["STATE_DIR"])
        self.assertEqual("planning-rex-dev", env["TAILSCALE_HOSTNAME"])
        self.assertEqual("/tmp/alt-work", env["PLANNING_WORK_DIR"])
        self.assertEqual("https://alt.example.ts.net:8792", env["PLANNING_API_URL"])

    def test_disabled_declares_no_agent(self):
        agents = studio("builtins.attrNames config.launchd.user.agents", "{ services.planning-rex.enable = lib.mkForce false; }")
        self.assertNotIn("planning-rex", agents)

    def test_invalid_option_values_are_refused(self):
        for bad in (
            '{ services.planning-rex.checkout = lib.mkForce "relative/path"; }',
            '{ services.planning-rex.stateDir = lib.mkForce "/path with spaces"; }',
            '{ services.planning-rex.tailscaleHostname = lib.mkForce "Bad_Host!"; }',
            '{ services.planning-rex.workDir = lib.mkForce "relative/work"; }',
            '{ services.planning-rex.planningApiUrl = lib.mkForce "ftp://invalid.example:8792"; }',
        ):
            with self.subTest(bad=bad):
                res = refused(bad)
                self.assertNotEqual(0, res.returncode, f"expected refusal for {bad}")

    def test_nixos_stub_exists(self):
        has_stub = studio('(builtins.getFlake "path:' + str(REPO) + '").modules.nixos ? planning-rex')
        self.assertTrue(has_stub)


if __name__ == "__main__":
    unittest.main()
