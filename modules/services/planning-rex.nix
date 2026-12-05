# Studio's dedicated Planning Rex host (durable-pi-workspace#645): runs
# `rex-tui/scripts/planning-rex-host.sh run` in the foreground under launchd
# `KeepAlive`, hosting the `Planning` Rex session (Plans, Decisions, Threads,
# Activity tabs running `planning-tui`) over a dedicated Unix socket and
# embedded Tailscale node (`planning-rex`), apart from the main Rex server,
# `sgg-rex`, and `studio-rex`.
#
# Like sgg-rex, studio-rex, pi-bots and pi-bots-voice, it runs from a checkout
# and user-installed binary (`~/.local/bin/planning-tui`), not the store:
# updating `planning-tui` or the host script needs
# `launchctl kickstart -k gui/$(id -u)/org.nixos.planning-rex`, not a system
# rebuild. Its ProgramArguments lead with `/bin/bash`, so `base/homebrew.nix`
# never needlessly re-pins or restarts it on brew upgrades.
{ inputs, ... }:
{
  flake.modules.darwin.planning-rex = { config, lib, ... }:
    let
      cfg = config.services.planning-rex;
      homeDir = "/Users/${config.system.primaryUser}";
    in
    {
      options.services.planning-rex = {
        enable = lib.mkEnableOption "the dedicated Planning Rex host (planning-rex-host.sh run) as a launchd user agent";

        checkout = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/code/durable-pi-workspace";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/durable-pi-workspace"'';
          description = "The durable-pi-workspace checkout holding `rex-tui/scripts/planning-rex-host.sh`.";
        };

        stateDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/.local/state/pi-durable/planning-rex";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/planning-rex"'';
          description = "State directory for the Planning Rex host's socket and embedded tsnet identity (preserved across restarts).";
        };

        tailscaleHostname = lib.mkOption {
          type = lib.types.strMatching "[a-z0-9][a-z0-9-]{0,62}";
          default = "planning-rex";
          description = "Embedded Tailscale (tsnet) device name when `localOnly` is false.";
        };

        localOnly = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = "When true, pass `--local-only` to `planning-rex-host.sh run` (Unix socket only, no embedded tsnet node).";
        };

        workDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/code/durable-pi-workspace";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/durable-pi-workspace"'';
          description = "Working directory passed as `PLANNING_WORK_DIR` to each tab's `planning-tui`.";
        };

        planningApiUrl = lib.mkOption {
          type = lib.types.nullOr (lib.types.strMatching "https?://[^[:space:]]+");
          default = null;
          example = "https://bryans-mac-studio.tail5ba690.ts.net:8792";
          description = "Optional `PLANNING_API_URL` override passed to each tab's `planning-tui`; null uses `planning-tui`'s built-in default.";
        };
      };

      config = lib.mkIf cfg.enable {
        launchd.user.agents.planning-rex.serviceConfig = {
          ProgramArguments = [
            "/bin/bash"
            "${cfg.checkout}/rex-tui/scripts/planning-rex-host.sh"
            "run"
          ] ++ lib.optional cfg.localOnly "--local-only";
          WorkingDirectory = cfg.checkout;
          EnvironmentVariables = {
            HOME = homeDir;
            PATH = lib.concatStringsSep ":" [
              "${homeDir}/.local/bin"
              "/run/current-system/sw/bin"
              "${config.homebrew.prefix}/bin"
              "/usr/local/bin"
              "/usr/bin"
              "/bin"
              "/usr/sbin"
              "/sbin"
            ];
            STATE_DIR = cfg.stateDir;
            TAILSCALE_HOSTNAME = cfg.tailscaleHostname;
            PLANNING_WORK_DIR = cfg.workDir;
          } // lib.optionalAttrs (cfg.planningApiUrl != null) {
            PLANNING_API_URL = cfg.planningApiUrl;
          };
          RunAtLoad = true;
          KeepAlive = true;
          ThrottleInterval = 30;
          ExitTimeOut = 15;
          StandardOutPath = "/tmp/planning-rex.log";
          StandardErrorPath = "/tmp/planning-rex.error.log";
        };
      };
    };

  # NixOS aspect - not implemented (the Planning Rex host runs on macOS Studio).
  flake.modules.nixos.planning-rex = { ... }: {
    # TODO: systemd user service equivalent if a NixOS host ever runs the Planning Rex host.
  };
}
