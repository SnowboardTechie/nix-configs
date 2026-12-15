# Manta bridge: the Studio side of the Supernote Manta's private link
# (durable-pi-workspace `workspaces/manta/`, plan
# vault/2026-12-14-supernote-manta-studio-bridge-plan.md). A loopback HTTP
# service on Nix's Node that the Manta's `.snplg` plugin reaches over
# Tailscale Serve: `/api/v1/*` behind a per-device bearer token, `/health` and
# `/metrics` (`manta_bridge_ready 1`) for the probe.
#
# Runs from the shared deployment checkout (`~/.local/share/pi-durable/sgg-deployment`,
# the same clean pushed-main checkout as services.pi-durable), compiled to
# `dist/workspaces/manta/src/main.js`.
#
# Nothing here reads or writes a secret. The service reads its non-secret
# config (`configPath`, 0644) and its 0600 token file (`tokenEnvFile`,
# `MANTA_BRIDGE_TOKEN=<64-hex>`) itself at start, so the token never enters the
# store or a plist; the plist carries only their paths. Until both exist the
# service exits 1 and KeepAlive retries at launchd's throttle.
#
# Loopback only: no firewall exception. With tailscaleHttpsPort, Tailscale
# Serve publishes it tailnet-only over HTTPS (never Funnel), as Artifact Shelf.
{ inputs, ... }:
{
  flake.modules.darwin.manta-bridge =
    { config
    , lib
    , options
    , pkgs
    , ...
    }:
    let
      cfg = config.services.manta-bridge;
      home = "/Users/${config.system.primaryUser}";
      loopback = cfg.host == "127.0.0.1";
      listen = "${cfg.host}:${toString cfg.port}";
      entrypoint = "${cfg.deploymentPath}/dist/workspaces/manta/src/main.js";

      # Normalized absolute path with no whitespace, newlines, `.`/`..`
      # segments or shell metacharacters (the rule pi-durable.nix applies to
      # its config paths): safe in ProgramArguments and the environment.
      isSafeAbsolutePath = s:
        let
          segments = lib.splitString "/" (lib.removePrefix "/" s);
        in
        lib.hasPrefix "/" s
        && !lib.hasSuffix "/" s
        && segments != [ ]
        && lib.all (seg: seg != "" && seg != "." && seg != ".." && builtins.match "[A-Za-z0-9._+-]+" seg != null) segments;
    in
    {
      options.services.manta-bridge = {
        enable = lib.mkEnableOption "the Manta bridge, the Studio service the Supernote Manta's plugin talks to";

        package = lib.mkOption {
          type = lib.types.package;
          default = pkgs.nodejs-slim_24;
          defaultText = lib.literalExpression "pkgs.nodejs-slim_24";
          description = ''
            Node that runs the bridge. A store path (as the pi-durable proxies'),
            so Homebrew's `node` upgrades never re-pin or restart it.
          '';
        };

        host = lib.mkOption {
          type = lib.types.str;
          default = "127.0.0.1";
          description = "Listen address. Loopback only (127.0.0.1); must match `listen` in configPath.";
        };

        port = lib.mkOption {
          type = lib.types.port;
          default = 8794;
          description = "Loopback port. Must equal the port in configPath's `listen`.";
        };

        tailscaleHttpsPort = lib.mkOption {
          type = lib.types.nullOr lib.types.port;
          default = 8794;
          description = ''
            Tailnet-only HTTPS port that Tailscale Serve forwards to the bridge
            (never Funnel). null publishes nothing. Requires services.tailscale.
          '';
        };

        deploymentPath = lib.mkOption {
          type = lib.types.str;
          default = "${home}/.local/share/pi-durable/sgg-deployment";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/share/pi-durable/sgg-deployment"'';
          description = "Deployment checkout holding `dist/workspaces/manta/src/main.js`.";
        };

        configPath = lib.mkOption {
          type = lib.types.str;
          default = "${home}/.config/pi-durable/manta-bridge.json";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.config/pi-durable/manta-bridge.json"'';
          description = "Non-secret JSON config the bridge reads at start (`--config`).";
        };

        tokenEnvFile = lib.mkOption {
          type = lib.types.str;
          default = "${home}/.secrets/pi-durable/manta-bridge.env";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.secrets/pi-durable/manta-bridge.env"'';
          description = ''
            0600 file holding `MANTA_BRIDGE_TOKEN=<64-hex>`. Only its path is
            passed (MANTA_BRIDGE_TOKEN_ENV_FILE); the bridge reads it itself.
          '';
        };
      };

      config = lib.mkIf cfg.enable (lib.mkMerge [
        {
          assertions = [
            {
              assertion = loopback;
              message = "services.manta-bridge.host must be 127.0.0.1";
            }
            {
              assertion = cfg.tailscaleHttpsPort == null || config.services.tailscale.enable;
              message = "services.manta-bridge.tailscaleHttpsPort requires services.tailscale";
            }
            {
              assertion = lib.all isSafeAbsolutePath [ cfg.deploymentPath cfg.configPath cfg.tokenEnvFile ];
              message = "services.manta-bridge.deploymentPath, configPath and tokenEnvFile must be normalized absolute paths without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !(lib.hasPrefix "/nix/store/" cfg.configPath) && !(lib.hasPrefix "/nix/store/" cfg.tokenEnvFile);
              message = "services.manta-bridge.configPath and tokenEnvFile must be runtime files, never store paths";
            }
          ];

          # Attribute name without the `pi-durable-` prefix, so pi-durable's
          # own list of its agents stays its own; the label keeps the family.
          launchd.user.agents.manta-bridge.serviceConfig = {
            Label = "org.nixos.pi-durable-manta-bridge";
            ProgramArguments = [
              "${cfg.package}/bin/node"
              entrypoint
              "--config"
              cfg.configPath
            ];
            # Paths only, never the token.
            EnvironmentVariables = {
              HOME = home;
              MANTA_BRIDGE_CONFIG = cfg.configPath;
              MANTA_BRIDGE_TOKEN_ENV_FILE = cfg.tokenEnvFile;
            };
            WorkingDirectory = cfg.deploymentPath;
            RunAtLoad = true;
            KeepAlive = true;
            # Missing config or token exits 1; don't spin.
            ThrottleInterval = 10;
            # SIGTERM deletes the bridge's reminders grant before exit.
            ExitTimeOut = 30;
            StandardOutPath = "/tmp/pi-durable-manta-bridge.log";
            StandardErrorPath = "/tmp/pi-durable-manta-bridge.error.log";
          };

          # Loopback listener: no firewall registration.
          system.activationScripts.extraActivation.text = lib.mkAfter (lib.optionalString (cfg.tailscaleHttpsPort != null) ''

            # === manta-bridge: bridge via Tailscale Serve ===
            if ! ${pkgs.coreutils}/bin/timeout --foreground 30s \
              ${config.services.tailscale.package}/bin/tailscale serve \
                --bg \
                --yes \
                --https=${toString cfg.tailscaleHttpsPort} \
                http://${listen}; then
              echo "Failed to configure Tailscale Serve for the Manta bridge on port ${toString cfg.tailscaleHttpsPort}" >&2
              exit 1
            fi
          '');
        }

        # Only hosts that import the monitoring module have this option.
        # `manta_bridge_ready 1` means config, token and reminders grant are live.
        (lib.optionalAttrs (options.services ? monitoring) {
          services.monitoring.blackbox.contentProbes."Manta Bridge" = {
            url = "http://${listen}/metrics";
            bodyMatches = "(?m)^manta_bridge_ready 1$";
          };
        })
      ]);
    };

  # NixOS stub per repository convention: the bridge is Studio-only.
  flake.modules.nixos.manta-bridge = { };
}
