#!/usr/bin/env python3
"""services.supernote-private-cloud: Nix module evaluation, Serve route, monitoring,
mirror script, and iCloud Drive backup + C launcher verification."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOME = "/Users/bryan"
MIRROR_SCRIPT = REPO / "scripts" / "supernote-private-cloud-mirror.py"
BACKUP_SCRIPT = REPO / "scripts" / "supernote-icloud-backup.sh"
SERVE = "# === supernote-private-cloud: server via Tailscale Serve ==="


def nix(*args: str) -> str:
    result = subprocess.run(["nix", *args], cwd=REPO, text=True, capture_output=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr[-4000:])
    return result.stdout


def studio_expr(expr: str, extra: str = "{ }") -> str:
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
        agents = config.launchd.user.agents;
        activation = config.system.activationScripts.extraActivation.text;
        probes = config.services.monitoring.blackbox.contentProbes;
      in {expr}
    """


@cache
def studio(expr: str, extra: str = "{ }"):
    return json.loads(nix("eval", "--json", "--impure", "--expr", studio_expr(expr, extra)))


def refused(extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["nix", "eval", "--impure", "--expr", studio_expr("config.system.build.toplevel.drvPath", extra)],
        cwd=REPO,
        text=True,
        capture_output=True,
    )


def failures(extra: str) -> list[str]:
    return studio("map (a: a.message) (builtins.filter (a: !a.assertion) config.assertions)", extra)


@cache
def realised():
    out = nix(
        "build",
        "--no-link",
        "--print-out-paths",
        "--impure",
        "--expr",
        studio_expr(
            """
      pkgs.writeText "supernote-private-cloud-paths.json" (builtins.toJSON {
        prometheusConfig = prometheusConfig;
        promtool = "${pkgs.prometheus.cli}/bin/promtool";
        python3 = "${pkgs.python3}/bin/python3";
        sqlite3 = "${pkgs.sqlite}/bin/sqlite3";
        zstd = "${pkgs.zstd}/bin/zstd";
        etcRun = config.environment.etc."supernote-icloud-backup/run.sh".source;
        runnerScript = builtins.head config.launchd.user.agents.supernote-private-cloud.serviceConfig.ProgramArguments;
      })
    """
        ),
    )
    return json.loads(Path(out.strip().splitlines()[-1]).read_text())


def block(script: str, heading: str) -> str:
    start = script.index(heading)
    end = script.index("fi\n", start)
    return script[start:end]


