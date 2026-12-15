# Nightly backup of macOS Supernote Partner's synced Supernote folder to an SMB
# share on the NAS.
#
# Runs scripts/supernote-nas-backup.sh from a user LaunchAgent. It resolves
# `sourceDir` (or auto-discovers `*/Supernote` inside `partnerRoot`), packs it
# into `supernote.tar.zst`, checks `zstd -t` and `tar -tf` on local disk, writes
# atomically to `.partial-<stamp>` on the NAS, checks SHA-256 readback, renames
# to `<stamp>`, and keeps the newest `keep` backups. Failures reach Prometheus
# via a textfile metric (SupernoteNasBackupFailed, SupernoteNasBackupOverdue,
# SupernoteNasBackupMissing) on hosts with the monitoring module.
{ inputs, ... }:
{
  flake.modules.darwin.supernote-nas-backup = { pkgs, config, lib, options, ... }:
    let
      cfg = config.services.supernote-nas-backup;
      homeDir = "/Users/${config.system.primaryUser}";
      script = pkgs.writeShellScript "supernote-nas-backup"
        (builtins.readFile ../../scripts/supernote-nas-backup.sh);
      logFile = "/tmp/supernote-nas-backup.log";
      time = "${toString cfg.hour}:${lib.fixedWidthNumber 2 cfg.minute}";

      rules = [
        {
          alert = "SupernoteNasBackupFailed";
          expr = "supernote_nas_backup_success == 0";
          labels = { severity = "warning"; };
          annotations = {
            summary = "The Supernote Partner backup failed";
            description = "The last nightly backup of Supernote Partner files did not reach the NAS; the previous archives are kept. See ${logFile} and /tmp/supernote-nas-backup.error.log.";
          };
        }
        {
          alert = "SupernoteNasBackupOverdue";
          expr = "time() - supernote_nas_backup_last_success_timestamp_seconds > ${toString (26 * 3600)}";
          "for" = "1h";
          labels = { severity = "warning"; };
          annotations = {
            summary = "No Supernote Partner backup in over a day";
            description = "The last Supernote Partner backup published to the NAS is {{ $value | humanizeDuration }} old (it runs daily at ${time}).";
          };
        }
        {
          alert = "SupernoteNasBackupMissing";
          expr = "absent(supernote_nas_backup_last_run_timestamp_seconds)";
          "for" = "26h";
          labels = { severity = "warning"; };
          annotations = {
            summary = "The Supernote Partner backup has never reported";
            description = "No Supernote Partner backup run has written its metrics in over a day (it runs daily at ${time}). Check `launchctl print gui/$(id -u)/org.nixos.supernote-nas-backup`.";
          };
        }
      ];
    in
    {
      options.services.supernote-nas-backup = {
        enable = lib.mkEnableOption "nightly backup of macOS Supernote Partner files to the NAS";

        partnerRoot = lib.mkOption {
          type = lib.types.strMatching "/[^\n]+";
          default = "${homeDir}/Library/Containers/com.ratta.supernote/Data/Library/Application Support/com.ratta.supernote";
          description = "Supernote Partner's container folder holding synced `<account>/Supernote` directories.";
        };

        sourceDir = lib.mkOption {
          type = lib.types.nullOr (lib.types.strMatching "/[^\n]+");
          default = null;
          description = "Optional explicit Supernote directory to back up instead of scanning partnerRoot.";
        };

        mountPoint = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          description = "Where the SMB share is mounted. The backup refuses to run unless it is a live smbfs mount.";
        };

        destDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          description = "Backup directory on the share; must be inside mountPoint.";
        };

        stagingDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/.local/state/supernote-nas-backup";
          description = "Local working directory (0700).";
        };

        metricsDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/.local/state/supernote-nas-backup/metrics";
          description = "Directory where runs write supernote-nas-backup.prom for node_exporter's textfile collector.";
        };

        keep = lib.mkOption {
          type = lib.types.ints.positive;
          default = 14;
          description = "Number of backups to keep on the share.";
        };

        hour = lib.mkOption {
          type = lib.types.ints.between 0 23;
          default = 3;
          description = "Hour of day to run.";
        };

        minute = lib.mkOption {
          type = lib.types.ints.between 0 59;
          default = 45;
          description = "Minute to run.";
        };

        timeout = lib.mkOption {
          type = lib.types.ints.between 10 3600;
          default = 300;
          description = "Seconds allowed for each step on the share.";
        };
      };

      config = lib.mkIf cfg.enable (lib.mkMerge [
        {
          assertions = [
            {
              assertion = lib.hasPrefix "${cfg.mountPoint}/" cfg.destDir
                && !(lib.hasInfix "/../" "${cfg.destDir}/")
                && !(lib.hasInfix "/./" "${cfg.destDir}/")
                && !(lib.hasInfix "//" cfg.destDir);
              message = "services.supernote-nas-backup.destDir must be a plain path inside mountPoint.";
            }
            {
              assertion = !(lib.hasPrefix "${cfg.mountPoint}/" cfg.stagingDir)
                && !(lib.hasPrefix "${cfg.mountPoint}/" cfg.metricsDir);
              message = "services.supernote-nas-backup: stagingDir and metricsDir must be on local disk, not the share.";
            }
          ];

          launchd.user.agents.supernote-nas-backup.serviceConfig = {
            Label = "org.nixos.supernote-nas-backup";
            ProgramArguments = [ "${script}" ];
            StartCalendarInterval = [{ Hour = cfg.hour; Minute = cfg.minute; }];
            EnvironmentVariables = {
              HOME = homeDir;
              PATH = "/usr/bin:/bin:/usr/sbin:/sbin";
              PARTNER_ROOT = cfg.partnerRoot;
              MOUNT_POINT = cfg.mountPoint;
              DEST_DIR = cfg.destDir;
              STAGING_DIR = cfg.stagingDir;
              METRICS_DIR = cfg.metricsDir;
              KEEP = toString cfg.keep;
              TIMEOUT = toString cfg.timeout;
              ZSTD = "${pkgs.zstd}/bin/zstd";
              TIMEOUT_CMD = "${pkgs.coreutils}/bin/timeout";
              MOUNT_CMD = "/sbin/mount";
            } // lib.optionalAttrs (cfg.sourceDir != null) {
              SOURCE_DIR = cfg.sourceDir;
            };
            ProcessType = "Background";
            ExitTimeOut = cfg.timeout + 15;
            LowPriorityIO = true;
            Nice = 10;
            StandardOutPath = logFile;
            StandardErrorPath = "/tmp/supernote-nas-backup.error.log";
          };
        }

        (lib.optionalAttrs (options.services ? monitoring) {
          services.monitoring = {
            nodeExporter.textfileDirectories = [ cfg.metricsDir ];
            extraAlertRules = rules;
          };
        })
      ]);
    };

  # NixOS stub per repository convention: backup targets macOS Supernote Partner on Studio.
  flake.modules.nixos.supernote-nas-backup = { };
}
