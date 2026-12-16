# Nightly backup of macOS Supernote Partner's synced Supernote folder to an SMB
# share on the NAS (`scripts/supernote-nas-backup.sh`).
{ inputs, ... }:
{
  flake.modules.darwin.supernote-nas-backup = { pkgs, config, lib, options, ... }:
    let
      cfg = config.services.supernote-nas-backup;
      homeDir = "/Users/${config.system.primaryUser}";
      script = ../../scripts/supernote-nas-backup.sh;
      hardenedLauncher = import ./_hardenedLauncher.nix { inherit pkgs lib config; };
      nasLauncher = hardenedLauncher {
        name = "supernote-nas-backup";
        runScriptPath = "/etc/supernote-nas-backup/run.sh";
        identifier = "com.snowboardtechie.supernote-nas-backup-launcher";
        agentLabel = "org.nixos.supernote-nas-backup";
        launcherDir = "/usr/local/libexec/supernote-nas-backup";
        varPrefix = "snb";
        bootoutIterations = 140;
        bootoutSleep = "0.5";
        warning = "re-grant Full Disk Access if backups report Operation not permitted.";
      };
      launcherPath = nasLauncher.launcherPath;
      runScript = pkgs.writeText "supernote-nas-backup-run.sh" ''
        set -euo pipefail
        cd /
        export HOME=${lib.escapeShellArg homeDir}
        export PATH=/usr/bin:/bin:/usr/sbin:/sbin
        export PARTNER_ROOT=${lib.escapeShellArg cfg.partnerRoot}
        export MOUNT_POINT=${lib.escapeShellArg cfg.mountPoint}
        export DEST_DIR=${lib.escapeShellArg cfg.destDir}
        export STAGING_DIR=${lib.escapeShellArg cfg.stagingDir}
        export METRICS_DIR=${lib.escapeShellArg cfg.metricsDir}
        export KEEP=${lib.escapeShellArg (toString cfg.keep)}
        export TIMEOUT=${lib.escapeShellArg (toString cfg.timeout)}
        export ZSTD=${lib.escapeShellArg "${pkgs.zstd}/bin/zstd"}
        export TIMEOUT_CMD=${lib.escapeShellArg "${pkgs.coreutils}/bin/timeout"}
        export MOUNT_CMD=/sbin/mount
        export MOUNT_DEVICE_CHECK=1
        exec /bin/bash ${lib.escapeShellArg "${script}"}
      '';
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
          # Allows spaces because "Supernote Sync" and legacy container paths contain spaces.
          type = lib.types.strMatching "/[^\n]+";
          default = "${homeDir}/Documents/Supernote Sync";
          description = "Supernote Partner sync folder holding `Note/` directly (2.6+) or legacy `<account>/Supernote` directories.";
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
            # Dedicated root-owned fork+execve launcher (--options runtime, clean env) so TCC Full Disk Access stays isolated from /bin/bash and survives nixpkgs updates.
            ProgramArguments = [ launcherPath ];
            StartCalendarInterval = [{ Hour = cfg.hour; Minute = cfg.minute; }];
            ProcessType = "Background";
            ExitTimeOut = cfg.timeout + 15;
            LowPriorityIO = true;
            Nice = 10;
            StandardOutPath = logFile;
            StandardErrorPath = "/tmp/supernote-nas-backup.error.log";
          };

          environment.etc."supernote-nas-backup/run.sh".source = runScript;

          system.activationScripts.extraActivation.text = nasLauncher.activation;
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
