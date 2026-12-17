#!/usr/bin/env python3
"""services.nix-gc: scheduled Nix generation pruning and store garbage collection.

The GC script runs against stand-in nix-env, nix and df commands and a fake
clock; it never touches the real /nix store or /nix/var/nix/profiles/system.
The module is evaluated through a `path:` flake reference so uncommitted edits
are evaluated as they sit on disk, and the generated alert rules and metrics
are checked with the real promtool. Nothing is activated.
"""
import json
import os
import subprocess
import tempfile
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "nix-gc.sh"
START = 1_800_000_000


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
        daemon = config.launchd.daemons.nix-gc.serviceConfig;
      in {expr}
    """


@cache
def studio(expr, extra="{ }"):
    return json.loads(nix("eval", "--json", "--impure", "--expr", studio_expr(expr, extra)))


@cache
def realised():
    out = nix("build", "--no-link", "--print-out-paths", "--impure", "--expr", studio_expr("""
      pkgs.writeText "nix-gc-paths.json" (builtins.toJSON {
        prometheusConfig = prometheusConfig;
        script = lib.last daemon.ProgramArguments;
        promtool = "${pkgs.prometheus.cli}/bin/promtool";
      })
    """))
    return json.loads(Path(out.strip().splitlines()[-1]).read_text())


def rules():
    rule_file = json.loads(Path(realised()["prometheusConfig"]).read_text())["rule_files"][0]
    return {r["alert"]: r for g in json.loads(Path(rule_file).read_text())["groups"] for r in g["rules"]}


class FakeNixEnv:
    def __init__(self, test):
        tmp = Path(tempfile.mkdtemp())
        test.addCleanup(subprocess.run, ["rm", "-rf", str(tmp)])
        self.tmp = tmp
        self.bin_dir = tmp / "bin"
        self.bin_dir.mkdir()
        self.metrics_dir = tmp / "metrics"
        self.profile = tmp / "system"
        self.profile.symlink_to("/nix/store/fake-system")
        self.log = tmp / "calls.log"
        self.df_values = tmp / "df_kb.queue"
        self.df_values.write_text("1000000\n1500000\n")

        self._write_bin("nix-env", f'''#!/bin/sh
echo "nix-env $*" >> "{self.log}"
[ ! -e "{tmp}/fail_nix_env" ]
''')
        self._write_bin("nix", f'''#!/bin/sh
echo "nix $*" >> "{self.log}"
[ ! -e "{tmp}/fail_nix" ]
''')
        self._write_bin("df", f'''#!/bin/sh
val=$(head -n 1 "{self.df_values}")
tail -n +2 "{self.df_values}" > "{self.df_values}.next" && mv "{self.df_values}.next" "{self.df_values}"
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
printf '/dev/disk3s7 10000000 5000000 %s 50%% /nix\n' "${{val:-0}}"
''')

        self.env = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "KEEP_GENERATIONS": "10",
            "SYSTEM_PROFILE": str(self.profile),
            "METRICS_DIR": str(self.metrics_dir),
            "NIX_ENV_CMD": str(self.bin_dir / "nix-env"),
            "NIX_CMD": str(self.bin_dir / "nix"),
            "DF_CMD": str(self.bin_dir / "df"),
            "NIX_STORE_MOUNT": "/nix",
            "NOW": str(START),
        }

    def _write_bin(self, name, content):
        p = self.bin_dir / name
        p.write_text(content)
        p.chmod(0o755)

    def run(self, **overrides):
        env = {**self.env, **overrides}
        return subprocess.run(["/bin/sh", str(SCRIPT)], env=env, text=True, capture_output=True)

    def metrics(self):
        out = {}
        for line in (self.metrics_dir / "nix-gc.prom").read_text().splitlines():
            if not line or line.startswith("#"):
                continue
            k, v = line.split(" ", 1)
            out[k] = int(v)
        return out


class ScriptTests(unittest.TestCase):
    def test_happy_path_prunes_runs_gc_and_writes_metrics(self):
        fx = FakeNixEnv(self)
        res = fx.run()
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = fx.log.read_text().splitlines()
        self.assertEqual(calls, [
            f"nix-env --profile {fx.profile} --delete-generations +10",
            "nix store gc",
        ])
        m = fx.metrics()
        self.assertEqual(m["nix_gc_success"], 1)
        self.assertEqual(m["nix_gc_last_run_timestamp_seconds"], START)
        self.assertEqual(m["nix_gc_last_success_timestamp_seconds"], START)
        self.assertEqual(m["nix_gc_reclaimed_bytes"], 500_000 * 1024)
        self.assertEqual(m["nix_gc_duration_seconds"], 0)

    def test_prune_failure_still_runs_gc_and_preserves_last_success(self):
        fx = FakeNixEnv(self)
        self.assertEqual(fx.run(NOW=str(START)).returncode, 0)

        (fx.tmp / "fail_nix_env").touch()
        fx.df_values.write_text("1500000\n1400000\n")
        res = fx.run(NOW=str(START + 3600))
        self.assertEqual(res.returncode, 1)
        calls = fx.log.read_text().splitlines()
        self.assertEqual(calls[-1], "nix store gc")
        m = fx.metrics()
        self.assertEqual(m["nix_gc_success"], 0)
        self.assertEqual(m["nix_gc_last_run_timestamp_seconds"], START + 3600)
        self.assertEqual(m["nix_gc_last_success_timestamp_seconds"], START)
        self.assertEqual(m["nix_gc_reclaimed_bytes"], 0)

    def test_gc_failure_exits_nonzero_and_omits_last_success_if_never_succeeded(self):
        fx = FakeNixEnv(self)
        (fx.tmp / "fail_nix").touch()
        res = fx.run()
        self.assertEqual(res.returncode, 1)
        m = fx.metrics()
        self.assertEqual(m["nix_gc_success"], 0)
        self.assertNotIn("nix_gc_last_success_timestamp_seconds", m)

    def test_skips_missing_profile_and_allows_empty_metrics_dir(self):
        fx = FakeNixEnv(self)
        fx.profile.unlink()
        res = fx.run(METRICS_DIR="")
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = fx.log.read_text().splitlines()
        self.assertEqual(calls, ["nix store gc"])
        self.assertFalse((fx.metrics_dir / "nix-gc.prom").exists())

    def test_rejects_invalid_keep_generations_and_relative_paths(self):
        fx = FakeNixEnv(self)
        self.assertEqual(fx.run(KEEP_GENERATIONS="0").returncode, 2)
        self.assertEqual(fx.run(KEEP_GENERATIONS="abc").returncode, 2)
        self.assertEqual(fx.run(SYSTEM_PROFILE="relative/path").returncode, 2)
        self.assertEqual(fx.run(METRICS_DIR="relative/metrics").returncode, 2)


class ModuleTests(unittest.TestCase):
    def test_studio_enables_weekly_root_daemon_with_wait_and_var_log(self):
        daemon = studio("daemon")
        cal = [{k: v for k, v in entry.items() if v is not None} for entry in daemon["StartCalendarInterval"]]
        self.assertEqual(cal, [{"Weekday": 0, "Hour": 4, "Minute": 30}])
        self.assertEqual(daemon["ProcessType"], "Background")
        self.assertTrue(daemon["LowPriorityIO"])
        self.assertEqual(daemon["Nice"], 10)
        self.assertEqual(daemon["StandardOutPath"], "/var/log/nix-gc.log")
        self.assertEqual(daemon["StandardErrorPath"], "/var/log/nix-gc.log")
        args = daemon["ProgramArguments"]
        self.assertEqual(args[:2], ["/bin/sh", "-c"])
        self.assertIn("/nix/var/nix/profiles/default/bin/nix", args[2])
        self.assertEqual(args[3], "wait-for-nix-store")
        env = daemon["EnvironmentVariables"]
        self.assertEqual(env["KEEP_GENERATIONS"], "10")
        self.assertEqual(env["SYSTEM_PROFILE"], "/nix/var/nix/profiles/system")
        self.assertEqual(env["METRICS_DIR"], "/var/db/nix-gc/metrics")

    def test_studio_wires_node_exporter_and_alerts(self):
        textfile_dirs = studio("config.services.monitoring.nodeExporter.textfileDirectories")
        self.assertIn("/var/db/nix-gc/metrics", textfile_dirs)
        activation = studio("config.system.activationScripts.extraActivation.text")
        self.assertIn("/var/db/nix-gc/metrics", activation)

        r = rules()
        self.assertIn("NixGcFailed", r)
        self.assertIn("NixGcOverdue", r)
        self.assertIn("777600", r["NixGcOverdue"]["expr"])  # 9 * 86400

    def test_daily_schedule_omits_weekday_and_uses_26h_overdue(self):
        daemon = studio("daemon", "{ services.nix-gc.weekday = null; }")
        cal = [{k: v for k, v in entry.items() if v is not None} for entry in daemon["StartCalendarInterval"]]
        self.assertEqual(cal, [{"Hour": 4, "Minute": 30}])
        overdue_expr = studio(
            '(lib.findFirst (r: r.alert == "NixGcOverdue") null config.services.monitoring.extraAlertRules).expr',
            "{ services.nix-gc.weekday = null; }",
        )
        self.assertIn("93600", overdue_expr)  # 26 * 3600

    def test_disabled_removes_daemon_and_alerts(self):
        has_daemon = studio("config.launchd.daemons ? nix-gc", "{ services.nix-gc.enable = lib.mkForce false; }")
        self.assertFalse(has_daemon)
        textfile_dirs = studio(
            "config.services.monitoring.nodeExporter.textfileDirectories",
            "{ services.nix-gc.enable = lib.mkForce false; }",
        )
        self.assertNotIn("/var/db/nix-gc/metrics", textfile_dirs)

    def test_works_on_host_without_monitoring(self):
        # mbp does not import monitoring; enabling nix-gc there must evaluate cleanly.
        out = nix("eval", "--json", "--impure", "--expr", f"""
          let
            flake = builtins.getFlake "path:{REPO}";
            mbp = flake.darwinConfigurations.mbp.extendModules {{
              modules = [ flake.modules.darwin.nix-gc {{ services.nix-gc.enable = true; }} ];
            }};
          in mbp.config.launchd.daemons.nix-gc.serviceConfig.StandardOutPath
        """)
        self.assertEqual(json.loads(out), "/var/log/nix-gc.log")

    def test_promtool_validates_metrics_and_rules(self):
        paths = realised()
        promtool = paths["promtool"]
        fx = FakeNixEnv(self)
        self.assertEqual(fx.run().returncode, 0)
        prom_bytes = (fx.metrics_dir / "nix-gc.prom").read_bytes()
        lint = subprocess.run([promtool, "check", "metrics"], input=prom_bytes, capture_output=True)
        self.assertEqual(lint.returncode, 0, lint.stderr.decode())

        rule_file = json.loads(Path(paths["prometheusConfig"]).read_text())["rule_files"][0]
        check = subprocess.run([promtool, "check", "rules", rule_file], text=True, capture_output=True)
        self.assertEqual(check.returncode, 0, check.stderr)


if __name__ == "__main__":
    unittest.main()
