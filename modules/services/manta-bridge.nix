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
# `MANTA_BRIDGE_TOKEN=<64-hex>`, named by the config's `token_env_file`)
# itself at start, so the token never enters the store or a plist; the plist
# carries only `--config <configPath>` and HOME. Until both exist the
# service exits 1 and KeepAlive retries at launchd's throttle.
#
# Loopback only: no firewall exception. With tailscaleHttpsPort, Tailscale
# Serve publishes it tailnet-only over HTTPS (never Funnel), as Artifact Shelf.
#
# Mermaid: a pinned browser `mermaid.min.js` (11.17.2, the npm tarball's
# dist file, fetched from jsDelivr by SRI hash) lets the renderer draw
# Mermaid blocks offline. `mermaidJs` reaches the bridge and vault sync as
# MANTA_MERMAID_JS and is linked at /etc/manta-bridge/mermaid.min.js, the
# stable path manta-bridge.json's `mermaid_js_path` names for CLI runs.
#
# Vault sync (`vaultSync`): `manta-review sync-vaults` every intervalSeconds
# renders the curated vaults to PDF and uploads them to the Private Cloud.
# It reads its Private Cloud API key from the config's
# `private_cloud_token_env_file` (privateCloudTokenEnvFile) itself, and
# writes `manta_vault_sync_*` textfile metrics to metricsDir.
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
      listen = "127.0.0.1:${toString cfg.port}";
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

      sync = cfg.vaultSync;

      # Directories another enabled module already gives node_exporter: the
      # textfile collector would read one twice and refuse duplicate series.
      exportedMetricsDirs = lib.optional
        (options.services ? supernote-private-cloud && config.services.supernote-private-cloud.enable)
        config.services.supernote-private-cloud.metricsDir;

      vaultSyncRunbook = "Look at /tmp/manta-vault-sync.error.log, then run `manta-review sync-vaults --config ${cfg.configPath}` by hand.";
      vaultSyncRules = [
        {
          alert = "MantaVaultSyncFailed";
          expr = "manta_vault_sync_success == 0";
          "for" = "15m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Manta vault sync is failing";
            description = "The last `manta-review sync-vaults` run failed and none has succeeded for 15 minutes, so vault PDFs on the Manta are going stale. ${vaultSyncRunbook}";
          };
        }
        {
          alert = "MantaVaultSyncOverdue";
          expr = "time() - manta_vault_sync_last_success_timestamp_seconds > 3600";
          "for" = "15m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Manta vault sync has not succeeded for over an hour";
            description = "No `manta-review sync-vaults` run has succeeded for over an hour (it runs every ${toString sync.intervalSeconds} s). ${vaultSyncRunbook}";
          };
        }
      ];
    in
    {
      options.services.manta-bridge = {
        enable = lib.mkEnableOption "the Manta bridge, the Studio service the Supernote Manta's plugin talks to";

        port = lib.mkOption {
          type = lib.types.port;
          default = 8794;
          description = "Loopback port on 127.0.0.1. Must equal the port in configPath's `listen`.";
        };

        tailscaleHttpsPort = lib.mkOption {
          type = lib.types.nullOr lib.types.port;
          default = null;
          example = 8794;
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
            0600 file holding `MANTA_BRIDGE_TOKEN=<64-hex>`, named by
            `token_env_file` in configPath, which must name this path. The
            bridge reads it itself; Nix only checks the path is a runtime file.
          '';
        };

        mermaidJs = lib.mkOption {
          type = lib.types.nullOr lib.types.path;
          default = pkgs.fetchurl {
            name = "mermaid-11.17.2.min.js";
            url = "https://cdn.jsdelivr.net/npm/mermaid@11.17.2/dist/mermaid.min.js";
            hash = "sha256-WB7X10vZBI0OOpE2OSfXLvIpQtdyJUayf3zCnjU5Drg=";
          };
          defaultText = lib.literalMD "mermaid 11.17.2's `dist/mermaid.min.js`, pinned by hash";
          description = ''
            Browser `mermaid.min.js` the renderer loads offline. Passed as
            MANTA_MERMAID_JS to the bridge and vault sync, and linked at
            /etc/manta-bridge/mermaid.min.js for CLI runs (`mermaid_js_path`).
            null: no Mermaid bundle, no link.
          '';
        };

        vaultSync = {
          enable = lib.mkEnableOption ''
            the vault sync agent (`org.nixos.manta-vault-sync`): runs
            `manta-review sync-vaults` every intervalSeconds, uploading the
            curated vaults' PDFs to the Private Cloud for the Manta'';

          intervalSeconds = lib.mkOption {
            type = lib.types.int;
            default = 900;
            description = "launchd StartInterval between sync runs, at least 60.";
          };

          metricsDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/supernote-private-cloud/metrics";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/supernote-private-cloud/metrics"'';
            description = "node_exporter textfile directory the sync writes `manta_vault_sync_*` metrics to (`--metrics-dir`).";
          };

          privateCloudTokenEnvFile = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.secrets/pi-durable/supernote-cloud.env";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.secrets/pi-durable/supernote-cloud.env"'';
            description = ''
              0600 file holding `SUPERNOTE_API_KEY=<key>`, named by
              `private_cloud_token_env_file` in configPath. The sync reads it
              itself; Nix only checks the path is a runtime file.
            '';
          };
        };
      };

      config = lib.mkIf cfg.enable (lib.mkMerge [
        {
          assertions = [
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
            {
              assertion = !sync.enable || sync.intervalSeconds >= 60;
              message = "services.manta-bridge.vaultSync.intervalSeconds must be at least 60 seconds";
            }
            {
              assertion = !sync.enable || lib.all isSafeAbsolutePath [ sync.metricsDir sync.privateCloudTokenEnvFile ];
              message = "services.manta-bridge.vaultSync.metricsDir and privateCloudTokenEnvFile must be normalized absolute paths without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !sync.enable || !(lib.hasPrefix "/nix/store/" sync.privateCloudTokenEnvFile);
              message = "services.manta-bridge.vaultSync.privateCloudTokenEnvFile must be a runtime file, never a store path";
            }
          ];

          # Attribute name without the `pi-durable-` prefix, so pi-durable's
          # own list of its agents stays its own; the label keeps the family.
          launchd.user.agents.manta-bridge.serviceConfig = {
            Label = "org.nixos.pi-durable-manta-bridge";
            # Nix's Node, a store path (as the pi-durable proxies'), so
            # Homebrew's `node` upgrades never re-pin or restart it.
            ProgramArguments = [
              "${pkgs.nodejs-slim_24}/bin/node"
              entrypoint
              "--config"
              cfg.configPath
            ];
            # The bridge finds its token file through configPath's
            # `token_env_file`; nothing secret is passed here.
            EnvironmentVariables = { HOME = home; }
              // lib.optionalAttrs (cfg.mermaidJs != null) { MANTA_MERMAID_JS = "${cfg.mermaidJs}"; };
            WorkingDirectory = cfg.deploymentPath;
            RunAtLoad = true;
            KeepAlive = true;
            # Missing config or token exits 1; don't spin.
            ThrottleInterval = 10;
            # On SIGTERM the server closes and exits cleanly.
            ExitTimeOut = 30;
            StandardOutPath = "/tmp/pi-durable-manta-bridge.log";
            StandardErrorPath = "/tmp/pi-durable-manta-bridge.error.log";
          };

          environment.etc."manta-bridge/mermaid.min.js" = lib.mkIf (cfg.mermaidJs != null) {
            source = cfg.mermaidJs;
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

        # Vault sync: one run per interval, never kept alive. Nix's Node on the
        # deployment's CLI. PATH: the `supernote` CLI (uv tool), Homebrew,
        # then the system. Nothing secret: the API key file is read at run.
        (lib.mkIf sync.enable {
          launchd.user.agents.manta-vault-sync.serviceConfig = {
            Label = "org.nixos.manta-vault-sync";
            ProgramArguments = [
              "${pkgs.nodejs-slim_24}/bin/node"
              "${cfg.deploymentPath}/dist/workspaces/manta/src/cli.js"
              "sync-vaults"
              "--config"
              cfg.configPath
              "--metrics-dir"
              sync.metricsDir
            ];
            EnvironmentVariables = {
              HOME = home;
              PATH = "${home}/.local/share/uv/tools/supernote/bin:${config.homebrew.prefix}/bin:/run/current-system/sw/bin:/usr/bin:/bin";
            } // lib.optionalAttrs (cfg.mermaidJs != null) { MANTA_MERMAID_JS = "${cfg.mermaidJs}"; };
            WorkingDirectory = cfg.deploymentPath;
            RunAtLoad = true;
            StartInterval = sync.intervalSeconds;
            ProcessType = "Background";
            LowPriorityIO = true;
            Nice = 10;
            ThrottleInterval = 10;
            ExitTimeOut = 120;
            StandardOutPath = "/tmp/manta-vault-sync.log";
            StandardErrorPath = "/tmp/manta-vault-sync.error.log";
          };
        })

        (lib.optionalAttrs (options.services ? monitoring) {
          services.monitoring = lib.mkIf sync.enable {
            nodeExporter.textfileDirectories =
              lib.optional (!(lib.elem sync.metricsDir exportedMetricsDirs)) sync.metricsDir;
            extraAlertRules = vaultSyncRules;
          };
        })

        # Only hosts that import the monitoring module have this option.
        # `manta_bridge_ready 1` means configuration and token are live.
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