class ModuleTests(unittest.TestCase):
    def test_defaults_and_nixos_stub(self):
        expr = f"""
          let
            flake = builtins.getFlake "path:{REPO}";
            mbp = flake.darwinConfigurations.mbp.extendModules {{
              modules = [ flake.modules.darwin.supernote-private-cloud ];
            }};
            c = mbp.config.services.supernote-private-cloud;
            stub = flake.modules.nixos.supernote-private-cloud;
          in {{
            inherit (c) enable version port tailscaleHttpsPort baseUrl;
            icloudBackupEnable = c.icloudBackup.enable;
            hasAgent = mbp.config.launchd.user.agents ? supernote-private-cloud;
            stubType = builtins.typeOf stub;
          }}
        """
        got = json.loads(nix("eval", "--json", "--impure", "--expr", expr))
        self.assertFalse(got["enable"])
        self.assertEqual("0.30.1", got["version"])
        self.assertEqual(8795, got["port"])
        self.assertIsNone(got["tailscaleHttpsPort"])
        self.assertIsNone(got["baseUrl"])
        self.assertFalse(got["icloudBackupEnable"])
        self.assertFalse(got["hasAgent"])
        self.assertEqual("set", got["stubType"])

    def test_studio_agents_config_serve_monitoring_and_launcher(self):
        got = studio(
            """{
          cfg = config.services.supernote-private-cloud;
          failed = map (a: a.message) (builtins.filter (a: !a.assertion) config.assertions);
          server = agents.supernote-private-cloud.serviceConfig;
          mirror = agents.supernote-private-cloud-mirror.serviceConfig;
          backup = agents.supernote-icloud-backup.serviceConfig;
          activation = activation;
          probes = config.services.monitoring.blackbox.contentProbes;
          scrapes = config.services.monitoring.extraScrapeConfigs;
          textfiles = config.services.monitoring.nodeExporter.textfileDirectories;
        }"""
        )
        self.assertEqual([], got["failed"])
        cfg = got["cfg"]
        self.assertTrue(cfg["enable"])
        self.assertEqual(8795, cfg["port"])
        self.assertEqual(8795, cfg["tailscaleHttpsPort"])
        self.assertEqual("https://bryans-mac-studio.tail5ba690.ts.net:8795", cfg["baseUrl"])
        self.assertTrue(cfg["icloudBackup"]["enable"])

        server = got["server"]
        self.assertEqual("org.nixos.supernote-private-cloud", server["Label"])
        self.assertEqual(HOME, server["WorkingDirectory"])
        self.assertEqual({"HOME": HOME}, server["EnvironmentVariables"])
        self.assertTrue(server["RunAtLoad"])
        self.assertTrue(server["KeepAlive"])
        self.assertEqual(10, server["ThrottleInterval"])
        self.assertEqual(30, server["ExitTimeOut"])
        self.assertEqual("/tmp/supernote-private-cloud.log", server["StandardOutPath"])
        self.assertEqual("/tmp/supernote-private-cloud.error.log", server["StandardErrorPath"])

        mirror = got["mirror"]
        self.assertEqual("org.nixos.supernote-private-cloud-mirror", mirror["Label"])
        self.assertIsNone(mirror.get("WatchPaths"))
        self.assertEqual(900, mirror["StartInterval"])

        backup = got["backup"]
        self.assertEqual("org.nixos.supernote-icloud-backup", backup["Label"])
        self.assertEqual(["/usr/local/libexec/supernote-icloud-backup/launcher"], backup["ProgramArguments"])
        self.assertIsNone(backup["EnvironmentVariables"])
        self.assertEqual(1, len(backup["StartCalendarInterval"]))
        self.assertEqual(3, backup["StartCalendarInterval"][0]["Hour"])
        self.assertEqual(45, backup["StartCalendarInterval"][0]["Minute"])

        runner_text = Path(realised()["runnerScript"]).read_text()
        marker = "serve --config-dir "
        self.assertIn(marker, runner_text)
        cfg_dir = Path(runner_text.split(marker, 1)[1].splitlines()[0].strip().strip('"'))
        server_cfg = json.loads((cfg_dir / "config.yaml").read_text())
        self.assertEqual(
            {
                "host": "127.0.0.1",
                "port": 8795,
                "base_url": "https://bryans-mac-studio.tail5ba690.ts.net:8795",
                "proxy_mode": "relaxed",
                "mcp_enabled": False,
                "web_enabled": True,
                "web_notebook_preview": True,
                "metrics_enabled": True,
                "metrics_path": "/metrics",
                "trace_log_file": "",
                "auth": {"enable_registration": False, "enable_remote_password_reset": False},
            },
            {k: v for k, v in server_cfg.items() if k != "storage_dir"},
        )
        self.assertIn("export SUPERNOTE_HOST=127.0.0.1 SUPERNOTE_PORT=8795 SUPERNOTE_MCP_ENABLED=false", runner_text)

        serve_block = block(got["activation"], SERVE)
        self.assertIn("--https=8795", serve_block)
        self.assertIn("http://127.0.0.1:8795;", serve_block)
        self.assertNotIn("funnel", serve_block.lower())

        # No firewall exception for supernote-private-cloud
        fw_lines = [line for line in got["activation"].splitlines() if "socketfilterfw" in line]
        self.assertFalse([line for line in fw_lines if "supernote" in line])

        # 8795 is unique across modules/
        hits = subprocess.run(["grep", "-rlw", "--include=*.nix", "8795", "modules"], cwd=REPO, text=True, capture_output=True).stdout.split()
        self.assertEqual(sorted(["modules/hosts/studio.nix", "modules/services/supernote-private-cloud.nix"]), sorted(hits))

        # Monitoring wiring + promtool validation
        self.assertEqual(
            {"url": "http://127.0.0.1:8795/api/health", "bodyMatches": "^Open Private Cloud Server\\s*$", "timeout": "5s"},
            got["probes"]["Supernote Private Cloud"],
        )
        spc_scrape = next((j for j in got["scrapes"] if j["job_name"] == "supernote-private-cloud"), None)
        self.assertIsNotNone(spc_scrape)
        self.assertNotIn("labels", spc_scrape["static_configs"][0])
        self.assertIn(cfg["metricsDir"], got["textfiles"])
        prom_cfg = json.loads(Path(realised()["prometheusConfig"]).read_text())
        rule_file = prom_cfg["rule_files"][0]
        check = subprocess.run([realised()["promtool"], "check", "rules", rule_file], text=True, capture_output=True)
        self.assertEqual(0, check.returncode, check.stderr)
        all_rules = {}
        for g in json.loads(Path(rule_file).read_text())["groups"]:
            for r in g["rules"]:
                all_rules[r["alert"]] = r
        for alert_name in (
            "SupernoteMirrorFailed",
            "SupernoteMirrorOverdue",
            "SupernoteIcloudBackupFailed",
            "SupernoteIcloudBackupOverdue",
            "SupernoteIcloudBackupMissing",
        ):
            self.assertIn(alert_name, all_rules)
        self.assertEqual(
            "time() - supernote_mirror_last_success_timestamp_seconds > 3600",
            all_rules["SupernoteMirrorOverdue"]["expr"],
        )
        self.assertEqual(
            "time() - supernote_icloud_backup_last_success_timestamp_seconds > 93600",
            all_rules["SupernoteIcloudBackupOverdue"]["expr"],
        )

        # Verify hardened C launcher binary & /etc/supernote-icloud-backup/run.sh
        run_sh = Path(realised()["etcRun"])
        subprocess.run(["/bin/bash", "-n", str(run_sh)], check=True)
        ctx_names = studio("builtins.attrNames (builtins.getContext config.system.activationScripts.extraActivation.text)")
        launcher_drv = next((d for d in ctx_names if "supernote-icloud-backup-launcher" in d), None)
        self.assertIsNotNone(launcher_drv)
        launcher_out = nix("build", "--no-link", "--print-out-paths", f"{launcher_drv}^*")
        launcher_bin = Path(launcher_out.strip().splitlines()[-1]) / "bin" / "supernote-icloud-backup-launcher"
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
                    "/usr/bin/codesign",
                    "--force",
                    "--sign",
                    "-",
                    "--options",
                    "runtime",
                    "--identifier",
                    "com.snowboardtechie.supernote-icloud-backup-launcher",
                    str(signed_copy),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            cs = subprocess.run(["/usr/bin/codesign", "-dv", str(signed_copy)], text=True, capture_output=True, check=True)
            self.assertIn("runtime", cs.stderr)
            self.assertIn("Identifier=com.snowboardtechie.supernote-icloud-backup-launcher", cs.stderr)

    def test_disabled_declares_nothing_and_refusals(self):
        got = studio(
            """{
          server = agents ? supernote-private-cloud;
          mirror = agents ? supernote-private-cloud-mirror;
          backup = agents ? supernote-icloud-backup;
          hasEtcRun = config.environment.etc ? "supernote-icloud-backup/run.sh";
          probe = probes ? "Supernote Private Cloud";
          serve = lib.hasInfix "supernote-private-cloud" activation;
          textfiles = config.services.monitoring.nodeExporter.textfileDirectories;
        }""",
            '{ services.supernote-private-cloud.enable = lib.mkForce false; services.supernote-private-cloud.metricsDir = lib.mkForce "/Users/bryan/spc-only-metrics"; }',
        )
        self.assertFalse(got["server"])
        self.assertFalse(got["mirror"])
        self.assertFalse(got["backup"])
        self.assertFalse(got["hasEtcRun"])
        self.assertFalse(got["probe"])
        self.assertFalse(got["serve"])
        # Siblings (vault sync, the SGG Manta synthesis) share the default directory, so move it.
        self.assertNotIn("/Users/bryan/spc-only-metrics", got["textfiles"])

        for extra, message in (
            ("{ services.tailscale.enable = lib.mkForce false; }", "requires services.tailscale"),
            ('{ services.supernote-private-cloud.stateDir = lib.mkForce "/nix/store/x"; }', "normalized absolute paths"),
            ('{ services.supernote-private-cloud.mirrorDir = lib.mkForce "/Users/bryan/mirror dir"; }', "normalized absolute paths"),
            ('{ services.supernote-private-cloud.icloudBackup.destDir = lib.mkForce "/Users/bryan/../escape"; }', "plain runtime absolute path"),
            ('{ services.supernote-private-cloud.icloudBackup.destDir = lib.mkForce "/Users/bryan/.local/state/supernote-private-cloud/mirror/sub"; }', "must not overlap"),
            ('{ services.supernote-private-cloud.icloudBackup.destDir = lib.mkForce "/Users/bryan/.local/state/supernote-private-cloud/icloud-staging"; }', "must not overlap"),
            ('{ services.supernote-private-cloud.mirrorDir = lib.mkForce "/Users/bryan/.local/state/supernote-private-cloud"; }', "must not equal or overlap"),
            ('{ services.supernote-private-cloud.mirrorDir = lib.mkForce "/Users/bryan/.local/state/supernote-private-cloud/Storage"; }', "must not equal or overlap"),
            ('{ services.supernote-private-cloud.userEmail = lib.mkForce "bad email"; }', "without whitespace"),
        ):
            with self.subTest(extra=extra):
                msgs = failures(extra)
                self.assertTrue(any(message in m for m in msgs), f"expected {message!r} in {msgs}")

        res = refused('{ services.supernote-private-cloud.baseUrl = lib.mkForce "ftp://bad"; }')
        self.assertNotEqual(0, res.returncode)


class MirrorAndBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sn-pc-test-")).resolve()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False))
        self.storage = self.tmp / "storage"
        self.mirror = self.tmp / "mirror"
        self.manifest = self.tmp / "mirror-manifest.json"
        self.metrics = self.tmp / "metrics"
        self.dest = self.tmp / "Documents" / "Supernote Private Cloud"
        self.staging = self.tmp / "staging"
        self.tools = realised()

    def _init_db(self, *, add_user: bool = True, email: str = "bryan@example.com") -> Path:
        sys_dir = self.storage / "system"
        sys_dir.mkdir(parents=True, exist_ok=True)
        db = sys_dir / "supernote.db"
        conn = sqlite3.connect(db)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              email TEXT UNIQUE,
              password_md5 TEXT,
              is_active INTEGER,
              display_name TEXT,
              total_capacity TEXT,
              is_admin INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS f_user_file (
              id INTEGER PRIMARY KEY,
              user_id INTEGER NOT NULL,
              directory_id INTEGER NOT NULL,
              file_name TEXT NOT NULL,
              is_folder TEXT NOT NULL,
              size INTEGER,
              md5 TEXT,
              storage_key TEXT,
              is_active TEXT NOT NULL,
              create_time INTEGER,
              update_time INTEGER
            )
            """
        )
        if add_user:
            conn.execute(
                "INSERT INTO users (id, email, password_md5, is_active, is_admin) VALUES (?, ?, 'x', 1, 1)",
                (1, email),
            )
        conn.commit()
        conn.close()
        return db

    def _write_blob(self, key: str, content: bytes) -> None:
        p = self.storage / "supernote-user-data" / key[:2] / key
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    def _mirror_argv(
        self,
        *extra: str,
        storage_dir: Path | None = None,
        mirror_dir: Path | None = None,
        manifest_path: Path | None = None,
        metrics_dir: Path | None = None,
    ) -> list[str]:
        return [
            self.tools["python3"],
            str(MIRROR_SCRIPT),
            "--storage-dir",
            str(storage_dir or self.storage),
            "--mirror-dir",
            str(mirror_dir or self.mirror),
            "--manifest-path",
            str(manifest_path or self.manifest),
            "--metrics-dir",
            str(metrics_dir or self.metrics),
            *extra,
        ]

    def _run_mirror(self, *extra: str, **path_overrides: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self._mirror_argv(*extra, **path_overrides),
            text=True,
            capture_output=True,
        )

    def _run_backup(self, stamp: str = "20261216T034500Z", **overrides: str) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.tmp),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "STORAGE_DIR": str(self.storage),
            "MIRROR_DIR": str(self.mirror),
            "MANIFEST_PATH": str(self.manifest),
            "DEST_DIR": str(self.dest),
            "STAGING_DIR": str(self.staging),
            "METRICS_DIR": str(self.metrics),
            "KEEP": "2",
            "PYTHON": self.tools["python3"],
            "MIRROR_SCRIPT": str(MIRROR_SCRIPT),
            "SQLITE3": self.tools["sqlite3"],
            "ZSTD": self.tools["zstd"],
            "RSYNC": "/usr/bin/rsync",
            "STAMP": stamp,
            **overrides,
        }
        return subprocess.run(["/bin/bash", str(BACKUP_SCRIPT)], env=env, text=True, capture_output=True)

    def test_pre_bootstrap_mirror_and_backup_succeed_cleanly(self):
        res = self._run_mirror()
        self.assertEqual(0, res.returncode, res.stderr)
        prom = (self.metrics / "supernote-private-cloud-mirror.prom").read_text()
        self.assertIn("supernote_mirror_success 1", prom)
        self.assertIn("supernote_mirror_bootstrapped 0", prom)

        bres = self._run_backup()
        self.assertEqual(0, bres.returncode, bres.stderr)
        bprom = (self.metrics / "supernote-icloud-backup.prom").read_text()
        self.assertIn("supernote_icloud_backup_success 1", bprom)
        self.assertIn("supernote_icloud_backup_bootstrapped 0", bprom)
        self.assertFalse(self.dest.exists())

    def test_mirror_unwraps_categories_updates_prunes_and_preserves_mtime(self):
        db = self._init_db()
        self._write_blob("abcdef01", b"work-daily-v1")
        self._write_blob("12345678", b"template-v1")
        self._write_blob("deadbeef", b"book-pdf")
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (?, 1, ?, ?, ?, ?, ?, 'Y', ?)",
            [
                (10, 0, "NOTE", "Y", 0, None, 1797400000000),
                (11, 10, "Note", "Y", 0, None, 1797400000000),
                (12, 11, "01-Work", "Y", 0, None, 1797400000000),
                (13, 12, "Daily", "Y", 0, None, 1797400000000),
                (14, 13, "2026", "Y", 0, None, 1797400000000),
                (15, 14, "Work Daily.note", "N", 13, "abcdef01", 1797401111000),
                (16, 10, "MyStyle", "Y", 0, None, 1797400000000),
                (17, 16, "grid.png", "N", 11, "12345678", 1797402222000),
                (20, 0, "DOCUMENT", "Y", 0, None, 1797400000000),
                (21, 20, "Document", "Y", 0, None, 1797400000000),
                (22, 21, "ddia.pdf", "N", 8, "deadbeef", 1797403333000),
            ],
        )
        conn.commit()
        conn.close()

        res = self._run_mirror()
        self.assertEqual(0, res.returncode, res.stderr)
        work_note = self.mirror / "Note" / "01-Work" / "Daily" / "2026" / "Work Daily.note"
        self.assertEqual(b"work-daily-v1", work_note.read_bytes())
        self.assertEqual(1797401111, int(work_note.stat().st_mtime))
        self.assertEqual(b"template-v1", (self.mirror / "MyStyle" / "grid.png").read_bytes())
        self.assertEqual(b"book-pdf", (self.mirror / "Document" / "ddia.pdf").read_bytes())
        self.assertEqual({"Document", "MyStyle", "Note"}, {p.name for p in self.mirror.iterdir()})

        # Second run with identical manifest + mtime skips rewrite (inode preserved)
        inode_before = work_note.stat().st_ino
        res2 = self._run_mirror()
        self.assertEqual(0, res2.returncode, res2.stderr)
        self.assertEqual(inode_before, work_note.stat().st_ino)

        # Update file blob + soft-delete ddia.pdf -> mirror updates and prunes
        self._write_blob("abcdef02", b"work-daily-v2-longer")
        conn = sqlite3.connect(db)
        conn.execute("UPDATE f_user_file SET storage_key = 'abcdef02', size = 20, update_time = 1797404444000 WHERE id = 15")
        conn.execute("UPDATE f_user_file SET is_active = 'N' WHERE id = 22")
        conn.commit()
        conn.close()

        res3 = self._run_mirror()
        self.assertEqual(0, res3.returncode, res3.stderr)
        self.assertEqual(b"work-daily-v2-longer", work_note.read_bytes())
        self.assertFalse((self.mirror / "Document" / "ddia.pdf").exists())

    def test_mirror_refuses_multi_user_without_filter_cycles_and_symlinks(self):
        db = self._init_db()
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO users (id, email, password_md5, is_active, is_admin) VALUES (2, 'other@example.com', 'x', 1, 0)")
        conn.commit()
        conn.close()

        res = self._run_mirror()
        self.assertNotEqual(0, res.returncode)
        prom = (self.metrics / "supernote-private-cloud-mirror.prom").read_text()
        self.assertIn("supernote_mirror_success 0", prom)

        # Passing --user-email disambiguates cleanly
        res_ok = self._run_mirror("--user-email", "bryan@example.com")
        self.assertEqual(0, res_ok.returncode, res_ok.stderr)

        # Symlink inside mirror dir is refused
        self.mirror.mkdir(parents=True, exist_ok=True)
        os.symlink("/etc/passwd", self.mirror / "evil")
        res_sym = self._run_mirror("--user-email", "bryan@example.com")
        self.assertNotEqual(0, res_sym.returncode)
        (self.mirror / "evil").unlink()

        # Cycle in f_user_file is refused
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (99, 1, 100, 'A', 'Y', 0, NULL, 'Y', 1)"
        )
        conn.execute(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (100, 1, 99, 'B', 'Y', 0, NULL, 'Y', 1)"
        )
        conn.commit()
        conn.close()
        res_cycle = self._run_mirror("--user-email", "bryan@example.com")
        self.assertNotEqual(0, res_cycle.returncode)

        # Case-folded collision in f_user_file is refused (clean out cycle first)
        self._write_blob("cafebabe", b"x")
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM f_user_file")
        conn.executemany(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (?, 1, 0, ?, 'N', 1, 'cafebabe', 'Y', 1)",
            [(201, "Daily.note"), (202, "daily.note")],
        )
        conn.commit()
        conn.close()
        res_case = self._run_mirror("--user-email", "bryan@example.com")
        self.assertNotEqual(0, res_case.returncode)

    def test_icloud_backup_snapshots_integrity_retention_and_failure_preservation(self):
        subprocess.run(["/bin/bash", "-n", str(BACKUP_SCRIPT)], check=True)
        sc = subprocess.run(["shellcheck", str(BACKUP_SCRIPT)], text=True, capture_output=True)
        self.assertEqual(0, sc.returncode, sc.stdout + sc.stderr)

        db = self._init_db()
        self._write_blob("aabbcc01", b"note-bytes")
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (?, 1, ?, ?, ?, ?, ?, 'Y', ?)",
            [
                (10, 0, "NOTE", "Y", 0, None, 1797400000000),
                (11, 10, "Note", "Y", 0, None, 1797400000000),
                (12, 11, "Personal Daily.note", "N", 10, "aabbcc01", 1797405555000),
            ],
        )
        conn.commit()
        conn.close()

        for stamp in ("20261214T034500Z", "20261215T034500Z", "20261216T034500Z"):
            res = self._run_backup(stamp=stamp)
            self.assertEqual(0, res.returncode, res.stderr)

        self.assertEqual(b"note-bytes", (self.dest / "Files" / "Note" / "Personal Daily.note").read_bytes())
        # The blob store travels with the DB snapshot so the server can be restored.
        self.assertEqual(b"note-bytes", (self.dest / "blobs" / "aa" / "aabbcc01").read_bytes())
        self.assertIn("supernote_icloud_backup_blobs 1", (self.metrics / "supernote-icloud-backup.prom").read_text())

        db_snaps = sorted(p.name for p in (self.dest / "db").iterdir())
        self.assertEqual(["supernote-20261215T034500Z.db.zst", "supernote-20261216T034500Z.db.zst"], db_snaps)

        # Decompress newest DB backup and verify quick_check + row intact
        restored = self.tmp / "restored.db"
        subprocess.run(
            [self.tools["zstd"], "-d", "-q", "-o", str(restored), str(self.dest / "db" / db_snaps[-1])],
            check=True,
        )
        rconn = sqlite3.connect(restored)
        self.assertEqual("ok", rconn.execute("PRAGMA quick_check;").fetchone()[0])
        self.assertEqual(1, rconn.execute("SELECT count(*) FROM users WHERE email = 'bryan@example.com'").fetchone()[0])
        rconn.close()

        # A revision gets a new blob key and upstream drops the old blob; older snapshots still need it.
        self._write_blob("aabbcc02", b"note-bytes-v2")
        conn = sqlite3.connect(db)
        conn.execute("UPDATE f_user_file SET storage_key = 'aabbcc02', size = 13 WHERE id = 12")
        conn.commit()
        conn.close()
        (self.storage / "supernote-user-data" / "aa" / "aabbcc01").unlink()
        res = self._run_backup(stamp="20261216T120000Z")
        self.assertEqual(0, res.returncode, res.stderr)
        self.assertEqual(b"note-bytes", (self.dest / "blobs" / "aa" / "aabbcc01").read_bytes())
        self.assertEqual(b"note-bytes-v2", (self.dest / "blobs" / "aa" / "aabbcc02").read_bytes())
        self.assertEqual(b"note-bytes-v2", (self.dest / "Files" / "Note" / "Personal Daily.note").read_bytes())

        prom_before = (self.metrics / "supernote-icloud-backup.prom").read_text()
        m_before = re.search(r"^supernote_icloud_backup_last_success_timestamp_seconds (\d+)$", prom_before, re.M)
        self.assertIsNotNone(m_before)

        # Trigger failure (symlink under dest/db) -> preserves last_success while setting success 0
        os.symlink("/etc/passwd", self.dest / "db" / "evil-link")
        fail_res = self._run_backup(stamp="20261217T034500Z")
        self.assertNotEqual(0, fail_res.returncode)
        prom_after = (self.metrics / "supernote-icloud-backup.prom").read_text()
        self.assertIn("supernote_icloud_backup_success 0", prom_after)
        self.assertIn(f"supernote_icloud_backup_last_success_timestamp_seconds {m_before.group(1)}", prom_after)

    def test_icloud_backup_corrupt_db_fails_closed(self):
        sys_dir = self.storage / "system"
        sys_dir.mkdir(parents=True, exist_ok=True)
        (sys_dir / "supernote.db").write_bytes(b"not-a-sqlite-database")
        res = self._run_backup(stamp="20261218T034500Z")
        self.assertNotEqual(0, res.returncode)
        prom = (self.metrics / "supernote-icloud-backup.prom").read_text()
        self.assertIn("supernote_icloud_backup_success 0", prom)

    def test_mirror_rejects_unicode_normalization_collision(self):
        db = self._init_db()
        self._write_blob("blobnfc01", b"one")
        self._write_blob("blobnfd02", b"two")
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (?, 1, 0, ?, 'N', 3, ?, 'Y', 1)",
            [(210, "Caf\u00e9.note", "blobnfc01"), (211, "Cafe\u0301.note", "blobnfd02")],
        )
        conn.commit()
        conn.close()
        res = self._run_mirror("--user-email", "bryan@example.com")
        self.assertNotEqual(0, res.returncode)

    def test_mirror_rejects_case_and_unicode_directory_collisions(self):
        for idx, (first, second) in enumerate((("work", "Work"), ("Caf\u00e9", "Cafe\u0301"))):
            with self.subTest(first=first, second=second):
                if (self.storage / "system").exists():
                    subprocess.run(["rm", "-rf", str(self.storage), str(self.mirror), str(self.manifest)], check=True)
                db = self._init_db()
                self._write_blob(f"dircol{idx}a", b"a")
                self._write_blob(f"dircol{idx}b", b"b")
                conn = sqlite3.connect(db)
                conn.executemany(
                    "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (?, 1, ?, ?, ?, ?, ?, 'Y', 1)",
                    [
                        (601, 0, "Note", "Y", 0, None),
                        (602, 601, first, "Y", 0, None),
                        (603, 601, second, "Y", 0, None),
                        (604, 602, "a.note", "N", 1, f"dircol{idx}a"),
                        (605, 603, "b.note", "N", 1, f"dircol{idx}b"),
                    ],
                )
                conn.commit()
                conn.close()
                res = self._run_mirror("--user-email", "bryan@example.com")
                self.assertNotEqual(0, res.returncode)
                self.assertIn("duplicate normalized VFS directory path", res.stderr)
                self.assertFalse((self.mirror / "Note").exists())

                # The backup still publishes the DB snapshot and blob store, then reports failure.
                subprocess.run(["rm", "-rf", str(self.dest), str(self.staging)], check=True)
                bres = self._run_backup()
                self.assertNotEqual(0, bres.returncode)
                self.assertIn("db/ and blobs/ were backed up", bres.stderr)
                self.assertEqual(1, len(list((self.dest / "db").glob("supernote-*.db.zst"))))
                self.assertEqual(b"a", (self.dest / "blobs" / "di" / f"dircol{idx}a").read_bytes())
                self.assertFalse(any((self.dest / "Files").iterdir()))
                prom = (self.metrics / "supernote-icloud-backup.prom").read_text()
                self.assertIn("supernote_icloud_backup_success 0", prom)

    def test_mirror_allows_files_sharing_a_directory(self):
        db = self._init_db()
        self._write_blob("shared01", b"one")
        self._write_blob("shared02", b"two")
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (?, 1, ?, ?, ?, ?, ?, 'Y', 1)",
            [
                (701, 0, "NOTE", "Y", 0, None),
                (702, 701, "Note", "Y", 0, None),
                (703, 702, "work", "Y", 0, None),
                (704, 703, "a.note", "N", 3, "shared01"),
                (705, 703, "b.note", "N", 3, "shared02"),
            ],
        )
        conn.commit()
        conn.close()
        res = self._run_mirror("--user-email", "bryan@example.com")
        self.assertEqual(0, res.returncode, res.stderr)
        self.assertEqual(["a.note", "b.note"], sorted(p.name for p in (self.mirror / "Note" / "work").iterdir()))

    def test_mirror_handles_file_dir_vfs_transitions(self):
        db = self._init_db()
        self._write_blob("fileblob1", b"as-file")
        self._write_blob("childblob", b"inside-dir")
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (301, 1, 0, 'Topic', 'N', 7, 'fileblob1', 'Y', 1000)"
        )
        conn.commit()
        res1 = self._run_mirror("--user-email", "bryan@example.com")
        self.assertEqual(0, res1.returncode, res1.stderr)
        self.assertTrue((self.mirror / "Topic").is_file())

        # Transition Topic: regular file -> directory holding child note
        conn.execute("UPDATE f_user_file SET is_active = 'N' WHERE id = 301")
        conn.execute(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (302, 1, 0, 'Topic', 'Y', 0, NULL, 'Y', 2000)"
        )
        conn.execute(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (303, 1, 302, 'Child.note', 'N', 10, 'childblob', 'Y', 2000)"
        )
        conn.commit()
        res2 = self._run_mirror("--user-email", "bryan@example.com")
        self.assertEqual(0, res2.returncode, res2.stderr)
        self.assertTrue((self.mirror / "Topic").is_dir())
        self.assertEqual(b"inside-dir", (self.mirror / "Topic" / "Child.note").read_bytes())

        # Transition Topic: directory -> regular file
        conn.execute("UPDATE f_user_file SET is_active = 'N' WHERE id IN (302, 303)")
        conn.execute(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (304, 1, 0, 'Topic', 'N', 7, 'fileblob1', 'Y', 3000)"
        )
        conn.commit()
        conn.close()
        res3 = self._run_mirror("--user-email", "bryan@example.com")
        self.assertEqual(0, res3.returncode, res3.stderr)
        self.assertTrue((self.mirror / "Topic").is_file())
        self.assertEqual(b"as-file", (self.mirror / "Topic").read_bytes())

    def test_mirror_rejects_symlink_parent_dir(self):
        self._init_db()
        real_dir = self.tmp / "real-parent"
        real_dir.mkdir()
        sym_parent = self.tmp / "sym-parent"
        os.symlink(real_dir, sym_parent)
        bad_mirror = sym_parent / "mirror"
        res = self._run_mirror(mirror_dir=bad_mirror)
        self.assertNotEqual(0, res.returncode)
        self.assertFalse(bad_mirror.exists())

    def test_mirror_serializes_concurrent_runs_with_flock(self):
        self._init_db()
        lock_path = self.manifest.parent / f"{self.manifest.name}.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            proc = subprocess.Popen(
                self._mirror_argv("--user-email", "bryan@example.com"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            time.sleep(0.25)
            self.assertIsNone(proc.poll())
        finally:
            os.close(fd)
        stdout, stderr = proc.communicate(timeout=10)
        self.assertEqual(0, proc.returncode, stdout + stderr)

    def test_mirror_rejects_symlink_storage_paths(self):
        real_storage = self.tmp / "real-storage"
        (real_storage / "system").mkdir(parents=True)
        sym_parent = self.tmp / "sym-storage-parent"
        os.symlink(real_storage, sym_parent)
        res1 = self._run_mirror(storage_dir=sym_parent / "child")
        self.assertNotEqual(0, res1.returncode)

        self._init_db()
        real_sys = self.tmp / "real-system"
        real_sys.mkdir()
        (real_sys / "supernote.db").write_bytes((self.storage / "system" / "supernote.db").read_bytes())
        subprocess.run(["rm", "-rf", str(self.storage / "system")], check=True)
        os.symlink(real_sys, self.storage / "system")
        res2 = self._run_mirror("--user-email", "bryan@example.com")
        self.assertNotEqual(0, res2.returncode)

    def test_mirror_preserves_existing_files_when_blob_is_missing(self):
        db = self._init_db()
        self._write_blob("goodblob1", b"keep-me")
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (401, 1, 0, 'Keep.note', 'N', 7, 'goodblob1', 'Y', 1000)"
        )
        conn.commit()
        res1 = self._run_mirror("--user-email", "bryan@example.com")
        self.assertEqual(0, res1.returncode, res1.stderr)
        self.assertTrue((self.mirror / "Keep.note").is_file())

        # Rename to a missing blob; mirror must fail WITHOUT deleting Keep.note.
        conn.execute("UPDATE f_user_file SET file_name = 'Missing.note', storage_key = 'nob1ob999' WHERE id = 401")
        conn.commit()
        conn.close()
        res2 = self._run_mirror("--user-email", "bryan@example.com")
        self.assertNotEqual(0, res2.returncode)
        self.assertEqual(b"keep-me", (self.mirror / "Keep.note").read_bytes())

    def test_mirror_refuses_overlapping_storage_and_mirror_dir(self):
        state = self.tmp / "state"
        storage = state / "storage"
        sys_dir = storage / "system"
        sys_dir.mkdir(parents=True)
        db = sys_dir / "supernote.db"
        db.write_bytes(b"placeholder")
        manifest = state / "mirror-manifest.json"
        for bad_mirror in (state, self.tmp / "State" / "storage", Path("/"), self.metrics):
            with self.subTest(bad_mirror=str(bad_mirror)):
                res = self._run_mirror(storage_dir=storage, mirror_dir=bad_mirror, manifest_path=manifest)
                self.assertNotEqual(0, res.returncode)
                self.assertTrue(db.exists())

    def test_dangling_db_symlink_and_symlinked_system_fail_closed(self):
        sys_dir = self.storage / "system"
        sys_dir.mkdir(parents=True)
        os.symlink(self.tmp / "nonexistent.db", sys_dir / "supernote.db")
        res_mirror = self._run_mirror()
        self.assertNotEqual(0, res_mirror.returncode)
        res_backup = self._run_backup(stamp="20261219T034500Z")
        self.assertNotEqual(0, res_backup.returncode)
        self.assertIn("supernote_icloud_backup_success 0", (self.metrics / "supernote-icloud-backup.prom").read_text())

        # Replace system/ with symlink to an empty real dir; backup must fail closed before pre-bootstrap skip.
        (sys_dir / "supernote.db").unlink()
        sys_dir.rmdir()
        empty_real = self.tmp / "empty-system"
        empty_real.mkdir()
        os.symlink(empty_real, sys_dir)
        res_backup2 = self._run_backup(stamp="20261219T034501Z")
        self.assertNotEqual(0, res_backup2.returncode)

    def test_mirror_applies_case_only_rename_on_apfs(self):
        db = self._init_db()
        self._write_blob("caseblob1", b"daily-bytes")
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO f_user_file (id, user_id, directory_id, file_name, is_folder, size, storage_key, is_active, update_time) VALUES (?, 1, ?, ?, ?, ?, ?, 'Y', 1000)",
            [
                (501, 0, "Note", "Y", 0, None),
                (502, 501, "work", "Y", 0, None),
                (503, 502, "daily.note", "N", 11, "caseblob1"),
            ],
        )
        conn.commit()
        res1 = self._run_mirror("--user-email", "bryan@example.com")
        self.assertEqual(0, res1.returncode, res1.stderr)
        self.assertEqual(["work"], [p.name for p in (self.mirror / "Note").iterdir()])
        self.assertEqual(["daily.note"], [p.name for p in (self.mirror / "Note" / "work").iterdir()])

        conn.execute("UPDATE f_user_file SET file_name = 'Work' WHERE id = 502")
        conn.execute("UPDATE f_user_file SET file_name = 'Daily.note' WHERE id = 503")
        conn.commit()
        conn.close()
        res2 = self._run_mirror("--user-email", "bryan@example.com")
        self.assertEqual(0, res2.returncode, res2.stderr)
        self.assertEqual(["Work"], [p.name for p in (self.mirror / "Note").iterdir()])
        self.assertEqual(["Daily.note"], [p.name for p in (self.mirror / "Note" / "Work").iterdir()])


if __name__ == "__main__":
    unittest.main()
