# Monitoring stack service
#   Prometheus + Alertmanager + Grafana + node_exporter + Loki + Alloy + blackbox_exporter
#
# Provides metrics collection, log aggregation, visualization, and alerting. Grafana,
# node_exporter, Loki, and Alloy use Homebrew. Prometheus, Alertmanager, and
# blackbox_exporter use nixpkgs derivations (Homebrew Prometheus builds with netgo which
# breaks multi-interface routing on macOS; Alertmanager isn't in Homebrew). Every listener
# binds 127.0.0.1 except Alloy's syslog receiver (UDP 0.0.0.0:1514, for Unraid). With
# tailscaleServe, Grafana, Prometheus and the Alloy UI are reachable tailnet-only over
# HTTPS through Tailscale Serve. Configuration is fully declarative.
#
# Alerting pipeline:
#   Prometheus (rule eval) → Alertmanager (dedup/group/route) → smtp2go → email
#                                                            ↘ webhook → (Studio: pi-bots' Steve → encrypted Matrix room)
# Grafana stays as pure visualization (Alertmanager added as datasource for alert-state
# view in UI). Set services.monitoring.alertEmail in the host config to enable, and
# services.monitoring.alertWebhook to also post every notification to a webhook.
{ inputs, ... }:
{
  # Darwin aspect - full configuration from modules/darwin/services/monitoring.nix
  flake.modules.darwin.monitoring = { pkgs, config, lib, ... }:
  let
    cfg = config.services.monitoring;
    homeDir = "/Users/${config.system.primaryUser}";
    alertingEnabled = cfg.alertEmail != null;
    webhookAlertingEnabled = alertingEnabled && cfg.alertWebhook != null;
    monitoringStoragePaths = [
      cfg.prometheus.storagePath
      cfg.grafana.dataPath
      cfg.loki.storagePath
      "${homeDir}/.alloy/data"
    ] ++ lib.optional alertingEnabled cfg.alertmanager.storagePath;
    installMonitoringStorageCommand = lib.escapeShellArgs (
      [ "/usr/bin/install" "-d" "-m" "0750" ] ++ monitoringStoragePaths
    );
    # Loopback web UIs published tailnet-only through Tailscale Serve, each on
    # an HTTPS port equal to its local port.
    tailscaleServeEnabled = cfg.tailscaleServe.enable;
    tailnetUrl = port: "https://${cfg.tailscaleServe.hostName}:${toString port}";
    # Content probes: one blackbox module per probe, so each carries its own
    # body match; the scrape picks it through the target's __param_module.
    contentProbeModule = name: "http_content_" + lib.toLower (lib.replaceStrings [ " " "-" ] [ "_" "_" ] name);
    contentProbeNames = lib.attrNames cfg.blackbox.contentProbes;
    contentProbeUrls = lib.mapAttrsToList (_: probe: probe.url) cfg.blackbox.contentProbes;
    servedWebUis = [
      { name = "Grafana"; port = cfg.grafana.port; }
      { name = "Prometheus"; port = cfg.prometheus.port; }
      { name = "Alloy"; port = cfg.alloy.port; }
    ];
    # System LaunchDaemons are loaded before the Nix volume is guaranteed to
    # be mounted. Keep launchd pointed at the always-available system shell and
    # wait there for the real Nix-store executable instead of entering the
    # penalty box with EX_CONFIG after a reboot.
    waitForNixStoreProgram = programArguments: [
      "/bin/sh"
      "-c"
      ''
        while [ ! -x "$1" ]; do
          /bin/sleep 1
        done
        exec "$@"
      ''
      "wait-for-nix-store"
    ] ++ programArguments;

    # Grafana custom config — overrides Homebrew defaults.ini
    # Only contains settings not handled by GF_* environment variables
    grafanaCustomIni = pkgs.writeText "grafana-custom.ini" ''
      [smtp]
      user = snowboardtechie.com
      password = $__file{${homeDir}/.secrets/grafana-smtp-password}
    '';

    # Loki stops taking writes (every log source, Unraid's syslog included)
    # once the disk holding its WAL is this full. Pinned here rather than left
    # to Loki's default so HighDiskUsageCritical fires at the same point.
    lokiDiskFullPercent = 90;
    dataVolumeUsage = "(1 - node_filesystem_avail_bytes{fstype=\"apfs\",mountpoint=\"/System/Volumes/Data\"} / node_filesystem_size_bytes{fstype=\"apfs\",mountpoint=\"/System/Volumes/Data\"}) * 100";

    # Prometheus alerting rules
    alertRulesFile = pkgs.writeText "alert-rules.yml" (builtins.toJSON {
      groups = [{
        name = "service-health";
        rules = [
          {
            alert = "ServiceDown";
            expr = "probe_success == 0";
            "for" = "5m";
            labels = { severity = "critical"; };
            annotations = {
              # A content probe is named by its `probe` label, others by URL.
              summary = "Service {{ if $labels.probe }}{{ $labels.probe }}{{ else }}{{ $labels.instance }}{{ end }} is down";
              description = "{{ if $labels.probe }}{{ $labels.probe }} ({{ $labels.instance }}){{ else }}{{ $labels.instance }}{{ end }} has failed its probe for more than 5 minutes.";
            };
          }
          # NOTE: node_* rules target the single macOS host (studio's own
          # node_exporter — the only node_exporter scrape target; unraid is an
          # HTTP/syslog target only). Metric names below are darwin/Mach, NOT
          # Linux /proc — do not "fix" them back to MemAvailable/MemTotal etc.
          {
            # darwin-OK as-is: node_cpu_seconds_total{mode="idle"} exists
            # (modes idle/user/system/nice). 100 - idle% = busy%.
            alert = "HighCpuUsage";
            expr = "100 - (avg by(instance) (rate(node_cpu_seconds_total{mode=\"idle\"}[5m])) * 100) > 85";
            "for" = "10m";
            labels = { severity = "warning"; };
            annotations = {
              summary = "High CPU usage on {{ $labels.instance }}";
              description = "CPU usage has been above 85% for more than 10 minutes.";
            };
          }
          {
            # macOS retains allocated swap after pressure subsides, so swap
            # usage alone produces a permanently firing alert on an otherwise
            # healthy host. Approximate currently available memory with the
            # free, inactive, and purgeable pools, require swap as corroborating
            # evidence, and alert only when the condition is sustained.
            alert = "HighMemoryPressure";
            expr = "100 * (node_memory_free_bytes + node_memory_inactive_bytes + node_memory_purgeable_bytes) / node_memory_total_bytes < 10 and node_memory_swap_used_bytes > 4294967296";
            "for" = "15m";
            labels = { severity = "warning"; };
            annotations = {
              summary = "Sustained memory pressure on {{ $labels.instance }}";
              description = "Reclaimable memory has remained below 10% with more than 4 GiB of swap in use for over 15 minutes; investigate sustained workload pressure.";
            };
          }
          {
            # macOS/APFS: pin to the real data volume. The sealed system
            # snapshot "/" and "/System/Volumes/Data" share one APFS container
            # and report the SAME avail but DIFFERENT size, so an unpinned rule
            # double-fires with confusing numbers. fstypes here are apfs/autofs/
            # nullfs — the Linux tmpfs/devtmpfs/overlay exclusion matched nothing.
            alert = "HighDiskUsage";
            expr = "${dataVolumeUsage} > 85";
            "for" = "15m";
            labels = { severity = "warning"; };
            annotations = {
              summary = "Disk usage above 85% on {{ $labels.instance }}";
              description = "Data volume is {{ $value | printf \"%.1f\" }}% full. Loki stops taking logs at ${toString lokiDiskFullPercent}%.";
            };
          }
          {
            # Past this, Loki refuses every write ("Ingester is shutting
            # down"), so logs from Studio's services and Unraid are dropped
            # until space is freed. Alertmanager holds HighDiskUsage back
            # while this fires.
            alert = "HighDiskUsageCritical";
            expr = "${dataVolumeUsage} >= ${toString lokiDiskFullPercent}";
            "for" = "5m";
            labels = { severity = "critical"; };
            annotations = {
              summary = "Disk usage at ${toString lokiDiskFullPercent}% or more on {{ $labels.instance }}: logs are being dropped";
              description = "Data volume is {{ $value | printf \"%.1f\" }}% full. Loki stops accepting writes at ${toString lokiDiskFullPercent}%, so logs from Studio's services and Unraid's syslog are being dropped until usage falls back below it.";
            };
          }
          {
            alert = "PrometheusTargetDown";
            expr = "up == 0";
            "for" = "5m";
            labels = { severity = "critical"; };
            annotations = {
              summary = "Prometheus target {{ $labels.job }} is down";
              description = "{{ $labels.instance }} (job {{ $labels.job }}) has been down for 5 minutes.";
            };
          }
        ] ++ lib.optional alertingEnabled {
          # Counts notifications Alertmanager gave up on after its retries.
          # It pre-creates these counters at 0 for every integration, so
          # increase() sees the first failure. A failing channel is reported
          # through the others: a webhook failure arrives by email, and an
          # email failure through the webhook.
          alert = "AlertDeliveryFailed";
          expr = "sum by (instance, job, integration) (increase(alertmanager_notifications_failed_total[15m])) > 0";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Alert notifications via {{ $labels.integration }} are failing";
            description = "Alertmanager gave up on at least one {{ $labels.integration }} notification in the last 15 minutes; see /tmp/alertmanager.log.";
          };
        } ++ cfg.extraAlertRules;
      }];
    });

    # Declarative prometheus.yml generated from Nix attrset
    # Alerting block points Prometheus at the real Alertmanager (localhost:9093)
    # when alertEmail is set.
    prometheusConfigFile = pkgs.writeText "prometheus.yml" (builtins.toJSON ({
      global = {
        scrape_interval = "15s";
        evaluation_interval = "15s";
      };
      rule_files = [ "${alertRulesFile}" ];
      scrape_configs = [
        {
          job_name = "prometheus";
          static_configs = [{ targets = [ "localhost:${toString cfg.prometheus.port}" ]; }];
        }
        {
          job_name = "grafana";
          static_configs = [{ targets = [ "localhost:${toString cfg.grafana.port}" ]; }];
        }
        {
          job_name = "node_exporter";
          static_configs = [{ targets = [ "localhost:${toString cfg.nodeExporter.port}" ]; }];
        }
        {
          job_name = "loki";
          static_configs = [{ targets = [ "localhost:${toString cfg.loki.port}" ]; }];
        }
        {
          job_name = "blackbox";
          metrics_path = "/probe";
          scrape_timeout = "14s";
          params = { module = ["http_2xx"]; };
          static_configs = [{ targets = cfg.blackbox.targets; }]
            ++ lib.mapAttrsToList
              (name: probe: {
                targets = [ probe.url ];
                labels = {
                  __param_module = contentProbeModule name;
                  probe = name;
                };
              })
              cfg.blackbox.contentProbes;
          relabel_configs = [
            {
              source_labels = ["__address__"];
              target_label = "__param_target";
            }
            {
              source_labels = ["__param_target"];
              target_label = "instance";
            }
            {
              target_label = "__address__";
              replacement = "127.0.0.1:${toString cfg.blackbox.port}";
            }
          ];
        }
        {
          job_name = "blackbox_exporter";
          static_configs = [{ targets = [ "127.0.0.1:${toString cfg.blackbox.port}" ]; }];
        }
      ] ++ lib.optional alertingEnabled {
        job_name = "alertmanager";
        static_configs = [{ targets = [ "127.0.0.1:${toString cfg.alertmanager.port}" ]; }];
      } ++ cfg.extraScrapeConfigs;
    } // lib.optionalAttrs alertingEnabled {
      alerting = {
        alertmanagers = [{
          # Real Prometheus Alertmanager running on localhost. We do NOT use
          # Grafana's embedded AM — as of Grafana 12.4 its /api/v2/alerts
          # endpoint expects a non-spec wrapped payload ({alerts: [...]}) while
          # Prometheus's client sends the standard bare-array AM v2 format,
          # causing 400 "cannot unmarshal array into PostableAlerts" on every
          # real alert. Real Alertmanager speaks canonical AM v2.
          static_configs = [{ targets = [ "localhost:${toString cfg.alertmanager.port}" ]; }];
        }];
      };
    }));

    # Grafana dashboard JSON directory (separate to avoid circular ref)
    # Feature modules add theirs through extraDashboards.
    dashboardJsonDir = pkgs.runCommand "grafana-dashboards" {} (''
      mkdir -p $out
      cp ${./grafana/dashboards/node-exporter-macos.json} $out/node-exporter-macos.json
      cp ${./grafana/dashboards/service-health.json} $out/service-health.json
      cp ${./grafana/dashboards/unraid.json} $out/unraid.json
      cp ${./grafana/dashboards/studio-logs.json} $out/studio-logs.json
    '' + lib.concatStrings (lib.mapAttrsToList (name: path: ''
      cp ${path} $out/${name}
    '') cfg.extraDashboards));
    builtinDashboards = [ "node-exporter-macos.json" "service-health.json" "unraid.json" "studio-logs.json" ];

    # Grafana datasource config (Prometheus + Loki + Alertmanager when alerting is on)
    datasourceConfig = pkgs.writeText "datasources.yml" (builtins.toJSON {
      apiVersion = 1;
      deleteDatasources = [
        { name = "Prometheus"; orgId = 1; }
        { name = "Loki"; orgId = 1; }
        { name = "Alertmanager"; orgId = 1; }
      ];
      datasources = [
        {
          name = "Prometheus";
          uid = "Prometheus";
          type = "prometheus";
          access = "proxy";
          url = "http://localhost:${toString cfg.prometheus.port}";
          isDefault = true;
          editable = false;
        }
        {
          name = "Loki";
          uid = "Loki";
          type = "loki";
          access = "proxy";
          url = "http://localhost:${toString cfg.loki.port}";
          editable = false;
        }
      ] ++ lib.optional alertingEnabled {
        name = "Alertmanager";
        uid = "Alertmanager";
        type = "alertmanager";
        access = "proxy";
        url = "http://localhost:${toString cfg.alertmanager.port}";
        jsonData = {
          implementation = "prometheus";
          handleGrafanaManagedAlerts = false;
        };
        editable = false;
      };
    });

    # Grafana dashboard provider config
    dashboardProviderConfig = pkgs.writeText "dashboard-provider.yml" (builtins.toJSON {
      apiVersion = 1;
      providers = [{
        name = "default";
        orgId = 1;
        folder = "";
        type = "file";
        disableDeletion = true;
        editable = false;
        options = {
          path = "${dashboardJsonDir}";
          foldersFromFilesStructure = false;
        };
      }];
    });

    # Alertmanager config — SMTP via smtp2go (reuses the same password file
    # Grafana uses for its own SMTP integration).
    alertmanagerConfigFile = pkgs.writeText "alertmanager.yml" (builtins.toJSON {
      global = {
        smtp_smarthost = "mail.smtp2go.com:2525";
        smtp_from = "grafana@snowboardtechie.com";
        smtp_auth_username = "snowboardtechie.com";
        smtp_auth_password_file = "${homeDir}/.secrets/grafana-smtp-password";
        smtp_require_tls = true;
      };
      route = {
        receiver = "primary";
        group_by = [ "alertname" "instance" ];
        group_wait = "30s";
        group_interval = "5m";
        repeat_interval = "4h";
      };
      # One disk notice at a time: the critical one replaces the warning.
      inhibit_rules = [{
        source_matchers = [ "alertname=\"HighDiskUsageCritical\"" ];
        target_matchers = [ "alertname=\"HighDiskUsage\"" ];
        equal = [ "instance" ];
      }];
      # Alertmanager notifies and retries each integration of a receiver
      # independently, so a webhook outage never delays or blocks email.
      receivers = [({
        name = "primary";
        email_configs = [{
          to = cfg.alertEmail;
          send_resolved = true;
        }];
      } // lib.optionalAttrs webhookAlertingEnabled {
        # Alertmanager reads the token from its file; it never enters the
        # store or the plist.
        webhook_configs = [{
          url = cfg.alertWebhook.url;
          send_resolved = true;
          http_config.http_headers.${cfg.alertWebhook.tokenHeader}.files = [ cfg.alertWebhook.tokenFile ];
        }];
      })];
    });

    # Loki configuration
    lokiConfigFile = pkgs.writeText "loki-local-config.yaml" (builtins.toJSON {
      # No auth, so loopback-only: Alloy and Grafana are its only clients.
      auth_enabled = false;
      server = {
        http_listen_address = "127.0.0.1";
        http_listen_port = cfg.loki.port;
        grpc_listen_address = "127.0.0.1";
      };
      common = {
        # Query frontend reads common.instance_addr (not common.ring.instance_addr);
        # without it, the querier dials the LAN IP on :9095 while gRPC only listens
        # on loopback, hanging every HTTP query indefinitely.
        instance_addr = "127.0.0.1";
        path_prefix = cfg.loki.storagePath;
        storage = {
          filesystem = {
            chunks_directory = "${cfg.loki.storagePath}/chunks";
            rules_directory = "${cfg.loki.storagePath}/rules";
          };
        };
        replication_factor = 1;
        ring = {
          instance_addr = "127.0.0.1";
          kvstore.store = "inmemory";
        };
      };
      schema_config = {
        configs = [{
          from = "2024-01-01";
          store = "tsdb";
          object_store = "filesystem";
          schema = "v13";
          index = {
            prefix = "index_";
            period = "24h";
          };
        }];
      };
      ingester.wal.disk_full_threshold = lokiDiskFullPercent / 100.0;
      limits_config = {
        retention_period = "720h";
      };
      compactor = {
        working_directory = "${cfg.loki.storagePath}/compactor";
        delete_request_store = "filesystem";
        retention_enabled = true;
      };
    });

    # Grafana Alloy configuration (replaces promtail — EOL March 2026)
    #
    # Pipeline:
    #   local.file_match → loki.source.file → loki.process (regex+labels) → loki.write
    #
    # The process stage extracts `service_name` from the basename of the log file
    # (e.g. /tmp/open-webui.error.log → service_name=open-webui) so LogQL queries
    # can filter by app instead of full filename.
    alloyConfigFile = pkgs.writeText "alloy-config.alloy" ''
      // Discover service log files
      local.file_match "service_logs" {
        path_targets = [{"__path__" = "/tmp/*.log", "host" = "studio"}]
      }

      // Read discovered log files and forward to processing
      loki.source.file "service_logs" {
        targets    = local.file_match.service_logs.targets
        forward_to = [loki.process.service_logs.receiver]
      }

      // Extract service_name label from the filename basename.
      // /tmp/ollama.log               -> service_name=ollama
      // /tmp/open-webui.error.log     -> service_name=open-webui
      // /tmp/open-webui.updater.log   -> service_name=open-webui  (strips first segment)
      loki.process "service_logs" {
        forward_to = [loki.write.default.receiver]

        stage.regex {
          expression = "/tmp/(?P<service>[^./]+)(?:\\.[^/]*)?\\.log$"
          source     = "filename"
        }

        stage.labels {
          values = { service_name = "service" }
        }
      }

      // Receive syslog from unraid
      loki.source.syslog "unraid" {
        listener {
          address       = "0.0.0.0:1514"
          protocol      = "udp"
          syslog_format = "rfc3164"
          labels        = { host = "unraid", service_name = "unraid" }
        }
        forward_to = [loki.relabel.syslog.receiver]
      }

      // Relabel syslog hostname
      loki.relabel "syslog" {
        rule {
          source_labels = ["__syslog_message_hostname"]
          target_label  = "hostname"
        }
        forward_to = [loki.write.default.receiver]
      }

      // Push logs to Loki
      loki.write "default" {
        endpoint {
          url = "http://localhost:${toString cfg.loki.port}/loki/api/v1/push"
        }
      }
    '';

    # Blackbox exporter configuration
    blackboxConfigFile = pkgs.writeText "blackbox.yml" (builtins.toJSON {
      modules = {
        http_2xx = {
          prober = "http";
          timeout = "5s";
          http = {
            preferred_ip_protocol = "ip4";
            valid_status_codes = [];
          };
        };
      } // lib.mapAttrs'
        (name: probe: lib.nameValuePair (contentProbeModule name) {
          prober = "http";
          timeout = probe.timeout;
          http = {
            preferred_ip_protocol = "ip4";
            valid_status_codes = [];
            fail_if_body_not_matches_regexp = [ probe.bodyMatches ];
          };
        })
        cfg.blackbox.contentProbes;
    });

    # Grafana provisioning directory (datasources + dashboards only).
    # Alerting lives in Alertmanager, not Grafana.
    grafanaProvisioning = pkgs.runCommand "grafana-provisioning" {} ''
      mkdir -p $out/datasources $out/dashboards
      cp ${datasourceConfig} $out/datasources/prometheus.yml
      cp ${dashboardProviderConfig} $out/dashboards/default.yml
    '';
  in
  {
    options.services.monitoring = {
      enable = lib.mkEnableOption "Prometheus and Grafana monitoring stack";

      alertEmail = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "bryan@snowboardtechie.com";
        description = ''
          Email address to deliver alert notifications to. Null disables
          Alertmanager entirely (Prometheus still evaluates rules but has no
          AM to send to).

          Wiring: Prometheus (rule eval) → Alertmanager (dedup/route/group) →
          smtp2go → this address. Grafana is kept as pure visualization; it
          gets Alertmanager added as a datasource so you can view alert state
          in its UI.

          Requires ~/.secrets/grafana-smtp-password (already used for
          Grafana's own SMTP integration — Alertmanager reuses it via
          smtp_auth_password_file).
        '';
      };

      alertWebhook = lib.mkOption {
        type = lib.types.nullOr (lib.types.submodule {
          options = {
            url = lib.mkOption {
              type = lib.types.strMatching "https?://[^[:space:]]+";
              example = "http://127.0.0.1:8645/webhooks/studio-alerts";
              description = "Endpoint that receives Alertmanager's webhook JSON.";
            };
            tokenHeader = lib.mkOption {
              type = lib.types.strMatching "[A-Za-z0-9-]+";
              example = "X-Pi-Bots-Token";
              description = "HTTP header that carries the shared token.";
            };
            tokenFile = lib.mkOption {
              type = lib.types.strMatching "/[^[:space:]]+";
              example = "/Users/bryan/.secrets/pi-bots/webhooks/studio-alerts.token";
              description = "0600 file holding the shared token, read by Alertmanager.";
            };
          };
        });
        default = null;
        description = ''
          Also post every alert notification (firing and resolved) to a
          token-authenticated webhook, alongside email. Null leaves delivery
          email-only.

          Wiring: Alertmanager → webhook (Alertmanager's JSON payload, token
          in `tokenHeader`). The endpoint owns delivery from there; on Studio
          it is the bot service's route, where Steve posts into an encrypted
          Matrix room.
          Requires alertEmail, since this adds an integration to the
          existing receiver rather than replacing it.
        '';
      };

      prometheus = {
        port = lib.mkOption {
          type = lib.types.port;
          default = 9090;
          description = "Port for Prometheus web interface";
        };

        storagePath = lib.mkOption {
          type = lib.types.str;
          default = "${homeDir}/.prometheus/data";
          description = "Path for Prometheus TSDB storage";
        };
      };

      grafana = {
        port = lib.mkOption {
          type = lib.types.port;
          default = 3000;
          description = "Port for Grafana web interface";
        };

        configFile = lib.mkOption {
          type = lib.types.str;
          default = "/opt/homebrew/etc/grafana/grafana.ini";
          description = "Path to Grafana configuration file";
        };

        dataPath = lib.mkOption {
          type = lib.types.str;
          default = "${homeDir}/.grafana/data";
          description = "Path for Grafana data (DB, plugins). Kept outside Homebrew Cellar to survive brew upgrades.";
        };
      };

      nodeExporter = {
        port = lib.mkOption {
          type = lib.types.port;
          default = 9100;
          description = "Port for node_exporter metrics endpoint";
        };

        textfileDirectories = lib.mkOption {
          type = lib.types.listOf (lib.types.strMatching "/[^[:space:]]+");
          default = [ ];
          example = [ "/var/db/fseventsd-watchdog/metrics" ];
          # A directory given twice is read twice and node_exporter refuses the
          # duplicate series, so modules sharing one directory each add it.
          apply = lib.unique;
          description = ''
            Directories node_exporter's textfile collector reads `*.prom` files
            from. Feature modules that export their own metrics add theirs
            (fseventsd-watchdog does); a directory several modules share is
            passed once.
          '';
        };
      };

      extraAlertRules = lib.mkOption {
        type = lib.types.listOf lib.types.attrs;
        default = [ ];
        description = ''
          Additional Prometheus alerting rules, appended to the service-health
          group. They are delivered like every other rule (email, plus the
          webhook when alertWebhook is set). Feature modules add their own
          (fseventsd-watchdog does).
        '';
      };

      extraDashboards = lib.mkOption {
        type = lib.types.attrsOf lib.types.path;
        default = { };
        example = lib.literalExpression ''{ "fseventsd.json" = ./fseventsd.json; }'';
        description = ''
          Additional Grafana dashboards by file name, provisioned beside the
          built-in ones. Feature modules add their own (fseventsd-watchdog does).
        '';
      };

      loki = {
        port = lib.mkOption {
          type = lib.types.port;
          default = 3100;
          description = "Port for Loki HTTP API";
        };
        storagePath = lib.mkOption {
          type = lib.types.str;
          default = "${homeDir}/.loki/data";
          description = "Path for Loki data storage";
        };
      };

      alloy = {
        port = lib.mkOption {
          type = lib.types.port;
          default = 12345;
          description = "Port for Alloy HTTP server";
        };
      };

      blackbox = {
        port = lib.mkOption {
          type = lib.types.port;
          default = 9115;
          description = "Port for blackbox_exporter";
        };
        targets = lib.mkOption {
          type = lib.types.listOf lib.types.str;
          default = [ ];
          description = ''
            HTTP endpoints probed for a 2xx only. Services with a module add a
            content probe of their own (contentProbes) instead.
          '';
        };
        contentProbes = lib.mkOption {
          type = lib.types.attrsOf (lib.types.submodule {
            options = {
              url = lib.mkOption {
                type = lib.types.strMatching "https?://[^[:space:]]+";
                example = "http://127.0.0.1:8096/health";
                description = "Endpoint to fetch.";
              };
              bodyMatches = lib.mkOption {
                type = lib.types.str;
                example = "^Healthy\\s*$";
                description = ''
                  Go regular expression the response body must match (RE2;
                  `^` is the start of the body unless the pattern sets `(?m)`).
                '';
              };
              timeout = lib.mkOption {
                type = lib.types.strMatching "[1-9][0-9]*s";
                default = "5s";
                example = "10s";
                description = ''
                  Per-probe timeout for blackbox_exporter (whole seconds, e.g. `"5s"`,
                  `"10s"`). Must stay below the blackbox job's `scrape_timeout` (14s).
                '';
              };
            };
          });
          default = { };
          example = lib.literalExpression ''{ Jellyfin = { url = "http://127.0.0.1:8096/health"; bodyMatches = "^Healthy\\s*$"; }; }'';
          description = ''
            Endpoints probed like `targets`, but healthy only when the answer
            is 2xx and its body matches `bodyMatches`, so a page that answers
            with the wrong content counts as down. Keyed by the name the
            series carries in its `probe` label (letters, digits, spaces and
            dashes). They are in the `blackbox` job, so ServiceDown and the
            Service Health dashboard cover them. Feature modules add their
            own; Studio Home's status dots read them by name.
          '';
        };
      };

      alertmanager = {
        port = lib.mkOption {
          type = lib.types.port;
          default = 9093;
          description = "Port for Alertmanager HTTP API / Web UI";
        };
        storagePath = lib.mkOption {
          type = lib.types.str;
          default = "${homeDir}/.alertmanager/data";
          description = "Path for Alertmanager data (silences, notification log)";
        };
      };

      extraScrapeConfigs = lib.mkOption {
        type = lib.types.listOf lib.types.attrs;
        default = [];
        description = "Additional Prometheus scrape configurations for remote targets";
      };

      tailscaleServe = {
        enable = lib.mkEnableOption ''
          tailnet-only HTTPS for Grafana, Prometheus and the Alloy UI through
          Tailscale Serve. Each listener stays on 127.0.0.1 and is published on
          the tailnet HTTPS port equal to its local port
        '';
        hostName = lib.mkOption {
          type = lib.types.nullOr lib.types.str;
          default = null;
          example = "studio.example.ts.net";
          description = ''
            This machine's tailnet DNS name. Grafana's root URL and Prometheus's
            external URL are built from it, so links in the UIs and in alert
            notifications open over the tailnet.
          '';
        };
      };
    };

    config = lib.mkIf cfg.enable {
      assertions = [
        {
          assertion = cfg.alertWebhook == null || alertingEnabled;
          message = "services.monitoring.alertWebhook adds a webhook to email delivery; set services.monitoring.alertEmail too.";
        }
        {
          assertion = !tailscaleServeEnabled
            || (config.services.tailscale.enable && cfg.tailscaleServe.hostName != null);
          message = "services.monitoring.tailscaleServe requires services.tailscale and services.monitoring.tailscaleServe.hostName";
        }
        {
          assertion = lib.all
            (name: builtins.match "[a-z0-9-]+\\.json" name != null && !(lib.elem name builtinDashboards))
            (lib.attrNames cfg.extraDashboards);
          message = "services.monitoring.extraDashboards names must look like `name.json` (lowercase letters, digits, dashes) and must not replace a built-in dashboard.";
        }
        {
          assertion = lib.all (name: builtins.match "[A-Za-z0-9][A-Za-z0-9 -]*" name != null) contentProbeNames
            && lib.length (lib.unique (map contentProbeModule contentProbeNames)) == lib.length contentProbeNames;
          message = "services.monitoring.blackbox.contentProbes names must be letters, digits, spaces and dashes, and stay distinct with spaces and dashes treated alike.";
        }
        {
          assertion = lib.length (lib.unique (contentProbeUrls ++ cfg.blackbox.targets))
            == lib.length contentProbeUrls + lib.length cfg.blackbox.targets;
          message = "services.monitoring.blackbox: each URL is probed once, in contentProbes or targets, not both.";
        }
        {
          assertion = lib.all
            (probe: builtins.fromJSON (lib.removeSuffix "s" probe.timeout) <= 12)
            (lib.attrValues cfg.blackbox.contentProbes);
          message = "services.monitoring.blackbox.contentProbes: timeout must be 12s or less so it fits within the 14s blackbox scrape_timeout.";
        }
      ];

      # This stack's own listeners are probed here. The names are the tiles'
      # on Studio Home, whose dots read these probes.
      services.monitoring.blackbox.contentProbes = {
        "Grafana Alloy" = {
          url = "http://127.0.0.1:${toString cfg.alloy.port}/-/ready";
          bodyMatches = "Alloy is ready";
        };
        Grafana = {
          url = "http://127.0.0.1:${toString cfg.grafana.port}/api/health";
          bodyMatches = "\"database\":\\s*\"ok\"";
        };
        Prometheus = {
          url = "http://127.0.0.1:${toString cfg.prometheus.port}/-/ready";
          bodyMatches = "Prometheus Server is Ready";
        };
        Loki = {
          url = "http://127.0.0.1:${toString cfg.loki.port}/ready";
          bodyMatches = "^ready\\s*$";
        };
      } // lib.optionalAttrs alertingEnabled {
        Alertmanager = {
          url = "http://127.0.0.1:${toString cfg.alertmanager.port}/-/ready";
          bodyMatches = "^OK\\s*$";
        };
      };

      # Ensure storage directories exist + run firewall rules, via the only
      # nix-darwin activation extension point that actually executes:
      # `extraActivation`. (nix-darwin's system.activationScripts only composes
      # a hard-coded set of named phases into the final activate script; custom
      # names like `monitoring-setup` are silently ignored. See services/AGENTS.md.)
      system.activationScripts.extraActivation.text = lib.mkAfter (''
        # === monitoring: migrate and ensure storage directories ===
        # The migration helper pins each physical parent before its no-follow
        # ownership repair. Routine creation and mode changes run unprivileged.
        /bin/sh ${../../scripts/migrate-monitoring-storage.sh} \
          ${lib.escapeShellArg "${config.system.primaryUser}:staff"} \
          ${lib.escapeShellArgs monitoringStoragePaths}
        /usr/bin/su - ${config.system.primaryUser} -c ${lib.escapeShellArg installMonitoringStorageCommand}

        # === monitoring: firewall rules ===
        # Only Alloy needs one, for Unraid's syslog on UDP 1514. Every other
        # listener binds 127.0.0.1, and loopback isn't filtered.
        /usr/libexec/ApplicationFirewall/socketfilterfw --add /opt/homebrew/opt/grafana-alloy/bin/alloy >/dev/null 2>&1 || true
        /usr/libexec/ApplicationFirewall/socketfilterfw --unblock /opt/homebrew/opt/grafana-alloy/bin/alloy >/dev/null 2>&1 || true
      '' + lib.optionalString tailscaleServeEnabled (lib.concatMapStrings (ui: ''

        # === monitoring: ${ui.name} via Tailscale Serve ===
        if ! ${pkgs.coreutils}/bin/timeout --foreground 30s \
          ${config.services.tailscale.package}/bin/tailscale serve \
            --bg \
            --yes \
            --https=${toString ui.port} \
            http://127.0.0.1:${toString ui.port}; then
          echo "Failed to configure Tailscale Serve for ${ui.name} on port ${toString ui.port}" >&2
          exit 1
        fi
      '') servedWebUis) + lib.optionalString alertingEnabled ''

        # === alertmanager: storage + preflight ===
        # No app-firewall rule: AM binds 127.0.0.1, and loopback isn't filtered.
        if [ ! -s "${homeDir}/.secrets/grafana-smtp-password" ]; then
          echo "WARNING: services.monitoring.alertEmail is set but ${homeDir}/.secrets/grafana-smtp-password" >&2
          echo "         is missing. Alertmanager will start but email delivery will fail." >&2
        fi
      '' + lib.optionalString webhookAlertingEnabled ''

        # === alertmanager: webhook preflight ===
        if [ ! -s ${lib.escapeShellArg cfg.alertWebhook.tokenFile} ]; then
          echo "WARNING: services.monitoring.alertWebhook is set but ${cfg.alertWebhook.tokenFile}" >&2
          echo "         is missing. Webhook delivery will fail (and alert by email); email is unaffected." >&2
        fi
      '');

      # Prometheus runs in launchd's system domain; UserName preserves ownership
      # of the TSDB. The system domain does not exempt it from Local Network
      # Privacy: macOS records one grant per Nix store path, so a new
      # prometheus build fails LAN scrapes with an instant EHOSTUNREACH until
      # it is allowed under Privacy & Security > Local Network (seen
      # 2026-11-02, 3.15.0 -> 3.15.1).
      launchd.daemons.prometheus = {
        serviceConfig = {
          UserName = config.system.primaryUser;
          ProgramArguments = waitForNixStoreProgram ([
            "${pkgs.prometheus}/bin/prometheus"
            "--config.file=${prometheusConfigFile}"
            "--web.listen-address=127.0.0.1:${toString cfg.prometheus.port}"
            "--storage.tsdb.path=${cfg.prometheus.storagePath}"
            "--storage.tsdb.retention.time=30d"
          ] ++ lib.optional tailscaleServeEnabled
            "--web.external-url=${tailnetUrl cfg.prometheus.port}/");
          RunAtLoad = true;
          KeepAlive = true;
          StandardOutPath = "/tmp/prometheus.log";
          StandardErrorPath = "/tmp/prometheus.error.log";
        };
      };

      # Grafana service configuration
      # SMTP password: read via $__file{} in grafanaCustomIni from ~/.secrets/grafana-smtp-password
      # Create the secret file:
      #   echo '<smtp-password>' > ~/.secrets/grafana-smtp-password && chmod 600 $_
      launchd.user.agents.grafana = {
        serviceConfig = {
          ProgramArguments = [
            "/opt/homebrew/opt/grafana/bin/grafana"
            "server"
            "--homepath=/opt/homebrew/opt/grafana/share/grafana"
            "--config=${grafanaCustomIni}"
          ];
          RunAtLoad = true;
          KeepAlive = true;
          StandardOutPath = "/tmp/grafana.log";
          StandardErrorPath = "/tmp/grafana.error.log";
          EnvironmentVariables = {
            GF_SERVER_HTTP_ADDR = "127.0.0.1";
            GF_SERVER_HTTP_PORT = toString cfg.grafana.port;
            GF_PATHS_PROVISIONING = "${grafanaProvisioning}";
            GF_PATHS_DATA = cfg.grafana.dataPath;
            GF_SMTP_ENABLED = "true";
            GF_SMTP_HOST = "mail.smtp2go.com:2525";
            GF_SMTP_FROM_ADDRESS = "grafana@snowboardtechie.com";
            GF_SMTP_FROM_NAME = "Studio Grafana";
          } // lib.optionalAttrs tailscaleServeEnabled {
            GF_SERVER_ROOT_URL = "${tailnetUrl cfg.grafana.port}/";
          };
          # Note: GF_SECURITY_ADMIN_PASSWORD__FILE is deliberately unset. The admin
          # password was changed out-of-band and lives in Grafana's database
          # (admin/admin is rejected); this module never manages it.
        };
      };

      # Grafana, Loki, Alloy and node_exporter are all brew-backed launchd
      # agents; base/homebrew.nix re-pins them in postActivation after the
      # homebrew phase upgrades their kegs.

      # node_exporter service configuration
      launchd.user.agents.node-exporter = {
        serviceConfig = {
          ProgramArguments = [
            "/opt/homebrew/opt/node_exporter/bin/node_exporter"
            "--web.listen-address=127.0.0.1:${toString cfg.nodeExporter.port}"
            "--no-collector.thermal"
          ] ++ map (dir: "--collector.textfile.directory=${dir}") cfg.nodeExporter.textfileDirectories;
          RunAtLoad = true;
          KeepAlive = true;
          StandardOutPath = "/tmp/node_exporter.log";
          StandardErrorPath = "/tmp/node_exporter.error.log";
        };
      };

      # Loki service configuration
      launchd.user.agents.loki = {
        serviceConfig = {
          ProgramArguments = [
            "/opt/homebrew/opt/loki/bin/loki"
            "-config.file=${lokiConfigFile}"
          ];
          RunAtLoad = true;
          KeepAlive = true;
          StandardOutPath = "/tmp/loki.log";
          StandardErrorPath = "/tmp/loki.error.log";
        };
      };

      # Grafana Alloy service configuration (log shipper → Loki)
      launchd.user.agents.alloy = {
        serviceConfig = {
          ProgramArguments = [
            "/opt/homebrew/opt/grafana-alloy/bin/alloy"
            "run"
            "${alloyConfigFile}"
            "--storage.path=${homeDir}/.alloy/data"
            "--server.http.listen-addr=127.0.0.1:${toString cfg.alloy.port}"
          ];
          RunAtLoad = true;
          KeepAlive = true;
          StandardOutPath = "/tmp/alloy.log";
          StandardErrorPath = "/tmp/alloy.error.log";
        };
      };

      # Like Prometheus, blackbox_exporter runs in the system launchd domain and
      # still needs a Local Network grant for each new Nix store path.
      launchd.daemons.blackbox-exporter = {
        serviceConfig = {
          UserName = config.system.primaryUser;
          ProgramArguments = waitForNixStoreProgram [
            "${pkgs.prometheus-blackbox-exporter}/bin/blackbox_exporter"
            "--config.file=${blackboxConfigFile}"
            "--web.listen-address=127.0.0.1:${toString cfg.blackbox.port}"
          ];
          RunAtLoad = true;
          KeepAlive = true;
          StandardOutPath = "/tmp/blackbox_exporter.log";
          StandardErrorPath = "/tmp/blackbox_exporter.error.log";
        };
      };

      # Alertmanager — receives alerts from Prometheus, dedups/groups/routes
      # and delivers via SMTP. Only started when alertEmail is configured.
      # Bound to 127.0.0.1 and never published through Tailscale Serve: AM's web
      # UI and /api/v2/silences are unauthenticated, so anyone who can reach the
      # port could suppress every alert. All consumers are local (Prometheus,
      # the activation preflight, and Grafana's datasource all use
      # localhost:9093), so loopback-only closes that hole with no functional loss.
      # `--cluster.listen-address=` intentionally empty: single-node, skip
      # gossip/HA which would otherwise bind on UDP:9094.
      launchd.user.agents.alertmanager = lib.mkIf alertingEnabled {
        serviceConfig = {
          ProgramArguments = [
            "${pkgs.prometheus-alertmanager}/bin/alertmanager"
            "--config.file=${alertmanagerConfigFile}"
            "--storage.path=${cfg.alertmanager.storagePath}"
            "--web.listen-address=127.0.0.1:${toString cfg.alertmanager.port}"
            "--cluster.listen-address="
          ];
          RunAtLoad = true;
          KeepAlive = true;
          StandardOutPath = "/tmp/alertmanager.log";
          StandardErrorPath = "/tmp/alertmanager.error.log";
        };
      };
    };
  };

  # NixOS aspect - stub for future implementation
  flake.modules.nixos.monitoring = { config, lib, ... }: {
    # TODO: Implement NixOS equivalent using systemd services
    # NixOS has native prometheus and grafana service modules
  };
}
