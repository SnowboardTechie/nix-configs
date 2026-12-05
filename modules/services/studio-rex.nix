# Studio's dedicated Ops Rex host (durable-pi-workspace#642): runs
# `rex-tui/scripts/studio-rex-host.sh run` in the foreground under launchd
# `KeepAlive`, hosting the `Studio Ops` Rex session (Home, Alerts, Updates,
# Usage tabs running `studio-tui`) over a dedicated Unix socket and embedded
# Tailscale node (`studio-rex`), apart from the main Rex server and `sgg-rex`.
#
# Like sgg-rex, pi-bots and pi-bots-voice, it runs from a checkout and
# user-installed binary (`~/.local/bin/studio-tui`), not the store: updating
# `studio-tui` or the host script needs
# `launchctl kickstart -k gui/$(id -u)/org.nixos.studio-rex`, not a system
# rebuild. Its ProgramArguments lead with `/bin/bash`, so `base/homebrew.nix`
# never needlessly re-pins or restarts it on brew upgrades.
{ inputs, ... }:
{
  flake.modules.darwin.studio-rex = { config, lib, ... }:
    let
      cfg = config.services.studio-rex;
      homeDir = "/Users/${config.system.primaryUser}";
    in
    {
      options.services.studio-rex = {
        enable = lib.mkEnableOption "the dedicated Studio Ops Rex host (studio-rex-host.sh run) as a launchd user agent";

        checkout = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/code/durable-pi-workspace";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/durable-pi-workspace"'';
          description = "The durable-pi-workspace checkout holding `rex-tui/scripts/studio-rex-host.sh`.";
        };

        stateDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/.local/state/pi-durable/studio-rex";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/studio-rex"'';
          description = "State directory for the Studio Ops Rex host's socket and embedded tsnet identity (preserved across restarts).";
        };

        tailscaleHostname = lib.mkOption {
          type = lib.types.strMatching "[a-z0-9][a-z0-9-]{0,62}";
          default = "studio-rex";
          description = "Embedded Tailscale (tsnet) device name when `localOnly` is false.";
        };

        localOnly = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = "When true, pass `--local-only` to `studio-rex-host.sh run` (Unix socket only, no embedded tsnet node).";
        };

        workDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/code/durable-pi-workspace";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/durable-pi-workspace"'';
          description = "Working directory passed as `STUDIO_WORK_DIR` to each tab's `studio-tui` for opening `pi` triage tabs.";
        };

        samplerApiUrl = lib.mkOption {
          type = lib.types.nullOr (lib.types.strMatching "https?://[^[:space:]]+");
          default = null;
          example = "http://127.0.0.1:8791";
          description = "Optional `SAMPLER_API_URL` override passed to each tab's `studio-tui`; null uses `studio-tui`'s built-in loopback default.";
        };
      };

      config = lib.mkIf cfg.enable {
        launchd.user.agents.studio-rex.serviceConfig = {
          ProgramArguments = [
            "/bin/bash"
            "${cfg.checkout}/rex-tui/scripts/studio-rex-host.sh"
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
            STUDIO_WORK_DIR = cfg.workDir;
          } // lib.optionalAttrs (cfg.samplerApiUrl != null) {
            SAMPLER_API_URL = cfg.samplerApiUrl;
          };
          RunAtLoad = true;
          KeepAlive = true;
          ThrottleInterval = 30;
          ExitTimeOut = 15;
          StandardOutPath = "/tmp/studio-rex.log";
          StandardErrorPath = "/tmp/studio-rex.error.log";
        };
      };
    };

  # NixOS aspect - not implemented (the Studio Ops Rex host runs on macOS Studio).
  flake.modules.nixos.studio-rex = { ... }: {
    # TODO: systemd user service equivalent if a NixOS host ever runs the Studio Ops Rex host.
  };
}
