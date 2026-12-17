#!/usr/bin/env python3
"""The Claude usage sampler's Prometheus scrape and OpenCode Go's allowance alerts.

durable-pi-workspace#399, then #699: the sampler reads each OpenCode Go window's
share from OpenCode's own usage endpoint (through the model proxy) and exports
it on its loopback /metrics; Prometheus scrapes that and these rules alert at
80% and 95% of any window, and when OpenCode's usage can't be read.

The module is evaluated through a `path:` flake reference so uncommitted
changes are evaluated as on disk. The generated rules are checked with the
Studio's own promtool, including `promtool test rules` on series shaped like
the sampler's /metrics. Nothing is activated or started.
"""
import json
import subprocess
import tempfile
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TARGET = {"instance": "127.0.0.1:8791", "job": "pi-durable-sampler"}

# The Go part of the sampler's /metrics as it writes it (durable-pi-workspace
# #699, 7396910e, read live on Studio 2026-12-17). When readable is 0 the share
# and rate_limited series are absent.
GO_METRICS = """\
# HELP pi_durable_sampler_opencode_go_share The OpenCode Go window's use as a fraction of its limit, as OpenCode reports it.
# TYPE pi_durable_sampler_opencode_go_share gauge
pi_durable_sampler_opencode_go_share{window="5-hour"} 0
pi_durable_sampler_opencode_go_share{window="weekly"} 0.52
pi_durable_sampler_opencode_go_share{window="monthly"} 0
# HELP pi_durable_sampler_opencode_go_rate_limited 1 when OpenCode reports the window rate-limited.
# TYPE pi_durable_sampler_opencode_go_rate_limited gauge
pi_durable_sampler_opencode_go_rate_limited{window="5-hour"} 0
pi_durable_sampler_opencode_go_rate_limited{window="weekly"} 0
pi_durable_sampler_opencode_go_rate_limited{window="monthly"} 0
# HELP pi_durable_sampler_opencode_go_readable 1 when OpenCode Go's usage could be read, else 0.
# TYPE pi_durable_sampler_opencode_go_readable gauge
pi_durable_sampler_opencode_go_readable 1
"""

# Each rule's severity: only 95% is critical.
SEVERITY = {"OpenCodeGoAllowanceHigh": "warning", "OpenCodeGoAllowanceCritical": "critical",
            "OpenCodeGoUsageUnreadable": "warning"}
