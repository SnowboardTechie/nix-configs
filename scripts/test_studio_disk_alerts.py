#!/usr/bin/env python3
"""Studio's data-volume alerts: a warning at 85% and a critical alert at Loki's limit.

Loki refuses every write once the disk holding its WAL passes
`ingester.wal.disk_full_threshold`, so logs from Studio's services and Unraid's
syslog are dropped from that point (2026-12-16, at 90.3%). HighDiskUsageCritical
fires at that same percentage and Alertmanager holds HighDiskUsage back while it
does. The rules run through Studio's own promtool and the inhibition through
amtool. Nothing is activated or started.
"""
import json
import subprocess
import tempfile
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TARGET = {"instance": "localhost:9100", "job": "node_exporter"}
VOLUME = {"device": "/dev/disk3s5", "fstype": "apfs", "mountpoint": "/System/Volumes/Data"}
SIZE = 2_000_000_000_000


def nix(*args):
    result = subprocess.run(["nix", *args], cwd=REPO, text=True, capture_output=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr[-4000:])
    return result.stdout


@cache
def realised():
    out = nix("build", "--no-link", "--print-out-paths", "--impure", "--expr", f"""
      let
        studio = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio;
        inherit (studio) pkgs config;
        inherit (pkgs) lib;
        flagValue = flag: args: lib.removePrefix flag (lib.findFirst (lib.hasPrefix flag) null args);
      in pkgs.writeText "studio-disk-alert-paths.json" (builtins.toJSON {{
        prometheusConfig = flagValue "--config.file=" config.launchd.daemons.prometheus.serviceConfig.ProgramArguments;
        alertmanagerConfig = flagValue "--config.file=" config.launchd.user.agents.alertmanager.serviceConfig.ProgramArguments;
        lokiConfig = flagValue "-config.file=" config.launchd.user.agents.loki.serviceConfig.ProgramArguments;
        promtool = "${{pkgs.prometheus.cli}}/bin/promtool";
        amtool = "${{pkgs.prometheus-alertmanager}}/bin/amtool";
      }})
    """)
    return json.loads(Path(out.strip().splitlines()[-1]).read_text())


@cache
def rules():
    rule_file = json.loads(Path(realised()["prometheusConfig"]).read_text())["rule_files"][0]
    return rule_file, {r["alert"]: r for g in json.loads(Path(rule_file).read_text())["groups"] for r in g["rules"]}


def loki_limit_percent():
    loki = json.loads(Path(realised()["lokiConfig"]).read_text())
    return round(loki["ingester"]["wal"]["disk_full_threshold"] * 100)


def usage_series(*percents_and_counts):
    """Free-space samples for the data volume, one value per minute: (percent used, minutes)."""
    labels = ",".join(f'{k}="{v}"' for k, v in {**TARGET, **VOLUME}.items())
    avail, size = [], []
    for percent, minutes in percents_and_counts:
        avail.append(f"{int(SIZE * (100 - percent) / 100)}x{minutes - 1}")
        size.append(f"{SIZE}x{minutes - 1}")
    return [{"series": f"node_filesystem_avail_bytes{{{labels}}}", "values": " ".join(avail)},
            {"series": f"node_filesystem_size_bytes{{{labels}}}", "values": " ".join(size)}]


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

    def firing(self, name, percent):
        annotations = {k: v.replace("{{ $labels.instance }}", TARGET["instance"])
                       .replace('{{ $value | printf "%.1f" }}', f"{percent:.1f}")
                       for k, v in rules()[1][name]["annotations"].items()}
        return [{"exp_labels": {**TARGET, **VOLUME, "severity": rules()[1][name]["labels"]["severity"]},
                 "exp_annotations": annotations}]

    def test_critical_threshold_is_lokis_limit(self):
        self.assertEqual(90, loki_limit_percent())
        rule = rules()[1]["HighDiskUsageCritical"]
        self.assertEqual("critical", rule["labels"]["severity"])
        self.assertTrue(rule["expr"].endswith(f">= {loki_limit_percent()}"), rule["expr"])
        self.assertIn("dropped", rule["annotations"]["summary"])

    def test_warning_stays_at_85_and_names_lokis_limit(self):
        rule = rules()[1]["HighDiskUsage"]
        self.assertEqual("warning", rule["labels"]["severity"])
        self.assertTrue(rule["expr"].endswith("> 85"), rule["expr"])
        self.assertIn(f"{loki_limit_percent()}%", rule["annotations"]["description"])

    def test_rules_are_accepted(self):
        result = subprocess.run([realised()["promtool"], "check", "rules", rules()[0]], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_89_percent_warns_but_is_not_critical(self):
        inputs = usage_series((89, 40))
        self.promtool_test(inputs, "HighDiskUsageCritical", ("30m", []))
        self.promtool_test(inputs, "HighDiskUsage", ("16m", self.firing("HighDiskUsage", 89)))

    def test_90_percent_is_critical_after_5_minutes(self):
        inputs = usage_series((80, 10), (90, 30))
        self.promtool_test(inputs, "HighDiskUsageCritical",
                           ("14m", []),
                           ("16m", self.firing("HighDiskUsageCritical", 90)))

    def test_falling_back_under_90_clears_critical(self):
        inputs = usage_series((92, 20), (88, 20))
        self.promtool_test(inputs, "HighDiskUsageCritical",
                           ("15m", self.firing("HighDiskUsageCritical", 92)),
                           ("25m", []))


class Inhibition(unittest.TestCase):
    def test_critical_holds_the_warning_back_on_the_same_instance(self):
        am = json.loads(Path(realised()["alertmanagerConfig"]).read_text())
        self.assertEqual([{"source_matchers": ['alertname="HighDiskUsageCritical"'],
                           "target_matchers": ['alertname="HighDiskUsage"'],
                           "equal": ["instance"]}], am["inhibit_rules"])
        result = subprocess.run([realised()["amtool"], "check-config", realised()["alertmanagerConfig"]],
                                text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
