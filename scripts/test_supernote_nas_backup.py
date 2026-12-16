#!/usr/bin/env python3
"""services.supernote-nas-backup: LaunchAgent, monitoring alerts, assertions, and backup script."""
import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "supernote-nas-backup.sh"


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
        agent = config.launchd.user.agents.supernote-nas-backup.serviceConfig;
      in {expr}
    """


@cache
def studio(expr, extra="{ }"):
    return json.loads(nix("eval", "--json", "--impure", "--expr", studio_expr(expr, extra)))


def refused(extra):
    return subprocess.run(
        ["nix", "eval", "--impure", "--expr", studio_expr("config.system.build.toplevel.drvPath", extra)],
        cwd=REPO, text=True, capture_output=True,
    )


@cache
def realised():
    out = nix("build", "--no-link", "--print-out-paths", "--impure", "--expr", studio_expr("""
      pkgs.writeText "supernote-backup-paths.json" (builtins.toJSON {
        prometheusConfig = prometheusConfig;
        promtool = "${pkgs.prometheus.cli}/bin/promtool";
        timeout = "${pkgs.coreutils}/bin/timeout";
        zstd = "${pkgs.zstd}/bin/zstd";
      })
    """, "{ services.supernote-nas-backup.enable = lib.mkForce true; }"))
    return json.loads(Path(out.strip().splitlines()[-1]).read_text())


def rules():
    rule_file = json.loads(Path(realised()["prometheusConfig"]).read_text())["rule_files"][0]
    return rule_file, {
        r["alert"]: r
        for g in json.loads(Path(rule_file).read_text())["groups"]
        for r in g["rules"]
    }


class Harness:
    """Stand-in Partner folder, SMB mount table, share, staging, and metrics."""

    def __init__(self, test: unittest.TestCase):
        self.tmp = Path(tempfile.mkdtemp())
        test.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        test.addCleanup(subprocess.run, ["chmod", "-R", "u+w", str(self.tmp)])
        self.partner = self.tmp / "Partner"
        self.share = self.tmp / "share"
        self.dest = self.share / "Backups" / "supernote"
        self.staging = self.tmp / "staging"
        self.metrics = self.tmp / "metrics"
        self.mount_cmd = self.tmp / "mount"
        self.share.mkdir(parents=True)
        self.seed_account("acct-1", "Note/01-Work/Daily/2026/2026-12.note", "work-content", mtime=1_800_000_000)
        self.mount(mounted=True)
        tools = realised()
        self.env = {
            "HOME": str(self.tmp),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "PARTNER_ROOT": str(self.partner),
            "MOUNT_POINT": str(self.share),
            "DEST_DIR": str(self.dest),
            "STAGING_DIR": str(self.staging),
            "METRICS_DIR": str(self.metrics),
            "KEEP": "14",
            "TIMEOUT": "30",
            "ZSTD": tools["zstd"],
            "TIMEOUT_CMD": tools["timeout"],
            "MOUNT_CMD": str(self.mount_cmd),
            "MOUNT_DEVICE_CHECK": "0",
        }

    def seed_account(self, account: str, rel: str, content: str, mtime: int):
        target = self.partner / account / "Supernote" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        os.utime(target, (mtime, mtime))
        return target

    def mount(self, *, mounted=True, fstype="smbfs"):
        if mounted:
            body = f"#!/bin/sh\necho '//bryan@nas/Bryan on {self.share} ({fstype}, synchronous)'\n"
        else:
            body = "#!/bin/sh\necho '/dev/disk1 on / (apfs)'\n"
        self.mount_cmd.write_text(body)
        self.mount_cmd.chmod(0o755)

    def run(self, stamp="20261215T114500Z", **overrides):
        env = {**self.env, "STAMP": stamp, **overrides}
        return subprocess.run(["/bin/bash", str(SCRIPT)], cwd=self.tmp, env=env, text=True, capture_output=True)

    def published(self):
        return sorted(p.name for p in self.dest.iterdir()) if self.dest.exists() else []

    def metric(self, name):
        prom = self.metrics / "supernote-nas-backup.prom"
        if not prom.exists():
            return None
        match = re.search(rf"^{re.escape(name)} (\d+)$", prom.read_text(), re.M)
        return int(match.group(1)) if match else None


class ModuleEval(unittest.TestCase):
    def test_defaults_and_nixos_stub(self):
        expr = f"""
          let
            flake = builtins.getFlake "path:{REPO}";
            mbp = flake.darwinConfigurations.mbp.extendModules {{
              modules = [ flake.modules.darwin.supernote-nas-backup ];
            }};
            c = mbp.config.services.supernote-nas-backup;
            stub = flake.modules.nixos.supernote-nas-backup;
          in {{
            inherit (c) enable partnerRoot keep hour minute timeout;
            hasAgent = mbp.config.launchd.user.agents ? supernote-nas-backup;
            stubType = builtins.typeOf stub;
          }}
        """
        got = json.loads(nix("eval", "--json", "--impure", "--expr", expr))
        self.assertFalse(got["enable"])
        self.assertTrue(got["partnerRoot"].endswith("/Documents/Supernote Sync"))
        self.assertEqual(14, got["keep"])
        self.assertEqual(3, got["hour"])
        self.assertEqual(45, got["minute"])
        self.assertEqual(300, got["timeout"])
        self.assertFalse(got["hasAgent"])
        self.assertEqual("set", got["stubType"])

    def test_studio_disables_nas_backup_by_default(self):
        got = studio("""{
          enable = config.services.supernote-nas-backup.enable;
          agent = config.launchd.user.agents ? supernote-nas-backup;
        }""")
        self.assertFalse(got["enable"])
        self.assertFalse(got["agent"])

    def test_studio_enables_agent_metrics_and_alerts(self):
        extra = "{ services.supernote-nas-backup.enable = lib.mkForce true; }"
        got = studio("""{
          cfg = config.services.supernote-nas-backup;
          agent = agent;
          activation = config.system.activationScripts.extraActivation.text;
          etcRun = config.environment.etc."supernote-nas-backup/run.sh".source;
          textfiles = config.services.monitoring.nodeExporter.textfileDirectories;
        }""", extra)
        cfg = got["cfg"]
        agent = got["agent"]
        self.assertTrue(cfg["enable"])
        self.assertEqual("/Users/bryan/Documents/Supernote Sync", cfg["partnerRoot"])
        self.assertEqual("/Users/bryan/NAS/Bryan", cfg["mountPoint"])
        self.assertEqual("/Users/bryan/NAS/Bryan/Backups/supernote", cfg["destDir"])
        self.assertEqual(1, len(agent["StartCalendarInterval"]))
        self.assertEqual(3, agent["StartCalendarInterval"][0]["Hour"])
        self.assertEqual(45, agent["StartCalendarInterval"][0]["Minute"])
        self.assertEqual("Background", agent["ProcessType"])
        self.assertTrue(agent["LowPriorityIO"])
        self.assertEqual(10, agent["Nice"])
        self.assertEqual("org.nixos.supernote-nas-backup", agent["Label"])
        self.assertEqual(["/usr/local/libexec/supernote-nas-backup/launcher"], agent["ProgramArguments"])
        self.assertIsNone(agent["EnvironmentVariables"])
        self.assertIn("com.snowboardtechie.supernote-nas-backup-launcher", got["activation"])
        self.assertIn("--options runtime", got["activation"])
        self.assertIn("launcher.rev", got["activation"])
        self.assertIn("launchctl bootout", got["activation"])
        self.assertIn("launchctl print", got["activation"])
        self.assertIn("org.nixos.supernote-nas-backup.plist", got["activation"])
        self.assertIn(".tmp", got["activation"])
        self.assertIn("mv -f", got["activation"])
        self.assertIn(cfg["metricsDir"], got["textfiles"])

        ctx_names = studio("builtins.attrNames (builtins.getContext config.system.activationScripts.extraActivation.text)", extra)
        launcher_drv = next((d for d in ctx_names if "supernote-nas-backup-launcher" in d), None)
        self.assertIsNotNone(launcher_drv)
        launcher_out = nix("build", "--no-link", "--print-out-paths", f"{launcher_drv}^*")
        launcher_bin = Path(launcher_out.strip().splitlines()[-1]) / "bin" / "supernote-nas-backup-launcher"
        self.assertTrue(launcher_bin.exists())
        otool = subprocess.run(["/usr/bin/otool", "-L", str(launcher_bin)], text=True, capture_output=True, check=True)
        libs = [line.strip().split(" (", 1)[0] for line in otool.stdout.splitlines()[1:] if line.strip()]
        self.assertEqual(["/usr/lib/libSystem.B.dylib"], libs)
        nm = subprocess.run(["/usr/bin/nm", "-u", str(launcher_bin)], text=True, capture_output=True, check=True)
        syms = set(nm.stdout.split())
        self.assertIn("_execve", syms)
        self.assertNotIn("_execv", syms)
        with tempfile.TemporaryDirectory() as sign_tmp:
            signed_copy = Path(sign_tmp) / "launcher"
            signed_copy.write_bytes(launcher_bin.read_bytes())
            signed_copy.chmod(0o755)
            subprocess.run(
                [
                    "/usr/bin/codesign", "--force", "--sign", "-",
                    "--options", "runtime",
                    "--identifier", "com.snowboardtechie.supernote-nas-backup-launcher",
                    str(signed_copy),
                ],
                check=True, capture_output=True, text=True,
            )
            cs = subprocess.run(["/usr/bin/codesign", "-dv", str(signed_copy)], text=True, capture_output=True, check=True)
            self.assertIn("runtime", cs.stderr)
            self.assertIn("Identifier=com.snowboardtechie.supernote-nas-backup-launcher", cs.stderr)

        run_drv = studio('config.environment.etc."supernote-nas-backup/run.sh".source.drvPath', extra)
        run_out = nix("build", "--no-link", "--print-out-paths", f"{run_drv}^*")
        run_sh = Path(run_out.strip().splitlines()[-1])
        self.assertEqual(str(run_sh), got["etcRun"])
        subprocess.run(["/bin/bash", "-n", str(run_sh)], check=True)
        run_text = run_sh.read_text()
        for expected in (
            "cd /",
            "export PARTNER_ROOT='/Users/bryan/Documents/Supernote Sync'",
            "export MOUNT_POINT=/Users/bryan/NAS/Bryan",
            "export DEST_DIR=/Users/bryan/NAS/Bryan/Backups/supernote",
            "export MOUNT_DEVICE_CHECK=1",
            f"export ZSTD={realised()['zstd']}",
            f"export TIMEOUT_CMD={realised()['timeout']}",
            "exec /bin/bash ",
        ):
            self.assertIn(expected, run_text)

        rule_file, all_rules = rules()
        for name in ("SupernoteNasBackupFailed", "SupernoteNasBackupOverdue", "SupernoteNasBackupMissing"):
            self.assertIn(name, all_rules)
        check = subprocess.run([realised()["promtool"], "check", "rules", rule_file], text=True, capture_output=True)
        self.assertEqual(0, check.returncode, check.stderr)

    def test_disabled_declares_nothing_and_assertions_refuse_bad_paths(self):
        got = studio("""{
          agent = config.launchd.user.agents ? supernote-nas-backup;
          hasEtcRun = config.environment.etc ? "supernote-nas-backup/run.sh";
          textfiles = config.services.monitoring.nodeExporter.textfileDirectories;
        }""", "{ services.supernote-nas-backup.enable = lib.mkForce false; }")
        self.assertFalse(got["agent"])
        self.assertFalse(got["hasEtcRun"])
        self.assertFalse(any("supernote-nas-backup" in p for p in got["textfiles"]))

        for extra, message in (
            ('{ services.supernote-nas-backup.enable = lib.mkForce true; services.supernote-nas-backup.destDir = lib.mkForce "/Users/bryan/local"; }', "plain path inside mountPoint"),
            ('{ services.supernote-nas-backup.enable = lib.mkForce true; services.supernote-nas-backup.destDir = lib.mkForce "/Users/bryan/NAS/Bryan/../escape"; }', "plain path inside mountPoint"),
            ('{ services.supernote-nas-backup.enable = lib.mkForce true; services.supernote-nas-backup.stagingDir = lib.mkForce "/Users/bryan/NAS/Bryan/staging"; }', "stagingDir and metricsDir must be on local disk"),
        ):
            with self.subTest(extra=extra):
                res = refused(extra)
                self.assertNotEqual(0, res.returncode)
                self.assertIn(message, res.stderr)


class BackupScript(unittest.TestCase):
    def test_publishes_verified_archive_from_newest_partner_account(self):
        h = Harness(self)
        h.seed_account("acct-new", "Note/01-Work/Daily/2026/2026-12.note", "newest-account-data", mtime=1_900_000_000)
        res = h.run()
        self.assertEqual(0, res.returncode, res.stderr)
        self.assertEqual(["20261215T114500Z"], h.published())

        stamp_dir = h.dest / "20261215T114500Z"
        manifest = json.loads((stamp_dir / "MANIFEST.json").read_text())
        self.assertEqual(manifest["archive"], "supernote.tar.zst")
        self.assertIn("acct-new/Supernote", manifest["source"])
        extracted = h.tmp / "extracted"
        extracted.mkdir()
        zstd = realised()["zstd"]
        subprocess.run(
            f'"{zstd}" -d -q -c "{stamp_dir / "supernote.tar.zst"}" | tar -C "{extracted}" -xf -',
            shell=True, check=True,
        )
        self.assertEqual(
            (extracted / "Note/01-Work/Daily/2026/2026-12.note").read_text(),
            "newest-account-data",
        )
        self.assertEqual(1, h.metric("supernote_nas_backup_success"))
        self.assertIsNotNone(h.metric("supernote_nas_backup_last_success_timestamp_seconds"))
        self.assertGreater(h.metric("supernote_nas_backup_archive_bytes"), 0)

    def test_publishes_direct_partner_sync_folder_and_refuses_empty_or_symlink_note(self):
        h = Harness(self)
        direct_root = h.tmp / "Documents" / "Supernote Sync"
        note = direct_root / "Note" / "01-Work" / "Daily" / "2026" / "2026-12.note"
        note.parent.mkdir(parents=True)
        note.write_text("direct-partner-note")
        res = h.run("20261215T114502Z", PARTNER_ROOT=str(direct_root))
        self.assertEqual(0, res.returncode, res.stderr)
        stamp_dir = h.dest / "20261215T114502Z"
        manifest = json.loads((stamp_dir / "MANIFEST.json").read_text())
        self.assertEqual(str(direct_root), manifest["source"])
        extracted = h.tmp / "extracted-direct"
        extracted.mkdir()
        zstd = realised()["zstd"]
        subprocess.run(
            f'"{zstd}" -d -q -c "{stamp_dir / "supernote.tar.zst"}" | tar -C "{extracted}" -xf -',
            shell=True, check=True,
        )
        self.assertEqual(
            (extracted / "Note/01-Work/Daily/2026/2026-12.note").read_text(),
            "direct-partner-note",
        )

        empty_direct = h.tmp / "empty-direct"
        (empty_direct / "Note").mkdir(parents=True)
        (empty_direct / ".DS_Store").write_text("finder")
        res_empty = h.run("20261215T114503Z", PARTNER_ROOT=str(empty_direct))
        self.assertNotEqual(0, res_empty.returncode)
        self.assertIn("no synced files found", res_empty.stderr)

        sym_direct = h.tmp / "sym-direct"
        sym_direct.mkdir()
        (sym_direct / "Note").symlink_to(direct_root / "Note")
        res_sym = h.run("20261215T114504Z", PARTNER_ROOT=str(sym_direct))
        self.assertNotEqual(0, res_sym.returncode)
        self.assertIn("must not be a symlink", res_sym.stderr)

    def test_refuses_unmounted_non_smbfs_and_missing_partner(self):
        h = Harness(self)
        self.assertEqual(0, h.run("20261214T114500Z").returncode)
        last = h.metric("supernote_nas_backup_last_success_timestamp_seconds")

        h.mount(mounted=False)
        time.sleep(1.1)
        res = h.run("20261215T114500Z")
        self.assertNotEqual(0, res.returncode)
        self.assertIn("is not mounted", res.stderr)
        self.assertEqual(0, h.metric("supernote_nas_backup_success"))
        self.assertEqual(last, h.metric("supernote_nas_backup_last_success_timestamp_seconds"))

        h.mount(mounted=True, fstype="apfs")
        self.assertNotEqual(0, h.run("20261215T114501Z").returncode)

        h2 = Harness(self)
        res2 = h2.run(PARTNER_ROOT=str(h2.tmp / "missing-partner"))
        self.assertNotEqual(0, res2.returncode)
        self.assertIn("not found", res2.stderr)
        self.assertFalse(h2.dest.exists())

    def test_corrupt_share_copy_fails_readback_and_publishes_nothing(self):
        h = Harness(self)
        bin_dir = h.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "cp").write_text('#!/bin/sh\n/bin/cp "$@" && for d; do :; done && printf x >> "$d/MANIFEST.json"\n')
        (bin_dir / "cp").chmod(0o755)
        res = h.run(PATH=f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin")
        self.assertNotEqual(0, res.returncode)
        self.assertIn("checksum mismatch", res.stderr)
        self.assertEqual([], h.published())
        self.assertEqual(0, h.metric("supernote_nas_backup_success"))

    def test_refuses_symlinked_staging_metrics_and_sweeps_symlinked_work(self):
        h = Harness(self)
        target = h.tmp / "target-dir"
        target.mkdir()

        bad_staging = h.tmp / "staging-link"
        bad_staging.symlink_to(target)
        res1 = h.run("20261215T114516Z", STAGING_DIR=str(bad_staging))
        self.assertNotEqual(0, res1.returncode)
        self.assertIn("must not be a symlink", res1.stderr)
        self.assertEqual([], list(target.iterdir()))

        bad_metrics = h.tmp / "metrics-link"
        bad_metrics.symlink_to(target)
        res2 = h.run("20261215T114517Z", METRICS_DIR=str(bad_metrics))
        self.assertNotEqual(0, res2.returncode)
        self.assertIn("must not be a symlink", res2.stderr)
        self.assertEqual([], list(target.iterdir()))

        h.staging.mkdir(mode=0o700, exist_ok=True)
        planted_work = h.staging / "work-20261215T114518Z"
        planted_work.symlink_to(target)
        res3 = h.run("20261215T114518Z")
        self.assertEqual(0, res3.returncode, res3.stderr)
        self.assertFalse(planted_work.exists() or planted_work.is_symlink())
        self.assertEqual([], list(target.iterdir()))
        self.assertEqual(["20261215T114518Z"], h.published())

        h.metrics.mkdir(mode=0o755, exist_ok=True)
        prom = h.metrics / "supernote-nas-backup.prom"
        prom.unlink(missing_ok=True)
        prom.symlink_to(target)
        res4 = h.run("20261215T114523Z")
        self.assertEqual(0, res4.returncode, res4.stderr)
        self.assertEqual([], list(target.iterdir()))
        self.assertFalse(prom.is_symlink())
        self.assertTrue(prom.is_file())
        self.assertEqual(1, h.metric("supernote_nas_backup_success"))

    def test_refuses_symlink_swap_before_copy_to_share(self):
        h = Harness(self)
        secret = h.tmp / "fda-secret.txt"
        secret.write_text("TOP-SECRET-DATA")
        bin_dir = h.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "cp").write_text(
            f'#!/bin/sh\n'
            f'for arg; do\n'
            f'  case "$arg" in\n'
            f'    */MANIFEST.json)\n'
            f'      /bin/rm -f "$arg"\n'
            f'      /bin/ln -s "{secret}" "$arg"\n'
            f'      ;;\n'
            f'  esac\n'
            f'done\n'
            f'exec /bin/cp "$@"\n'
        )
        (bin_dir / "cp").chmod(0o755)
        res = h.run("20261215T114519Z", PATH=f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin")
        self.assertNotEqual(0, res.returncode)
        self.assertIn("must not be a symlink", res.stderr)
        self.assertEqual([], h.published())
        self.assertEqual(0, h.metric("supernote_nas_backup_success"))

    def test_retention_keeps_newest_and_cleans_unfinished_partials(self):
        h = Harness(self)
        h.dest.mkdir(parents=True)
        for name in ("20261210T114500Z", "20261211T114500Z", "20261212T114500Z", "keep-manual", ".partial-20261213T114500Z"):
            (h.dest / name).mkdir()
        res = h.run("20261215T114500Z", KEEP="2")
        self.assertEqual(0, res.returncode, res.stderr)
        self.assertEqual(["20261212T114500Z", "20261215T114500Z", "keep-manual"], h.published())

    def test_concurrent_lock_skips_and_stale_lock_recovers(self):
        h = Harness(self)
        h.staging.mkdir(mode=0o700)
        (h.staging / "lock").mkdir()
        active_work = h.staging / "work-20261215T114500Z"
        active_work.mkdir()
        (active_work / "in-progress").write_text("busy")
        holder = subprocess.Popen(["sleep", "30"])
        self.addCleanup(holder.kill)
        (h.staging / "lock" / "pid").write_text(str(holder.pid))
        skipped = h.run("20261215T114500Z")
        self.assertEqual(0, skipped.returncode)
        self.assertIn("is running; skipping", skipped.stdout)
        self.assertTrue(active_work.exists(), "skipping run must not delete active work dir")
        self.assertEqual([], h.published())

        holder.kill()
        holder.wait()
        (h.staging / "lock" / "pid").write_text("999999")
        recovered = h.run("20261215T114505Z")
        self.assertEqual(0, recovered.returncode, recovered.stderr)
        self.assertEqual(["20261215T114505Z"], h.published())

    def test_skips_newer_empty_account_and_refuses_symlink_dest_and_unreadable_partner(self):
        h = Harness(self)
        empty_newer = h.partner / "acct-empty" / "Supernote" / "Note"
        empty_newer.mkdir(parents=True)
        os.utime(empty_newer.parent, (2_000_000_000, 2_000_000_000))
        res = h.run("20261215T114510Z")
        self.assertEqual(0, res.returncode, res.stderr)
        manifest = json.loads((h.dest / "20261215T114510Z" / "MANIFEST.json").read_text())
        self.assertIn("acct-1/Supernote", manifest["source"])

        off_share = h.tmp / "off-share"
        off_share.mkdir()
        link_parent = h.share / "BackupsLink"
        link_parent.symlink_to(off_share)
        sym_res = h.run("20261215T114511Z", DEST_DIR=str(link_parent / "supernote"))
        self.assertNotEqual(0, sym_res.returncode)
        self.assertIn("must not be a symlink", sym_res.stderr)
        self.assertFalse((off_share / "supernote").exists(), "mkdir -p must not create dirs through a symlinked ancestor")

        if os.geteuid() != 0:
            nested_parent = h.tmp / "tcc-parent"
            nested_parent.mkdir()
            nested_partner = nested_parent / "Data" / "Partner"
            nested_partner.mkdir(parents=True)
            nested_parent.chmod(0o000)
            try:
                tcc_res = h.run("20261215T114512Z", PARTNER_ROOT=str(nested_partner))
                self.assertNotEqual(0, tcc_res.returncode)
                self.assertIn("Full Disk Access", tcc_res.stderr)
            finally:
                nested_parent.chmod(0o755)

    def test_share_check_timeout_fails_closed(self):
        h = Harness(self)
        fake_timeout = h.tmp / "fake-timeout"
        real_timeout = realised()["timeout"]
        fake_timeout.write_text(
            f'#!/bin/sh\n'
            f'if [ "$4" = "/bin/test" ]; then exit 124; fi\n'
            f'exec "{real_timeout}" "$@"\n'
        )
        fake_timeout.chmod(0o755)
        res = h.run("20261215T114515Z", TIMEOUT_CMD=str(fake_timeout))
        self.assertNotEqual(0, res.returncode)
        self.assertIn("timed out or failed", res.stderr)
        self.assertEqual([], h.published())
        self.assertEqual(0, h.metric("supernote_nas_backup_success"))

    def test_refuses_symlinks_planted_in_work_and_final(self):
        h = Harness(self)
        victim = h.tmp / "victim.txt"
        victim.write_text("ORIGINAL")
        real_zstd = realised()["zstd"]
        zstd_wrap = h.tmp / "zstd-wrap"
        zstd_wrap.write_text(
            f'#!/bin/sh\n'
            f'for a; do\n'
            f'  case "$a" in\n'
            f'    */supernote.tar.zst) /bin/ln -sf "{victim}" "${{a%/*}}/listed" ;;\n'
            f'  esac\n'
            f'done\n'
            f'exec "{real_zstd}" "$@"\n'
        )
        zstd_wrap.chmod(0o755)
        res1 = h.run("20261215T114520Z", ZSTD=str(zstd_wrap))
        self.assertNotEqual(0, res1.returncode)
        self.assertEqual("ORIGINAL", victim.read_text())
        self.assertEqual([], h.published())
        self.assertEqual(0, h.metric("supernote_nas_backup_success"))

        dangling = h.tmp / "dangling-target"
        bin_dir = h.tmp / "bin-tar"
        bin_dir.mkdir()
        (bin_dir / "tar").write_text(
            f'#!/bin/sh\n'
            f'case "$*" in\n'
            f'  *-tf*)\n'
            f'    for d in "{h.staging}"/work-*; do\n'
            f'      [ -d "$d" ] && /bin/ln -sf "{dangling}" "$d/supernote.tar.zst"\n'
            f'    done\n'
            f'    ;;\n'
            f'esac\n'
            f'exec /usr/bin/tar "$@"\n'
        )
        (bin_dir / "tar").chmod(0o755)
        res2 = h.run("20261215T114521Z", PATH=f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin")
        self.assertNotEqual(0, res2.returncode)
        self.assertFalse(dangling.exists())
        self.assertEqual([], h.published())
        self.assertEqual(0, h.metric("supernote_nas_backup_success"))

        final_target = h.tmp / "final-target"
        final_target.mkdir()
        h.dest.mkdir(parents=True, exist_ok=True)
        (h.dest / "20261215T114522Z").symlink_to(final_target)
        res3 = h.run("20261215T114522Z")
        self.assertNotEqual(0, res3.returncode)
        self.assertIn("already exists or is a symlink", res3.stderr)
        self.assertEqual([], list(final_target.iterdir()))
        self.assertEqual(0, h.metric("supernote_nas_backup_success"))


if __name__ == "__main__":
    unittest.main()