ALERTS = set(SEVERITY)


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
        flagValue = flag: args: lib.removePrefix flag (lib.findFirst (lib.hasPrefix flag) null args);
        prometheusConfig = flagValue "--config.file="
          config.launchd.daemons.prometheus.serviceConfig.ProgramArguments;
      in {expr}
    """


@cache
def realised(extra="{ }"):
    out = nix("build", "--no-link", "--print-out-paths", "--impure", "--expr", studio_expr("""
      pkgs.writeText "opencode-go-alert-paths.json" (builtins.toJSON {
        prometheusConfig = prometheusConfig;
        promtool = "${pkgs.prometheus.cli}/bin/promtool";
        samplerPort = config.services.pi-durable.sampler.port;
      })
    """, extra))
    return json.loads(Path(out.strip().splitlines()[-1]).read_text())


@cache
def prometheus(extra="{ }"):
    return json.loads(Path(realised(extra)["prometheusConfig"]).read_text())


@cache
def rules(extra="{ }"):
    rule_file = prometheus(extra)["rule_files"][0]
    return rule_file, {r["alert"]: r for g in json.loads(Path(rule_file).read_text())["groups"]
                       for r in g["rules"]}


class Scrape(unittest.TestCase):
    def test_prometheus_scrapes_the_samplers_loopback_metrics(self):
        jobs = {j["job_name"]: j for j in prometheus()["scrape_configs"]}
        self.assertIn("pi-durable-sampler", jobs)
        port = realised()["samplerPort"]
        self.assertEqual(8791, port, "Studio's sampler page port")
        self.assertEqual({"job_name": "pi-durable-sampler", "metrics_path": "/metrics",
                          "static_configs": [{"targets": [f"127.0.0.1:{port}"]}]}, jobs["pi-durable-sampler"])

    def test_the_target_follows_the_samplers_port(self):
        jobs = {j["job_name"]: j for j in prometheus("{ services.pi-durable.sampler.port = lib.mkForce 9801; }")["scrape_configs"]}
        self.assertEqual(["127.0.0.1:9801"], jobs["pi-durable-sampler"]["static_configs"][0]["targets"])

    def test_without_the_sampler_neither_scrape_nor_rules(self):
        extra = "{ services.pi-durable.sampler.enable = lib.mkForce false; }"
        self.assertNotIn("pi-durable-sampler", {j["job_name"] for j in prometheus(extra)["scrape_configs"]})
        self.assertFalse(ALERTS & set(rules(extra)[1]))

    def test_the_metrics_text_is_what_promtool_reads(self):
        result = subprocess.run([realised()["promtool"], "check", "metrics"], input=GO_METRICS,
                                text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)


class Rules(unittest.TestCase):
    def promtool_test(self, inputs, alertname, *expectations):
        rule_file, _ = rules()
        spec = {"rule_files": [rule_file], "evaluation_interval": "1m", "tests": [{
            "interval": "1m", "input_series": inputs, "alert_rule_test": [
                {"eval_time": t, "alertname": alertname, "exp_alerts": exp} for t, exp in expectations]}]}
        with tempfile.TemporaryDirectory() as tmp:
            test_file = Path(tmp) / "t.json"
            test_file.write_text(json.dumps(spec))
            result = subprocess.run([realised()["promtool"], "test", "rules", str(test_file)],
                                    text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    @staticmethod
    def series(name, values, **labels):
        text = ",".join(f'{k}="{v}"' for k, v in {**TARGET, **labels}.items())
        return {"series": f"{name}{{{text}}}", "values": values}

    def firing(self, name, value="", **labels):
        rule = rules()[1][name]
        annotations = {k: v.replace("{{ $labels.window }}", labels.get("window", ""))
                       .replace("{{ $value | humanizePercentage }}", value)
                       .replace("{{ $value }}", value) for k, v in rule["annotations"].items()}
        return [{"exp_labels": {**TARGET, **labels, "severity": SEVERITY[name]},
                 "exp_annotations": annotations}]

    def healthy(self):
        return [self.series("pi_durable_sampler_opencode_go_readable", "1x120")]

    def test_rules_are_generated_and_accepted(self):
        rule_file, by_name = rules()
        self.assertTrue(ALERTS <= set(by_name))
        result = subprocess.run([realised()["promtool"], "check", "rules", rule_file],
                                text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        for name in ALERTS:
            self.assertIn("console", by_name[name]["annotations"]["description"], f"{name} says the console is authoritative")
            self.assertIn("100%", by_name[name]["annotations"]["description"], f"{name} says what 100% means")

    def test_a_healthy_sampler_under_80_percent_raises_nothing(self):
        inputs = self.healthy() + [self.series("pi_durable_sampler_opencode_go_share", "0.79x120", window="weekly")]
        for alert in ALERTS:
            self.promtool_test(inputs, alert, ("60m", []))

    def test_80_percent_warns_after_5_minutes_per_window(self):
        inputs = self.healthy() + [self.series("pi_durable_sampler_opencode_go_share", "0.5x10 0.8x30", window="weekly"),
                                   self.series("pi_durable_sampler_opencode_go_share", "0.1x40", window="5-hour")]
        self.promtool_test(inputs, "OpenCodeGoAllowanceHigh",
                           ("14m", []),
                           ("16m", self.firing("OpenCodeGoAllowanceHigh", value="80%", window="weekly")))
        self.promtool_test(inputs, "OpenCodeGoAllowanceCritical", ("30m", []))

    def test_94_percent_is_not_critical(self):
        inputs = self.healthy() + [self.series("pi_durable_sampler_opencode_go_share", "0.94x30", window="5-hour")]
        self.promtool_test(inputs, "OpenCodeGoAllowanceCritical", ("20m", []))

    def test_95_percent_is_critical_and_still_warns(self):
        inputs = self.healthy() + [self.series("pi_durable_sampler_opencode_go_share", "0.95x30", window="5-hour")]
        self.promtool_test(inputs, "OpenCodeGoAllowanceCritical",
                           ("4m", []),
                           ("6m", self.firing("OpenCodeGoAllowanceCritical", value="95%", window="5-hour")))
        self.promtool_test(inputs, "OpenCodeGoAllowanceHigh",
                           ("6m", self.firing("OpenCodeGoAllowanceHigh", value="95%", window="5-hour")))

    def test_a_window_that_drops_back_resolves(self):
        inputs = self.healthy() + [self.series("pi_durable_sampler_opencode_go_share", "0.9x20 0.5x20", window="monthly")]
        self.promtool_test(inputs, "OpenCodeGoAllowanceHigh",
                           ("10m", self.firing("OpenCodeGoAllowanceHigh", value="90%", window="monthly")),
                           ("25m", []))

    def test_unreadable_warns_after_30_minutes(self):
        # Unreadable: readable 0 and no share or rate_limited series at all.
        inputs = [self.series("pi_durable_sampler_opencode_go_readable", "0x60")]
        self.promtool_test(inputs, "OpenCodeGoUsageUnreadable",
                           ("29m", []),
                           ("31m", self.firing("OpenCodeGoUsageUnreadable")))
        for alert in ("OpenCodeGoAllowanceHigh", "OpenCodeGoAllowanceCritical"):
            self.promtool_test(inputs, alert, ("40m", []))

    def test_a_brief_outage_raises_nothing(self):
        inputs = [self.series("pi_durable_sampler_opencode_go_readable", "1x10 0x20 1x30")]
        self.promtool_test(inputs, "OpenCodeGoUsageUnreadable", ("29m", []), ("45m", []))

    def test_rate_limited_alone_raises_nothing(self):
        inputs = self.healthy() + [self.series("pi_durable_sampler_opencode_go_rate_limited", "1x60", window="5-hour"),
                                   self.series("pi_durable_sampler_opencode_go_share", "0.5x60", window="5-hour")]
        for alert in ALERTS:
            self.promtool_test(inputs, alert, ("40m", []))


if __name__ == "__main__":
    unittest.main()
