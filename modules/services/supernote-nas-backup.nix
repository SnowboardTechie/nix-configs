# Nightly backup of macOS Supernote Partner's synced Supernote folder to an SMB
# share on the NAS (`scripts/supernote-nas-backup.sh`).
{ inputs, ... }:
{
  flake.modules.darwin.supernote-nas-backup = { pkgs, config, lib, options, ... }:
    let
      cfg = config.services.supernote-nas-backup;
      homeDir = "/Users/${config.system.primaryUser}";
      script = ../../scripts/supernote-nas-backup.sh;
      launcherSource = ''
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
            char *const envp[] = { "PATH=/usr/bin:/bin:/usr/sbin:/sbin", NULL };
            execve(args[0], args, envp);
            perror("execve");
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
      '';
      launcher = pkgs.runCommand "supernote-nas-backup-launcher"
        {
          nativeBuildInputs = [ pkgs.stdenv.cc ];
          passAsFile = [ "launcherSource" ];
          inherit launcherSource;
        }
        ''
          mkdir -p "$out/bin"
          cp "$launcherSourcePath" main.c
          cc -O2 -Wall -Wextra -Werror main.c -o "$out/bin/supernote-nas-backup-launcher"
        '';
      launcherIdentifier = "com.snowboardtechie.supernote-nas-backup-launcher";
      launcherSignArgs = [ "--force" "--sign" "-" "--options" "runtime" "--identifier" launcherIdentifier ];
      launcherRevision = builtins.substring 0 32 (builtins.hashString "sha256" "${launcherSource}\n${lib.concatStringsSep " " launcherSignArgs}\n");
      launcherDir = "/usr/local/libexec/supernote-nas-backup";
      launcherPath = "${launcherDir}/launcher";
      launcherStamp = "${launcherDir}/launcher.rev";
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
          # Allows spaces because the default contains "Application Support".
          type = lib.types.strMatching "/[^\n]+";
          default = "${homeDir}/Library/Containers/com.ratta.supernote/Data/Library/Application Support/com.ratta.supernote";
          description = "Supernote Partner's container folder holding synced `<account>/Supernote` directories.";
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

          system.activationScripts.extraActivation.text = lib.mkAfter ''
            /usr/bin/install -d -m 0755 -o root -g wheel "${launcherDir}"
            snb_current_rev=$(/bin/cat "${launcherStamp}" 2>/dev/null || true)
            if [ ! -x "${launcherPath}" ] || [ "$snb_current_rev" != "${launcherRevision}" ]; then
              snb_existed=0
              if [ -e "${launcherPath}" ]; then
                snb_existed=1
              fi
              /bin/rm -f "${launcherPath}.tmp" "${launcherStamp}.tmp"
              /usr/bin/install -m 0755 -o root -g wheel "${launcher}/bin/supernote-nas-backup-launcher" "${launcherPath}.tmp"
              /usr/bin/codesign ${lib.escapeShellArgs launcherSignArgs} "${launcherPath}.tmp"
              /bin/mv -f "${launcherPath}.tmp" "${launcherPath}"
              printf '%s\n' "${launcherRevision}" > "${launcherStamp}.tmp"
              /usr/sbin/chown root:wheel "${launcherStamp}.tmp"
              /bin/chmod 0644 "${launcherStamp}.tmp"
              /bin/mv -f "${launcherStamp}.tmp" "${launcherStamp}"
              if [ "$snb_existed" -eq 1 ]; then
                snb_uid=$(/usr/bin/id -u ${lib.escapeShellArg config.system.primaryUser} 2>/dev/null || true)
                if [ -n "$snb_uid" ]; then
                  /bin/launchctl bootout "gui/$snb_uid/org.nixos.supernote-nas-backup" >/dev/null 2>&1 || true
                  snb_waited=0
                  while /bin/launchctl print "gui/$snb_uid/org.nixos.supernote-nas-backup" >/dev/null 2>&1; do
                    [ "$snb_waited" -ge 140 ] && break
                    /bin/sleep 0.5
                    snb_waited=$((snb_waited + 1))
                  done
                fi
                /bin/rm -f ${lib.escapeShellArg "${homeDir}/Library/LaunchAgents/org.nixos.supernote-nas-backup.plist"}
                echo "WARNING: supernote-nas-backup launcher updated at ${launcherPath}; re-grant Full Disk Access if backups report Operation not permitted." >&2
              fi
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
