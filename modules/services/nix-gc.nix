# Scheduled Nix garbage collection: prune old nix-darwin system generations and
# collect unreferenced /nix/store paths on Determinate Nix hosts.
#
# Because Determinate Nix manages /etc/nix/nix.conf (`nix.enable = false` in
# modules/base/nix-settings.nix), nix-darwin's built-in `nix.gc` is disabled.
# This module runs scripts/nix-gc.sh from a root LaunchDaemon (root is needed
# to lock and prune /nix/var/nix/profiles/system) on a calendar schedule with
# low-priority background I/O.
#
# With the monitoring module on the same host, it writes nix-gc.prom for
# node_exporter's textfile collector and alerts on failures (NixGcFailed) and
# overdue runs (NixGcOverdue).
{ inputs, ... }:
{
  flake.modules.darwin.nix-gc = { pkgs, config, lib, options, ... }:
    let
      cfg = config.services.nix-gc;
      script = pkgs.writeScript "nix-gc"
        (builtins.readFile ../../scripts/nix-gc.sh);
      logFile = "/var/log/nix-gc.log";
      label = config.launchd.daemons.nix-gc.serviceConfig.Label;
      scheduleText =
        let
          weekdays = [ "Sunday" "Monday" "Tuesday" "Wednesday" "Thursday" "Friday" "Saturday" ];
          time = "${toString cfg.hour}:${lib.fixedWidthNumber 2 cfg.minute}";
        in
        if cfg.weekday == null then "daily at ${time}"
        else "weekly on ${builtins.elemAt weekdays cfg.weekday} at ${time}";
      # Weekly: warn if no success for 9 days (allows one delayed/missed wake);
      # Daily: warn if no success for 26 hours.
      overdueSeconds = if cfg.weekday == null then 26 * 3600 else 9 * 86400;

      calendarEntry =
        {
          Hour = cfg.hour;
          Minute = cfg.minute;
        }
        // lib.optionalAttrs (cfg.weekday != null) {
          Weekday = cfg.weekday;
        };

      alertRules = [
        {
          alert = "NixGcFailed";
          expr = "nix_gc_success == 0";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Scheduled Nix garbage collection failed on {{ $labels.instance }}";
            description = "The last scheduled Nix GC run (${scheduleText}, keeping ${toString cfg.keepGenerations} system generations) failed. See ${logFile} and `sudo launchctl print system/${label}`.";
          };
        }
        {
          alert = "NixGcOverdue";
          expr = "time() - nix_gc_last_success_timestamp_seconds > ${toString overdueSeconds}";
          "for" = "1h";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Scheduled Nix garbage collection is overdue on {{ $labels.instance }}";
            description = "The last successful Nix GC run is {{ $value | humanizeDuration }} old (scheduled ${scheduleText}). See ${logFile} and `sudo launchctl print system/${label}`.";
          };
        }
      ];
    in
    {
      options.services.nix-gc = {
        enable = lib.mkEnableOption "scheduled Nix generation pruning and store garbage collection";

        keepGenerations = lib.mkOption {
          type = lib.types.ints.positive;
          default = 10;
          description = "Number of nix-darwin system generations to retain when pruning.";
        };

        weekday = lib.mkOption {
          type = lib.types.nullOr (lib.types.ints.between 0 6);
          default = 0;
          description = "Day of week (0 = Sunday .. 6 = Saturday) to run GC; null runs daily.";
        };

        hour = lib.mkOption {
          type = lib.types.ints.between 0 23;
          default = 4;
          description = "Hour of day (0-23) to run scheduled Nix GC.";
        };

        minute = lib.mkOption {
          type = lib.types.ints.between 0 59;
          default = 30;
          description = "Minute of hour (0-59) to run scheduled Nix GC.";
        };

        systemProfile = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "/nix/var/nix/profiles/system";
          description = "Path to the nix-darwin system profile to prune.";
        };

        metricsDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "/var/db/nix-gc/metrics";
          description = "Root-owned, world-readable directory where nix-gc writes nix-gc.prom for node_exporter.";
        };
      };

      config = lib.mkIf cfg.enable (lib.mkMerge [
        {
          launchd.daemons.nix-gc.serviceConfig = {
            # A system daemon must not exec /nix/store directly: wait for the
            # Nix volume and default profile first (see services/AGENTS.md).
            ProgramArguments = [
              "/bin/sh"
              "-c"
              ''
                while [ ! -x "$1" ] || [ ! -x /nix/var/nix/profiles/default/bin/nix ]; do
                  /bin/sleep 1
                done
                exec "$@"
              ''
              "wait-for-nix-store"
              "${script}"
            ];
            StartCalendarInterval = [ calendarEntry ];
            ProcessType = "Background";
            LowPriorityIO = true;
            Nice = 10;
            EnvironmentVariables = {
              PATH = "/usr/bin:/bin:/usr/sbin:/sbin";
              KEEP_GENERATIONS = toString cfg.keepGenerations;
              SYSTEM_PROFILE = cfg.systemProfile;
              METRICS_DIR = cfg.metricsDir;
            };
            # Root daemons log under /var/log, never /tmp (services/AGENTS.md).
            StandardOutPath = logFile;
            StandardErrorPath = logFile;
          };

          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === nix-gc: metrics directory ===
            /usr/bin/install -d -o root -g wheel -m 0755 ${lib.escapeShellArg cfg.metricsDir}
          '';
        }

        # Only hosts that import the monitoring module have these options.
        (lib.optionalAttrs (options.services ? monitoring) {
          services.monitoring = {
            nodeExporter.textfileDirectories = [ cfg.metricsDir ];
            extraAlertRules = alertRules;
          };
        })
      ]);
    };

  # NixOS aspect: delegates to native nix.gc when enabled.
  flake.modules.nixos.nix-gc = { config, lib, ... }:
    let
      cfg = config.services.nix-gc;
    in
    {
      options.services.nix-gc = {
        enable = lib.mkEnableOption "scheduled Nix garbage collection";

        dates = lib.mkOption {
          type = lib.types.str;
          default = "weekly";
          description = "systemd calendar schedule for nix.gc.";
        };

        deleteOlderThan = lib.mkOption {
          type = lib.types.str;
          default = "14d";
          description = "Age threshold passed to nix-collect-garbage --delete-older-than.";
        };
      };

      config = lib.mkIf cfg.enable {
        nix.gc = {
          automatic = true;
          dates = cfg.dates;
          options = "--delete-older-than ${cfg.deleteOlderThan}";
        };
      };
    };
}
