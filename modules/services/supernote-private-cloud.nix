# Supernote Open Private Cloud (allenporter/supernote) service for Studio:
# 1. Server (`org.nixos.supernote-private-cloud`): uv tool venv (`supernote[all]`),
#    loopback HTTP listener (`127.0.0.1:<port>`), published tailnet-only over HTTPS
#    through Tailscale Serve when `tailscaleHttpsPort` is set (never Funnel, no
#    macOS firewall rule). Non-secret `config.yaml` lives in the store; auth keys
#    and credentials live strictly at runtime in SQLite (`<storageDir>/system/supernote.db`).
# 2. Mirror (`org.nixos.supernote-private-cloud-mirror`): event-driven + 15-minute
#    Python mirror extracting active VFS notebooks/documents/MyStyle templates into
#    plain files under `mirrorDir` so `manta-review notes` and `manta-notes` work
#    without Supernote Partner GUI or TCC prompts.
# 3. iCloud Backup (`org.nixos.supernote-icloud-backup`, optional): daily verified
#    online SQLite backup + plain-file sync into iCloud-backed `~/Documents/Supernote Private Cloud`
#    via a dedicated root-owned hardened-runtime C fork+execve launcher (isolated TCC).
{ inputs, ... }:
{
  flake.modules.darwin.supernote-private-cloud = { pkgs, config, lib, options, ... }:
    let
      cfg = config.services.supernote-private-cloud;
      homeDir = "/Users/${config.system.primaryUser}";
      uvPath = "/opt/homebrew/bin/uv";
      toolRoot = "${homeDir}/.local/share/uv/tools/supernote";
      toolVenvPython = "${toolRoot}/bin/python";
      toolServerBin = "${toolRoot}/bin/supernote-server";
      listen = "127.0.0.1:${toString cfg.port}";

      mirrorScript = ../../scripts/supernote-private-cloud-mirror.py;
      icloudBackupScript = ../../scripts/supernote-icloud-backup.sh;

      # Strict normalized absolute path check (no spaces, metacharacters, `.` / `..`, or store paths).
      isSafeAbsolutePath = s:
        let
          segments = lib.splitString "/" (lib.removePrefix "/" s);
        in
        lib.hasPrefix "/" s
        && !lib.hasSuffix "/" s
        && segments != [ ]
        && !(lib.hasPrefix "/nix/store/" s)
        && lib.all (seg: seg != "" && seg != "." && seg != ".." && builtins.match "[A-Za-z0-9._+-]+" seg != null) segments;

      # Plain absolute path check allowing spaces (e.g. `~/Documents/Supernote Private Cloud`).
      isSafeSpacedAbsolutePath = s:
        lib.hasPrefix "/" s
        && !lib.hasSuffix "/" s
        && !(lib.hasPrefix "/nix/store/" s)
        && !(lib.hasInfix "/../" "${s}/")
        && !(lib.hasInfix "/./" "${s}/")
        && !(lib.hasInfix "//" s)
        && !(lib.hasInfix "\n" s)
        && !(lib.hasInfix "\r" s);

      configDir = pkgs.writeTextDir "config.yaml" ''
        host: "127.0.0.1"
        port: ${toString cfg.port}
        ${lib.optionalString (cfg.baseUrl != null) ''base_url: "${cfg.baseUrl}"''}
        storage_dir: "${cfg.storageDir}"
        proxy_mode: "relaxed"
        mcp_enabled: ${lib.boolToString cfg.mcpEnabled}
        web_enabled: ${lib.boolToString cfg.webEnabled}
        web_notebook_preview: ${lib.boolToString cfg.webNotebookPreview}
        metrics_enabled: true
        metrics_path: "/metrics"
        default_user_quota: ${toString cfg.defaultUserQuota}
        log_level: "${cfg.logLevel}"
        trace_log_file: ""
        auth:
          enable_registration: false
          enable_remote_password_reset: false
      '';

      preflight = ''
        if [ ! -x "${uvPath}" ]; then
          echo "ERROR: uv not found at ${uvPath}" >&2
          echo "Install with: brew install uv" >&2
          exit 1
        fi
      '';

      importProbe = ''
        if [ ! -x "${toolVenvPython}" ]; then
          echo "IMPORT PROBE: python missing at ${toolVenvPython}" >&2
          return 1
        fi
        if ! "${toolVenvPython}" -c "
        import supernote.server.app
        import supernote.server.config
        import aiosqlite
        import aiohttp
        import aiohttp_remotes
        import sqlalchemy
        import alembic
        import prometheus_client
        " 2>&1; then
          echo "IMPORT PROBE: supernote install cannot load required modules" >&2
          return 1
        fi
        return 0
      '';

      serverRunner = pkgs.writeShellScriptBin "run-supernote-private-cloud" ''
        #!/bin/bash
        set -euo pipefail

        export HOME=${lib.escapeShellArg homeDir}
        export PATH="/opt/homebrew/bin:${homeDir}/.local/bin:$PATH"

        ${preflight}

        if [ ! -x "${toolServerBin}" ]; then
          echo "Installing supernote[all]==${cfg.version} into uv tool venv..."
          "${uvPath}" tool install --python ${lib.escapeShellArg cfg.pythonVersion} ${lib.escapeShellArg "supernote[all]==${cfg.version}"}
        fi

        mkdir -p ${lib.escapeShellArg cfg.stateDir}
        chmod 700 ${lib.escapeShellArg cfg.stateDir}
        mkdir -p ${lib.escapeShellArg "${cfg.storageDir}/system"}
        chmod 700 ${lib.escapeShellArg cfg.storageDir}
        mkdir -p ${lib.escapeShellArg cfg.mirrorDir}
        chmod 700 ${lib.escapeShellArg cfg.mirrorDir}
        mkdir -p ${lib.escapeShellArg cfg.metricsDir}

        exec "${toolServerBin}" serve --config-dir "${configDir}"
      '';

      upgradeScript = pkgs.writeShellScriptBin "upgrade-supernote-private-cloud" ''
        #!/bin/bash
        set -euo pipefail

        TARGET_VERSION="''${1:-${cfg.version}}"

        ${preflight}

        CURRENT_VERSION=$("${uvPath}" tool list 2>/dev/null | awk '/^supernote /{print $2}' || true)
        echo "Current version: ''${CURRENT_VERSION:-not installed}"
        echo "Installing supernote[all]==$TARGET_VERSION ..."
        "${uvPath}" tool install --python ${lib.escapeShellArg cfg.pythonVersion} --force "supernote[all]==$TARGET_VERSION"

        NEW_VERSION=$("${uvPath}" tool list 2>/dev/null | awk '/^supernote /{print $2}' || true)
        echo "New version: ''${NEW_VERSION:-unknown}"

        import_probe() {
          ${importProbe}
        }

        if ! import_probe; then
          echo "ERROR: New install failed import probe. NOT restarting service." >&2
          exit 1
        fi

        launchctl kickstart -k "gui/$(id -u)/org.nixos.supernote-private-cloud"
        echo "Service restarted at http://${listen}"
      '';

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
            char *const args[] = { "/bin/bash", "/etc/supernote-icloud-backup/run.sh", NULL };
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
      launcher = pkgs.runCommand "supernote-icloud-backup-launcher"
        {
          nativeBuildInputs = [ pkgs.stdenv.cc ];
          passAsFile = [ "launcherSource" ];
          inherit launcherSource;
        }
        ''
          mkdir -p "$out/bin"
          cp "$launcherSourcePath" main.c
          cc -O2 -Wall -Wextra -Werror main.c -o "$out/bin/supernote-icloud-backup-launcher"
        '';
      launcherIdentifier = "com.snowboardtechie.supernote-icloud-backup-launcher";
      launcherSignArgs = [ "--force" "--sign" "-" "--options" "runtime" "--identifier" launcherIdentifier ];
      launcherRevision = builtins.substring 0 32 (builtins.hashString "sha256" "${launcherSource}\n${lib.concatStringsSep " " launcherSignArgs}\n");
      launcherDir = "/usr/local/libexec/supernote-icloud-backup";
      launcherPath = "${launcherDir}/launcher";
      launcherStamp = "${launcherDir}/launcher.rev";

      icloudBackupRunScript = pkgs.writeText "supernote-icloud-backup-run.sh" ''
        set -euo pipefail
        cd /
        export HOME=${lib.escapeShellArg homeDir}
        export PATH=/usr/bin:/bin:/usr/sbin:/sbin
        export STORAGE_DIR=${lib.escapeShellArg cfg.storageDir}
        export MIRROR_DIR=${lib.escapeShellArg cfg.mirrorDir}
        export MANIFEST_PATH=${lib.escapeShellArg "${cfg.stateDir}/mirror-manifest.json"}
        export DEST_DIR=${lib.escapeShellArg cfg.icloudBackup.destDir}
        export STAGING_DIR=${lib.escapeShellArg cfg.icloudBackup.stagingDir}
        export METRICS_DIR=${lib.escapeShellArg cfg.metricsDir}
        export KEEP=${lib.escapeShellArg (toString cfg.icloudBackup.keep)}
        export PYTHON=${lib.escapeShellArg "${pkgs.python3}/bin/python3"}
        export MIRROR_SCRIPT=${lib.escapeShellArg "${mirrorScript}"}
        export SQLITE3=${lib.escapeShellArg "${pkgs.sqlite}/bin/sqlite3"}
        export ZSTD=${lib.escapeShellArg "${pkgs.zstd}/bin/zstd"}
        export RSYNC=/usr/bin/rsync
        ${lib.optionalString (cfg.userEmail != null) "export USER_EMAIL=${lib.escapeShellArg cfg.userEmail}"}
        exec /bin/bash ${lib.escapeShellArg "${icloudBackupScript}"}
      '';

      icloudBackupTime = "${toString cfg.icloudBackup.hour}:${lib.fixedWidthNumber 2 cfg.icloudBackup.minute}";

      alertRules = [
        {
          alert = "SupernoteMirrorFailed";
          expr = "supernote_mirror_success == 0";
          "for" = "10m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Supernote Private Cloud plain-file mirror failed";
            description = "The local mirror of Supernote Private Cloud files failed. See /tmp/supernote-private-cloud-mirror.error.log.";
          };
        }
      ] ++ lib.optionals cfg.icloudBackup.enable [
        {
          alert = "SupernoteIcloudBackupFailed";
          expr = "supernote_icloud_backup_success == 0";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Supernote Private Cloud iCloud backup failed";
            description = "The last daily backup of Supernote Private Cloud did not finish cleanly. See /tmp/supernote-icloud-backup.log and /tmp/supernote-icloud-backup.error.log.";
          };
        }
        {
          alert = "SupernoteIcloudBackupOverdue";
          expr = "(supernote_icloud_backup_bootstrapped == 1) and ((time() - supernote_icloud_backup_last_success_timestamp_seconds) > ${toString (26 * 3600)})";
          "for" = "1h";
          labels = { severity = "warning"; };
          annotations = {
            summary = "No Supernote Private Cloud iCloud backup in over a day";
            description = "The last Supernote Private Cloud iCloud backup is {{ $value | humanizeDuration }} old (scheduled daily at ${icloudBackupTime}).";
          };
        }
        {
          alert = "SupernoteIcloudBackupMissing";
          expr = "absent(supernote_icloud_backup_last_run_timestamp_seconds)";
          "for" = "26h";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Supernote Private Cloud iCloud backup has never reported";
            description = "No Supernote Private Cloud iCloud backup run has written its metrics in over a day (scheduled daily at ${icloudBackupTime}).";
          };
        }
      ];
    in
    {
      options.services.supernote-private-cloud = {
        enable = lib.mkEnableOption "Allen Porter Open Private Cloud for Supernote";

        version = lib.mkOption {
          type = lib.types.str;
          default = "0.30.1";
          description = "Pinned `supernote` PyPI package version installed via `uv tool install`.";
        };

        pythonVersion = lib.mkOption {
          type = lib.types.str;
          default = "3.13";
          description = "Python version passed to `uv tool install --python`.";
        };

        port = lib.mkOption {
          type = lib.types.port;
          default = 8795;
          description = "Loopback port on 127.0.0.1 for the Open Private Cloud server.";
        };

        tailscaleHttpsPort = lib.mkOption {
          type = lib.types.nullOr lib.types.port;
          default = null;
          example = 8795;
          description = "Tailnet-only HTTPS port published by Tailscale Serve (never Funnel). null publishes nothing.";
        };

        baseUrl = lib.mkOption {
          type = lib.types.nullOr (lib.types.strMatching "https?://[^/[:space:]]+");
          default = null;
          example = "https://bryans-mac-studio.tail5ba690.ts.net:8795";
          description = "Public base_url reported in signed OSS upload/download URLs.";
        };

        stateDir = lib.mkOption {
          type = lib.types.str;
          default = "${homeDir}/.local/state/supernote-private-cloud";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/supernote-private-cloud"'';
          description = "State directory for Private Cloud data, mirror, and metrics.";
        };

        storageDir = lib.mkOption {
          type = lib.types.str;
          default = "${cfg.stateDir}/storage";
          defaultText = lib.literalExpression ''"''${config.services.supernote-private-cloud.stateDir}/storage"'';
          description = "Open Private Cloud `storage_dir` holding SQLite DB, blobs, and preview cache.";
        };

        mirrorDir = lib.mkOption {
          type = lib.types.str;
          default = "${cfg.stateDir}/mirror";
          defaultText = lib.literalExpression ''"''${config.services.supernote-private-cloud.stateDir}/mirror"'';
          description = "Local plain-file mirror directory fed to `manta-review notes`.";
        };

        metricsDir = lib.mkOption {
          type = lib.types.str;
          default = "${cfg.stateDir}/metrics";
          defaultText = lib.literalExpression ''"''${config.services.supernote-private-cloud.stateDir}/metrics"'';
          description = "Prometheus node_exporter textfile collector directory for mirror and backup metrics.";
        };

        userEmail = lib.mkOption {
          type = lib.types.nullOr lib.types.str;
          default = null;
          description = "Optional user email passed to mirror/backup scripts if more than one active account exists.";
        };

        webEnabled = lib.mkOption {
          type = lib.types.bool;
          default = true;
          description = "Serve the Open Private Cloud Web UI.";
        };

        webNotebookPreview = lib.mkOption {
          type = lib.types.bool;
          default = true;
          description = "Generate PNG notebook page previews for Web UI viewing.";
        };

        mcpEnabled = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = "Whether to enable the built-in MCP HTTP endpoint.";
        };

        defaultUserQuota = lib.mkOption {
          type = lib.types.ints.unsigned;
          default = 0;
          description = "Default per-user quota in bytes (0 = bounded by volume free space).";
        };

        logLevel = lib.mkOption {
          type = lib.types.enum [ "DEBUG" "INFO" "WARNING" "ERROR" ];
          default = "INFO";
          description = "Open Private Cloud server log verbosity.";
        };

        icloudBackup = {
          enable = lib.mkEnableOption "daily verified SQLite + plain-file mirror backup to iCloud Drive";

          destDir = lib.mkOption {
            type = lib.types.strMatching "/[^\n]+";
            default = "${homeDir}/Documents/Supernote Private Cloud";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/Documents/Supernote Private Cloud"'';
            description = "Destination folder inside iCloud-synced Documents holding `Files/` and `db/`.";
          };

          stagingDir = lib.mkOption {
            type = lib.types.str;
            default = "${cfg.stateDir}/backup-staging";
            defaultText = lib.literalExpression ''"''${config.services.supernote-private-cloud.stateDir}/backup-staging"'';
            description = "Local temporary staging directory for online SQLite backup + compression.";
          };

          keep = lib.mkOption {
            type = lib.types.ints.positive;
            default = 7;
            description = "Number of compressed `supernote.db` snapshots retained in `destDir/db/`.";
          };

          hour = lib.mkOption {
            type = lib.types.ints.between 0 23;
            default = 3;
            description = "Hour of day to run iCloud backup.";
          };

          minute = lib.mkOption {
            type = lib.types.ints.between 0 59;
            default = 45;
            description = "Minute to run iCloud backup.";
          };
        };
      };

      config = lib.mkIf cfg.enable (lib.mkMerge [
        {
          assertions = [
            {
              assertion = cfg.tailscaleHttpsPort == null || config.services.tailscale.enable;
              message = "services.supernote-private-cloud.tailscaleHttpsPort requires services.tailscale";
            }
            {
              assertion = lib.all isSafeAbsolutePath [ cfg.stateDir cfg.storageDir cfg.mirrorDir cfg.metricsDir cfg.icloudBackup.stagingDir ];
              message = "services.supernote-private-cloud directories must be normalized absolute paths without whitespace or shell metacharacters";
            }
            {
              assertion = isSafeSpacedAbsolutePath cfg.icloudBackup.destDir;
              message = "services.supernote-private-cloud.icloudBackup.destDir must be a plain runtime absolute path";
            }
            {
              assertion =
                let
                  d = cfg.icloudBackup.destDir;
                  internal = [ cfg.stateDir cfg.storageDir cfg.mirrorDir cfg.metricsDir ];
                in
                lib.all (p: d != p && !(lib.hasPrefix "${p}/" d) && !(lib.hasPrefix "${d}/" p)) internal;
              message = "services.supernote-private-cloud.icloudBackup.destDir must not overlap stateDir, storageDir, mirrorDir, or metricsDir";
            }
            {
              assertion = cfg.userEmail == null || (cfg.userEmail != "" && builtins.match "[^[:space:]]+" cfg.userEmail != null);
              message = "services.supernote-private-cloud.userEmail must be null or a non-empty string without whitespace";
            }
            {
              assertion = builtins.match "[A-Za-z0-9._-]+" cfg.version != null && builtins.match "[0-9]+\\.[0-9]+" cfg.pythonVersion != null;
              message = "services.supernote-private-cloud.version and pythonVersion must be well-formed version strings";
            }
          ];

          environment.systemPackages = [ upgradeScript ];

          launchd.user.agents.supernote-private-cloud.serviceConfig = {
            Label = "org.nixos.supernote-private-cloud";
            ProgramArguments = [ "${serverRunner}/bin/run-supernote-private-cloud" ];
            WorkingDirectory = cfg.stateDir;
            EnvironmentVariables.HOME = homeDir;
            RunAtLoad = true;
            KeepAlive = true;
            ThrottleInterval = 10;
            ExitTimeOut = 30;
            SoftResourceLimits.NumberOfFiles = 8192;
            HardResourceLimits.NumberOfFiles = 8192;
            StandardOutPath = "/tmp/supernote-private-cloud.log";
            StandardErrorPath = "/tmp/supernote-private-cloud.error.log";
          };

          launchd.user.agents.supernote-private-cloud-mirror.serviceConfig = {
            Label = "org.nixos.supernote-private-cloud-mirror";
            ProgramArguments = [
              "${pkgs.python3}/bin/python3"
              "${mirrorScript}"
              "--storage-dir"
              cfg.storageDir
              "--mirror-dir"
              cfg.mirrorDir
              "--manifest-path"
              "${cfg.stateDir}/mirror-manifest.json"
              "--metrics-dir"
              cfg.metricsDir
            ] ++ lib.optionals (cfg.userEmail != null) [ "--user-email" cfg.userEmail ];
            RunAtLoad = true;
            WatchPaths = [ "${cfg.storageDir}/system" ];
            StartInterval = 900;
            ThrottleInterval = 5;
            ProcessType = "Background";
            LowPriorityIO = true;
            Nice = 10;
            StandardOutPath = "/tmp/supernote-private-cloud-mirror.log";
            StandardErrorPath = "/tmp/supernote-private-cloud-mirror.error.log";
          };

          # Loopback listener only: no macOS firewall exception.
          system.activationScripts.extraActivation.text = lib.mkAfter (lib.optionalString (cfg.tailscaleHttpsPort != null) ''

            # === supernote-private-cloud: server via Tailscale Serve ===
            if ! ${pkgs.coreutils}/bin/timeout --foreground 30s \
              ${config.services.tailscale.package}/bin/tailscale serve \
                --bg \
                --yes \
                --https=${toString cfg.tailscaleHttpsPort} \
                http://${listen}; then
              echo "Failed to configure Tailscale Serve for Supernote Private Cloud on port ${toString cfg.tailscaleHttpsPort}" >&2
              exit 1
            fi
          '');
        }

        (lib.mkIf cfg.icloudBackup.enable {
          launchd.user.agents.supernote-icloud-backup.serviceConfig = {
            Label = "org.nixos.supernote-icloud-backup";
            ProgramArguments = [ launcherPath ];
            StartCalendarInterval = [{ Hour = cfg.icloudBackup.hour; Minute = cfg.icloudBackup.minute; }];
            ProcessType = "Background";
            ExitTimeOut = 315;
            LowPriorityIO = true;
            Nice = 10;
            StandardOutPath = "/tmp/supernote-icloud-backup.log";
            StandardErrorPath = "/tmp/supernote-icloud-backup.error.log";
          };

          environment.etc."supernote-icloud-backup/run.sh".source = icloudBackupRunScript;

          system.activationScripts.extraActivation.text = lib.mkAfter ''
            /usr/bin/install -d -m 0755 -o root -g wheel "${launcherDir}"
            sib_current_rev=$(/bin/cat "${launcherStamp}" 2>/dev/null || true)
            if [ ! -x "${launcherPath}" ] || [ "$sib_current_rev" != "${launcherRevision}" ]; then
              sib_existed=0
              if [ -e "${launcherPath}" ]; then
                sib_existed=1
              fi
              /bin/rm -f "${launcherPath}.tmp" "${launcherStamp}.tmp"
              /usr/bin/install -m 0755 -o root -g wheel "${launcher}/bin/supernote-icloud-backup-launcher" "${launcherPath}.tmp"
              /usr/bin/codesign ${lib.escapeShellArgs launcherSignArgs} "${launcherPath}.tmp"
              /bin/mv -f "${launcherPath}.tmp" "${launcherPath}"
              printf '%s\n' "${launcherRevision}" > "${launcherStamp}.tmp"
              /usr/sbin/chown root:wheel "${launcherStamp}.tmp"
              /bin/chmod 0644 "${launcherStamp}.tmp"
              /bin/mv -f "${launcherStamp}.tmp" "${launcherStamp}"
              sib_uid=$(/usr/bin/id -u ${lib.escapeShellArg config.system.primaryUser} 2>/dev/null || true)
              if [ -n "$sib_uid" ]; then
                /bin/launchctl bootout "gui/$sib_uid/org.nixos.supernote-icloud-backup" >/dev/null 2>&1 || true
                # Wait up to ~5s for bootout to finish so userLaunchd reloads a fresh cdhash.
                for _ in $(/usr/bin/seq 1 25); do
                  /bin/launchctl print "gui/$sib_uid/org.nixos.supernote-icloud-backup" >/dev/null 2>&1 || break
                  /bin/sleep 0.2
                done
              fi
              /bin/rm -f ${lib.escapeShellArg "${homeDir}/Library/LaunchAgents/org.nixos.supernote-icloud-backup.plist"}
              if [ "$sib_existed" = 1 ]; then
                echo "WARNING: supernote-icloud-backup launcher updated at ${launcherPath}; re-grant Documents access if macOS prompts." >&2
              fi
            fi
          '';
        })

        (lib.optionalAttrs (options.services ? monitoring) {
          services.monitoring.blackbox.contentProbes."Supernote Private Cloud" = {
            url = "http://${listen}/api/health";
            bodyMatches = "^Open Private Cloud Server\\s*$";
          };

          services.monitoring.extraScrapeConfigs = [{
            job_name = "supernote-private-cloud";
            static_configs = [{
              targets = [ listen ];
              labels = {
                host = "studio";
                service = "supernote-private-cloud";
              };
            }];
          }];

          services.monitoring.nodeExporter.textfileDirectories = [ cfg.metricsDir ];
          services.monitoring.extraAlertRules = alertRules;
        })
      ]);
    };

  flake.modules.nixos.supernote-private-cloud = { };
}
