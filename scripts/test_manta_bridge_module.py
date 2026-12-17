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
METRICS = f"{HOME}/.local/state/supernote-private-cloud/metrics"
CLOUD_TOKEN = f"{HOME}/.secrets/pi-durable/supernote-cloud.env"
MERMAID_VERSION = "11.17.2"
MERMAID_HASH = "sha256-WB7X10vZBI0OOpE2OSfXLvIpQtdyJUayf3zCnjU5Drg="
CLIP_TOKEN = f"{HOME}/.secrets/pi-durable/manta-clip.env"
X_OAUTH = f"{HOME}/.secrets/pi-durable/x-oauth.json"
CLIP_INBOX = f"{HOME}/.local/state/pi-durable/manta-bridge/clip-inbox"
CLI = f"{DEPLOYMENT}/dist/workspaces/manta/src/cli.js"
NODE = r"^/nix/store/[a-z0-9]{32}-nodejs-slim-24[^/]*/bin/node$"
DEFUDDLE = r"^/nix/store/[a-z0-9]{32}-defuddle-[^/]+/bin/defuddle$"
QRENCODE = r"^/nix/store/[a-z0-9]{32}-qrencode-[^/]+/bin/qrencode$"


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
        sync = agents.manta-vault-sync.serviceConfig;
        xsync = agents.manta-x-sync.serviceConfig;
        clip = agents.manta-clip-worker.serviceConfig;
        rules = config.services.monitoring.extraAlertRules;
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
            inherit (c) enable port tailscaleHttpsPort deploymentPath configPath tokenEnvFile;
            vaultSync = {{ inherit (c.vaultSync) enable intervalSeconds metricsDir privateCloudTokenEnvFile; }};
            readingQueue = {{
              inherit (c.readingQueue) enable xSyncIntervalSeconds clipTokenEnvFile xOauthStateFile clipInboxDir;
              defuddle = c.readingQueue.defuddlePackage == mbp.pkgs.defuddle;
              qrencode = c.readingQueue.qrencodePackage == mbp.pkgs.qrencode;
            }};
            agents = builtins.filter (n: builtins.elem n [ "manta-bridge" "manta-vault-sync" "manta-x-sync" "manta-clip-worker" ])
              (builtins.attrNames mbp.config.launchd.user.agents);
          }}
        """.format(repo=REPO)
        got = json.loads(nix("eval", "--json", "--impure", "--expr", expr))
        self.assertEqual({
            "enable": False, "port": 8794, "tailscaleHttpsPort": None,
            "deploymentPath": DEPLOYMENT, "configPath": CONFIG, "tokenEnvFile": TOKEN,
            "vaultSync": {"enable": False, "intervalSeconds": 900, "metricsDir": METRICS,
                          "privateCloudTokenEnvFile": CLOUD_TOKEN},
            "readingQueue": {"enable": False, "xSyncIntervalSeconds": 3600, "clipTokenEnvFile": CLIP_TOKEN,
                             "xOauthStateFile": X_OAUTH, "clipInboxDir": CLIP_INBOX,
                             "defuddle": True, "qrencode": True},
            "agents": [],
        }, got)

    def test_studio_enables_it_on_8794(self):
        got = studio("{ inherit (config.services.manta-bridge) enable port tailscaleHttpsPort; "
                     "readingQueue = config.services.manta-bridge.readingQueue.enable; failed = "
                     "map (a: a.message) (builtins.filter (a: !a.assertion) config.assertions); }")
        self.assertEqual({"enable": True, "port": 8794, "tailscaleHttpsPort": 8794, "readingQueue": True,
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

    def test_environment_is_home_and_mermaid_only(self):
        # The bridge finds its token file through the config's token_env_file.
        env = studio("agent")["EnvironmentVariables"]
        self.assertEqual({"HOME", "MANTA_MERMAID_JS"}, set(env))
        self.assertEqual(HOME, env["HOME"])
        self.assertRegex(env["MANTA_MERMAID_JS"], rf"^/nix/store/[a-z0-9]{{32}}-mermaid-{MERMAID_VERSION}\.min\.js$")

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
        self.assertTrue(failures('{ services.manta-bridge.tokenEnvFile = lib.mkForce "/nix/store/x-manta.env"; }'))

    def test_disabled_declares_nothing(self):
        got = studio("""{
          agent = agents ? manta-bridge;
          probe = probes ? "Manta Bridge";
          serve = lib.hasInfix "manta-bridge" activation;
          sync = agents ? manta-vault-sync;
          xsync = agents ? manta-x-sync;
          clip = agents ? manta-clip-worker;
          tools = builtins.filter (p: p == pkgs.defuddle || p == pkgs.qrencode) config.environment.systemPackages;
          mermaid = config.environment.etc ? "manta-bridge/mermaid.min.js";
          alerts = builtins.filter (r: lib.hasPrefix "MantaVaultSync" r.alert || lib.hasPrefix "MantaXSync" r.alert) rules;
        }""", "{ services.manta-bridge.enable = lib.mkForce false; }")
        self.assertEqual({"agent": False, "probe": False, "serve": False, "sync": False, "mermaid": False,
                          "xsync": False, "clip": False, "tools": [], "alerts": []}, got)


class Mermaid(unittest.TestCase):
    def test_pinned_bundle_by_hash(self):
        got = studio("""{
          url = config.services.manta-bridge.mermaidJs.url;
          hash = config.services.manta-bridge.mermaidJs.outputHash;
          name = config.services.manta-bridge.mermaidJs.name;
        }""")
        self.assertEqual(f"https://cdn.jsdelivr.net/npm/mermaid@{MERMAID_VERSION}/dist/mermaid.min.js", got["url"])
        self.assertEqual(MERMAID_HASH, got["hash"])
        self.assertEqual(f"mermaid-{MERMAID_VERSION}.min.js", got["name"])

    def test_stable_etc_link_and_same_bundle_everywhere(self):
        got = studio("""{
          etc = "${config.environment.etc."manta-bridge/mermaid.min.js".source}";
          bundle = "${config.services.manta-bridge.mermaidJs}";
          bridge = agent.EnvironmentVariables.MANTA_MERMAID_JS;
          sync = sync.EnvironmentVariables.MANTA_MERMAID_JS;
        }""")
        self.assertEqual({got["bundle"]}, {got["etc"], got["bridge"], got["sync"]})

    def test_null_disables_link_and_env(self):
        got = studio("""{
          etc = config.environment.etc ? "manta-bridge/mermaid.min.js";
          bridge = agent.EnvironmentVariables ? MANTA_MERMAID_JS;
          sync = sync.EnvironmentVariables ? MANTA_MERMAID_JS;
        }""", "{ services.manta-bridge.mermaidJs = lib.mkForce null; }")
        self.assertEqual({"etc": False, "bridge": False, "sync": False}, got)


class VaultSync(unittest.TestCase):
    def test_runs_sync_vaults_on_nix_node(self):
        agent = studio("sync")
        self.assertEqual("org.nixos.manta-vault-sync", agent["Label"])
        node, *rest = agent["ProgramArguments"]
        self.assertRegex(node, r"^/nix/store/[a-z0-9]{32}-nodejs-slim-24[^/]*/bin/node$")
        self.assertEqual([f"{DEPLOYMENT}/dist/workspaces/manta/src/cli.js", "sync-vaults",
                          "--config", CONFIG, "--metrics-dir", METRICS], rest)
        self.assertNotIn("--include-meeting-prep", rest, "the config decides meeting prep, not the plist")

    def test_schedule_and_priority(self):
        agent = studio("sync")
        self.assertTrue(agent["RunAtLoad"])
        self.assertIsNone(agent["KeepAlive"])
        self.assertEqual(900, agent["StartInterval"])
        self.assertEqual("Background", agent["ProcessType"])
        self.assertTrue(agent["LowPriorityIO"])
        self.assertEqual(10, agent["Nice"])
        self.assertIsNone(agent["ThrottleInterval"], "a StartInterval job needs no throttle")
        self.assertEqual(120, agent["ExitTimeOut"])
        self.assertEqual("/tmp/manta-vault-sync.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/manta-vault-sync.error.log", agent["StandardErrorPath"])

    def test_environment_carries_no_secret(self):
        env = studio("sync")["EnvironmentVariables"]
        self.assertEqual({"HOME", "PATH", "MANTA_MERMAID_JS", "MANTA_DEFUDDLE_BIN", "MANTA_QRENCODE_BIN"}, set(env))
        self.assertEqual(
            f"{HOME}/.local/share/uv/tools/supernote/bin:/opt/homebrew/bin:/run/current-system/sw/bin:/usr/bin:/bin",
            env["PATH"])
        plist = studio("builtins.toJSON sync")
        self.assertNotIn("SUPERNOTE_API_KEY", plist)
        self.assertNotIn("supernote-cloud.env", plist, "the token file is named by the config, never the plist")

    def test_metrics_dir_exported_once(self):
        dirs = studio("config.services.monitoring.nodeExporter.textfileDirectories")
        self.assertEqual(1, dirs.count(METRICS))
        moved = studio("config.services.monitoring.nodeExporter.textfileDirectories",
                       f'{{ services.manta-bridge.vaultSync.metricsDir = lib.mkForce "{HOME}/vault-sync-metrics"; }}')
        self.assertIn(f"{HOME}/vault-sync-metrics", moved)
        # Any directory another exporter already gives node_exporter is passed once.
        shared = studio("config.services.monitoring.nodeExporter.textfileDirectories",
                        '{ services.manta-bridge.vaultSync.metricsDir = lib.mkForce "/var/db/fseventsd-watchdog/metrics"; }')
        self.assertEqual(1, shared.count("/var/db/fseventsd-watchdog/metrics"))
        self.assertEqual(len(set(shared)), len(shared))
        args = studio("config.launchd.user.agents.node-exporter.serviceConfig.ProgramArguments")
        self.assertEqual(1, args.count(f"--collector.textfile.directory={METRICS}"))

    def test_alerts(self):
        got = studio('map (r: { inherit (r) alert expr; for = r."for"; }) '
                     '(builtins.filter (r: lib.hasPrefix "MantaVaultSync" r.alert) rules)')
        self.assertEqual([
            {"alert": "MantaVaultSyncFailed", "expr": "manta_vault_sync_success == 0", "for": "15m"},
            {"alert": "MantaVaultSyncOverdue",
             "expr": "time() - manta_vault_sync_last_success_timestamp_seconds > 3600", "for": "15m"},
        ], got)

    def test_disabled_declares_no_agent_or_alerts(self):
        got = studio("""{
          sync = agents ? manta-vault-sync;
          bridge = agents ? manta-bridge;
          alerts = builtins.filter (r: lib.hasPrefix "MantaVaultSync" r.alert) rules;
        }""", "{ services.manta-bridge.vaultSync.enable = lib.mkForce false; }")
        self.assertEqual({"sync": False, "bridge": True, "alerts": []}, got)

    def test_refusals(self):
        for extra, message in (
            ("{ services.manta-bridge.vaultSync.intervalSeconds = lib.mkForce 30; }", "at least 60 seconds"),
            ('{ services.manta-bridge.vaultSync.metricsDir = lib.mkForce "/Users/bryan/a b"; }', "normalized absolute paths"),
            ('{ services.manta-bridge.vaultSync.privateCloudTokenEnvFile = lib.mkForce "x.env"; }', "normalized absolute paths"),
            ('{ services.manta-bridge.vaultSync.privateCloudTokenEnvFile = lib.mkForce "/nix/store/x-cloud.env"; }', "never a store path"),
        ):
            with self.subTest(extra=extra):
                self.assertTrue(any(message in m for m in failures(extra)), failures(extra))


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
        # Every socketfilterfw line is identical with the bridge on and off.
        lines = '(builtins.filter (lib.hasInfix "socketfilterfw") (lib.splitString "\\n" activation))'
        on = studio(lines)
        off = studio(lines, "{ services.manta-bridge.enable = lib.mkForce false; }")
        self.assertTrue(on, "Studio has other firewall exceptions to compare")
        self.assertEqual(off, on)

    def test_null_port_publishes_nothing(self):
        script = studio("activation", "{ services.manta-bridge.tailscaleHttpsPort = lib.mkForce null; }")
        self.assertNotIn(SERVE, script)
        self.assertNotIn("--https=8794", script)

    def test_refusals(self):
        for extra, message in (
            ("{ services.tailscale.enable = lib.mkForce false; }", "requires services.tailscale"),
            ('{ services.manta-bridge.configPath = lib.mkForce "/Users/bryan/x y.json"; }', "normalized absolute paths"),
            ('{ services.manta-bridge.tokenEnvFile = lib.mkForce "relative.env"; }', "normalized absolute paths"),
            ('{ services.manta-bridge.deploymentPath = lib.mkForce "/Users/bryan/../x"; }', "normalized absolute paths"),
        ):
            with self.subTest(extra=extra):
                result = refused(extra)
                self.assertNotEqual(0, result.returncode)
                self.assertIn(message, result.stderr)


class ReadingQueue(unittest.TestCase):
    def test_x_sync_runs_hourly_on_nix_node(self):
        agent = studio("xsync")
        self.assertEqual("org.nixos.manta-x-sync", agent["Label"])
        node, *rest = agent["ProgramArguments"]
        self.assertRegex(node, NODE)
        self.assertEqual([CLI, "reading-queue", "x-sync", "--config", CONFIG, "--metrics-dir", METRICS], rest)
        self.assertEqual(3600, agent["StartInterval"])
        self.assertTrue(agent["RunAtLoad"])
        self.assertIsNone(agent["KeepAlive"])
        self.assertIsNone(agent["WatchPaths"])
        self.assertEqual("Background", agent["ProcessType"])
        self.assertTrue(agent["LowPriorityIO"])
        self.assertEqual(10, agent["Nice"])
        self.assertEqual(DEPLOYMENT, agent["WorkingDirectory"])
        self.assertEqual("/tmp/manta-x-sync.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/manta-x-sync.error.log", agent["StandardErrorPath"])

    def test_clip_worker_watches_the_inbox(self):
        agent = studio("clip")
        self.assertEqual("org.nixos.manta-clip-worker", agent["Label"])
        node, *rest = agent["ProgramArguments"]
        self.assertRegex(node, NODE)
        self.assertEqual([CLI, "reading-queue", "drain-inbox", "--config", CONFIG], rest)
        self.assertEqual([CLIP_INBOX], agent["WatchPaths"])
        self.assertEqual(5, agent["ThrottleInterval"])
        self.assertIsNone(agent["KeepAlive"])
        self.assertIsNone(agent["StartInterval"])
        self.assertTrue(agent["LowPriorityIO"])
        self.assertEqual(10, agent["Nice"])
        self.assertEqual("/tmp/manta-clip-worker.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/manta-clip-worker.error.log", agent["StandardErrorPath"])

    def test_extractor_pins_reach_exactly_the_cli_agents(self):
        got = studio("""{
          sync = sync.EnvironmentVariables;
          xsync = xsync.EnvironmentVariables;
          clip = clip.EnvironmentVariables;
          defuddle = "${pkgs.defuddle}/bin/defuddle";
          qrencode = "${pkgs.qrencode}/bin/qrencode";
        }""")
        for name in ("sync", "xsync", "clip"):
            with self.subTest(agent=name):
                env = got[name]
                self.assertEqual({"HOME", "PATH", "MANTA_MERMAID_JS", "MANTA_DEFUDDLE_BIN", "MANTA_QRENCODE_BIN"}, set(env))
                self.assertRegex(env["MANTA_DEFUDDLE_BIN"], DEFUDDLE)
                self.assertRegex(env["MANTA_QRENCODE_BIN"], QRENCODE)
                self.assertEqual(got["defuddle"], env["MANTA_DEFUDDLE_BIN"])
                self.assertEqual(got["qrencode"], env["MANTA_QRENCODE_BIN"])

    def test_bridge_stays_egress_free(self):
        # The bridge only queues clips: no extractor, no new argv.
        agent = studio("agent")
        self.assertEqual({"HOME", "MANTA_MERMAID_JS"}, set(agent["EnvironmentVariables"]))
        self.assertEqual([f"{DEPLOYMENT}/dist/workspaces/manta/src/main.js", "--config", CONFIG],
                         agent["ProgramArguments"][1:])
        plist = studio("builtins.toJSON agent")
        for needle in ("defuddle", "qrencode", "MANTA_CLIP_TOKEN", "SUPERNOTE_API_KEY"):
            self.assertNotIn(needle, plist)

    def test_no_secret_in_the_plists(self):
        plist = studio("builtins.toJSON [ xsync clip ]")
        for needle in ("MANTA_CLIP_TOKEN", "SUPERNOTE_API_KEY", "manta-clip.env", "x-oauth.json", "supernote-cloud.env"):
            self.assertNotIn(needle, plist)

    def test_tools_on_the_system_path(self):
        got = studio("map (p: lib.elem p config.environment.systemPackages) [ pkgs.defuddle pkgs.qrencode ]")
        self.assertEqual([True, True], got)

    def test_alerts(self):
        got = studio('map (r: { inherit (r) alert expr; for = r."for"; }) '
                     '(builtins.filter (r: lib.hasPrefix "MantaXSync" r.alert) rules)')
        self.assertEqual([
            {"alert": "MantaXSyncAuthFailed", "expr": "manta_x_sync_auth_failed == 1", "for": "5m"},
            {"alert": "MantaXSyncFailed",
             "expr": "manta_x_sync_success == 0 unless on() manta_x_sync_auth_failed == 1", "for": "2h"},
            {"alert": "MantaXSyncOverdue",
             "expr": "time() - manta_x_sync_last_success_timestamp_seconds > 10800", "for": "15m"},
        ], got)

    def test_disabled_declares_nothing_and_leaves_vault_sync_alone(self):
        got = studio("""{
          xsync = agents ? manta-x-sync;
          clip = agents ? manta-clip-worker;
          tools = builtins.filter (p: p == pkgs.defuddle || p == pkgs.qrencode) config.environment.systemPackages;
          alerts = builtins.filter (r: lib.hasPrefix "MantaXSync" r.alert) rules;
          syncEnv = builtins.attrNames sync.EnvironmentVariables;
          syncArgs = builtins.tail sync.ProgramArguments;
        }""", "{ services.manta-bridge.readingQueue.enable = lib.mkForce false; }")
        self.assertEqual({"xsync": False, "clip": False, "tools": [], "alerts": [],
                          "syncEnv": ["HOME", "MANTA_MERMAID_JS", "PATH"],
                          "syncArgs": [CLI, "sync-vaults", "--config", CONFIG, "--metrics-dir", METRICS]}, got)

    def test_refusals(self):
        for extra, message in (
            ("{ services.manta-bridge.vaultSync.enable = lib.mkForce false; }", "requires services.manta-bridge.vaultSync"),
            ("{ services.manta-bridge.readingQueue.xSyncIntervalSeconds = lib.mkForce 60; }", "at least 300 seconds"),
            ('{ services.manta-bridge.readingQueue.clipInboxDir = lib.mkForce "/Users/bryan/a b"; }', "normalized absolute paths"),
            ('{ services.manta-bridge.readingQueue.clipTokenEnvFile = lib.mkForce "clip.env"; }', "normalized absolute paths"),
            ('{ services.manta-bridge.readingQueue.xOauthStateFile = lib.mkForce "/Users/bryan/../x.json"; }', "normalized absolute paths"),
            ('{ services.manta-bridge.readingQueue.clipTokenEnvFile = lib.mkForce "/nix/store/x-clip.env"; }', "never store paths"),
            ('{ services.manta-bridge.readingQueue.xOauthStateFile = lib.mkForce "/nix/store/x-oauth.json"; }', "never store paths"),
        ):
            with self.subTest(extra=extra):
                self.assertTrue(any(message in m for m in failures(extra)), failures(extra))


class Studio(unittest.TestCase):
    def test_probe(self):
        self.assertEqual(
            {"url": "http://127.0.0.1:8794/metrics", "bodyMatches": "(?m)^manta_bridge_ready 1$", "timeout": "5s"},
            studio('probes."Manta Bridge"'))

    def test_adb_is_installed(self):
        self.assertTrue(studio("lib.elem pkgs.android-tools config.environment.systemPackages"))

    def test_8794_is_unique_to_the_bridge(self):
        # No other module in the tree names 8794.
        hits = subprocess.run(["grep", "-rlw", "--include=*.nix", "8794", "modules"], cwd=REPO, text=True, capture_output=True).stdout.split()
        self.assertEqual(sorted(["modules/hosts/studio.nix", "modules/services/manta-bridge.nix"]), sorted(hits))
        serve_ports = [line for line in studio("activation").splitlines() if "--https=8794" in line]
        self.assertEqual(1, len(serve_ports))


if __name__ == "__main__":
    unittest.main()
