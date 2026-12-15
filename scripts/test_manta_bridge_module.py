#!/usr/bin/env python3
"""services.manta-bridge: the Supernote Manta bridge's launchd agent, Serve
route, content probe and Studio's `adb`.

The module is evaluated through a `path:` flake reference so uncommitted
changes are evaluated as on disk. The Serve block is only read; nothing is
activated, started or exposed.
"""
import json
import subprocess
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOME = "/Users/bryan"
DEPLOYMENT = f"{HOME}/.local/share/pi-durable/sgg-deployment"
CONFIG = f"{HOME}/.config/pi-durable/manta-bridge.json"
TOKEN = f"{HOME}/.secrets/pi-durable/manta-bridge.env"
SERVE = "# === manta-bridge: bridge via Tailscale Serve ==="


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
        agents = config.launchd.user.agents;
        agent = agents.manta-bridge.serviceConfig;
        activation = config.system.activationScripts.extraActivation.text;
        probes = config.services.monitoring.blackbox.contentProbes;
      in {expr}
    """


@cache
def studio(expr, extra="{ }"):
    return json.loads(nix("eval", "--json", "--impure", "--expr", studio_expr(expr, extra)))


def refused(extra):
    return subprocess.run(["nix", "eval", "--impure", "--expr",
                           studio_expr("config.system.build.toplevel.drvPath", extra)],
                          cwd=REPO, text=True, capture_output=True)


def failures(extra):
    return studio("map (a: a.message) (builtins.filter (a: !a.assertion) config.assertions)", extra)


def block(script, heading):
    start = script.index(heading)
    end = script.index("fi\n", start)
    return script[start:end]


class Options(unittest.TestCase):
    def test_defaults(self):
        expr = """
          let
            flake = builtins.getFlake "path:{repo}";
            mbp = flake.darwinConfigurations.mbp.extendModules {{ modules = [ flake.modules.darwin.manta-bridge ]; }};
            c = mbp.config.services.manta-bridge;
          in {{
            inherit (c) enable host port tailscaleHttpsPort deploymentPath configPath tokenEnvFile;
            node = c.package.name;
            agents = builtins.filter (n: n == "manta-bridge") (builtins.attrNames mbp.config.launchd.user.agents);
          }}
        """.format(repo=REPO)
        got = json.loads(nix("eval", "--json", "--impure", "--expr", expr))
        node = got.pop("node")
        self.assertTrue(node.startswith("nodejs-slim-24"), node)
        self.assertEqual({
            "enable": False, "host": "127.0.0.1", "port": 8794, "tailscaleHttpsPort": 8794,
            "deploymentPath": DEPLOYMENT, "configPath": CONFIG, "tokenEnvFile": TOKEN,
            "agents": [],
        }, got)

    def test_studio_enables_it_on_8794(self):
        got = studio("{ inherit (config.services.manta-bridge) enable port tailscaleHttpsPort host; failed = "
                     "map (a: a.message) (builtins.filter (a: !a.assertion) config.assertions); }")
        self.assertEqual({"enable": True, "port": 8794, "tailscaleHttpsPort": 8794, "host": "127.0.0.1",
                          "failed": []}, got)


class Agent(unittest.TestCase):
    def test_runs_nix_node_on_the_deployment_entrypoint(self):
        agent = studio("agent")
        self.assertEqual("org.nixos.pi-durable-manta-bridge", agent["Label"])
        node, *rest = agent["ProgramArguments"]
        self.assertRegex(node, r"^/nix/store/[a-z0-9]{32}-nodejs-slim-24[^/]*/bin/node$")
        self.assertEqual([f"{DEPLOYMENT}/dist/workspaces/manta/src/main.js", "--config", CONFIG], rest)
        self.assertNotIn("/opt/homebrew", node, "a store Node is never re-pinned by base/homebrew.nix")
        self.assertEqual(DEPLOYMENT, agent["WorkingDirectory"])

    def test_restartable_with_kickstart(self):
        agent = studio("agent")
        self.assertTrue(agent["RunAtLoad"])
        self.assertTrue(agent["KeepAlive"])
        self.assertEqual(10, agent["ThrottleInterval"])
        self.assertEqual(30, agent["ExitTimeOut"])
        self.assertEqual("/tmp/pi-durable-manta-bridge.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-manta-bridge.error.log", agent["StandardErrorPath"])

    def test_environment_carries_paths_never_the_token(self):
        env = studio("agent")["EnvironmentVariables"]
        self.assertEqual({"HOME": HOME, "MANTA_BRIDGE_CONFIG": CONFIG, "MANTA_BRIDGE_TOKEN_ENV_FILE": TOKEN}, env)
        self.assertNotIn("MANTA_BRIDGE_TOKEN", env)

    def test_no_secret_enters_the_store(self):
        # Everything the agent's plist and activation carry: only paths to the
        # runtime files, never their content, and nothing under /nix/store
        # names the config or the token.
        got = studio("""{
          plist = builtins.toJSON agent;
          serve = activation;
          storeRefs = builtins.filter (lib.hasPrefix "/nix/store/") agent.ProgramArguments;
        }""")
        self.assertEqual(1, len(got["storeRefs"]), "only the Node binary is a store path")
        for text in (got["plist"], got["serve"]):
            self.assertNotRegex(text, r"MANTA_BRIDGE_TOKEN=")
            self.assertNotRegex(text, r"\b[0-9a-f]{64}\b")
        for path in (CONFIG, TOKEN):
            self.assertFalse(path.startswith("/nix/store"))
        self.assertTrue(failures('{ services.manta-bridge.tokenEnvFile = lib.mkForce "/nix/store/x-manta.env"; }'))

    def test_disabled_declares_nothing(self):
        got = studio("""{
          agent = agents ? manta-bridge;
          probe = probes ? "Manta Bridge";
          serve = lib.hasInfix "manta-bridge" activation;
        }""", "{ services.manta-bridge.enable = lib.mkForce false; }")
        self.assertEqual({"agent": False, "probe": False, "serve": False}, got)


class Serve(unittest.TestCase):
    def test_tailnet_only_https_on_8794_to_loopback(self):
        serve = block(studio("activation"), SERVE)
        self.assertIn("serve \\", serve)
        self.assertIn("--bg", serve)
        self.assertIn("--https=8794", serve)
        self.assertIn("http://127.0.0.1:8794;", serve)
        self.assertNotIn("funnel", serve.lower())
        self.assertNotIn("0.0.0.0", serve)
        self.assertNotIn("--tcp", serve)

    def test_no_firewall_exception(self):
        script = studio("activation")
        node = studio("agent")["ProgramArguments"][0]
        firewall = [line for line in script.splitlines() if "socketfilterfw" in line]
        self.assertFalse([line for line in firewall if "manta" in line or line.rstrip().endswith(node)])

    def test_null_port_publishes_nothing(self):
        script = studio("activation", "{ services.manta-bridge.tailscaleHttpsPort = lib.mkForce null; }")
        self.assertNotIn(SERVE, script)
        self.assertNotIn("--https=8794", script)

    def test_refusals(self):
        for extra, message in (
            ('{ services.manta-bridge.host = lib.mkForce "0.0.0.0"; }', "must be 127.0.0.1"),
            ('{ services.manta-bridge.host = lib.mkForce "100.121.238.48"; }', "must be 127.0.0.1"),
            ("{ services.tailscale.enable = lib.mkForce false; }", "requires services.tailscale"),
            ('{ services.manta-bridge.configPath = lib.mkForce "/Users/bryan/x y.json"; }', "normalized absolute paths"),
            ('{ services.manta-bridge.tokenEnvFile = lib.mkForce "relative.env"; }', "normalized absolute paths"),
            ('{ services.manta-bridge.deploymentPath = lib.mkForce "/Users/bryan/../x"; }', "normalized absolute paths"),
        ):
            with self.subTest(extra=extra):
                result = refused(extra)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(message, result.stderr)


class Studio(unittest.TestCase):
    def test_probe(self):
        self.assertEqual(
            {"url": "http://127.0.0.1:8794/metrics", "bodyMatches": "(?m)^manta_bridge_ready 1$", "timeout": "5s"},
            studio('probes."Manta Bridge"'))

    def test_adb_is_installed(self):
        got = studio("""{
          android = lib.any (p: (p.pname or "") == "android-tools") config.environment.systemPackages;
          adb = lib.elem pkgs.android-tools config.environment.systemPackages;
        }""")
        self.assertEqual({"android": True, "adb": True}, got)

    def test_8794_is_unique_to_the_bridge(self):
        # No other module in the tree names 8794.
        hits = subprocess.run(["grep", "-rlw", "--include=*.nix", "8794", "modules"], cwd=REPO, text=True, capture_output=True).stdout.split()
        self.assertEqual(sorted(["modules/hosts/studio.nix", "modules/services/manta-bridge.nix"]), sorted(hits))
        serve_ports = [line for line in studio("activation").splitlines() if "--https=8794" in line]
        self.assertEqual(1, len(serve_ports))


if __name__ == "__main__":
    unittest.main()
