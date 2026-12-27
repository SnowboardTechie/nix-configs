#!/usr/bin/env python3
"""services.snowboardtechie-said-sync: the X quote sync's launchd agent,
refusals, node_exporter wiring and alert rules.

The module is evaluated through a `path:` flake reference so uncommitted
changes are evaluated as on disk. The rules are checked with the real
promtool. Nothing is activated, started or published.
"""
import json
import subprocess
import tempfile
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOME = "/Users/bryan"
SITE = f"{HOME}/code/snowboardtechie-site"
TOKEN = f"{HOME}/.secrets/snowboardtechie-site/x-bearer.env"
STATE = f"{HOME}/.local/state/snowboardtechie-site/said-state.json"
METRICS = f"{HOME}/.local/state/snowboardtechie-site/metrics"
DEST = "agent@snowboardtechie.com:/var/www/my_webapp/www/said.json"
SSH = (f"-o BatchMode=yes -o IdentitiesOnly=yes -i {HOME}/.ssh/yunohost-agent "
       "-o HostKeyAlias=[git.snowboardtechie.com]:5518 -p 5518")
NODE = r"^/nix/store/[a-z0-9]{32}-nodejs-slim-24[^/]*/bin/node$"
AUTH, FAILED, OVERDUE = (f"SnowboardtechieSaidSync{n}" for n in ("AuthFailed", "Failed", "Overdue"))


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
        agent = agents.snowboardtechie-said-sync.serviceConfig;
        monitoring = config.services.monitoring;
        rules = builtins.filter (r: lib.hasPrefix "SnowboardtechieSaidSync" r.alert) monitoring.extraAlertRules;
      in {expr}
    """


@cache
def studio(expr, extra="{ }"):
    return json.loads(nix("eval", "--json", "--impure", "--expr", studio_expr(expr, extra)))


def option(name, value):
    return f"{{ services.snowboardtechie-said-sync.{name} = lib.mkForce {value}; }}"


def failures(extra):
    return studio("map (a: a.message) (builtins.filter (a: !a.assertion) config.assertions)", extra)


@cache
def realised():
    """The generated rules in a rule file, and promtool, built locally."""
    out = nix("build", "--no-link", "--print-out-paths", "--impure", "--expr", studio_expr("""
      pkgs.writeText "said-sync-paths.json" (builtins.toJSON {
        rules = pkgs.writeText "said-sync-rules.json" (builtins.toJSON {
          groups = [ { name = "said-sync"; inherit rules; } ];
        });
        promtool = "${pkgs.prometheus.cli}/bin/promtool";
      })
    """))
    return json.loads(Path(out.strip().splitlines()[-1]).read_text())


class Options(unittest.TestCase):
    def test_defaults_and_disabled_without_monitoring(self):
        # mbp does not import the monitoring module; the module still evaluates.
        expr = f"""
          let
            flake = builtins.getFlake "path:{REPO}";
            mbp = extra: (flake.darwinConfigurations.mbp.extendModules {{
              modules = [ flake.modules.darwin.snowboardtechie-said-sync extra ];
            }});
            off = mbp {{ }};
            on = mbp {{ services.snowboardtechie-said-sync.enable = true; }};
            agent = c: c.config.launchd.user.agents ? snowboardtechie-said-sync;
          in {{
            options = removeAttrs off.config.services.snowboardtechie-said-sync [ "_module" ];
            monitoring = off.options.services ? monitoring;
            off = agent off;
            on = agent on;
          }}
        """
        got = json.loads(nix("eval", "--json", "--impure", "--expr", expr))
        self.assertEqual({
            "options": {
                "enable": False, "repoPath": SITE, "username": "SnowboardTechie", "tokenFile": TOKEN,
                "stateFile": STATE, "metricsDir": METRICS, "intervalSeconds": 3600,
                "ollamaUrl": "http://127.0.0.1:11434", "ollamaModel": "qwen4-35b-a3b-obliterated:mxfp8",
                "deployDest": DEST, "deploySsh": SSH,
            },
            "monitoring": False, "off": False, "on": True,
        }, got)

    def test_disabled_declares_nothing(self):
        got = studio(f"""{{
          agent = agents ? snowboardtechie-said-sync;
          inherit rules;
          textfile = lib.elem "{METRICS}" monitoring.nodeExporter.textfileDirectories;
        }}""", option("enable", "false"))
        self.assertEqual({"agent": False, "rules": [], "textfile": False}, got)

    def test_nixos_aspect_is_a_stub(self):
        got = json.loads(nix("eval", "--json", "--impure", "--expr",
                             f'(builtins.getFlake "path:{REPO}").modules.nixos ? snowboardtechie-said-sync'))
        self.assertTrue(got)


class Agent(unittest.TestCase):
    def test_studio_enables_it_with_no_failed_assertion(self):
        self.assertTrue(studio("config.services.snowboardtechie-said-sync.enable"))
        self.assertEqual([], failures("{ }"))

    def test_runs_the_site_script_on_nix_node(self):
        agent = studio("agent")
        self.assertEqual("org.nixos.snowboardtechie-said-sync", agent["Label"])
        node, *rest = agent["ProgramArguments"]
        self.assertRegex(node, NODE)
        self.assertNotIn("/opt/homebrew", json.dumps(agent), "a store Node is never re-pinned by base/homebrew.nix")
        self.assertEqual([
            f"{SITE}/scripts/sync-said.mjs",
            "--username", "SnowboardTechie",
            "--token-file", TOKEN,
            "--state-file", STATE,
            "--metrics-dir", METRICS,
            "--ollama-url", "http://127.0.0.1:11434",
            "--ollama-model", "qwen4-35b-a3b-obliterated:mxfp8",
            "--dest", DEST,
            "--ssh", SSH,
        ], rest)
        self.assertEqual(SITE, agent["WorkingDirectory"])

    def test_schedule_priority_and_logs(self):
        agent = studio("agent")
        self.assertTrue(agent["RunAtLoad"])
        self.assertIsNone(agent["KeepAlive"])
        self.assertEqual(3600, agent["StartInterval"])
        self.assertEqual("Background", agent["ProcessType"])
        self.assertTrue(agent["LowPriorityIO"])
        self.assertEqual(10, agent["Nice"])
        self.assertEqual(120, agent["ExitTimeOut"])
        self.assertEqual("/tmp/snowboardtechie-said-sync.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/snowboardtechie-said-sync.error.log", agent["StandardErrorPath"])

    def test_environment_and_no_secret(self):
        agent = studio("agent")
        self.assertEqual({"HOME": HOME, "PATH": "/usr/bin:/bin:/run/current-system/sw/bin"},
                         agent["EnvironmentVariables"])
        plist = json.dumps(agent)
        # The token's path and nothing that looks like a token or a key.
        self.assertEqual(1, plist.count(TOKEN))
        self.assertNotRegex(plist, r"(?i)bearer[ =]|AAAAAAAA|PRIVATE KEY|token=")
        self.assertEqual(1, plist.count("/nix/store/"), "only the Node binary is a store path")

    def test_settings_follow_the_options(self):
        extra = """{ services.snowboardtechie-said-sync = {
          intervalSeconds = 300; username = "other_1"; ollamaUrl = "http://localhost:1234"; }; }"""
        self.assertEqual([], failures(extra))
        agent = studio("agent", extra)
        self.assertEqual(300, agent["StartInterval"])
        self.assertIn("other_1", agent["ProgramArguments"])
        self.assertIn("http://localhost:1234", agent["ProgramArguments"])
        self.assertIn("> 900", {r["alert"]: r["expr"] for r in studio("rules", extra)}[OVERDUE])


class Refusals(unittest.TestCase):
    def check(self, name, value, message):
        with self.subTest(option=name, value=value):
            got = failures(option(name, value))
            self.assertTrue(any("snowboardtechie-said-sync" in m and message in m for m in got), got)

    def test_store_paths(self):
        for name in ("repoPath", "tokenFile", "stateFile", "metricsDir"):
            self.check(name, '"/nix/store/x-said"', "never store paths")

    def test_unsafe_paths(self):
        for name in ("repoPath", "tokenFile", "stateFile", "metricsDir"):
            self.check(name, '"relative/said"', "normalized absolute paths")
            self.check(name, '"/Users/bryan/../said"', "normalized absolute paths")
        # node_exporter's own type refuses whitespace in metricsDir first.
        for name in ("repoPath", "tokenFile", "stateFile"):
            self.check(name, '"/Users/bryan/a b"', "normalized absolute paths")
            self.check(name, '"/Users/bryan/a\\nb"', "normalized absolute paths")

    def test_interval(self):
        self.check("intervalSeconds", "299", "at least 300 seconds")

    def test_username(self):
        for value in ('""', '"@SnowboardTechie"', '"has space"', '"sixteen_letters_"', '"name\\n"'):
            self.check("username", value, "username must be")

    def test_deploy_dest(self):
        for value in ("snowboardtechie.com:/www/said.json", "agent@host:www/said.json", "agent@host:/www/index.html",
                      "agent@host:/www/saidXjson", "agent@host:/w w/said.json", "agent@host:/www/said.json.bak",
                      "/www/said.json", "agent@host:/www/$(id)/said.json", "-oProxyCommand=id@host:/www/said.json",
                      "agent@host:/www/not_said.json"):
            self.check("deployDest", json.dumps(value), "deployDest must be")

    def test_ollama_url(self):
        for value in ("http://192.168.1.3:11434", "http://127.0.0.1.example.com:80", "127.0.0.1:11434",
                      "http://127.0.0.1:11434@evil.example.com", "http://127.0.0.1:", "https://",
                      "https://ollama.example.com/a b"):
            self.check("ollamaUrl", json.dumps(value), "ollamaUrl must be")
        self.assertEqual([], failures(option("ollamaUrl", '"https://ollama.example.com"')))


class Monitoring(unittest.TestCase):
    INSTANCE = {"instance": "localhost:9100", "job": "node_exporter"}

    def test_metrics_dir_reaches_node_exporter_once(self):
        self.assertEqual(1, studio("monitoring.nodeExporter.textfileDirectories").count(METRICS))
        args = studio("agents.node-exporter.serviceConfig.ProgramArguments")
        self.assertEqual(1, args.count(f"--collector.textfile.directory={METRICS}"))

    def test_rules(self):
        rules = studio("rules")
        self.assertEqual([
            (AUTH, "snowboardtechie_said_sync_auth_failed == 1", "5m"),
            (FAILED, "snowboardtechie_said_sync_success == 0 unless on() snowboardtechie_said_sync_auth_failed == 1", "2h"),
            (OVERDUE, "time() - snowboardtechie_said_sync_last_success_timestamp_seconds > 10800", "15m"),
        ], [(r["alert"], r["expr"], r["for"]) for r in rules])
        for rule in rules:
            with self.subTest(alert=rule["alert"]):
                self.assertEqual({"severity": "warning"}, rule["labels"])
                description = rule["annotations"]["description"]
                self.assertIn("/tmp/snowboardtechie-said-sync.error.log", description)
                self.assertIn(f"node {SITE}/scripts/sync-said.mjs --dry-run", description)

    def test_promtool_accepts_the_rules(self):
        paths = realised()
        result = subprocess.run([paths["promtool"], "check", "rules", paths["rules"]], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("3 rules found", result.stdout)

    def case(self, success, auth, last_success, *expectations):
        """One minute per sample. expectations: (time, the alerts firing then)."""
        labels = ",".join(f'{k}="{v}"' for k, v in self.INSTANCE.items())
        annotations = {r["alert"]: r["annotations"] for r in studio("rules")}
        return {
            "interval": "1m",
            "input_series": [{"series": f"snowboardtechie_said_sync_{name}{{{labels}}}", "values": values}
                             for name, values in (("success", success), ("auth_failed", auth),
                                                  ("last_success_timestamp_seconds", last_success))],
            "alert_rule_test": [
                {"eval_time": time, "alertname": alert, "exp_alerts": [
                    {"exp_labels": {**self.INSTANCE, "severity": "warning"}, "exp_annotations": annotations[alert]},
                ] if alert in firing else []}
                for time, firing in expectations for alert in (AUTH, FAILED, OVERDUE)],
        }

    def promtool_test(self, *cases):
        paths = realised()
        spec = {"rule_files": [paths["rules"]], "evaluation_interval": "1m", "tests": list(cases)}
        with tempfile.TemporaryDirectory() as tmp:
            test_file = Path(tmp) / "said-sync-rule-test.json"
            test_file.write_text(json.dumps(spec))
            result = subprocess.run([paths["promtool"], "test", "rules", str(test_file)], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_healthy_is_silent(self):
        self.promtool_test(self.case("1x400", "0x400", "0+60x400", ("10m", ()), ("6h", ())))

    def test_auth_failure_fires_and_suppresses_failed(self):
        self.promtool_test(self.case("0x400", "1x400", "0+60x400",
                                     ("4m", ()), ("6m", (AUTH,)), ("3h", (AUTH,)), ("6h", (AUTH,))))

    def test_other_failure_fires_after_two_hours_and_clears(self):
        self.promtool_test(self.case("0x150 1x100", "0x250", "0+60x250",
                                     ("1h", ()), ("119m", ()), ("121m", (FAILED,)), ("155m", ())))

    def test_failed_takes_over_once_authorization_returns(self):
        self.promtool_test(self.case("0x400", "1x60 0x340", "0+60x400",
                                     ("1h", (AUTH,)), ("2h", ()), ("185m", (FAILED,))))

    def test_overdue_fires_after_three_intervals_and_clears(self):
        # Success stops at 0 s: over 10800 s from 181m, firing 15 minutes later.
        self.promtool_test(self.case("1x400", "0x400", "0x220 13260+60x180",
                                     ("3h", ()), ("195m", ()), ("197m", (OVERDUE,)), ("222m", ())))


if __name__ == "__main__":
    unittest.main()
