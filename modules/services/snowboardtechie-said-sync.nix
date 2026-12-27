# X quote sync for snowboardtechie.com: an hourly one-shot run of the site
# checkout's `scripts/sync-said.mjs` on Nix's Node, which syncs the account's
# X posts, with the local Ollama model's help, to the web server's `said.json`
# over SSH.
#
# Nothing here reads or writes a secret. The script reads its own dedicated
# read-only X Bearer token from `tokenFile` at run, and ssh reads the deploy
# key itself: the plist carries only their paths.
#
# No listener, so no firewall exception, Serve route or content probe. The
# script writes `snowboardtechie_said_sync_*` metrics to `metricsDir`, which
# the alert rules below read.
{ inputs, ... }:
{
  flake.modules.darwin.snowboardtechie-said-sync =
    { config
    , lib
    , options
    , pkgs
    , ...
    }:
    let
      cfg = config.services.snowboardtechie-said-sync;
      home = "/Users/${config.system.primaryUser}";

      # Normalized absolute path with no whitespace, newlines, `.`/`..`
      # segments or shell metacharacters (manta-bridge.nix's rule): safe in
      # ProgramArguments and the environment.
      isSafeAbsolutePath = s:
        let
          segments = lib.splitString "/" (lib.removePrefix "/" s);
        in
        lib.hasPrefix "/" s
        && !lib.hasSuffix "/" s
        && segments != [ ]
        && lib.all (seg: seg != "" && seg != "." && seg != ".." && builtins.match "[A-Za-z0-9._+-]+" seg != null) segments;

      runtimePaths = [ cfg.repoPath cfg.tokenFile cfg.stateFile cfg.metricsDir ];

      overdueSeconds = toString (3 * cfg.intervalSeconds);
      runbook = "Look at /tmp/snowboardtechie-said-sync.error.log, then run `node ${cfg.repoPath}/scripts/sync-said.mjs --dry-run` by hand.";
      rules = [
        {
          alert = "SnowboardtechieSaidSyncAuthFailed";
          expr = "snowboardtechie_said_sync_auth_failed == 1";
          "for" = "5m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "snowboardtechie.com quote sync lost its X API authorization";
            description = "The X API refused the quote sync's Bearer token, so new X posts are not reaching snowboardtechie.com/said.json. Check the token in ${cfg.tokenFile} and the X developer console's credits. ${runbook}";
          };
        }
        {
          alert = "SnowboardtechieSaidSyncFailed";
          expr = "snowboardtechie_said_sync_success == 0 unless on() snowboardtechie_said_sync_auth_failed == 1";
          "for" = "2h";
          labels = { severity = "warning"; };
          annotations = {
            summary = "snowboardtechie.com quote sync is failing";
            description = "The quote sync has been failing for 2 hours for a reason other than X authorization, so new X posts are not reaching snowboardtechie.com/said.json. ${runbook}";
          };
        }
        {
          alert = "SnowboardtechieSaidSyncOverdue";
          expr = "time() - snowboardtechie_said_sync_last_success_timestamp_seconds > ${overdueSeconds}";
          "for" = "15m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "snowboardtechie.com quote sync has not succeeded for three intervals";
            description = "No quote sync run has succeeded for over ${overdueSeconds} s (it runs every ${toString cfg.intervalSeconds} s). ${runbook}";
          };
        }
      ];
    in
    {
      options.services.snowboardtechie-said-sync = {
        enable = lib.mkEnableOption "hourly X quote sync for snowboardtechie.com";

        repoPath = lib.mkOption {
          type = lib.types.str;
          default = "${home}/code/snowboardtechie-site";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/snowboardtechie-site"'';
          description = "Site checkout holding `scripts/sync-said.mjs`.";
        };

        username = lib.mkOption {
          type = lib.types.str;
          default = "SnowboardTechie";
          description = "X account whose posts are synced, without the `@` (`--username`).";
        };

        tokenFile = lib.mkOption {
          type = lib.types.str;
          default = "${home}/.secrets/snowboardtechie-site/x-bearer.env";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.secrets/snowboardtechie-site/x-bearer.env"'';
          description = ''
            0600 file holding the sync's own read-only X Bearer token
            (`--token-file`). The script reads it itself; Nix only checks the
            path is a runtime file.
          '';
        };

        stateFile = lib.mkOption {
          type = lib.types.str;
          default = "${home}/.local/state/snowboardtechie-site/said-state.json";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/snowboardtechie-site/said-state.json"'';
          description = "Mutable state the script keeps between runs (`--state-file`).";
        };

        metricsDir = lib.mkOption {
          type = lib.types.str;
          default = "${home}/.local/state/snowboardtechie-site/metrics";
          defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/snowboardtechie-site/metrics"'';
          description = "node_exporter textfile directory the script writes `snowboardtechie_said_sync_*` metrics to (`--metrics-dir`).";
        };

        intervalSeconds = lib.mkOption {
          type = lib.types.ints.positive;
          default = 3600;
          description = "launchd StartInterval between runs, at least 300.";
        };

        ollamaUrl = lib.mkOption {
          type = lib.types.str;
          default = "http://127.0.0.1:11434";
          description = "Ollama API base URL (`--ollama-url`): loopback, or HTTPS elsewhere.";
        };

        ollamaModel = lib.mkOption {
          type = lib.types.str;
          default = "qwen4-35b-a3b-obliterated:mxfp8";
          description = "Ollama model the script uses (`--ollama-model`).";
        };

        deployDest = lib.mkOption {
          type = lib.types.str;
          default = "agent@snowboardtechie.com:/var/www/my_webapp/www/said.json";
          description = "`user@host:/absolute/path/said.json` the result is published to (`--dest`).";
        };

        deploySsh = lib.mkOption {
          type = lib.types.str;
          default = "-o BatchMode=yes -o IdentitiesOnly=yes -i ${home}/.ssh/yunohost-agent -o HostKeyAlias=[git.snowboardtechie.com]:5518 -p 5518";
          defaultText = lib.literalExpression ''"-o BatchMode=yes -o IdentitiesOnly=yes -i /Users/''${config.system.primaryUser}/.ssh/yunohost-agent -o HostKeyAlias=[git.snowboardtechie.com]:5518 -p 5518"'';
          description = "ssh options for the publish, passed as one argument (`--ssh`). Names the key file, never its content.";
        };
      };

      config = lib.mkIf cfg.enable (lib.mkMerge [
        {
          assertions = [
            {
              assertion = cfg.intervalSeconds >= 300;
              message = "services.snowboardtechie-said-sync.intervalSeconds must be at least 300 seconds";
            }
            {
              assertion = lib.all isSafeAbsolutePath runtimePaths;
              message = "services.snowboardtechie-said-sync.repoPath, tokenFile, stateFile and metricsDir must be normalized absolute paths without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = lib.all (p: !(lib.hasPrefix "/nix/store/" p)) runtimePaths;
              message = "services.snowboardtechie-said-sync.repoPath, tokenFile, stateFile and metricsDir must be runtime paths, never store paths";
            }
            # builtins.match anchors both ends.
            {
              assertion = builtins.match "[A-Za-z0-9_]{1,15}" cfg.username != null;
              message = "services.snowboardtechie-said-sync.username must be an X username: 1 to 15 letters, digits or underscores, without the @";
            }
            {
              assertion = builtins.match "[A-Za-z0-9_][A-Za-z0-9._-]*@[A-Za-z0-9][A-Za-z0-9._-]*:/([A-Za-z0-9._/+-]*/)?said\\.json" cfg.deployDest != null;
              message = "services.snowboardtechie-said-sync.deployDest must be user@host:/absolute/path ending in said.json, without whitespace";
            }
            {
              assertion = builtins.match "http://(127\\.0\\.0\\.1|localhost):[0-9]+|https://[^/@[:space:]]+" cfg.ollamaUrl != null;
              message = "services.snowboardtechie-said-sync.ollamaUrl must be http://127.0.0.1:<port>, http://localhost:<port> or an https:// URL";
            }
          ];

          # One run per interval, never kept alive.
          launchd.user.agents.snowboardtechie-said-sync.serviceConfig = {
            Label = "org.nixos.snowboardtechie-said-sync";
            # Nix's Node, a store path, so Homebrew's `node` upgrades never
            # re-pin or restart it.
            ProgramArguments = [
              "${pkgs.nodejs-slim_24}/bin/node"
              "${cfg.repoPath}/scripts/sync-said.mjs"
              "--username"
              cfg.username
              "--token-file"
              cfg.tokenFile
              "--state-file"
              cfg.stateFile
              "--metrics-dir"
              cfg.metricsDir
              "--ollama-url"
              cfg.ollamaUrl
              "--ollama-model"
              cfg.ollamaModel
              "--dest"
              cfg.deployDest
              "--ssh"
              cfg.deploySsh
            ];
            EnvironmentVariables = {
              HOME = home;
              PATH = "/usr/bin:/bin:/run/current-system/sw/bin";
            };
            WorkingDirectory = cfg.repoPath;
            RunAtLoad = true;
            StartInterval = cfg.intervalSeconds;
            ProcessType = "Background";
            LowPriorityIO = true;
            Nice = 10;
            ExitTimeOut = 120;
            StandardOutPath = "/tmp/snowboardtechie-said-sync.log";
            StandardErrorPath = "/tmp/snowboardtechie-said-sync.error.log";
          };
        }

        # Only hosts that import the monitoring module have these options.
        (lib.optionalAttrs (options.services ? monitoring) {
          services.monitoring = {
            nodeExporter.textfileDirectories = [ cfg.metricsDir ];
            extraAlertRules = rules;
          };
        })
      ]);
    };

  # NixOS stub per repository convention: the sync is Studio-only.
  flake.modules.nixos.snowboardtechie-said-sync = { };
}
