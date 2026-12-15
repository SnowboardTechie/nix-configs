# Nightly backup of macOS Supernote Partner's synced Supernote folder to an SMB
# share on the NAS (`scripts/supernote-nas-backup.sh`).
{ inputs, ... }:
{
  flake.modules.darwin.supernote-nas-backup = { pkgs, config, lib, options, ... }:
    let
      cfg = config.services.supernote-nas-backup;
      homeDir = "/Users/${config.system.primaryUser}";
      script = ../../scripts/supernote-nas-backup.sh;
      launcherPath = "/usr/local/libexec/supernote-nas-backup/launcher";
      launcher = pkgs.runCommand "supernote-nas-backup-launcher"
        { nativeBuildInputs = [ pkgs.stdenv.cc ]; }
        ''
          mkdir -p "$out/bin"
          cat > main.c <<'EOF'
          #include <errno.h>
          #include <signal.h>
          #include <stdio.h>
          #include <sys/wait.h>
          #include <unistd.h>

          static volatile sig_atomic_t g_child = -1;

          static void forward_signal(int sig) {
            pid_t pid = (pid_t)g_child;
            if (pid > 0) {
              kill(pid, sig);
            }
          }

          int main(void) {
            sigset_t mask, oldmask;
            sigemptyset(&mask);
            sigaddset(&mask, SIGTERM);
            sigaddset(&mask, SIGINT);
            sigaddset(&mask, SIGHUP);
            if (sigprocmask(SIG_BLOCK, &mask, &oldmask) != 0) {
              perror("sigprocmask");
              return 1;
            }

            pid_t pid = fork();
            if (pid < 0) {
              perror("fork");
              return 1;
            }
            if (pid == 0) {
              sigprocmask(SIG_SETMASK, &oldmask, NULL);
              char *const args[] = { "/bin/bash", "/etc/supernote-nas-backup/run.sh", NULL };
              execv(args[0], args);
              perror("execv");
              _exit(127);
            }

            g_child = pid;
            struct sigaction sa;
            sa.sa_handler = forward_signal;
            sigemptyset(&sa.sa_mask);
            sa.sa_flags = SA_RESTART;
            sigaction(SIGTERM, &sa, NULL);
            sigaction(SIGINT, &sa, NULL);
            sigaction(SIGHUP, &sa, NULL);
            if (sigprocmask(SIG_SETMASK, &oldmask, NULL) != 0) {
              perror("sigprocmask");
            }

            int status = 0;
            while (waitpid(pid, &status, 0) < 0) {
              if (errno != EINTR) {
                perror("waitpid");
                return 1;
              }
            }
            if (WIFEXITED(status)) return WEXITSTATUS(status);
            if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
            return 1;
          }
          EOF
          cc -O2 -Wall -Wextra -Werror main.c -o "$out/bin/supernote-nas-backup-launcher"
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
            # Invoke through a dedicated root-owned fork+execv launcher so TCC Full Disk Access stays isolated from /bin/bash and survives nixpkgs updates.
            ProgramArguments = [ launcherPath ];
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

          system.activationScripts.extraActivation.text = lib.mkAfter ''
            install -d -m 0755 -o root -g wheel /etc/supernote-nas-backup
            ln -sfn "${script}" /etc/supernote-nas-backup/run.sh
            install -d -m 0755 -o root -g wheel /usr/local/libexec/supernote-nas-backup
            if [ ! -x "${launcherPath}" ]; then
              install -m 0755 -o root -g wheel "${launcher}/bin/supernote-nas-backup-launcher" "${launcherPath}"
              /usr/bin/codesign --force --sign - --identifier com.snowboardtechie.supernote-nas-backup-launcher "${launcherPath}"
            fi
          '';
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
