# The SGG workspace's dedicated Rex host (durable-pi-workspace#632): runs
# `rex-tui/scripts/sgg-rex-host.sh run` in the foreground under launchd
# `KeepAlive`, hosting the `SGG Pre-Review` Rex session (Reviews, Dependencies,
# Audit Fixes, Feed & Metrics tabs running `sgg-tui`) over a dedicated Unix
# socket and embedded Tailscale node (`sgg-rex`), apart from the main Rex
# server.
#
# Like pi-bots and pi-bots-voice, it runs from a checkout and user-installed
# binary (`~/.local/bin/sgg-tui`), not the store: updating `sgg-tui` or the
# host script needs `launchctl kickstart -k gui/$(id -u)/org.nixos.sgg-rex`,
# not a system rebuild. Its ProgramArguments lead with `/bin/bash`, so
# `base/homebrew.nix` never needlessly re-pins or restarts it on brew upgrades.
{ inputs, ... }:
{
  flake.modules.darwin.sgg-rex = { config, lib, ... }:
    let
      cfg = config.services.sgg-rex;
      homeDir = "/Users/${config.system.primaryUser}";
    in
    {
      options.services.sgg-rex = {
        enable = lib.mkEnableOption "the dedicated SGG Rex host (sgg-rex-host.sh run) as a launchd user agent";

        checkout = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/code/durable-pi-workspace";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/durable-pi-workspace"'';
          description = "The durable-pi-workspace checkout holding `rex-tui/scripts/sgg-rex-host.sh`.";
        };

        stateDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/.local/state/pi-durable/sgg-rex";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/sgg-rex"'';
          description = "State directory for the SGG Rex host's socket and embedded tsnet identity (preserved across restarts).";
        };

        tailscaleHostname = lib.mkOption {
          type = lib.types.strMatching "[a-z0-9][a-z0-9-]{0,62}";
          default = "sgg-rex";
          description = "Embedded Tailscale (tsnet) device name when `localOnly` is false.";
        };

        localOnly = lib.mkOption {
          type = lib.types.bool;
          default = false;
          description = "When true, pass `--local-only` to `sgg-rex-host.sh run` (Unix socket only, no embedded tsnet node).";
        };

        sggCheckoutDir = lib.mkOption {
          type = lib.types.strMatching "/[^[:space:]]+";
          default = "${homeDir}/code/sgg";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/sgg"'';
          description = "Working directory passed as `SGG_CHECKOUT_DIR` to each tab's `sgg-tui` for opening `pi` tabs.";
        };

        apiUrl = lib.mkOption {
          type = lib.types.nullOr (lib.types.strMatching "https://[^[:space:]]+");
          default = null;
          example = "https://bryans-mac-studio.tail5ba690.ts.net:8790";
          description = "Optional `SGG_API_URL` override passed to each tab's `sgg-tui`; null uses `sgg-tui`'s built-in default.";
        };
      };

      config = lib.mkIf cfg.enable {
        launchd.user.agents.sgg-rex.serviceConfig = {
          ProgramArguments = [
            "/bin/bash"
            "${cfg.checkout}/rex-tui/scripts/sgg-rex-host.sh"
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
            SGG_CHECKOUT_DIR = cfg.sggCheckoutDir;
          } // lib.optionalAttrs (cfg.apiUrl != null) {
            SGG_API_URL = cfg.apiUrl;
          };
          RunAtLoad = true;
          KeepAlive = true;
          ThrottleInterval = 30;
          ExitTimeOut = 15;
          StandardOutPath = "/tmp/sgg-rex.log";
          StandardErrorPath = "/tmp/sgg-rex.error.log";
        };
      };
    };

  # NixOS aspect - not implemented (the SGG Rex host runs on macOS Studio).
  flake.modules.nixos.sgg-rex = { ... }: {
    # TODO: systemd user service equivalent if a NixOS host ever runs the SGG Rex host.
  };
}
