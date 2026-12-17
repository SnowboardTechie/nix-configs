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
# carries `--config <configPath>`, HOME and, with mermaidJs, MANTA_MERMAID_JS.
# Until both exist the service exits 1 and KeepAlive retries at launchd's
# throttle.
#
# Loopback only: no firewall exception. With tailscaleHttpsPort, Tailscale
# Serve publishes it tailnet-only over HTTPS (never Funnel), as Artifact Shelf.
#
# Also: the pinned offline Mermaid bundle (`mermaidJs`), the vault sync
# agent (`vaultSync`) and the reading queue's X bookmark poller and clip
# worker (`readingQueue`, durable-pi-workspace vault
# 2026-12-17-reading-queue-and-x-bookmarks-plan.md); their options describe
# them. The bridge itself stays egress-free: it only queues clips, so it gets
# neither defuddle nor qrencode.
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

      rq = cfg.readingQueue;

      # Pinned extractors for the reading queue (the plan's zero-npm-dependency
      # rule): only the agents that fetch or render readings get them.
      readingQueueEnv = lib.optionalAttrs rq.enable {
        MANTA_DEFUDDLE_BIN = "${rq.defuddlePackage}/bin/defuddle";
        MANTA_QRENCODE_BIN = "${rq.qrencodePackage}/bin/qrencode";
      };

      # Environment shared by the CLI agents (vault sync, X sync, clip
      # worker). PATH: the `supernote` CLI (uv tool), Homebrew, then the
      # system. Nothing secret: every key file is named by the config.
      cliEnv = {
        HOME = home;
        PATH = "${home}/.local/share/uv/tools/supernote/bin:${config.homebrew.prefix}/bin:/run/current-system/sw/bin:/usr/bin:/bin";
      } // lib.optionalAttrs (cfg.mermaidJs != null) { MANTA_MERMAID_JS = "${cfg.mermaidJs}"; }
      // readingQueueEnv;

      cliArgs = args: [
        "${pkgs.nodejs-slim_24}/bin/node"
        "${cfg.deploymentPath}/dist/workspaces/manta/src/cli.js"
      ] ++ args;

      xSyncRunbook = "Look at /tmp/manta-x-sync.error.log, then run `manta-review reading-queue x-sync --dry-run --config ${cfg.configPath}` by hand.";
      xSyncRules = [
        {
          alert = "MantaXSyncAuthFailed";
          expr = "manta_x_sync_auth_failed == 1";
          "for" = "5m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Manta X bookmark sync lost its X API authorization";
            description = "The X API refused the reading queue's bookmark poll (400, 401 or 402: revoked or expired refresh token, or no prepaid credits). Check the X developer console's credits, then run `manta-review reading-queue x-login --config ${cfg.configPath}` on Studio.";
          };
        }
        {
          alert = "MantaXSyncFailed";
          expr = "manta_x_sync_success == 0 unless on() manta_x_sync_auth_failed == 1";
          "for" = "2h";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Manta X bookmark sync is failing";
            description = "The last `manta-review reading-queue x-sync` runs failed for a reason other than authorization, so new X bookmarks are not reaching the reading queue. ${xSyncRunbook}";
          };
        }
        {
          alert = "MantaXSyncOverdue";
          expr = "time() - manta_x_sync_last_success_timestamp_seconds > ${toString (3 * rq.xSyncIntervalSeconds)}";
          "for" = "15m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Manta X bookmark sync has not succeeded for three intervals";
            description = "No `manta-review reading-queue x-sync` run has succeeded for over ${toString (3 * rq.xSyncIntervalSeconds)} s (it runs every ${toString rq.xSyncIntervalSeconds} s). ${xSyncRunbook}";
          };
        }
      ];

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

        readingQueue = {
          enable = lib.mkEnableOption ''
            the reading queue: the hourly X bookmark poller
            (`org.nixos.manta-x-sync`), the clip inbox worker
            (`org.nixos.manta-clip-worker`) and pinned defuddle and qrencode for
            them and the vault sync. Requires vaultSync, which renders the
            queue's notes to the Manta'';

          xSyncIntervalSeconds = lib.mkOption {
            type = lib.types.int;
            default = 3600;
            description = "launchd StartInterval between X bookmark polls, at least 300.";
          };

          clipTokenEnvFile = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.secrets/pi-durable/manta-clip.env";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.secrets/pi-durable/manta-clip.env"'';
            description = ''
              0600 file holding `MANTA_CLIP_TOKEN=<64-hex>`, named by
              `clip_token_env_file` in configPath. The bridge reads it itself;
              Nix only checks the path is a runtime file.
            '';
          };

          xOauthStateFile = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.secrets/pi-durable/x-oauth.json";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.secrets/pi-durable/x-oauth.json"'';
            description = ''
              0600 X OAuth 2.0 token state written by `manta-review
              reading-queue x-login`, named by `x_api.token_state_file` in
              configPath. Nix only checks the path is a runtime file.
            '';
          };

          clipInboxDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/pi-durable/manta-bridge/clip-inbox";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/manta-bridge/clip-inbox"'';
            description = ''
              `<state_dir>/clip-inbox` from configPath, where the bridge queues
              clips. The clip worker's WatchPaths, so it must match the config.
            '';
          };

          defuddlePackage = lib.mkOption {
            type = lib.types.package;
            default = pkgs.defuddle;
            defaultText = lib.literalExpression "pkgs.defuddle";
            description = "defuddle, passed as MANTA_DEFUDDLE_BIN (HTML to Markdown, fed over stdin).";
          };

          qrencodePackage = lib.mkOption {
            type = lib.types.package;
            default = pkgs.qrencode;
            defaultText = lib.literalExpression "pkgs.qrencode";
            description = "qrencode, passed as MANTA_QRENCODE_BIN (the page-1 reply-link QR code).";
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
            {
              assertion = !rq.enable || sync.enable;
              message = "services.manta-bridge.readingQueue requires services.manta-bridge.vaultSync, which renders the queue to the Manta";
            }
            {
              assertion = !rq.enable || rq.xSyncIntervalSeconds >= 300;
              message = "services.manta-bridge.readingQueue.xSyncIntervalSeconds must be at least 300 seconds";
            }
            {
              assertion = !rq.enable || lib.all isSafeAbsolutePath [ rq.clipTokenEnvFile rq.xOauthStateFile rq.clipInboxDir ];
              message = "services.manta-bridge.readingQueue.clipTokenEnvFile, xOauthStateFile and clipInboxDir must be normalized absolute paths without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !rq.enable || lib.all (p: !(lib.hasPrefix "/nix/store/" p)) [ rq.clipTokenEnvFile rq.xOauthStateFile rq.clipInboxDir ];
              message = "services.manta-bridge.readingQueue.clipTokenEnvFile, xOauthStateFile and clipInboxDir must be runtime paths, never store paths";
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
        # deployment's CLI. Nothing secret: the API key file is read at run.
        (lib.mkIf sync.enable {
          launchd.user.agents.manta-vault-sync.serviceConfig = {
            Label = "org.nixos.manta-vault-sync";
            ProgramArguments = cliArgs [
              "sync-vaults"
              "--config"
              cfg.configPath
              "--metrics-dir"
              sync.metricsDir
            ];
            EnvironmentVariables = cliEnv;
            WorkingDirectory = cfg.deploymentPath;
            RunAtLoad = true;
            StartInterval = sync.intervalSeconds;
            ProcessType = "Background";
            LowPriorityIO = true;
            Nice = 10;
            ExitTimeOut = 120;
            StandardOutPath = "/tmp/manta-vault-sync.log";
            StandardErrorPath = "/tmp/manta-vault-sync.error.log";
          };
        })

        # Reading queue: the hourly X bookmark poll and the clip inbox drain,
        # both one-shot runs on the deployment's CLI. The X OAuth state and the
        # Private Cloud key are read at run, never passed here.
        (lib.mkIf rq.enable {
          environment.systemPackages = [ rq.defuddlePackage rq.qrencodePackage ];

          launchd.user.agents.manta-x-sync.serviceConfig = {
            Label = "org.nixos.manta-x-sync";
            ProgramArguments = cliArgs [
              "reading-queue"
              "x-sync"
              "--config"
              cfg.configPath
              "--metrics-dir"
              sync.metricsDir
            ];
            EnvironmentVariables = cliEnv;
            WorkingDirectory = cfg.deploymentPath;
            RunAtLoad = true;
            StartInterval = rq.xSyncIntervalSeconds;
            ProcessType = "Background";
            LowPriorityIO = true;
            Nice = 10;
            ExitTimeOut = 120;
            StandardOutPath = "/tmp/manta-x-sync.log";
            StandardErrorPath = "/tmp/manta-x-sync.error.log";
          };

          # Started whenever the bridge drops a clip into the inbox; RunAtLoad
          # drains anything queued while it was unloaded.
          launchd.user.agents.manta-clip-worker.serviceConfig = {
            Label = "org.nixos.manta-clip-worker";
            ProgramArguments = cliArgs [
              "reading-queue"
              "drain-inbox"
              "--config"
              cfg.configPath
            ];
            EnvironmentVariables = cliEnv;
            WorkingDirectory = cfg.deploymentPath;
            RunAtLoad = true;
            WatchPaths = [ rq.clipInboxDir ];
            ThrottleInterval = 5;
            ProcessType = "Background";
            LowPriorityIO = true;
            Nice = 10;
            ExitTimeOut = 120;
            StandardOutPath = "/tmp/manta-clip-worker.log";
            StandardErrorPath = "/tmp/manta-clip-worker.error.log";
          };
        })

        (lib.optionalAttrs (options.services ? monitoring) {
          services.monitoring = lib.mkIf (rq.enable && sync.enable) {
            extraAlertRules = xSyncRules;
          };
        })

        (lib.optionalAttrs (options.services ? monitoring) {
          services.monitoring = lib.mkIf sync.enable {
            nodeExporter.textfileDirectories = [ sync.metricsDir ];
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
