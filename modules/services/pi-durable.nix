# Pi Durable SGG PR pre-review: the workspace's launchd agent, its egress
# proxy and the standing page's Tailscale route. Also the shared Claude usage
# sampler (workspaces/sampler/OPERATIONS.md): its agent and its page's route.
# And the model-provider proxy (workspaces/proxies/OPERATIONS.md): its agent on
# Nix's Node, its firewall exception and its port in the sandbox's pf anchor
# (and, with `planning.modelProxy`, the planning network's). It binds every
# address in model-proxy.json's `listen`; pf decides which network reaches it.
# And the workspace supervisor (the proxies runbook §11, durable-pi-workspace
# #443): one agent on the same Node that starts each workspace's VMs from its
# definition, detached, and relays its page on loopback; its metrics files and
# alerts. With `sampler.hostAgent` off, the host sampler's agent goes while its
# page's route, probe, scrape and alerts stay, for the supervisor's relay. With
# `hostAgent` off (SGG's cut-over, durable-pi-workspace#555), the host SGG
# service's agent goes while its page's route and probe stay, for the VM
# supervisor's port forwarder on the same loopback port, and the sandbox
# anchor stops passing the model proxy and the push listener, which serve
# SGG's VMs on their own networks' anchors.
# And the GitHub write proxy (the same runbook, §7): its agent on the same Node,
# with Nix's git and openssh on its PATH, and its gateway port (8893: case VMs'
# pushes and signature requests) in the pf anchor, sharing that exception.
# And the replay proxy (durable-pi-workspace#21): a second tinyproxy on the same
# gateway for the evaluation's replay VMs, whose allowlist holds the package
# hosts and no GitHub host, so GitHub context comes only from a case's bundle.
# And planning on VMs (durable-pi-workspace#48, #535): the forge broker (proxies
# runbook §8) on both networks' gateways at 8894; the planning service network,
# whose service and sandbox VMs the VM supervisor runs, its page routed from
# the VM supervisor's port forwarder on loopback through the same Serve guard;
# and a second pf anchor that confines the planning service network to the
# forge broker and any workspace relay ports (the SSH port forwarders, the
# service VM's leg to a sandbox). A relay port never enters the sandbox's
# anchor, so an agent VM cannot reach it.
# And planning's sandbox network (durable-pi-workspace#535): a third VM network,
# for planning's sandbox VMs alone, with a pf anchor that passes it to its own
# sandbox proxy (a tinyproxy on its gateway) and the Forgejo proxy's port, and
# nothing else.
# And SGG's service and sandbox networks (durable-pi-workspace#555): internal VM
# networks of SGG's own, apart from the legacy sandbox network, with their own
# pf anchors (`103` and `104`). With `sggServiceNetwork.mailProxy` and
# `sggServiceNetwork.calendarProxy`, SGG's service network also reaches the Mail
# proxy and Calendar proxy on its gateway (never the Search proxy or Reminders
# proxy).
# And the capability host proxies (durable-pi-workspace#495, #496, #555): the
# Search proxy (8901) and Mail proxy (8902) on Nix's Node (sharing its one
# firewall exception), and the Reminders proxy (8903) and Calendar proxy (8904)
# as signed Swift binaries started directly by launchd (never through a wrapper,
# so macOS TCC keeps each EventKit grant bound to its binary path), each with
# its own firewall exception.
# And second-brain's service and sandbox networks: two further internal VM
# networks with pf anchors `105` and `106`. The service network reaches the
# model proxy, the Forgejo proxy, its SSH port forwarders and whichever
# capability host proxies are enabled on it (never a sandbox proxy, replay proxy
# or GitHub proxy); the sandbox network reaches only its own tinyproxy (package
# hosts only, never GitHub) and the Forgejo proxy.
# And the VM networks' anchors (durable-pi-workspace#418): one agent per
# network that keeps an idle, detached VM attached to it, so Apple `container`
# never takes the network's bridge down and gives its unit to another network.
# The VM outlives its agent: a restart of the agent adopts the running VM, and
# disabling it here leaves the VM running. Each agent records the VMs it starts
# for Prometheus, and an alert says when one had to be started again or is not
# running. Nothing here restarts a network helper.
#
# Application and runbook: ~/code/durable-pi-workspace
# (workspaces/sgg/OPERATIONS.md). The service starts paused and holds every
# side effect until its own commissioning gates are recorded; this module only
# supervises it. Nothing here reads or writes a secret: the service reads its
# 0600 secrets file and deploy key itself, so neither enters the store or a plist.
#
# Fail closed by construction. `enable` alone runs the paused agent and its
# loopback page. The proxy runs only once its listen address and client subnet
# (from `container network create --internal`) are set; the page is routed only
# once an HTTPS port is set, and activation refuses a port that already serves
# anything else. With the proxy comes a pf anchor that refuses the network
# everything but the proxy. Neither is proof that the VM cannot bypass them:
# that is the application's live sandbox gate.
#
# Not installed here: Apple `container`. Studio runs 1.7.1 (from 1.5.0 on
# 2026-11-18), installed from Apple's signed installer and deliberately pinned:
# nixpkgs pins 1.1.0, and Homebrew would float it at activation. An upgrade is a
# deliberate install of the next signed package; the service's config names it
# as `sandbox.cli`.
{ inputs, ... }:
{
  flake.modules.darwin.pi-durable =
    { config
    , lib
    , options
    , pkgs
    , ...
    }:
    let
      # OpenCode Go's allowance, from the sampler's /metrics. Since
      # durable-pi-workspace#699 the sampler reads OpenCode's own usage
      # endpoint through the model proxy rather than estimating from session
      # records. At 100% of any window every paid Go model stops until it
      # resets.
      goLimit = "At 100% of any window every paid Go model stops until it resets; free models keep working.";
      goConsole = "These are OpenCode's own figures, read from its usage endpoint; the OpenCode console (https://opencode.ai/console) shows the same. ${goLimit}";
      goAlertRules = [
        {
          alert = "OpenCodeGoAllowanceHigh";
          expr = "pi_durable_sampler_opencode_go_share >= 0.8";
          "for" = "5m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "OpenCode Go's {{ $labels.window }} window is at {{ $value | humanizePercentage }}";
            description = "OpenCode reports its Go {{ $labels.window }} window at 80% or more for 5 minutes. ${goConsole}";
          };
        }
        {
          alert = "OpenCodeGoAllowanceCritical";
          expr = "pi_durable_sampler_opencode_go_share >= 0.95";
          "for" = "5m";
          labels = { severity = "critical"; };
          annotations = {
            summary = "OpenCode Go's {{ $labels.window }} window is at {{ $value | humanizePercentage }}";
            description = "OpenCode reports its Go {{ $labels.window }} window at 95% or more for 5 minutes: paid Go models are about to stop. ${goConsole}";
          };
        }
        {
          # readable is 0 on a network error, 401/403, a malformed body or a
          # reading older than 5 minutes; the share series are absent then.
          alert = "OpenCodeGoUsageUnreadable";
          expr = "pi_durable_sampler_opencode_go_readable == 0";
          "for" = "30m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "OpenCode Go's usage can't be read";
            description = "For 30 minutes the sampler couldn't read OpenCode Go's usage endpoint through the model proxy, so the allowance alerts are blind. The Studio Ops Usage tab shows the reason; the OpenCode console (https://opencode.ai/console) still has the figures. ${goLimit}";
          };
        }
      ];
      cfg = config.services.pi-durable;
      home = "/Users/${config.system.primaryUser}";
      # Dedicated clean, pushed-main checkout; human/agent work stays in ~/code.
      # Prepare and verify its build before Bryan activates with update-system.
      # Do not substitute a temporary worktree or an installed-plist override.
      checkout = "${home}/.local/share/pi-durable/sgg-deployment";
      tinyproxy = "${pkgs.tinyproxy}/bin/tinyproxy";
      # The proxies' Node: a store path, so the firewall exception below
      # names exactly this binary and Homebrew's node never gets one. The slim
      # package's bin/node is the binary itself; nodejs_24's is a symlink to it,
      # and the firewall would see the target, not the name it was given.
      # Node 24 satisfies the application's engines (>=22.19.0).
      node = "${pkgs.nodejs-slim_24}/bin/node";
      # Each proxy or broker listening on a gateway needs that one exception.
      # The supervisor listens on loopback and needs none for that.
      # The exception is per binary (socketfilterfw takes a path, never an
      # address), so one covers every address a listener binds.
      nodeListens = cfg.modelProxy.enable || cfg.githubProxy.enable
        || cfg.forgeBroker.enable || cfg.searchProxy.enable
        || cfg.mailProxy.enable || cfg.routinesProxy.enable;
      # Each tinyproxy listener on a gateway needs that one exception.
      # The exception is per binary (socketfilterfw takes a path, never an
      # address), so one covers every tinyproxy listener without coupling it to
      # the legacy `proxy.listenAddress` listener.
      tinyproxyListens = cfg.enable && (
        cfg.proxy.listenAddress != null
        || cfg.planningSandbox.enable
        || cfg.sggSandboxNetwork.enable
        || cfg.secondBrainSandboxNetwork.enable
      );
      # All five capability host proxy ports, unconditionally reserved against
      # smuggling through unrelated VM networks even while a proxy is disabled.
      capabilityProxyPorts = [
        cfg.searchProxy.port
        cfg.mailProxy.port
        cfg.remindersProxy.port
        cfg.calendarProxy.port
        cfg.routinesProxy.port
      ];

      # A normalized absolute path whose every segment matches `segment`: no
      # empty, `.` or `..` segment and no trailing slash.
      isAbsolutePathOf = segment: s:
        let
          segments = lib.splitString "/" (lib.removePrefix "/" s);
        in
        lib.hasPrefix "/" s
        && !lib.hasSuffix "/" s
        && segments != [ ]
        && lib.all (seg: seg != "." && seg != ".." && builtins.match segment seg != null) segments;

      # Normalized absolute file path with no whitespace, newlines, `.`/`..`
      # segments or shell metacharacters: safe in launchd ProgramArguments and
      # activation firewall commands.
      isSafeAbsolutePath = isAbsolutePathOf "[A-Za-z0-9._+-]+";

      # The same, but a segment may also hold inner spaces and `~`: iCloud
      # Drive containers live under `~/Library/Mobile Documents/iCloud~<bundle
      # id>`. Safe in launchd ProgramArguments and quoted with
      # `lib.escapeShellArg`, never bare in a shell command.
      isSafeAbsoluteDirWithSpaces = isAbsolutePathOf "[A-Za-z0-9._+~-]([A-Za-z0-9._+~ -]*[A-Za-z0-9._+~-])?";

      # Routine Runner's two jobs read the app's iCloud Drive container, which
      # macOS TCC guards: a bare Nix store `node` under launchd hangs on an
      # invisible consent prompt there (probed 2026-12-20), and a grant to a
      # store path would cover every other proxy on the same Node and break on
      # each Node update. Each job runs instead through its own root-owned,
      # hardened-runtime launcher at a stable path, which holds the one Full
      # Disk Access grant and execs `/bin/bash` on a fixed run script that
      # `exec`s Nix's Node (modules/services/_hardenedLauncher.nix).
      hardenedLauncher = import ./_hardenedLauncher.nix { inherit pkgs lib config; };
      routinesProxyLauncher = hardenedLauncher {
        name = "pi-durable-routines-proxy";
        runScriptPath = "/etc/pi-durable-routines-proxy/run.sh";
        identifier = "com.snowboardtechie.pi-durable-routines-proxy-launcher";
        agentLabel = "org.nixos.pi-durable-routines-proxy";
        launcherDir = "/usr/local/libexec/pi-durable-routines-proxy";
        warning = "re-grant Full Disk Access if the Routines proxy reports Operation not permitted or hangs on iCloud Drive.";
      };
      routinesProxyRunScript = pkgs.writeText "pi-durable-routines-proxy-run.sh" ''
        set -euo pipefail
        cd /
        export HOME=${lib.escapeShellArg home}
        exec ${lib.escapeShellArg node} ${lib.escapeShellArg "${checkout}/dist/workspaces/proxies/src/routines-main.js"} serve --config ${lib.escapeShellArg cfg.routinesProxy.configFile}
      '';
      routinesSyncLauncher = hardenedLauncher {
        name = "pi-durable-routines-sync";
        runScriptPath = "/etc/pi-durable-routines-sync/run.sh";
        identifier = "com.snowboardtechie.pi-durable-routines-sync-launcher";
        agentLabel = "org.nixos.pi-durable-routines-sync";
        launcherDir = "/usr/local/libexec/pi-durable-routines-sync";
        warning = "re-grant Full Disk Access if Routine Runner vault sync reports Operation not permitted or hangs on iCloud Drive.";
      };
      # PATH: Homebrew's gpg (signed commits), the system profile's git, and
      # /usr/bin's ssh (the push) and brctl (evicted iCloud Drive files).
      routinesSyncRunScript = pkgs.writeText "pi-durable-routines-sync-run.sh" ''
        set -euo pipefail
        cd /
        export HOME=${lib.escapeShellArg home}
        export PATH=${lib.escapeShellArg "${config.homebrew.prefix}/bin:/run/current-system/sw/bin:/usr/bin:/bin"}
        exec ${lib.escapeShellArg node} ${lib.escapeShellArg "${checkout}/dist/workspaces/proxies/src/routines-sync-main.js"} sync --source ${lib.escapeShellArg cfg.routinesSync.sourceDir} --vault ${lib.escapeShellArg cfg.routinesSync.vaultDir} --commit --metrics-file ${lib.escapeShellArg cfg.routinesSync.metricsFile}
      '';

      # Canonical dotted-quad only (octets 0-255, no leading zeros, whitespace
      # or newline), so a value can never widen or add a tinyproxy directive.
      # This validates configuration syntax, not the VM's network isolation.
      octet = "(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])";
      ipv4 = "${octet}\\.${octet}\\.${octet}\\.${octet}";
      isAddress = s: builtins.match ipv4 s != null && s != "0.0.0.0";
      isClient = s: isAddress s || builtins.match "${ipv4}/([1-9]|[12][0-9]|3[0-2])" s != null;
      # Lowercase hex and colons with a /1 to /128 prefix: nothing that could
      # end a pf rule or add one. pfctl checks the address itself at load.
      hextet = "[0-9a-f]{0,4}";
      isIpv6Subnet = s: builtins.match "${hextet}(:${hextet}){2,7}/([1-9]|[1-9][0-9]|1[01][0-9]|12[0-8])" s != null;

      # Exact hostnames only (fnmatch of a name without wildcards is equality);
      # FilterDefaultDeny makes the list the only reachable destinations.
      proxyConfig = pkgs.writeText "pi-durable-tinyproxy.conf" ''
        Listen ${toString cfg.proxy.listenAddress}
        Port ${toString cfg.proxy.port}
        ${lib.concatMapStrings (client: "Allow ${client}\n") cfg.proxy.allowedClients}
        ConnectPort 443
        FilterType fnmatch
        FilterDefaultDeny Yes
        Filter "${pkgs.writeText "pi-durable-proxy-allowlist" (lib.concatLines cfg.proxy.allowedDomains)}"
      '';

      # The replay proxy: the sandbox proxy's listener and clients on its own
      # port, with its own allowlist. A replay VM sits on the same network as
      # a review's, so pf cannot tell them apart; this filter is what denies a
      # replay GitHub (the application's live replay gate attests it).
      replayProxyConfig = pkgs.writeText "pi-durable-replay-tinyproxy.conf" ''
        Listen ${toString cfg.proxy.listenAddress}
        Port ${toString cfg.replayProxy.port}
        ${lib.concatMapStrings (client: "Allow ${client}\n") cfg.proxy.allowedClients}
        ConnectPort 443
        FilterType fnmatch
        FilterDefaultDeny Yes
        Filter "${pkgs.writeText "pi-durable-replay-proxy-allowlist" (lib.concatLines cfg.replayProxy.allowedDomains)}"
      '';
      isGithubHost = domain:
        domain == "github.com"
        || lib.hasSuffix ".github.com" domain
        || lib.hasSuffix "githubusercontent.com" domain;
      # The application contract's allowlist for SGG's task VMs: the default of
      # the sandbox proxy (`proxy.allowedDomains`) and of SGG's sandbox
      # network's sandbox proxy. The three GitHub content hosts
      # (durable-pi-workspace#174) serve raw files, Actions logs behind `gh run
      # view --log`, and release downloads; `data.ca.gov` serves the read-only
      # California Grants Portal CKAN API (`datastore_search` / `package_show`)
      # for `py-cg-california` and `ts-cg-california` reviews. The live sandbox
      # gate re-attests the list after any change.
      sggAllowedDomains = [
        "github.com"
        "api.github.com"
        "codeload.github.com"
        "objects.githubusercontent.com"
        "registry.npmjs.org"
        "pypi.org"
        "files.pythonhosted.org"
        "raw.githubusercontent.com"
        "results-receiver.actions.githubusercontent.com"
        "release-assets.githubusercontent.com"
        "data.ca.gov"
      ];

      # Planning's sandbox proxy (durable-pi-workspace#535): the sandbox
      # proxy's shape on planning's sandbox network's gateway, with its own
      # clients and allowlist (the package hosts a sandbox container's
      # installs need; never GitHub).
      planningSandboxProxyConfig = pkgs.writeText "pi-durable-planning-sandbox-tinyproxy.conf" ''
        Listen ${toString cfg.planningSandbox.listenAddress}
        Port ${toString cfg.planningSandbox.sandboxProxy.port}
        ${lib.concatMapStrings (client: "Allow ${client}\n") cfg.planningSandbox.allowedClients}
        ConnectPort 443
        FilterType fnmatch
        FilterDefaultDeny Yes
        Filter "${pkgs.writeText "pi-durable-planning-sandbox-proxy-allowlist" (lib.concatLines cfg.planningSandbox.sandboxProxy.allowedDomains)}"
      '';

      # SGG's sandbox network (durable-pi-workspace#555): its sandbox proxy,
      # the sandbox proxy's shape on that network's gateway with today's
      # allowlist for SGG's task VMs, plus one hostname, the GitHub proxy's
      # read hostname, sent to the read listener on the same gateway as an
      # HTTP upstream. tinyproxy 1.11.3 (reqs.c) filters the request's host
      # name as a string (fnmatch, no lookup) before it picks an upstream, so
      # the hostname must be on the allowlist; with an upstream it opens a
      # socket to the upstream's address alone and never resolves the
      # hostname, so no DNS entry is needed; and it sends `CONNECT
      # <hostname>:443` to the upstream unchanged, which the read listener
      # expects. The upstream is matched by exact name (hostspec.c's
      # string_match: no leading dot, so no subdomain), and no other host has
      # one, so every other allowed host is fetched directly as today.
      sggSandboxProxyConfig = pkgs.writeText "pi-durable-sgg-sandbox-tinyproxy.conf" ''
        Listen ${toString cfg.sggSandboxNetwork.listenAddress}
        Port ${toString cfg.sggSandboxNetwork.sandboxProxy.port}
        ${lib.concatMapStrings (client: "Allow ${client}\n") cfg.sggSandboxNetwork.allowedClients}
        ConnectPort 443
        FilterType fnmatch
        FilterDefaultDeny Yes
        Filter "${pkgs.writeText "pi-durable-sgg-sandbox-proxy-allowlist" (lib.concatLines sggSandboxAllowlist)}"
        Upstream http ${toString cfg.sggSandboxNetwork.listenAddress}:${toString cfg.githubProxy.readListener.port} "${cfg.sggSandboxNetwork.sandboxProxy.readHostname}"
      '';
      sggSandboxAllowlist = lib.unique (cfg.sggSandboxNetwork.sandboxProxy.allowedDomains ++ [ cfg.sggSandboxNetwork.sandboxProxy.readHostname ]);
      # Its replay proxy, for `pi-sgg-replay`: the replay proxy's shape on the
      # same gateway, package hosts only, never GitHub or the read hostname.
      sggSandboxReplayProxyConfig = pkgs.writeText "pi-durable-sgg-sandbox-replay-tinyproxy.conf" ''
        Listen ${toString cfg.sggSandboxNetwork.listenAddress}
        Port ${toString cfg.sggSandboxNetwork.replayProxy.port}
        ${lib.concatMapStrings (client: "Allow ${client}\n") cfg.sggSandboxNetwork.allowedClients}
        ConnectPort 443
        FilterType fnmatch
        FilterDefaultDeny Yes
        Filter "${pkgs.writeText "pi-durable-sgg-sandbox-replay-proxy-allowlist" (lib.concatLines cfg.sggSandboxNetwork.replayProxy.allowedDomains)}"
      '';

      # Second-brain's sandbox proxy: the planning sandbox proxy's shape on
      # second-brain's sandbox network's gateway, with its own clients and
      # allowlist (package registries only; never GitHub or open web).
      secondBrainSandboxProxyConfig = pkgs.writeText "pi-durable-second-brain-sandbox-tinyproxy.conf" ''
        Listen ${toString cfg.secondBrainSandboxNetwork.listenAddress}
        Port ${toString cfg.secondBrainSandboxNetwork.sandboxProxy.port}
        ${lib.concatMapStrings (client: "Allow ${client}\n") cfg.secondBrainSandboxNetwork.allowedClients}
        ConnectPort 443
        FilterType fnmatch
        FilterDefaultDeny Yes
        Filter "${pkgs.writeText "pi-durable-second-brain-sandbox-proxy-allowlist" (lib.concatLines cfg.secondBrainSandboxNetwork.sandboxProxy.allowedDomains)}"
      '';

      # The sandbox network reaches tinyproxy on its gateway and nothing else:
      # no service of this host on any address (gateway, LAN, tailnet), no
      # LAN, tailnet or internet. Without it, a VM on the network reached every
      # service bound to all interfaces, over IPv4 and IPv6, and the
      # tailnet-only ones (measured 2026-10-16; the application firewall does
      # not filter vmnet bridges).
      #
      # The rules match the network's addresses, not its interface: vmnet
      # names the bridge when the first VM attaches (bridge100 or bridge101,
      # by what else runs), and macOS has no interface groups. lo0 is exempt
      # so this host's own connections from the gateway address still work.
      # Link-local IPv6 carries no address of the network, so TCP and UDP from
      # link-local are refused on every bridge vmnet may use.
      #
      # Each port the network may reach on the gateway: tinyproxy's, then the
      # model proxy's, the write proxy's, the replay proxy's and the forge
      # broker's when each runs. Nothing else is passed, so with all four
      # disabled the anchor is exactly tinyproxy's.
      pfAnchor = "com.apple/100.pi-durable-sgg";
      gatewayPorts = [ cfg.proxy.port ]
        ++ lib.optional cfg.modelProxy.enable cfg.modelProxy.port
        ++ lib.optional cfg.githubProxy.enable cfg.githubProxy.port
        ++ lib.optional cfg.replayProxy.enable cfg.replayProxy.port
        ++ lib.optional cfg.forgeBroker.enable cfg.forgeBroker.port;
      # Without the host SGG service (`hostAgent` off, SGG's cut-over) the
      # anchor passes neither the model proxy's nor the write proxy's port:
      # both still run and serve SGG's VMs through SGG's service and sandbox
      # anchors, and this network keeps only the host's leftovers (tinyproxy,
      # the replay proxy, the forge broker). Assertions still treat every
      # port in `gatewayPorts` as taken, since each has a listener.
      sandboxPfPorts = [ cfg.proxy.port ]
        ++ lib.optional (cfg.modelProxy.enable && cfg.hostAgent) cfg.modelProxy.port
        ++ lib.optional (cfg.githubProxy.enable && cfg.hostAgent) cfg.githubProxy.port
        ++ lib.optional cfg.replayProxy.enable cfg.replayProxy.port
        ++ lib.optional cfg.forgeBroker.enable cfg.forgeBroker.port;
      # One network's confinement: its clients reach `address` at `ports` and
      # nothing else on any interface but lo0, and link-local IPv6 is refused
      # on every bridge vmnet may use.
      confinement = { title, clients, address, ports, ipv6Subnet }: ''
        # ${title}: nix-configs modules/services/pi-durable.nix
        ${lib.concatMapStrings (port: "pass in quick inet proto tcp from { ${lib.concatStringsSep " " clients} } to ${toString address} port ${toString port} flags S/SA keep state\n") ports}block return in quick on ! lo0 inet from { ${lib.concatStringsSep " " clients} } to any
        block return in quick on ! lo0 inet6 from ${toString ipv6Subnet} to any
        block return in quick on { ${lib.concatMapStringsSep " " (n: "bridge${toString n}") (lib.range 100 115)} } inet6 proto { tcp udp } from fe80::/10 to any
      '';
      pfRules = pkgs.writeText "pi-durable-sgg.pf" (confinement {
        title = "Pi Durable SGG sandbox isolation";
        clients = cfg.proxy.allowedClients;
        address = cfg.proxy.listenAddress;
        ports = sandboxPfPorts;
        inherit (cfg.proxy) ipv6Subnet;
      });
      pfLoader = [ "${pkgs.bash}/bin/bash" "${./pi-durable-pf.sh}" "/sbin/pfctl" pfAnchor "${pfRules}" "/var/run/pi-durable-pf.token" ];

      # The planning service network, the same way in its own anchor: the
      # service VM reaches the forge broker on its gateway, then each
      # workspace relay port (none by default), and nothing else.
      # The same loader keeps it, with its own enable reference, at
      # activation and from its own boot daemon.
      planningPfAnchor = "com.apple/101.pi-durable-planning";
      planningBrokerPorts = [ cfg.forgeBroker.port ];
      # With `planning.modelProxy`, the model proxy's port after the forge broker's:
      # a workspace VM on this network (the sampler's) reaches the proxy on
      # this gateway, where model-proxy.json's `listen` binds it too.
      planningPorts = planningBrokerPorts
        ++ lib.optional cfg.planning.modelProxy cfg.modelProxy.port
        ++ cfg.planning.workspaceRelayPorts;
      planningPfRules = pkgs.writeText "pi-durable-planning.pf" (confinement {
        title = "Pi Durable planning service network isolation";
        clients = cfg.planning.allowedClients;
        address = cfg.planning.listenAddress;
        ports = planningPorts;
        inherit (cfg.planning) ipv6Subnet;
      });
      planningPfLoader = [ "${pkgs.bash}/bin/bash" "${./pi-durable-pf.sh}" "/sbin/pfctl" planningPfAnchor "${planningPfRules}" "/var/run/pi-durable-planning-pf.token" ];

      # Planning's sandbox network (durable-pi-workspace#535), the same way in
      # a third anchor: its sandbox VMs reach their sandbox proxy and the
      # Forgejo proxy on their gateway, and nothing else. Never the model
      # proxy or a workspace relay port (the SSH port
      # forwarders): assertions refuse them. The SSH port forwarders' own
      # connections to a sandbox VM's port 22 go out from this host, which no
      # anchor's `in` rules match.
      planningSandboxPfAnchor = "com.apple/102.pi-durable-planning-sandbox";
      planningSandboxPorts = [ cfg.planningSandbox.sandboxProxy.port cfg.forgeBroker.port ];
      planningSandboxNever = [
        cfg.forgeBroker.port
        cfg.modelProxy.port
        cfg.githubProxy.port
        cfg.githubProxy.serviceListener.port
        cfg.githubProxy.readListener.port
      ] ++ capabilityProxyPorts
        ++ pagePorts
        ++ cfg.planning.workspaceRelayPorts;
      planningSandboxPfRules = pkgs.writeText "pi-durable-planning-sandbox.pf" (confinement {
        title = "Pi Durable planning sandbox network isolation";
        clients = cfg.planningSandbox.allowedClients;
        address = cfg.planningSandbox.listenAddress;
        ports = planningSandboxPorts;
        inherit (cfg.planningSandbox) ipv6Subnet;
      });
      planningSandboxPfLoader = [ "${pkgs.bash}/bin/bash" "${./pi-durable-pf.sh}" "/sbin/pfctl" planningSandboxPfAnchor "${planningSandboxPfRules}" "/var/run/pi-durable-planning-sandbox-pf.token" ];

      # SGG's service network (durable-pi-workspace#555), a fourth anchor: its
      # service VM reaches the model proxy, the GitHub proxy's service
      # listener, the Forgejo proxy, the SSH port forwarders for SGG's sandbox
      # VMs and (when enabled on it) the Mail proxy and Calendar proxy on its
      # gateway, and nothing else. No sandbox proxy, Search proxy or Reminders
      # proxy.
      sggServicePfAnchor = "com.apple/103.pi-durable-sgg-service";
      sggServicePorts = [ cfg.modelProxy.port cfg.githubProxy.serviceListener.port cfg.forgeBroker.port ]
        ++ cfg.sggServiceNetwork.portForwarderPorts
        ++ lib.optional cfg.sggServiceNetwork.mailProxy cfg.mailProxy.port
        ++ lib.optional cfg.sggServiceNetwork.calendarProxy cfg.calendarProxy.port;
      sggServiceNever = [
        cfg.proxy.port
        cfg.githubProxy.port
        cfg.githubProxy.readListener.port
        cfg.replayProxy.port
        cfg.sggSandboxNetwork.sandboxProxy.port
        cfg.sggSandboxNetwork.replayProxy.port
        cfg.searchProxy.port
        cfg.remindersProxy.port
        cfg.routinesProxy.port
      ] ++ pagePorts
        ++ lib.optional (!cfg.sggServiceNetwork.mailProxy) cfg.mailProxy.port
        ++ lib.optional (!cfg.sggServiceNetwork.calendarProxy) cfg.calendarProxy.port;
      sggServicePfRules = pkgs.writeText "pi-durable-sgg-service.pf" (confinement {
        title = "Pi Durable SGG service network isolation";
        clients = cfg.sggServiceNetwork.allowedClients;
        address = cfg.sggServiceNetwork.listenAddress;
        ports = sggServicePorts;
        inherit (cfg.sggServiceNetwork) ipv6Subnet;
      });
      sggServicePfLoader = [ "${pkgs.bash}/bin/bash" "${./pi-durable-pf.sh}" "/sbin/pfctl" sggServicePfAnchor "${sggServicePfRules}" "/var/run/pi-durable-sgg-service-pf.token" ];

      # SGG's sandbox network (durable-pi-workspace#555), a fifth anchor: its
      # sandbox VMs reach their sandbox proxy, the replay proxy (for
      # `pi-sgg-replay`), the Forgejo proxy and the GitHub proxy's push
      # listener (our command's mirror refresh and publish) on their gateway,
      # and nothing else. Never the GitHub proxy's read listener: only the
      # sandbox proxy, on the host, connects to it (from the gateway address
      # over lo0, which no anchor filters), so a sandbox VM reaches the read
      # route only through the sandbox proxy's upstream. Never the model proxy,
      # the service listener, a capability proxy, a page port or a port
      # forwarder: assertions refuse them. The SSH port forwarders' connections
      # to a sandbox VM's port 22 go out from this host, which no anchor's `in`
      # rules match.
      sggSandboxPfAnchor = "com.apple/104.pi-durable-sgg-sandbox";
      sggSandboxPorts = [ cfg.sggSandboxNetwork.sandboxProxy.port cfg.sggSandboxNetwork.replayProxy.port cfg.forgeBroker.port cfg.githubProxy.port ];
      sggSandboxPfRules = pkgs.writeText "pi-durable-sgg-sandbox.pf" (confinement {
        title = "Pi Durable SGG sandbox network isolation";
        clients = cfg.sggSandboxNetwork.allowedClients;
        address = cfg.sggSandboxNetwork.listenAddress;
        ports = sggSandboxPorts;
        inherit (cfg.sggSandboxNetwork) ipv6Subnet;
      });
      sggSandboxPfLoader = [ "${pkgs.bash}/bin/bash" "${./pi-durable-pf.sh}" "/sbin/pfctl" sggSandboxPfAnchor "${sggSandboxPfRules}" "/var/run/pi-durable-sgg-sandbox-pf.token" ];
      # Ports SGG's sandbox network must never reach on its gateway.
      sggSandboxNever = [
        cfg.modelProxy.port
        cfg.githubProxy.serviceListener.port
        cfg.githubProxy.readListener.port
      ] ++ capabilityProxyPorts
        ++ pagePorts
        ++ cfg.sggServiceNetwork.portForwarderPorts;

      # Second-brain's service network, a sixth anchor: its service VM reaches
      # the model proxy, the Forgejo proxy, the SSH port forwarders for its
      # sandbox VM and whichever capability host proxies are enabled on it
      # (Search, Mail, Reminders, Calendar, Routines) on its gateway, and
      # nothing else. Never a sandbox proxy, replay proxy or GitHub proxy.
      secondBrainServicePfAnchor = "com.apple/105.pi-durable-second-brain-service";
      secondBrainServicePorts = [ cfg.modelProxy.port cfg.forgeBroker.port ]
        ++ cfg.secondBrainServiceNetwork.portForwarderPorts
        ++ lib.optional cfg.secondBrainServiceNetwork.searchProxy cfg.searchProxy.port
        ++ lib.optional cfg.secondBrainServiceNetwork.mailProxy cfg.mailProxy.port
        ++ lib.optional cfg.secondBrainServiceNetwork.remindersProxy cfg.remindersProxy.port
        ++ lib.optional cfg.secondBrainServiceNetwork.calendarProxy cfg.calendarProxy.port
        ++ lib.optional cfg.secondBrainServiceNetwork.routinesProxy cfg.routinesProxy.port;
      secondBrainServiceNever = [
        cfg.proxy.port
        cfg.replayProxy.port
        cfg.githubProxy.port
        cfg.githubProxy.serviceListener.port
        cfg.githubProxy.readListener.port
        cfg.secondBrainSandboxNetwork.sandboxProxy.port
      ] ++ pagePorts
        ++ lib.optional cfg.planningSandbox.enable cfg.planningSandbox.sandboxProxy.port
        ++ lib.optionals cfg.sggSandboxNetwork.enable [
          cfg.sggSandboxNetwork.sandboxProxy.port
          cfg.sggSandboxNetwork.replayProxy.port
        ]
        ++ lib.optional (!cfg.secondBrainServiceNetwork.searchProxy) cfg.searchProxy.port
        ++ lib.optional (!cfg.secondBrainServiceNetwork.mailProxy) cfg.mailProxy.port
        ++ lib.optional (!cfg.secondBrainServiceNetwork.remindersProxy) cfg.remindersProxy.port
        ++ lib.optional (!cfg.secondBrainServiceNetwork.calendarProxy) cfg.calendarProxy.port
        ++ lib.optional (!cfg.secondBrainServiceNetwork.routinesProxy) cfg.routinesProxy.port;
      secondBrainServicePfRules = pkgs.writeText "pi-durable-second-brain-service.pf" (confinement {
        title = "Pi Durable second-brain service network isolation";
        clients = cfg.secondBrainServiceNetwork.allowedClients;
        address = cfg.secondBrainServiceNetwork.listenAddress;
        ports = secondBrainServicePorts;
        inherit (cfg.secondBrainServiceNetwork) ipv6Subnet;
      });
      secondBrainServicePfLoader = [ "${pkgs.bash}/bin/bash" "${./pi-durable-pf.sh}" "/sbin/pfctl" secondBrainServicePfAnchor "${secondBrainServicePfRules}" "/var/run/pi-durable-second-brain-service-pf.token" ];

      # Second-brain's sandbox network, a seventh anchor: its sandbox VM
      # reaches only its own sandbox proxy (package registries only) and the
      # Forgejo proxy on its gateway, and nothing else. Never the model proxy,
      # any capability host proxy, the GitHub proxy or a port forwarder.
      secondBrainSandboxPfAnchor = "com.apple/106.pi-durable-second-brain-sandbox";
      secondBrainSandboxPorts = [ cfg.secondBrainSandboxNetwork.sandboxProxy.port cfg.forgeBroker.port ];
      secondBrainSandboxNever = [
        cfg.modelProxy.port
        cfg.githubProxy.port
        cfg.githubProxy.serviceListener.port
        cfg.githubProxy.readListener.port
      ] ++ capabilityProxyPorts
        ++ pagePorts
        ++ cfg.secondBrainServiceNetwork.portForwarderPorts;
      secondBrainSandboxPfRules = pkgs.writeText "pi-durable-second-brain-sandbox.pf" (confinement {
        title = "Pi Durable second-brain sandbox network isolation";
        clients = cfg.secondBrainSandboxNetwork.allowedClients;
        address = cfg.secondBrainSandboxNetwork.listenAddress;
        ports = secondBrainSandboxPorts;
        inherit (cfg.secondBrainSandboxNetwork) ipv6Subnet;
      });
      secondBrainSandboxPfLoader = [ "${pkgs.bash}/bin/bash" "${./pi-durable-pf.sh}" "/sbin/pfctl" secondBrainSandboxPfAnchor "${secondBrainSandboxPfRules}" "/var/run/pi-durable-second-brain-sandbox-pf.token" ];

      # pf rules do not survive a restart, and nix-darwin does not re-run
      # activation at boot. Retried until the anchor is loaded and checked.
      pfBootDaemon = loader: log: {
        ProgramArguments = [
          "/bin/sh"
          "-c"
          ''
            while [ ! -x "$1" ]; do
              /bin/sleep 1
            done
            exec "$@"
          ''
          "wait-for-nix-store"
        ] ++ loader;
        RunAtLoad = true;
        KeepAlive.SuccessfulExit = false;
        StandardOutPath = log;
        StandardErrorPath = log;
      };

      # The pages' loopback ports: the SGG page's, and the sampler's and
      # planning's (the VM supervisor's port forwarder) when each runs.
      pagePorts = [ cfg.page.port ]
        ++ lib.optional cfg.sampler.enable cfg.sampler.port
        ++ lib.optional cfg.planning.enable cfg.planning.relayPort;

      # Ports already owned by existing host proxies, pages, sandbox proxies
      # and port forwarders; capability host proxies must never collide with
      # any of them or with each other.
      nonCapabilityReservedPorts = [ cfg.proxy.port ]
        ++ pagePorts
        ++ lib.optional cfg.modelProxy.enable cfg.modelProxy.port
        ++ lib.optionals cfg.githubProxy.enable [
          cfg.githubProxy.port
          cfg.githubProxy.serviceListener.port
          cfg.githubProxy.readListener.port
        ]
        ++ lib.optional cfg.replayProxy.enable cfg.replayProxy.port
        ++ lib.optional cfg.forgeBroker.enable cfg.forgeBroker.port
        ++ lib.optionals cfg.planning.enable cfg.planning.workspaceRelayPorts
        ++ lib.optional cfg.planningSandbox.enable cfg.planningSandbox.sandboxProxy.port
        ++ lib.optionals cfg.sggServiceNetwork.enable cfg.sggServiceNetwork.portForwarderPorts
        ++ lib.optionals cfg.sggSandboxNetwork.enable [
          cfg.sggSandboxNetwork.sandboxProxy.port
          cfg.sggSandboxNetwork.replayProxy.port
        ]
        ++ lib.optionals cfg.secondBrainServiceNetwork.enable cfg.secondBrainServiceNetwork.portForwarderPorts
        ++ lib.optional cfg.secondBrainSandboxNetwork.enable cfg.secondBrainSandboxNetwork.sandboxProxy.port;
      otherCapabilityProxyPorts = name:
        lib.optional (name != "searchProxy" && cfg.searchProxy.enable) cfg.searchProxy.port
        ++ lib.optional (name != "mailProxy" && cfg.mailProxy.enable) cfg.mailProxy.port
        ++ lib.optional (name != "remindersProxy" && cfg.remindersProxy.enable) cfg.remindersProxy.port
        ++ lib.optional (name != "calendarProxy" && cfg.calendarProxy.enable) cfg.calendarProxy.port
        ++ lib.optional (name != "routinesProxy" && cfg.routinesProxy.enable) cfg.routinesProxy.port;
      otherCapabilityConfigFiles = name:
        lib.optional (name != "searchProxy" && cfg.searchProxy.enable) cfg.searchProxy.configFile
        ++ lib.optional (name != "mailProxy" && cfg.mailProxy.enable) cfg.mailProxy.configFile
        ++ lib.optional (name != "remindersProxy" && cfg.remindersProxy.enable) cfg.remindersProxy.configFile
        ++ lib.optional (name != "calendarProxy" && cfg.calendarProxy.enable) cfg.calendarProxy.configFile
        ++ lib.optional (name != "routinesProxy" && cfg.routinesProxy.enable) cfg.routinesProxy.configFile;

      # Every active internal VM network's addresses, for cross-network
      # uniqueness assertions.
      otherVmNetworks = name:
        lib.filter (n: n.name != name && n.on) [
          { name = "proxy"; on = cfg.enable && cfg.proxy.listenAddress != null; inherit (cfg.proxy) listenAddress allowedClients ipv6Subnet; }
          { name = "planning"; on = cfg.enable && cfg.planning.enable; inherit (cfg.planning) listenAddress allowedClients ipv6Subnet; }
          { name = "planningSandbox"; on = cfg.enable && cfg.planningSandbox.enable; inherit (cfg.planningSandbox) listenAddress allowedClients ipv6Subnet; }
          { name = "sggServiceNetwork"; on = cfg.enable && cfg.sggServiceNetwork.enable; inherit (cfg.sggServiceNetwork) listenAddress allowedClients ipv6Subnet; }
          { name = "sggSandboxNetwork"; on = cfg.enable && cfg.sggSandboxNetwork.enable; inherit (cfg.sggSandboxNetwork) listenAddress allowedClients ipv6Subnet; }
          { name = "secondBrainServiceNetwork"; on = cfg.enable && cfg.secondBrainServiceNetwork.enable; inherit (cfg.secondBrainServiceNetwork) listenAddress allowedClients ipv6Subnet; }
          { name = "secondBrainSandboxNetwork"; on = cfg.enable && cfg.secondBrainSandboxNetwork.enable; inherit (cfg.secondBrainSandboxNetwork) listenAddress allowedClients ipv6Subnet; }
        ];
      networkCollidesWith = net: others:
        (net.listenAddress != null && lib.elem net.listenAddress (map (o: o.listenAddress) others))
        || lib.any (client: lib.elem client (lib.concatMap (o: o.allowedClients) others)) net.allowedClients
        || (net.ipv6Subnet != null && lib.elem net.ipv6Subnet (map (o: o.ipv6Subnet) others));

      # The VM networks' anchors (durable-pi-workspace#418): one per network
      # that is named, the sandbox's with the sandbox proxy, the planning
      # service network's with `planning`, planning's sandbox network's
      # with `planningSandbox`, SGG's service and sandbox networks' with
      # `sggServiceNetwork` and `sggSandboxNetwork`, and second-brain's service
      # and sandbox networks' with `secondBrainServiceNetwork` and
      # `secondBrainSandboxNetwork`. Each keeps an idle, detached VM
      # attached, so the network's vmnet bridge (and gateway) stays up from
      # before anything else uses it and its unit is never given to another
      # network. The agent only starts the VM when it isn't running and
      # watches it; it never stops it (pi-durable-net-anchor.sh).
      anchored = lib.filter (n: n.on && n.network != null) [
        { on = cfg.enable; inherit (cfg.proxy) network listenAddress; }
        { on = cfg.enable && cfg.planning.enable; inherit (cfg.planning) network listenAddress; }
        { on = cfg.enable && cfg.planningSandbox.enable; inherit (cfg.planningSandbox) network listenAddress; }
        { on = cfg.enable && cfg.sggServiceNetwork.enable; inherit (cfg.sggServiceNetwork) network listenAddress; }
        { on = cfg.enable && cfg.sggSandboxNetwork.enable; inherit (cfg.sggSandboxNetwork) network listenAddress; }
        { on = cfg.enable && cfg.secondBrainServiceNetwork.enable; inherit (cfg.secondBrainServiceNetwork) network listenAddress; }
        { on = cfg.enable && cfg.secondBrainSandboxNetwork.enable; inherit (cfg.secondBrainSandboxNetwork) network listenAddress; }
      ];
      netAnchorNetworks = map (n: n.network) anchored;
      netAnchorGateways = map (n: n.listenAddress) anchored;
      netAnchorAgent = network: "pi-durable-net-anchor-${network}";
      # Each network with its gateway and the gateways of the networks whose
      # anchors come before it, in this fixed order: the sandbox's, the
      # planning network's, planning's sandbox network's, SGG's service
      # network's, SGG's sandbox network's, second-brain's service network's,
      # then second-brain's sandbox network's (the order the networks were
      # made in, so a running Studio's existing anchors keep their arguments
      # and the new ones come after them). An anchor that
      # has to start a VM waits for every earlier gateway first, so two
      # networks' first attaches never happen at the same moment (never
      # probed; at boot every agent would otherwise start together).
      netAnchors = lib.imap0
        (i: network: {
          inherit network;
          gateway = builtins.elemAt netAnchorGateways i;
          earlier = lib.take i netAnchorGateways;
        })
        netAnchorNetworks;
      # A network name `container network create` accepts and a launchd label
      # and file name can carry: lowercase, digits and inner hyphens.
      isNetworkName = s: builtins.match "[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?" s != null;
      # An image reference: name, optional tag or digest; no space or anything
      # a shell or launchd could read as another argument.
      isImageRef = s: builtins.match "[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(@sha256:[0-9a-f]{64})?" s != null;
      netAnchorRunbook = "Check every network before starting any VM: `container list` shows a net-anchor-<network> VM running for each, and each gateway (${lib.concatStringsSep ", " (map toString netAnchorGateways)}) appears on a host bridge in `ifconfig`. Never `launchctl kickstart` a com.apple.container.container-network-vmnet.* helper: that takes the bridge down and can hang `container exec` everywhere. Recovery: durable-pi-workspace workspaces/proxies/OPERATIONS.md §9. Logs: /tmp/pi-durable-net-anchor-<network>.log and .error.log.";
      netAnchorRules = [
        {
          alert = "PiDurableNetAnchorRestarted";
          # Anchor VMs started this boot (an agent that adopts a running VM
          # counts nothing); the first is the boot's, or the first activation's.
          # It fires for an hour after each later start, so one notifies once
          # and resolves, and a loop keeps it firing. A later start means the
          # previous VM had ended, so the bridge really went down.
          expr = "pi_durable_net_anchor_runs_since_boot > 1 and (time() - pi_durable_net_anchor_last_run_timestamp_seconds) < 3600";
          labels = { severity = "warning"; };
          annotations = {
            summary = "VM network {{ $labels.network }}'s bridge went down: its anchor VM ended and a new one was started";
            description = "The anchor VM that holds VM network {{ $labels.network }}'s bridge up ended, and its agent started a new one ({{ $value }} anchor VMs started since boot), so the bridge and its gateway were down in between. The VM networks may collide until each is checked: one network's bridge can take another's gateway, cutting its VMs off from the proxies and brokers. ${netAnchorRunbook}";
          };
        }
        {
          alert = "PiDurableNetAnchorDown";
          # Not attached (or waiting for an earlier network's gateway), no
          # check written for 5 minutes (a hung agent, or a file left from
          # before a reboot: the agent writes every poll and every wait, and
          # up 0 before its first `container` call), or no metrics at all for
          # a configured network.
          expr = lib.concatStringsSep " or " ([
            "pi_durable_net_anchor_up == 0"
            "(time() - pi_durable_net_anchor_last_check_timestamp_seconds) > 300"
          ] ++ map (network: ''absent(pi_durable_net_anchor_up{network="${network}"})'') netAnchorNetworks);
          "for" = "5m";
          labels = { severity = "critical"; };
          annotations = {
            summary = "VM network {{ $labels.network }}'s anchor VM isn't running, or its agent has stopped checking: its bridge may be down";
            description = "For 5 minutes no anchor VM has been seen holding VM network {{ $labels.network }}'s bridge up: the anchor isn't running, is waiting for an earlier network's gateway, its agent has stopped writing its checks (hung, or gone since a reboot), or it has never reported. So the bridge and its gateway may be down or held only by whatever VM is on the network. The VM networks may collide until each is checked: the next network to come up can take this one's bridge unit, and with it a gateway. ${netAnchorRunbook}";
          };
        }
        {
          alert = "PiDurableNetAnchorGatewayMissing";
          # The anchor VM is attached, yet its network's gateway is on no host
          # interface. The agent never deletes or restarts anything for it.
          expr = "pi_durable_net_anchor_up == 1 and pi_durable_net_anchor_gateway_present == 0";
          "for" = "3m";
          labels = { severity = "critical"; };
          annotations = {
            summary = "VM network {{ $labels.network }} has no gateway on the host, though its anchor VM is attached";
            description = "For 3 minutes VM network {{ $labels.network }}'s anchor VM has been running and attached, but the network's gateway is on no host interface, so its VMs can't reach the proxies and brokers and nothing new starts on it. This is the bridge collision (another network's bridge took this one's unit) or a killed InternetSharing. It needs a person: follow the recovery in durable-pi-workspace workspaces/proxies/OPERATIONS.md §9 (nothing restarts it automatically). The VM networks may collide until each is checked. ${netAnchorRunbook}";
          };
        }
      ];

      # The overnight SGG Manta synthesis: one run a night, so a failure
      # stays until the next night's run succeeds.
      sggMantaSynthesisRules = [
        {
          alert = "SggMantaSynthesisFailed";
          expr = "sgg_manta_synthesis_success == 0";
          labels = { severity = "warning"; };
          annotations = {
            summary = "The overnight SGG Manta synthesis failed";
            description = "The last overnight run of the SGG Manta synthesis failed, so no draft of the day's handwritten notes reached the sgg vault. Look at /tmp/pi-durable-sgg-manta-synthesis.error.log, then run `node ~/.local/share/pi-durable/sgg-deployment/dist/workspaces/sgg/src/manta-synthesis/main.js run` with the agent's arguments by hand.";
          };
        }
        {
          alert = "SggMantaSynthesisOverdue";
          # Nightly: 36 hours is one missed night plus slack.
          expr = "time() - sgg_manta_synthesis_last_success_timestamp_seconds > ${toString (36 * 3600)}";
          "for" = "15m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "No successful overnight SGG Manta synthesis in over 36 hours";
            description = "The last successful SGG Manta synthesis is {{ $value | humanizeDuration }} old (scheduled nightly at ${toString cfg.sggMantaSynthesis.hour}:${lib.fixedWidthNumber 2 cfg.sggMantaSynthesis.minute}). Look at /tmp/pi-durable-sgg-manta-synthesis.error.log and `launchctl print gui/$(id -u)/org.nixos.pi-durable-sgg-manta-synthesis`.";
          };
        }
      ];

      # The overnight second-brain Manta synthesis: one run a night, so a
      # failure stays until the next night's run succeeds.
      secondBrainMantaSynthesisRules = [
        {
          alert = "SecondBrainMantaSynthesisFailed";
          expr = "second_brain_manta_synthesis_success == 0";
          labels = { severity = "warning"; };
          annotations = {
            summary = "The overnight second-brain Manta synthesis failed";
            description = "The last overnight run of the second-brain Manta synthesis failed, so no draft of the day's personal handwritten notes reached ~/second-brain. Look at /tmp/pi-durable-second-brain-manta-synthesis.error.log, then run `node ~/.local/share/pi-durable/sgg-deployment/dist/workspaces/second-brain/src/manta-synthesis/main.js run` with the agent's arguments by hand.";
          };
        }
        {
          alert = "SecondBrainMantaSynthesisOverdue";
          # Nightly: 36 hours is one missed night plus slack.
          expr = "time() - second_brain_manta_synthesis_last_success_timestamp_seconds > ${toString (36 * 3600)}";
          "for" = "15m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "No successful overnight second-brain Manta synthesis in over 36 hours";
            description = "The last successful second-brain Manta synthesis is {{ $value | humanizeDuration }} old (scheduled nightly at ${toString cfg.secondBrainMantaSynthesis.hour}:${lib.fixedWidthNumber 2 cfg.secondBrainMantaSynthesis.minute}). Look at /tmp/pi-durable-second-brain-manta-synthesis.error.log and `launchctl print gui/$(id -u)/org.nixos.pi-durable-second-brain-manta-synthesis`.";
          };
        }
      ];

      # The SGG Rex Agent Tabs reconciler: a pass every intervalSeconds, so
      # a failure or a stall shows within minutes.
      sggAgentTabsRules = [
        {
          alert = "SggAgentTabsFailed";
          expr = "sgg_agent_tabs_success == 0";
          "for" = "10m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "The SGG Agent Tabs reconciler is failing";
            description = "For 10 minutes the SGG Agent Tabs reconciler's passes have failed, so Meeting Prep, teammate PR pre-review, returned Manta markup and Morning Brief tabs in the `${lib.replaceStrings [ "{{" ] [ ''{{ "{{" }}'' ] cfg.sggAgentTabs.sessionLabel}` Rex session on sgg-rex are not being opened or resumed. Look at /tmp/pi-durable-sgg-agent-tabs.error.log, then run `sgg-agent-tabs doctor` (sgg-rex reachable, agent-config.json parsed, manta-review reachable, SGG prep healthy).";
          };
        }
        {
          alert = "SggAgentTabsOverdue";
          # 15 minutes is at least three missed passes (default interval 120 s).
          expr = "time() - sgg_agent_tabs_last_success_timestamp_seconds > 900";
          "for" = "10m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "No successful SGG Agent Tabs reconcile in over 15 minutes";
            description = "The last successful SGG Agent Tabs reconcile is {{ $value | humanizeDuration }} old (scheduled every ${toString cfg.sggAgentTabs.intervalSeconds} s). Check the agent is loaded and running with `launchctl print gui/$(id -u)/org.nixos.pi-durable-sgg-agent-tabs`, then look at /tmp/pi-durable-sgg-agent-tabs.error.log and run `sgg-agent-tabs doctor`.";
          };
        }
      ];

      # Routine Runner's vault sync: a pass every intervalSeconds, so a
      # failure or a stall shows within the hour.
      routinesSyncRunbook = "Look at /tmp/pi-durable-routines-sync.error.log; the exact command is in /etc/pi-durable-routines-sync/run.sh, and running /usr/local/libexec/pi-durable-routines-sync/launcher runs one pass by hand through the launcher that holds the Full Disk Access grant (re-grant it if the pass hangs or reports Operation not permitted on iCloud Drive).";
      routinesSyncRules = [
        {
          alert = "RoutinesSyncFailed";
          expr = "routines_sync_success == 0";
          "for" = "30m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Routine Runner's vault sync is failing";
            description = "For 30 minutes the Routines sync has failed, so ~/second-brain/routines/ no longer matches Routine Runner's iCloud Drive container. ${routinesSyncRunbook}";
          };
        }
        {
          alert = "RoutinesSyncOverdue";
          # Three missed passes, or none ever recorded (a first pass hung on TCC).
          expr = "time() - routines_sync_last_run_timestamp_seconds > ${toString (3 * cfg.routinesSync.intervalSeconds)} or absent(routines_sync_last_run_timestamp_seconds)";
          "for" = "15m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "No Routine Runner vault sync pass in over ${toString (3 * cfg.routinesSync.intervalSeconds)} s";
            description = "The last Routines sync pass is {{ $value | humanizeDuration }} old (scheduled every ${toString cfg.routinesSync.intervalSeconds} s). ${routinesSyncRunbook}";
          };
        }
      ];

      # The VM supervisor (proxies runbook §11): its metrics, one file per
      # workspace, and the alerts on them. It reconciles every 5 minutes and
      # checks each VM's health every 30 s, restarting it after 3 failures.
      supervisorRunbook = "`node ~/.local/share/pi-durable/sgg-deployment/dist/workspaces/proxies/src/vm-supervisor-main.js status` shows each workspace's definition, its VMs and the newest event of each kind; events are in ~/.local/state/pi-durable/supervisor/events.jsonl, logs in /tmp/pi-durable-supervisor.log and .error.log. Runbook: durable-pi-workspace workspaces/proxies/OPERATIONS.md §11.";
      supervisorRules = [
        {
          alert = "PiDurableWorkspaceVmDown";
          expr = "pi_durable_vm_supervisor_vm_up == 0";
          "for" = "5m";
          labels = { severity = "critical"; };
          annotations = {
            summary = "Workspace {{ $labels.workspace }}'s VM {{ $labels.vm }} is down";
            description = "For 5 minutes VM {{ $labels.vm }} of workspace {{ $labels.workspace }} has not answered its health check (its page socket's /metrics), so its service and page are down. The VM supervisor restarts a VM after 3 failed checks and backs off between restarts, so it has not come back by itself: look at why it fails before restarting anything by hand. ${supervisorRunbook}";
          };
        }
        {
          alert = "PiDurableWorkspaceReconcileFailed";
          # Reconciles run every 5 minutes, so 10 is at least two more
          # failing after the first: one the next fixes never notifies.
          expr = "pi_durable_vm_supervisor_reconcile_ok == 0";
          "for" = "10m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "The VM supervisor can't bring workspace {{ $labels.workspace }} to its definition";
            description = "For 10 minutes the VM supervisor's reconciles of workspace {{ $labels.workspace }} have failed: its definition was refused or couldn't be read, the VM list couldn't be read, or a VM couldn't be built, started or replaced. VMs already running are left running; nothing in the definition since then is applied. The events (definition-refused, vm-reconcile-failed, removal-unconfirmed) name the cause. ${supervisorRunbook}";
          };
        }
        {
          alert = "PiDurableVmSupervisorSilent";
          # Every 5 minutes a reconcile ends and stamps the time (0 until the
          # first); one stopped early (a refused definition, an unreadable VM
          # list) doesn't stamp it. Over 15 minutes is three missed, held 10
          # more, since an image build may hold one reconcile up to 30
          # minutes. Not `absent`: until supervisor.json exists (between
          # update-system and commissioning) there is no file, and that is
          # expected; its files persist, so a supervisor gone after a reboot
          # goes stale here.
          expr = "(time() - pi_durable_vm_supervisor_last_reconcile_timestamp_seconds) > 900";
          "for" = "10m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "The VM supervisor hasn't finished a reconcile of workspace {{ $labels.workspace }} for over 15 minutes";
            description = "The VM supervisor reconciles each workspace every 5 minutes, and none of workspace {{ $labels.workspace }}'s has finished for over 15 minutes: the VM supervisor isn't running (no supervisor.json, another one holding the lock, or a crash), is stuck (an image build can hold it up to 30 minutes), or every reconcile stops early (a refused definition or an unreadable VM list, which also raises PiDurableWorkspaceReconcileFailed). Its VMs keep running, but nothing checks, restarts or renews their grants (a grant lasts 24 hours). A workspace dropped from supervisor.json leaves its file behind: remove pi-durable-supervisor-<workspace>.prom from the metrics directory. ${supervisorRunbook}";
          };
        }
        {
          alert = "PiDurableWorkspaceHeld";
          # Kept as PiDurableWorkspaceHeld (durable-pi-workspace's vault names
          # it). Set by a failed update. Since durable-pi-workspace#568 the
          # next commit on main that the auto-deployer applies and that passes
          # its post-deploy check clears it by itself (the failed commit is
          # never applied again), and `release` still clears it by hand; 5
          # minutes only lets a release just made land in the next
          # reconcile's file.
          expr = "pi_durable_vm_supervisor_updates_halted == 1";
          "for" = "5m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Workspace {{ $labels.workspace }}'s updates are halted after a failed update";
            description = "A build applied to workspace {{ $labels.workspace }} failed its post-deploy check or its VM couldn't be started, so the VM supervisor rolled it back and halted the workspace's updates. The commit that failed is never applied again. The halt ends when the auto-deployer applies the next commit on main and it passes its post-deploy check, or by hand with `vm-supervisor-main.js release {{ $labels.workspace }}`; until then a hand apply is refused. Its grants are still renewed and its health watched. `status` gives why and since when, and the events (post-deploy-check-failed, rolled-back, updates-halted, updates-resumed) name the builds. If PiDurableWorkspaceUpdatesHaltedWorst fires too, no build was brought to pass. ${supervisorRunbook}";
          };
        }
        {
          alert = "PiDurableWorkspaceUpdatesHaltedWorst";
          # The worst state: updates halted with no build that passed (no
          # last good build, or its rollback failed the post-deploy check
          # too). The VM is left as it is, so the page may or may not still
          # answer.
          expr = "pi_durable_vm_supervisor_updates_halted_worst == 1";
          "for" = "5m";
          labels = { severity = "critical"; };
          annotations = {
            summary = "Workspace {{ $labels.workspace }}'s updates are halted with no build that passes";
            description = "An update of workspace {{ $labels.workspace }} failed and there was no last good build to roll back to, or the rollback failed its post-deploy check too. The workspace's updates are halted in the worst state with its VM left as it is, not stopped: it may still serve its page, or nothing. Nothing is retried until someone looks: `status` gives why, the events (post-deploy-check-failed, updates-halted with worst) the builds. Fix the cause, then `vm-supervisor-main.js release {{ $labels.workspace }}` and apply a build that passes. ${supervisorRunbook}";
          };
        }
        {
          alert = "PiDurableWorkspaceDiskHigh";
          # used / budget, only where the budget is above 0 (0: no definition
          # read yet). Used is -1 when not measured, which never exceeds 0.8.
          # Measured every 5-minute reconcile; nothing is ever deleted.
          expr = "pi_durable_vm_supervisor_disk_used_bytes / (pi_durable_vm_supervisor_disk_budget_bytes > 0) > 0.8";
          "for" = "15m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Workspace {{ $labels.workspace }}'s volumes use {{ $value | humanizePercentage }} of its disk budget";
            description = "For 15 minutes the volumes of workspace {{ $labels.workspace }} have used over 80% of its definition's disk_budget_bytes, measured on the host with du. Nothing enforces the budget and the VM supervisor deletes nothing. `status` lists each volume's use and any unclaimed pi-{{ $labels.workspace }}-… volumes (pi_durable_vm_supervisor_unclaimed_volumes counts them), which no VM uses and may be removed by hand once checked. Otherwise trim the service's records or raise the budget in the definition. ${supervisorRunbook}";
          };
        }
        {
          alert = "PiDurableWorkspaceExportFailing";
          # 0 only after a failed export (1 success, -1 none yet). A failure
          # is retried no sooner than an hour later, so 2 hours is at least
          # one retry failing too. A workspace with no `export` writes none
          # of the export metrics, and absence is never alerted.
          expr = "pi_durable_vm_supervisor_last_export_ok == 0";
          "for" = "2h";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Workspace {{ $labels.workspace }}'s record export has been failing for over 2 hours";
            description = "The VM supervisor's last record export of workspace {{ $labels.workspace }} failed, and the hourly retries since have not succeeded for 2 hours. The records exist only on the VM's volume, which is in no backup, until an export succeeds; the last good copy is still in exports/{{ $labels.workspace }}/current. The export-failed event's why, and `status`'s export_failure, give the cause (the VM unhealthy, its export socket missing, a post-deploy check in progress, a bound passed, nothing exported). Run one by hand with `vm-supervisor-main.js export {{ $labels.workspace }}` once fixed. Runbook §11.6. ${supervisorRunbook}";
          };
        }
        {
          alert = "PiDurableWorkspaceExportStale";
          # The last successful export's start, 0 until there has been one
          # (`> 0` drops that, so a workspace that never exported is not
          # stale here). Exports run daily by default; 50 hours is two missed
          # with room. Missing entirely for a workspace without `export`.
          # Not alerted: no export yet a day after the workspace's VM came
          # up. Nothing in the metrics says when that was (the VM's start
          # isn't written), so a rule would be a guess; `status` shows it.
          expr = "(time() - (pi_durable_vm_supervisor_last_export_timestamp_seconds > 0)) > 180000";
          "for" = "10m";
          labels = { severity = "warning"; };
          annotations = {
            summary = "Workspace {{ $labels.workspace }}'s last successful record export is {{ $value | humanizeDuration }} old";
            description = "No record export of workspace {{ $labels.workspace }} has succeeded for over 50 hours, though exports run every day by default (the definition's export.every_hours). Either they fail (PiDurableWorkspaceExportFailing fires too after 2 hours) or none is being attempted: the VM supervisor isn't reconciling (PiDurableVmSupervisorSilent), the VM isn't healthy, or a post-deploy check is recorded. Until one succeeds the newest records exist only on the VM's volume, which is in no backup. Runbook §11.6. ${supervisorRunbook}";
          };
        }
      ];

      # No secret: only what finds node, git, claude, hermes, pi-bots (the
      # system profile's, installed only while services.pi-bots is enabled;
      # notify.pi_bots in sgg.json and sampler.json names it) and container
      # (Apple's installer puts it in /usr/local/bin).
      agentEnvironment = {
        HOME = home;
        PATH = lib.concatStringsSep ":" [
          "${home}/.local/bin"
          "/run/current-system/sw/bin"
          "${config.homebrew.prefix}/bin"
          "/usr/local/bin"
          "/usr/bin"
          "/bin"
          "/usr/sbin"
          "/sbin"
        ];
      };

      # Tailscale Serve route through the guard, which refuses a port that
      # already serves anything else.
      pageRoute = what: httpsPort: port: ''
        # === pi-durable ${what} via Tailscale Serve ===
        if ! ${pkgs.coreutils}/bin/timeout --foreground 30s \
          /bin/bash ${./pi-durable-page-route.sh} \
            ${config.services.tailscale.package}/bin/tailscale ${pkgs.jq}/bin/jq \
            ${toString httpsPort} http://127.0.0.1:${toString port}; then
          echo "Failed to route the Pi Durable ${what} through Tailscale Serve on port ${toString httpsPort}" >&2
          exit 1
        fi
      '';
    in
    {
      options.services.pi-durable = {
        netAnchor = {
          image = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "pi-durable-planning-agent:30bade4";
            description = ''
              Image every VM network's anchor runs (`sleep infinity`). It must
              already be in the local `container` image store: the anchor never
              builds one, and a missing image fails its start, so the network's
              bridge stays down. A change does not replace a running anchor
              VM: it takes effect only once that VM is gone (removed by hand
              with `container delete --force net-anchor-<network>`, which takes
              the network's bridge down, or a restart of the host). Required
              while any anchor runs (`proxy.network` with `enable`,
              `planning.network` with `planning.enable`).
            '';
          };
          metricsDir = lib.mkOption {
            type = lib.types.strMatching "/[^[:space:]]+";
            default = "/Users/${config.system.primaryUser}/.local/state/pi-durable-net-anchors/metrics";
            description = "Directory each anchor writes net-anchor-<network>.prom into for node_exporter's textfile collector.";
          };
          recoverySudo.enable = lib.mkEnableOption ''
            one passwordless sudoers rule for the primary user: exactly
            `/usr/bin/killall InternetSharing` as root, the VM networks'
            recovery when two collide or a network helper cannot create its
            network (durable-pi-workspace's proxies runbook §9). Anything that
            runs as that user can then drop every VM network. Inert unless
            `enable` is set'';
        };

        enable = lib.mkEnableOption ''
          the Pi Durable SGG pre-review agent. It starts paused and
          uncommissioned; see the application's OPERATIONS.md before enabling'';

        hostAgent = lib.mkOption {
          type = lib.types.bool;
          default = true;
          description = ''
            Whether the host runs the SGG service's launchd agent
            (`org.nixos.pi-durable-sgg`). False (SGG's cut-over,
            durable-pi-workspace#555) removes that agent and takes the model
            proxy's and the write proxy's ports out of the sandbox network's
            pf anchor; with `enable`, the page's Serve route on
            `page.tailscaleHttpsPort` and the `SGG pre-review` content probe
            stay, since the VM supervisor's port forwarder serves SGG's
            service VM on the same loopback `page.port`. The host proxies,
            the sandbox proxy and its anchor stay.
          '';
        };

        page = {
          port = lib.mkOption {
            type = lib.types.port;
            default = 8790;
            description = "Loopback port of the standing page. Must equal `page.port` in the service's config.";
          };
          tailscaleHttpsPort = lib.mkOption {
            type = lib.types.nullOr lib.types.port;
            default = null;
            description = ''
              Tailnet-only HTTPS port that Tailscale Serve forwards to the
              page. Null: no route. Activation refuses a port that already
              serves another route.
            '';
          };
        };

        proxy = {
          network = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "pi-durable-sgg";
            description = ''
              Name of the sandbox's internal container network, whose gateway
              is `listenAddress`. Set: an agent keeps an idle, detached anchor
              VM (`net-anchor-<network>`, `netAnchor.image`) attached to it, so
              its bridge never goes down. Requires `listenAddress`; the agent
              runs only with `enable`. Null: no agent. The VM outlives its
              agent, so unsetting this leaves it running; `container delete
              --force net-anchor-<network>` removes it and takes the network's
              bridge down.
            '';
          };
          listenAddress = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              Gateway IPv4 address of the sandbox's internal container
              network, where tinyproxy listens. Null: no proxy, so the VM has
              no egress.
            '';
          };
          port = lib.mkOption {
            type = lib.types.port;
            default = 8888;
            description = "tinyproxy port; the service's `sandbox.proxy` is http://<listenAddress>:<port>.";
          };
          allowedClients = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            default = [ ];
            description = ''
              Addresses or CIDR ranges allowed to use the proxy: the internal
              network's subnet. pf refuses them everything else.
            '';
          };
          ipv6Subnet = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              The internal network's IPv6 prefix (`container network inspect`:
              `ipv6Subnet`). The proxy does not listen on it; pf refuses it
              everything. Required with `listenAddress`.
            '';
          };
          allowedDomains = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            # The application contract's allowlist (`sggAllowedDomains`,
            # above; SGG's sandbox network's sandbox proxy takes it too).
            default = sggAllowedDomains;
            description = "Exact lowercase hostnames the VM may reach through the proxy; every other destination is refused.";
          };
        };

        modelProxy = {
          enable = lib.mkEnableOption ''
            the model-provider proxy: the sandbox's VMs reach Claude and Jev
            through it with a per-case placeholder, and it alone reads the real
            credentials. It binds every address in model-proxy.json's
            `listen`: the sandbox network's gateway (`proxy.listenAddress`),
            so it requires the sandbox proxy, and with `planning.modelProxy`
            the planning service network's too. pf decides which network
            reaches it. It exits 1 until ~/.config/pi-durable/model-proxy.json
            exists; see the application's workspaces/proxies/OPERATIONS.md
            before enabling'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8892;
            description = ''
              Port the model proxy listens on at each gateway, which the
              sandbox anchor passes besides tinyproxy's (and the planning
              anchor with `planning.modelProxy`). Must equal each `listen`
              entry's port in model-proxy.json.
            '';
          };
        };

        githubProxy = {
          enable = lib.mkEnableOption ''
            the GitHub write proxy: the workspaces' services write to GitHub
            only through it, on a Unix socket in its state directory, and it
            alone reads the agents' GitHub tokens and signing keys. Case VMs
            push and request commit signatures through its listener on the
            sandbox network's gateway (`proxy.listenAddress`, at `port`), so it
            requires the sandbox proxy. It exits 1 until
            ~/.config/pi-durable/github-proxy.json exists; see the application's
            workspaces/proxies/OPERATIONS.md §7 before enabling'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8893;
            description = ''
              Port the write proxy's push and signing listener uses at
              `proxy.listenAddress`, which pf passes the network to besides
              tinyproxy's and the model proxy's. Must equal `push.listen.port`
              in github-proxy.json (the application's
              workspaces/proxies/OPERATIONS.md §7). Without that `push` block
              the proxy opens no port, and pf passing it reaches nothing.
            '';
          };
          serviceListener.port = lib.mkOption {
            type = lib.types.port;
            default = 8899;
            description = ''
              Port of the GitHub proxy's service listener (the grant, API and
              read routes, durable-pi-workspace#555) on SGG's service network's
              gateway, which only that network's pf anchor passes. Must equal
              `service.listen.port` in github-proxy.json (its default, 8899).
              Without that `service` block the proxy opens no such port.
            '';
          };
          readListener.port = lib.mkOption {
            type = lib.types.port;
            default = 8900;
            description = ''
              Port of the GitHub proxy's read listener on SGG's sandbox
              network's gateway, the upstream SGG's sandbox proxy forwards the
              read hostname to. No pf anchor passes it: only the sandbox proxy,
              on this host, connects. Must equal `service.read.tls.listen.port`
              in github-proxy.json (its default, 8900).
            '';
          };
        };

        replayProxy = {
          enable = lib.mkEnableOption ''
            the replay proxy: a second tinyproxy on the sandbox network's
            gateway (`proxy.listenAddress`) for the evaluation's replay VMs,
            whose allowlist omits GitHub so a replay's GitHub context comes
            only from its case's bundle. It requires the sandbox proxy, and
            its port must equal `sandbox.proxy`'s in
            ~/.config/pi-durable/replay.json'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8889;
            description = ''
              Port the replay proxy listens on at `proxy.listenAddress`, which
              pf passes the network to besides the other proxies'. The replay
              config's `sandbox.proxy` is http://<listenAddress>:<port>.
            '';
          };
          allowedDomains = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            # The sandbox allowlist's package hosts. No GitHub host may ever be
            # added: a replay's GitHub context comes only from its case's
            # bundle, and an assertion refuses one.
            default = [
              "registry.npmjs.org"
              "pypi.org"
              "files.pythonhosted.org"
            ];
            description = "Exact lowercase hostnames a replay VM may reach through the replay proxy, never a GitHub host; every other destination is refused.";
          };
        };

        forgeBroker = {
          enable = lib.mkEnableOption ''
            the forge broker: agent and service VMs fetch from and push to
            Forgejo only through it, with a grant's placeholder, and it alone
            reads the machine accounts' tokens and signing keys. It listens on
            the sandbox network's gateway (`proxy.listenAddress`) and, with
            `planning`, on the planning service network's, so it requires the
            sandbox proxy. It exits 1 until ~/.config/pi-durable/forge-broker.json
            exists; see the application's workspaces/proxies/OPERATIONS.md §8
            before enabling'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8894;
            description = ''
              Port the forge broker listens on at each gateway, which both
              networks' pf anchors pass their clients to. Must equal
              `listen.port` in forge-broker.json.
            '';
          };
        };

        searchProxy = {
          enable = lib.mkEnableOption ''
            the Search proxy (durable-pi-workspace#496): the host proxy in
            front of web search and page fetches. Service VMs reach it on their
            service network's gateway with a workspace service grant, and it
            alone reads the search capability provider's API key. It binds every
            gateway listed in `configFile` at `port`; pf decides which service
            network reaches it. Runs on Nix's Node (sharing its application
            firewall exception). Exits 1 until `configFile` exists'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8901;
            description = ''
              Port the Search proxy listens on at each configured service
              network gateway. Must equal `listen.port` in `configFile` (its
              default, 8901).
            '';
          };
          configFile = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.config/pi-durable/search-proxy.json";
            description = ''
              Absolute normalized path to the Search proxy's JSON configuration
              file (passed to `search-main.js run --config`).
            '';
          };
        };

        mailProxy = {
          enable = lib.mkEnableOption ''
            the Mail proxy (durable-pi-workspace#495, #555): the host proxy in
            front of the mail capability provider (IMAP read + draft creation,
            never send, delete or move). Service VMs reach it on their service
            network's gateway with a workspace service grant, and it alone
            reads the app-specific passwords. It binds every gateway listed in
            `configFile` at `port`; pf decides which service network reaches
            it. Runs on Nix's Node (sharing its application firewall
            exception). Exits 1 until `configFile` exists'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8902;
            description = ''
              Port the Mail proxy listens on at each configured service network
              gateway. Must equal `listen.port` in `configFile` (default 8902).
            '';
          };
          configFile = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.config/pi-durable/mail-proxy.json";
            description = ''
              Absolute normalized path to the Mail proxy's JSON configuration
              file (passed to `mail-main.js serve --config`).
            '';
          };
        };

        remindersProxy = {
          enable = lib.mkEnableOption ''
            the Reminders proxy (durable-pi-workspace#495, #555): the host
            proxy in front of the reminders capability provider, run directly
            from its signed Swift binary (never via a wrapper, so macOS TCC
            keeps EventKit permission bound to that exact binary path). It
            binds every gateway listed in `configFile` at `port`; pf decides
            which service network reaches it. Exits 2 until `configFile`
            exists and exits until Reminders access is granted'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8903;
            description = ''
              Port the Reminders proxy listens on at each configured service
              network gateway. Must equal `listen.port` in `configFile`
              (default 8903).
            '';
          };
          binary = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/bin/reminders-proxy";
            description = ''
              Fixed absolute normalized path to the signed `reminders-proxy`
              binary. Launchd executes this path directly and activation adds a
              macOS application firewall exception for it.
            '';
          };
          configFile = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.config/pi-durable/reminders-proxy.json";
            description = ''
              Absolute normalized path to the Reminders proxy's JSON
              configuration file (passed to `reminders-proxy serve --config`).
            '';
          };
        };

        calendarProxy = {
          enable = lib.mkEnableOption ''
            the Calendar proxy (durable-pi-workspace#495, #555): the host proxy
            in front of the calendar capability provider, run directly from its
            signed Swift binary (never via a wrapper, so macOS TCC keeps
            EventKit permission bound to that exact binary path). It binds
            every gateway listed in `configFile` at `port`; pf decides which
            service network reaches it. Exits 2 until `configFile` exists and
            exits until Calendar access is granted'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8904;
            description = ''
              Port the Calendar proxy listens on at each configured service
              network gateway. Must equal `listen.port` in `configFile`
              (default 8904).
            '';
          };
          binary = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/bin/calendar-proxy";
            description = ''
              Fixed absolute normalized path to the signed `calendar-proxy`
              binary. Launchd executes this path directly and activation adds a
              macOS application firewall exception for it.
            '';
          };
          configFile = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.config/pi-durable/calendar-proxy.json";
            description = ''
              Absolute normalized path to the Calendar proxy's JSON
              configuration file (passed to `calendar-proxy serve --config`).
            '';
          };
        };

        routinesProxy = {
          enable = lib.mkEnableOption ''
            the Routines proxy (durable-pi-workspace vault
            2026-12-20-routine-runner-app-and-second-brain-sync-plan.md): the
            host MCP capability proxy in front of Routine Runner's iCloud Drive
            container (list, read and edit routines, list runs). Service VMs
            reach it on their service network's gateway with a workspace
            service grant; no secret of its own. It binds every gateway listed
            in `configFile` at `port`; pf decides which service network reaches
            it. Runs on Nix's Node (sharing its application firewall
            exception). Exits 1 until `configFile` exists'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8905;
            description = ''
              Port the Routines proxy listens on at each configured service
              network gateway. Must equal `listen.port` in `configFile` (its
              default, 8905).
            '';
          };
          configFile = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.config/pi-durable/routines-proxy.json";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.config/pi-durable/routines-proxy.json"'';
            description = ''
              Absolute normalized path to the Routines proxy's JSON
              configuration file (passed to `routines-main.js serve --config`).
            '';
          };
        };

        routinesSync = {
          enable = lib.mkEnableOption ''
            the Routines vault sync (`org.nixos.pi-durable-routines-sync`): every
            intervalSeconds it projects Routine Runner's iCloud Drive container
            (`sourceDir`) one way into `<vaultDir>/routines/`, commits only that
            directory with a signed commit and pushes it'';
          intervalSeconds = lib.mkOption {
            type = lib.types.int;
            default = 900;
            description = "Launchd StartInterval (seconds) between sync passes; at least 60.";
          };
          sourceDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/Library/Mobile Documents/iCloud~com~snowboardtechie~routine-runner/Documents";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/Library/Mobile Documents/iCloud~com~snowboardtechie~routine-runner/Documents"'';
            description = ''
              Routine Runner's iCloud Drive container `Documents` directory
              (`--source`). May hold spaces and `~`; never a shell metacharacter.
            '';
          };
          vaultDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/second-brain";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/second-brain"'';
            description = "The vault checkout the projection writes `routines/` into and commits (`--vault`).";
          };
          metricsFile = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/supernote-private-cloud/metrics/routines-sync.prom";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/supernote-private-cloud/metrics/routines-sync.prom"'';
            description = ''
              Prometheus textfile the sync writes `routines_sync_*` into
              (`--metrics-file`); its directory joins node_exporter's textfile
              collector.
            '';
          };
        };

        planning = {
          network = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "pi-durable-planning";
            description = ''
              Name of the planning service network, whose gateway is
              `listenAddress`. Set: an agent keeps an idle, detached anchor
              VM (`net-anchor-<network>`, `netAnchor.image`) attached to it, as
              `proxy.network` does for the sandbox's, only with `enable`.
              Null: no agent; as there, a running VM is left running.
            '';
          };
          enable = lib.mkEnableOption ''
            the host side of planning on VMs: the pf anchor that confines the
            planning service network to the forge broker (and any workspace
            relay ports), the Serve route to its page and the page's content
            probe. The VM supervisor runs the service VM and relays its page
            to loopback `relayPort`. It requires the forge broker'';
          listenAddress = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              Gateway IPv4 address of the planning service network
              (`container network create --internal`), where the forge broker
              listens for the service VM. Required with `enable`; never the
              sandbox network's.
            '';
          };
          allowedClients = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            default = [ ];
            description = ''
              Addresses or CIDR ranges of the planning service network: its
              subnet. pf passes them to the forge broker and refuses them
              everything else.
            '';
          };
          ipv6Subnet = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              The planning service network's IPv6 prefix (`container network
              inspect`: `ipv6Subnet`); pf refuses it everything. Required with
              `enable`.
            '';
          };
          relayPort = lib.mkOption {
            type = lib.types.port;
            default = 8792;
            description = "Loopback port of the VM supervisor's port forwarder for planning's page, which the Serve route and the content probe reach (8792).";
          };
          workspaceRelayPorts = lib.mkOption {
            type = lib.types.listOf lib.types.port;
            default = [ ];
            example = [ 8896 ];
            description = ''
              Ports on the planning service network's gateway
              (`listenAddress`) that its VMs may reach for workspace relays:
              the host relays that carry a service VM to a sandbox VM. The
              planning anchor passes each as it passes the forge broker's port.
              Never passed by the sandbox network's anchor, so a sandbox has
              no path to a relay. Empty: the anchor is the forge broker's alone.
            '';
          };
          modelProxy = lib.mkEnableOption ''
            the planning service network's pass to the model proxy: its
            anchor passes `allowedClients` to `listenAddress` at
            `modelProxy.port`, after the forge broker's port, so a workspace VM on
            this network reaches the proxy on this gateway. The proxy binds
            it once model-proxy.json's `listen` names this gateway. Requires
            `modelProxy.enable` and `planning.enable`'';
          tailscaleHttpsPort = lib.mkOption {
            type = lib.types.nullOr lib.types.port;
            default = null;
            description = ''
              Tailnet-only HTTPS port that Tailscale Serve forwards to the
              VM supervisor's port forwarder on `relayPort`. Null: no route. Activation refuses a port that already
              serves another route.
            '';
          };
        };

        planningSandbox = {
          enable = lib.mkEnableOption ''
            planning's sandbox network (durable-pi-workspace#535): its own
            internal VM network for planning's sandbox VMs, kept apart from
            SGG's sandbox network and the planning service network. Adds its
            anchor VM (with `network`), its sandbox proxy on its gateway, and a
            pf anchor that passes its clients to that sandbox proxy and the
            Forgejo proxy (`forgeBroker.port`) on its gateway and refuses them
            everything else. Requires `enable`, `planning` and `forgeBroker`;
            the Forgejo proxy's `listen.hosts` in forge-broker.json must name
            this gateway for it to bind there'';
          network = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "pi-durable-planning-sandbox";
            description = ''
              Name of planning's sandbox network, whose gateway is
              `listenAddress`. Set: an agent keeps an idle, detached anchor VM
              (`net-anchor-<network>`, `netAnchor.image`) attached to it, after
              the other two networks' anchors, only with `enable`. Null: no
              agent; a running VM is left running.
            '';
          };
          listenAddress = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              Gateway IPv4 address of planning's sandbox network (`container
              network create --internal`), where its sandbox proxy and the
              Forgejo proxy listen. Required with `enable`; never another
              network's.
            '';
          };
          allowedClients = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            default = [ ];
            description = ''
              Addresses or CIDR ranges of planning's sandbox network: its
              subnet. pf passes them to the sandbox proxy and the Forgejo proxy
              and refuses them everything else.
            '';
          };
          ipv6Subnet = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              The network's IPv6 prefix (`container network inspect`:
              `ipv6Subnet`); pf refuses it everything. Required with `enable`.
            '';
          };
          sandboxProxy = {
            port = lib.mkOption {
              type = lib.types.port;
              default = 8888;
              description = ''
                Port of planning's sandbox proxy (tinyproxy) on
                `listenAddress`; a sandbox VM's proxy is
                http://<listenAddress>:<port>. The same number as SGG's sandbox
                proxy, on another address.
              '';
            };
            allowedDomains = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              # The replay proxy's package hosts; never a GitHub host (an
              # assertion refuses one).
              # Playwright's Chrome download would need cdn.playwright.dev, storage.googleapis.com and playwright.download.prss.microsoft.com; the session image carries Chrome instead.
              default = [
                "registry.npmjs.org"
                "pypi.org"
                "files.pythonhosted.org"
              ];
              description = "Exact lowercase hostnames planning's sandbox VMs may reach through their sandbox proxy, never a GitHub host; every other destination is refused.";
            };
          };
        };

        sggServiceNetwork = {
          enable = lib.mkEnableOption ''
            SGG's service network (durable-pi-workspace#555): an internal VM
            network of its own for SGG's service VM, apart from the sandbox
            network the host SGG service's task VMs use. Adds its anchor VM
            (with `network`) and a pf anchor that passes its clients to the
            model proxy, the GitHub proxy's service listener, the Forgejo proxy
            and `portForwarderPorts` on its gateway and refuses them everything
            else. No sandbox proxy: a service VM reaches nothing outside the
            host proxies. Requires `enable`, `modelProxy`, `githubProxy` and
            `forgeBroker`; each binds this gateway only once its config's
            `listen` names it'';
          network = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "pi-durable-sgg-service";
            description = ''
              Name of SGG's service network, whose gateway is
              `listenAddress`. Set: an agent keeps an idle, detached anchor VM
              (`net-anchor-<network>`, `netAnchor.image`) attached to it, after
              the earlier networks' anchors, only with `enable`. Null: no
              agent; a running VM is left running.
            '';
          };
          listenAddress = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              Gateway IPv4 address of SGG's service network (`container network
              create --internal`), where the host proxies and the SSH port
              forwarders listen for the service VM. Required with `enable`;
              never another network's.
            '';
          };
          allowedClients = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            default = [ ];
            description = ''
              Addresses or CIDR ranges of SGG's service network: its subnet.
              pf passes them to the listed ports and refuses them everything
              else.
            '';
          };
          ipv6Subnet = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              The network's IPv6 prefix (`container network inspect`:
              `ipv6Subnet`); pf refuses it everything. Required with `enable`.
            '';
          };
          portForwarderPorts = lib.mkOption {
            type = lib.types.listOf lib.types.port;
            default = [ ];
            example = [ 8896 8897 8898 ];
            description = ''
              Ports on SGG's service network's gateway where the SSH port
              forwarders for SGG's sandbox VMs listen for the service VM, one
              per sandbox VM. The anchor passes each after the host proxies'.
              Never passed by SGG's sandbox network's anchor. Nothing listens
              there from this module.
            '';
          };
          mailProxy = lib.mkEnableOption ''
            SGG's service network pass to the Mail proxy: its anchor passes
            `allowedClients` to `listenAddress` at `mailProxy.port`, after
            `portForwarderPorts`, so SGG's service VM reaches the Mail proxy on
            this gateway once mail-proxy.json's `listen.hosts` names it.
            Requires `mailProxy.enable` and `sggServiceNetwork.enable`'';
          calendarProxy = lib.mkEnableOption ''
            SGG's service network pass to the Calendar proxy: its anchor passes
            `allowedClients` to `listenAddress` at `calendarProxy.port`, after
            `portForwarderPorts` (and `mailProxy.port` when enabled), so SGG's
            service VM reaches the Calendar proxy on this gateway once
            calendar-proxy.json's `listen.hosts` names it. Requires
            `calendarProxy.enable` and `sggServiceNetwork.enable`'';
        };

        sggSandboxNetwork = {
          enable = lib.mkEnableOption ''
            SGG's sandbox network (durable-pi-workspace#555): an internal VM
            network of its own for SGG's sandbox VMs, apart from the sandbox
            network the host SGG service's task VMs use. Adds its anchor VM
            (with `network`), its sandbox proxy and a replay proxy on its
            gateway, and a pf anchor that passes its clients to those two and
            the Forgejo proxy (`forgeBroker.port`) and refuses them everything
            else, the GitHub proxy's read listener included (only the sandbox
            proxy reaches it, as its upstream). Requires `enable`,
            `githubProxy` and `forgeBroker`'';
          network = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "pi-durable-sgg-sandbox";
            description = ''
              Name of SGG's sandbox network, whose gateway is `listenAddress`.
              Set: an agent keeps an idle, detached anchor VM
              (`net-anchor-<network>`, `netAnchor.image`) attached to it, last
              of the anchors, only with `enable`. Null: no agent; a running VM
              is left running.
            '';
          };
          listenAddress = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              Gateway IPv4 address of SGG's sandbox network (`container network
              create --internal`), where its sandbox proxy, its replay proxy,
              the Forgejo proxy and the GitHub proxy's read listener listen.
              Required with `enable`; never another network's.
            '';
          };
          allowedClients = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            default = [ ];
            description = ''
              Addresses or CIDR ranges of SGG's sandbox network: its subnet.
              Both proxies take them as clients; pf passes them to the passed
              ports and refuses them everything else.
            '';
          };
          ipv6Subnet = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              The network's IPv6 prefix (`container network inspect`:
              `ipv6Subnet`); pf refuses it everything. Required with `enable`.
            '';
          };
          sandboxProxy = {
            port = lib.mkOption {
              type = lib.types.port;
              default = 8888;
              description = ''
                Port of SGG's sandbox proxy (tinyproxy) on `listenAddress`; a
                sandbox VM's proxy is http://<listenAddress>:<port>. The same
                number as the other sandbox proxies, on another address.
              '';
            };
            allowedDomains = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              # Today's allowlist for SGG's task VMs (`proxy.allowedDomains`'
              # default): the package hosts, the GitHub hosts, and `data.ca.gov`.
              default = sggAllowedDomains;
              description = "Exact lowercase hostnames SGG's sandbox VMs may reach through their sandbox proxy (besides `readHostname`); every other destination is refused.";
            };
            readHostname = lib.mkOption {
              type = lib.types.str;
              default = "github-read.sgg.internal";
              description = ''
                The GitHub proxy's read hostname: the sandbox proxy allows it
                and forwards it, as an HTTP upstream, to the read listener on
                `listenAddress` at `githubProxy.readListener.port`. It needs
                no DNS entry. Must equal `service.read.tls.hostname` in
                github-proxy.json.
              '';
            };
          };
          replayProxy = {
            port = lib.mkOption {
              type = lib.types.port;
              default = 8889;
              description = ''
                Port of the replay proxy on `listenAddress`, for
                `pi-sgg-replay` (a sandbox VM's egress rule passes one proxy
                port, so the replay VM's is this one).
              '';
            };
            allowedDomains = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              # The replay proxy's package hosts; never a GitHub host or the
              # read hostname (assertions refuse them).
              default = [
                "registry.npmjs.org"
                "pypi.org"
                "files.pythonhosted.org"
              ];
              description = "Exact lowercase hostnames the replay VM may reach through this replay proxy, never a GitHub host or the read hostname; every other destination is refused.";
            };
          };
        };

        secondBrainServiceNetwork = {
          enable = lib.mkEnableOption ''
            second-brain's service network (durable-pi-workspace#480, #495): an
            internal VM network of its own for second-brain's service VM
            (`pi-second-brain-vm`). Adds its anchor VM (with `network`) and a
            pf anchor (`com.apple/105.pi-durable-second-brain-service`) that
            passes its clients to the model proxy, the Forgejo proxy,
            `portForwarderPorts` and whichever capability host proxies
            (`searchProxy`, `mailProxy`, `remindersProxy`, `calendarProxy`,
            `routinesProxy`) are enabled on it, and refuses them everything
            else. Never a sandbox proxy, replay proxy or GitHub proxy.
            Requires `enable`, `modelProxy` and `forgeBroker`; each host proxy
            binds this gateway only once its config's `listen` names it'';
          network = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "pi-durable-second-brain-service";
            description = ''
              Name of second-brain's service network, whose gateway is
              `listenAddress`. Set: an agent keeps an idle, detached anchor VM
              (`net-anchor-<network>`, `netAnchor.image`) attached to it, after
              the earlier networks' anchors, only with `enable`. Null: no
              agent; a running VM is left running.
            '';
          };
          listenAddress = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "192.168.133.1";
            description = ''
              Gateway IPv4 address of second-brain's service network
              (`container network create --internal`), where the host proxies
              and the SSH port forwarder listen for the service VM. Required
              with `enable`; never another network's.
            '';
          };
          allowedClients = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            default = [ ];
            example = [ "192.168.133.0/24" ];
            description = ''
              Addresses or CIDR ranges of second-brain's service network: its
              subnet. pf passes them to the listed ports and refuses them
              everything else.
            '';
          };
          ipv6Subnet = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              The network's IPv6 prefix (`container network inspect`:
              `ipv6Subnet`); pf refuses it everything. Required with `enable`.
            '';
          };
          portForwarderPorts = lib.mkOption {
            type = lib.types.listOf lib.types.port;
            default = [ 8896 ];
            example = [ 8896 ];
            description = ''
              Ports on second-brain's service network's gateway where the SSH
              port forwarder for second-brain's sandbox VM (`pi-second-brain-work`)
              listens for the service VM. Never passed by second-brain's
              sandbox network's anchor. Nothing listens there from this module.
            '';
          };
          searchProxy = lib.mkEnableOption ''
            second-brain's service network pass to the Search proxy
            (`searchProxy.port`). Requires `searchProxy.enable` and
            `secondBrainServiceNetwork.enable`'';
          mailProxy = lib.mkEnableOption ''
            second-brain's service network pass to the Mail proxy
            (`mailProxy.port`). Requires `mailProxy.enable` and
            `secondBrainServiceNetwork.enable`'';
          remindersProxy = lib.mkEnableOption ''
            second-brain's service network pass to the Reminders proxy
            (`remindersProxy.port`). Requires `remindersProxy.enable` and
            `secondBrainServiceNetwork.enable`'';
          calendarProxy = lib.mkEnableOption ''
            second-brain's service network pass to the Calendar proxy
            (`calendarProxy.port`). Requires `calendarProxy.enable` and
            `secondBrainServiceNetwork.enable`'';
          routinesProxy = lib.mkEnableOption ''
            second-brain's service network pass to the Routines proxy
            (`routinesProxy.port`). Requires `routinesProxy.enable` and
            `secondBrainServiceNetwork.enable`'';
        };

        secondBrainSandboxNetwork = {
          enable = lib.mkEnableOption ''
            second-brain's sandbox network (durable-pi-workspace#480): an
            internal VM network of its own for second-brain's work sandbox VM
            (`pi-second-brain-work`), kept apart from every other VM network.
            Adds its anchor VM (with `network`), its sandbox proxy (tinyproxy,
            package registries only) on its gateway, and a pf anchor
            (`com.apple/106.pi-durable-second-brain-sandbox`) that passes its
            clients to that sandbox proxy and the Forgejo proxy
            (`forgeBroker.port`) on its gateway and refuses them everything
            else: never the model proxy, capability host proxies, GitHub proxy
            or port forwarders. Requires `enable`, `secondBrainServiceNetwork`
            and `forgeBroker`'';
          network = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "pi-durable-second-brain-sandbox";
            description = ''
              Name of second-brain's sandbox network, whose gateway is
              `listenAddress`. Set: an agent keeps an idle, detached anchor VM
              (`net-anchor-<network>`, `netAnchor.image`) attached to it, after
              the earlier networks' anchors, only with `enable`. Null: no
              agent; a running VM is left running.
            '';
          };
          listenAddress = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            example = "192.168.134.1";
            description = ''
              Gateway IPv4 address of second-brain's sandbox network
              (`container network create --internal`), where its sandbox proxy
              and the Forgejo proxy listen. Required with `enable`; never
              another network's.
            '';
          };
          allowedClients = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            default = [ ];
            example = [ "192.168.134.0/24" ];
            description = ''
              Addresses or CIDR ranges of second-brain's sandbox network: its
              subnet. pf passes them to the sandbox proxy and the Forgejo proxy
              and refuses them everything else.
            '';
          };
          ipv6Subnet = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = ''
              The network's IPv6 prefix (`container network inspect`:
              `ipv6Subnet`); pf refuses it everything. Required with `enable`.
            '';
          };
          sandboxProxy = {
            port = lib.mkOption {
              type = lib.types.port;
              default = 8888;
              description = ''
                Port of second-brain's sandbox proxy (tinyproxy) on
                `listenAddress`; a sandbox VM's proxy is
                http://<listenAddress>:<port>. The same number as the other
                sandbox proxies, on another address.
              '';
            };
            allowedDomains = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              # Package registries only; never GitHub or open web (an assertion
              # refuses any GitHub host or wildcard).
              default = [
                "registry.npmjs.org"
                "pypi.org"
                "files.pythonhosted.org"
              ];
              description = "Exact lowercase hostnames second-brain's sandbox VM may reach through its sandbox proxy, never a GitHub host; every other destination is refused.";
            };
          };
        };

        supervisor = {
          enable = lib.mkEnableOption ''
            the workspace supervisor: it starts each workspace's VMs
            (detached, so they outlive it) from the definitions named in
            ~/.config/pi-durable/supervisor.json, keeps their grants renewed,
            restarts unhealthy ones and relays each page on loopback. It exits
            1 until that file exists; see the application's
            workspaces/proxies/OPERATIONS.md §11 before enabling'';
          metricsDir = lib.mkOption {
            type = lib.types.strMatching "/[^[:space:]]+";
            default = "/Users/${config.system.primaryUser}/.local/state/pi-durable/supervisor/metrics";
            description = ''
              Directory the supervisor writes pi-durable-supervisor-<workspace>.prom
              into, for node_exporter's textfile collector. Must equal the
              `metrics_dir` supervisor.json resolves to (its default,
              `<state_dir>/metrics`, is this one).
            '';
          };
          # The follower's signature verifier (proxies runbook §11.8), linked
          # at /run/current-system/sw/bin/ for supervisor.json to name by path.
          follower = {
            keyring = lib.mkOption {
              type = lib.types.strMatching "/[^[:space:]]+";
              default = "${home}/.config/pi-durable/follower-keyring.gpg";
              description = ''
                Exported public key(s) `pi-durable-verify-commit-signature`
                accepts, and nothing else: gpgv's only keyring. Missing or
                unreadable, every verification fails.
              '';
            };
          };
        };

        sampler = {
          enable = lib.mkEnableOption ''
            the shared Claude usage sampler: it reads each subscription's usage
            on a schedule, serves the shared usage page and sends the weekly
            message. It refuses to start without
            ~/.config/pi-durable/sampler.json; see the application's
            workspaces/sampler/OPERATIONS.md before enabling'';
          port = lib.mkOption {
            type = lib.types.port;
            default = 8791;
            description = "Loopback port of the sampler's page. Must equal `page.port` in sampler.json.";
          };
          tailscaleHttpsPort = lib.mkOption {
            type = lib.types.nullOr lib.types.port;
            default = null;
            description = ''
              Tailnet-only HTTPS port that Tailscale Serve forwards to the
              sampler's page. Null: no route. Activation refuses a port that
              already serves another route.
            '';
          };
          hostAgent = lib.mkOption {
            type = lib.types.bool;
            default = true;
            description = ''
              Whether the host runs the sampler's launchd agent
              (`org.nixos.pi-durable-sampler`). False removes only that agent:
              with `enable`, the page's Serve route, its content probe, the
              scrape job and OpenCode Go's alert rules stay, since the
              supervisor's relay serves the sampler's VM on the same loopback
              `port`.
            '';
          };
        };

        sggPrep = {
          enable = lib.mkEnableOption ''
            the host-side SGG prep collectors (durable-pi-workspace#665–#667):
            runs `--all` every intervalSeconds on Studio to synthesize registered
            SGG prep tabs into sgg-host/prep while keeping cache and drill-down
            context isolated in privateDir'';
          intervalSeconds = lib.mkOption {
            type = lib.types.int;
            default = 900;
            description = "Launchd StartInterval (seconds) between host SGG prep collection passes.";
          };
          prepDir = lib.mkOption {
            type = lib.types.strMatching "/[^[:space:]]+";
            default = "${home}/.local/state/pi-durable/sgg-host/prep";
            description = "Host-to-VM read-only prep snapshot directory mounted into pi-sgg-vm.";
          };
          privateDir = lib.mkOption {
            type = lib.types.strMatching "/[^[:space:]]+";
            default = "${home}/.local/state/pi-durable/sgg-prep-host";
            description = "Non-VM-mounted host directory for fingerprint cache and drill-down context markdown.";
          };
        };

        sggMantaSynthesis = {
          enable = lib.mkEnableOption ''
            the overnight SGG Manta synthesis (`org.nixos.pi-durable-sgg-manta-synthesis`):
            once a night it reads the day's handwritten Manta pages and marked
            vault PDFs and writes a draft into the sgg vault'';
          hour = lib.mkOption {
            type = lib.types.ints.between 0 23;
            default = 2;
            description = "Hour of the nightly run (launchd StartCalendarInterval).";
          };
          minute = lib.mkOption {
            type = lib.types.ints.between 0 59;
            default = 0;
            description = "Minute of the nightly run (launchd StartCalendarInterval).";
          };
          vaultDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/code/sgg/vault";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/sgg/vault"'';
            description = "The sgg vault the synthesis writes its draft into (`--vault-dir`).";
          };
          stateDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/pi-durable/sgg-prep-host/manta-synthesis";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/sgg-prep-host/manta-synthesis"'';
            description = "Host-only state (watermarks) of the synthesis (`--state-dir`), never mounted into a VM.";
          };
          metricsDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/supernote-private-cloud/metrics";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/supernote-private-cloud/metrics"'';
            description = "node_exporter textfile directory for `sgg_manta_synthesis_*` metrics (`--metrics-dir`).";
          };
        };

        secondBrainMantaSynthesis = {
          enable = lib.mkEnableOption ''
            the overnight second-brain Manta synthesis
            (`org.nixos.pi-durable-second-brain-manta-synthesis`): once a night it
            reads the day's personal handwritten Manta pages and marked vault PDFs
            and writes a draft into the personal vault'';
          hour = lib.mkOption {
            type = lib.types.ints.between 0 23;
            default = 2;
            description = "Hour of the nightly run (launchd StartCalendarInterval).";
          };
          minute = lib.mkOption {
            type = lib.types.ints.between 0 59;
            # Five minutes after the SGG synthesis's 02:00.
            default = 5;
            description = "Minute of the nightly run (launchd StartCalendarInterval).";
          };
          vaultDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/second-brain";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/second-brain"'';
            description = "The personal vault the synthesis writes its draft into (`--vault-dir`).";
          };
          stateDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/pi-durable/second-brain-host/manta-synthesis";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/second-brain-host/manta-synthesis"'';
            description = "Host-only state (watermarks) of the synthesis (`--state-dir`), never mounted into a VM.";
          };
          metricsDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/supernote-private-cloud/metrics";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/supernote-private-cloud/metrics"'';
            description = "node_exporter textfile directory for `second_brain_manta_synthesis_*` metrics (`--metrics-dir`).";
          };
        };

        sggAgentTabs = {
          enable = lib.mkEnableOption ''
            the host-side SGG Rex Agent Tabs reconciler (`org.nixos.pi-durable-sgg-agent-tabs`):
            reconciles Meeting Prep, teammate human PR pre-reviews, returned SGG
            Manta markups, and daily Morning Brief tabs in the `SGG Agent Tabs`
            Rex session on `sgg-rex`'';
          intervalSeconds = lib.mkOption {
            type = lib.types.int;
            default = 120;
            description = "Launchd StartInterval (seconds) between reconcile passes; at least 60.";
          };
          sessionLabel = lib.mkOption {
            type = lib.types.str;
            default = "SGG Agent Tabs";
            description = "The Rex session on sgg-rex the agent tabs live in (`--session`).";
          };
          rexSocketPath = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/pi-durable/sgg-rex/server.sock";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/sgg-rex/server.sock"'';
            description = "sgg-rex's Unix socket (`--rex-server unix://<path>`).";
          };
          prepDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/pi-durable/sgg-host/prep";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/sgg-host/prep"'';
            description = "The host SGG prep snapshot directory the reconciler reads (`--prep-dir`).";
          };
          privateDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/pi-durable/sgg-prep-host";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/sgg-prep-host"'';
            description = "The host-only SGG prep directory (drill-down context), never mounted into a VM (`--private-dir`).";
          };
          stateDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/pi-durable/sgg-prep-host/agent-tabs";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/pi-durable/sgg-prep-host/agent-tabs"'';
            description = "Host-only reconciler state (`state.json`, briefings, Pi sessions), never mounted into a VM (`--state-dir`).";
          };
          vaultDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/code/sgg/vault";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/sgg/vault"'';
            description = "The sgg vault (`--vault-dir`).";
          };
          sggCheckoutDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/code/sgg";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/sgg"'';
            description = "The sgg workspace checkout agent tabs start in (`--sgg-dir`).";
          };
          agentConfigPath = lib.mkOption {
            type = lib.types.str;
            default = "${home}/code/dotfiles/dot-agents/agent-config.json";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/code/dotfiles/dot-agents/agent-config.json"'';
            description = "The harness and model roles file (`--agent-config`).";
          };
          metricsDir = lib.mkOption {
            type = lib.types.str;
            default = "${home}/.local/state/supernote-private-cloud/metrics";
            defaultText = lib.literalExpression ''"/Users/''${config.system.primaryUser}/.local/state/supernote-private-cloud/metrics"'';
            description = "node_exporter textfile directory for `sgg_agent_tabs_*` metrics (`--metrics-dir`).";
          };
        };
      };

      config = lib.mkMerge [
        (lib.mkIf cfg.enable (lib.mkMerge [
          {
            assertions = [
              {
                assertion = cfg.page.tailscaleHttpsPort == null || config.services.tailscale.enable;
                message = "services.pi-durable.page.tailscaleHttpsPort requires services.tailscale";
              }
              {
                assertion = lib.all (domain: builtins.match "[a-z0-9.-]+" domain != null) cfg.proxy.allowedDomains;
                message = "services.pi-durable.proxy.allowedDomains takes exact lowercase hostnames, no wildcards";
              }
            ];
          }

          # `hostAgent = false` removes this agent (and takes the model
          # proxy's and write proxy's ports out of the sandbox anchor): the route
          # and probe below stay for the VM supervisor's port forwarder, which
          # serves SGG's service VM on the same loopback `page.port`.
          (lib.mkIf cfg.hostAgent {
            launchd.user.agents.pi-durable-sgg.serviceConfig = {
              ProgramArguments = [
                "${config.homebrew.prefix}/bin/node"
                "${checkout}/dist/workspaces/sgg/src/main.js"
                "run"
                "--config"
                "${home}/.config/pi-durable/sgg.json"
              ];
              EnvironmentVariables = agentEnvironment;
              RunAtLoad = true;
              KeepAlive = true;
              # SIGTERM stops reviews, the store and the page in order.
              ExitTimeOut = 60;
              StandardOutPath = "/tmp/pi-durable-sgg.log";
              StandardErrorPath = "/tmp/pi-durable-sgg.error.log";
            };
          })

          (lib.mkIf (cfg.proxy.listenAddress != null) {
            assertions = [
              {
                assertion = isAddress cfg.proxy.listenAddress;
                message = "services.pi-durable.proxy.listenAddress must be the internal network's gateway as one canonical IPv4 address, not a wildcard, name or anything else";
              }
              {
                assertion = cfg.proxy.allowedClients != [ ] && lib.all isClient cfg.proxy.allowedClients;
                message = "services.pi-durable.proxy.allowedClients must name the internal network's subnet as canonical IPv4 addresses or CIDR ranges with a /1 to /32 prefix";
              }
              {
                assertion = cfg.proxy.ipv6Subnet != null && isIpv6Subnet cfg.proxy.ipv6Subnet;
                message = "services.pi-durable.proxy.ipv6Subnet must name the internal network's IPv6 prefix (`container network inspect`: ipv6Subnet) in lowercase hex with a /1 to /128 prefix, so pf can confine the network";
              }
              {
                assertion = !(networkCollidesWith cfg.proxy (otherVmNetworks "proxy"));
                message = "services.pi-durable.proxy's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's (planning.*, planningSandbox.*, sggServiceNetwork.*, sggSandboxNetwork.*, secondBrainServiceNetwork.*, secondBrainSandboxNetwork.*): the sandbox network is its own";
              }
            ];

            launchd.user.agents.pi-durable-proxy.serviceConfig = {
              ProgramArguments = [ tinyproxy "-d" "-c" "${proxyConfig}" ];
              RunAtLoad = true;
              # Until the internal network exists, its gateway cannot be bound:
              # tinyproxy exits and launchd retries.
              KeepAlive = true;
              StandardOutPath = "/tmp/pi-durable-proxy.log";
              StandardErrorPath = "/tmp/pi-durable-proxy.error.log";
            };

            system.activationScripts.extraActivation.text = lib.mkAfter ''
              # === pi-durable sandbox isolation (pf) ===
              if ! ${lib.escapeShellArgs pfLoader}; then
                echo "Failed to load the Pi Durable sandbox's pf anchor ${pfAnchor}" >&2
                exit 1
              fi
            '';

            launchd.daemons.pi-durable-pf.serviceConfig = pfBootDaemon pfLoader "/var/log/pi-durable-pf.log";
          })

          (lib.mkIf (cfg.page.tailscaleHttpsPort != null) {
            system.activationScripts.extraActivation.text =
              lib.mkAfter (pageRoute "standing page" cfg.page.tailscaleHttpsPort cfg.page.port);
          })

          # The page's /metrics answers on loopback without its Tailscale
          # login; a live service exports its PR polling cycle counter. With
          # `hostAgent` off the same URL reaches SGG's service VM through the
          # VM supervisor's port forwarder.
          (lib.optionalAttrs (options.services ? monitoring) {
            services.monitoring.blackbox.contentProbes."SGG pre-review" = {
              url = "http://127.0.0.1:${toString cfg.page.port}/metrics";
              bodyMatches = "(?m)^sgg_pr_polling_cycles_total";
            };
          })
        ]))

        # The model proxy rides on the sandbox proxy: its gateway address and the
        # pf anchor that confines the network both come from there.
        (lib.mkIf cfg.modelProxy.enable {
          assertions = [
            {
              assertion = cfg.enable && cfg.proxy.listenAddress != null;
              message = "services.pi-durable.modelProxy requires services.pi-durable.enable and proxy.listenAddress: it binds the sandbox network's gateway, and only the sandbox proxy's pf anchor confines that network";
            }
            {
              assertion = cfg.modelProxy.port != cfg.proxy.port;
              message = "services.pi-durable.modelProxy.port must differ from services.pi-durable.proxy.port (tinyproxy)";
            }
            {
              assertion = cfg.modelProxy.port != cfg.page.port && (!cfg.sampler.enable || cfg.modelProxy.port != cfg.sampler.port);
              message = "services.pi-durable.modelProxy.port must differ from the pages' ports (page.port and sampler.port)";
            }
          ];

          # It binds every address in model-proxy.json's `listen` (the sandbox
          # gateway, and the planning one for `planning.modelProxy`), each on
          # its own; pf decides which network reaches which. Until a gateway
          # exists its bind fails; the proxy retries in-process and KeepAlive
          # covers an exit. Without
          # model-proxy.json, `run` exits 1 and KeepAlive retries it at
          # launchd's throttle.
          launchd.user.agents.pi-durable-model-proxy.serviceConfig = {
            ProgramArguments = [
              node
              "${checkout}/dist/workspaces/proxies/src/model-main.js"
              "run"
              "--config"
              "${home}/.config/pi-durable/model-proxy.json"
            ];
            # HOME only: the proxy finds its config, grants and token files
            # under it and runs no other program, so it needs no PATH. launchd's
            # default (/usr/bin:/bin:/usr/sbin:/sbin) holds no node, and Node is
            # named by store path above. No secret: it reads its 0600 files.
            EnvironmentVariables.HOME = home;
            RunAtLoad = true;
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-model-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-model-proxy.error.log";
          };
        })

        # The proxies and brokers listen on the gateways from the same Node
        # binary: one exception, while any is enabled. The application
        # firewall is per binary, so a second address (the model proxy on the
        # planning gateway) needs nothing more; vmnet bridges aren't filtered
        # by it anyway (measured 2026-10-16), which is why pf confines them.
        (lib.mkIf nodeListens {
          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === pi-durable proxies' Node firewall ===
            /usr/libexec/ApplicationFirewall/socketfilterfw --add ${node} >/dev/null 2>&1 || true
            /usr/libexec/ApplicationFirewall/socketfilterfw --unblock ${node} >/dev/null 2>&1 || true
          '';
        })

        # Every sandbox and replay proxy runs the same nixpkgs tinyproxy
        # binary: one exception while any of them is enabled, independent of
        # the legacy `proxy.listenAddress` listener.
        (lib.mkIf tinyproxyListens {
          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === pi-durable proxy firewall ===
            /usr/libexec/ApplicationFirewall/socketfilterfw --add ${tinyproxy} >/dev/null 2>&1 || true
            /usr/libexec/ApplicationFirewall/socketfilterfw --unblock ${tinyproxy} >/dev/null 2>&1 || true
          '';
        })

        # The GitHub write proxy, from the same deployment checkout: its API
        # route is a Unix socket (0600, in a 0700 state directory); with the
        # `push` block in github-proxy.json it also listens on the gateway at
        # `githubProxy.port` for case VMs' pushes and `/sign`, retrying the
        # bind until vmnet brings the gateway up, as the model proxy does.
        # Like the model proxy, it rides on the sandbox proxy's address and pf
        # anchor. Without github-proxy.json, `run` exits 1 and KeepAlive
        # retries it at launchd's throttle.
        (lib.mkIf cfg.githubProxy.enable {
          assertions = [
            {
              assertion = cfg.enable && cfg.proxy.listenAddress != null;
              message = "services.pi-durable.githubProxy requires services.pi-durable.enable and proxy.listenAddress: its push listener is on the sandbox network's gateway, and only the sandbox proxy's pf anchor confines that network";
            }
            {
              assertion = cfg.githubProxy.port != cfg.proxy.port && (!cfg.modelProxy.enable || cfg.githubProxy.port != cfg.modelProxy.port);
              message = "services.pi-durable.githubProxy.port must differ from services.pi-durable.proxy.port (tinyproxy) and modelProxy.port";
            }
            {
              assertion = cfg.githubProxy.port != cfg.page.port && (!cfg.sampler.enable || cfg.githubProxy.port != cfg.sampler.port);
              message = "services.pi-durable.githubProxy.port must differ from the pages' ports (page.port and sampler.port)";
            }
          ];

          launchd.user.agents.pi-durable-github-proxy.serviceConfig = {
            ProgramArguments = [
              node
              "${checkout}/dist/workspaces/proxies/src/github-main.js"
              "run"
              "--config"
              "${home}/.config/pi-durable/github-proxy.json"
            ];
            # HOME: it finds its config, the policy plugin's files and the
            # agents' 0600 token and signing-key files under it. PATH: only
            # Nix's git (git, `git http-backend`, `git verify-commit`) and
            # openssh (`ssh-keygen -Y sign`, and verify-commit's ssh-keygen),
            # at store paths, so nothing finds Homebrew's node or any other
            # tool. No system directory: on Studio (2026-11-03), with only these
            # two, git signed and verified a commit, served receive-pack, ran a
            # `#!/bin/sh` pre-receive hook and reached GitHub over HTTPS without
            # a certificate variable. No secret.
            EnvironmentVariables = {
              HOME = home;
              PATH = lib.makeBinPath [ pkgs.git pkgs.openssh ];
            };
            RunAtLoad = true;
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-github-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-github-proxy.error.log";
          };
        })

        # The replay proxy rides on the sandbox proxy: its listen address,
        # clients and pf anchor come from there, and so does its firewall
        # exception (the same tinyproxy binary, added while listenAddress is
        # set, which this requires).
        (lib.mkIf cfg.replayProxy.enable {
          assertions = [
            {
              assertion = cfg.enable && cfg.proxy.listenAddress != null;
              message = "services.pi-durable.replayProxy requires services.pi-durable.enable and proxy.listenAddress: it listens on the sandbox network's gateway, and only the sandbox proxy's pf anchor confines that network";
            }
            {
              assertion = lib.all (domain: builtins.match "[a-z0-9.-]+" domain != null) cfg.replayProxy.allowedDomains;
              message = "services.pi-durable.replayProxy.allowedDomains takes exact lowercase hostnames, no wildcards";
            }
            {
              assertion = !lib.any isGithubHost cfg.replayProxy.allowedDomains;
              message = "services.pi-durable.replayProxy.allowedDomains must hold no GitHub host (github.com, *.github.com, *githubusercontent.com): a replay's GitHub context comes only from its case's bundle";
            }
            {
              assertion = cfg.replayProxy.port != cfg.proxy.port && cfg.replayProxy.port != cfg.modelProxy.port && cfg.replayProxy.port != cfg.githubProxy.port;
              message = "services.pi-durable.replayProxy.port must differ from services.pi-durable.proxy.port (tinyproxy), modelProxy.port and githubProxy.port";
            }
          ];

          launchd.user.agents.pi-durable-replay-proxy.serviceConfig = {
            ProgramArguments = [ tinyproxy "-d" "-c" "${replayProxyConfig}" ];
            RunAtLoad = true;
            # As the sandbox proxy: until a VM brings the gateway up the bind
            # fails, tinyproxy exits and launchd retries.
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-replay-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-replay-proxy.error.log";
          };
        })

        # The forge broker, from the same deployment checkout on the same
        # Node: it listens on the sandbox network's gateway (agent VMs) and,
        # with `planning`, the planning service network's (the service VM),
        # retrying each bind until vmnet brings that gateway up. Like the
        # proxies, it rides on the sandbox proxy's address and pf anchor; its
        # port joins that anchor's and the planning one's. Without
        # forge-broker.json, `run` exits 1 and KeepAlive retries it at
        # launchd's throttle.
        (lib.mkIf cfg.forgeBroker.enable {
          assertions = [
            {
              assertion = cfg.enable && cfg.proxy.listenAddress != null;
              message = "services.pi-durable.forgeBroker requires services.pi-durable.enable and proxy.listenAddress: it listens on the sandbox network's gateway, and only the sandbox proxy's pf anchor confines that network";
            }
            {
              assertion = !lib.elem cfg.forgeBroker.port ([ cfg.proxy.port ]
                ++ lib.optional cfg.modelProxy.enable cfg.modelProxy.port
                ++ lib.optional cfg.githubProxy.enable cfg.githubProxy.port
                ++ lib.optional cfg.replayProxy.enable cfg.replayProxy.port);
              message = "services.pi-durable.forgeBroker.port must differ from services.pi-durable.proxy.port (tinyproxy), modelProxy.port, githubProxy.port and replayProxy.port";
            }
            {
              assertion = !lib.elem cfg.forgeBroker.port pagePorts;
              message = "services.pi-durable.forgeBroker.port must differ from the pages' ports (page.port, sampler.port and planning.relayPort)";
            }
          ];

          launchd.user.agents.pi-durable-forge-broker.serviceConfig = {
            ProgramArguments = [
              node
              "${checkout}/dist/workspaces/proxies/src/forgejo-proxy-main.js"
              "run"
              "--config"
              "${home}/.config/pi-durable/forge-broker.json"
            ];
            # As the write proxy's: HOME for its config, the grants and the
            # machine accounts' 0600 token and key files; PATH only Nix's git
            # (`git http-backend`, fetches and pushes to Forgejo) and openssh
            # (`ssh-keygen -Y sign` and verify). No secret.
            EnvironmentVariables = {
              HOME = home;
              PATH = lib.makeBinPath [ pkgs.git pkgs.openssh ];
            };
            RunAtLoad = true;
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-forge-broker.log";
            StandardErrorPath = "/tmp/pi-durable-forge-broker.error.log";
          };
        })

        # The Search proxy (durable-pi-workspace#496): on the proxies' Nix Node
        # (sharing its one application firewall exception), binding every
        # service network gateway named in its config file. Runs no child
        # processes, so HOME only and no secret.
        (lib.mkIf cfg.searchProxy.enable {
          assertions = [
            {
              assertion = cfg.enable;
              message = "services.pi-durable.searchProxy requires services.pi-durable.enable";
            }
            {
              assertion = isSafeAbsolutePath cfg.searchProxy.configFile;
              message = "services.pi-durable.searchProxy.configFile must be a normalized absolute path without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !lib.elem cfg.searchProxy.configFile (otherCapabilityConfigFiles "searchProxy");
              message = "services.pi-durable.searchProxy.configFile must differ from the other capability host proxies' configFile paths";
            }
            {
              assertion = !lib.elem cfg.searchProxy.port (nonCapabilityReservedPorts ++ otherCapabilityProxyPorts "searchProxy");
              message = "services.pi-durable.searchProxy.port must differ from every other host proxy's, page's, sandbox proxy's and port forwarder's port";
            }
          ];

          launchd.user.agents.pi-durable-search-proxy.serviceConfig = {
            ProgramArguments = [
              node
              "${checkout}/dist/workspaces/proxies/src/search-main.js"
              "run"
              "--config"
              cfg.searchProxy.configFile
            ];
            EnvironmentVariables.HOME = home;
            RunAtLoad = true;
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-search-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-search-proxy.error.log";
          };
        })

        # The Mail proxy (durable-pi-workspace#495, #555): on the proxies' Nix
        # Node (sharing its one application firewall exception), binding every
        # service network gateway named in its config file. Reads app-specific
        # passwords from 0600 secrets files itself; HOME only, no secret.
        (lib.mkIf cfg.mailProxy.enable {
          assertions = [
            {
              assertion = cfg.enable;
              message = "services.pi-durable.mailProxy requires services.pi-durable.enable";
            }
            {
              assertion = isSafeAbsolutePath cfg.mailProxy.configFile;
              message = "services.pi-durable.mailProxy.configFile must be a normalized absolute path without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !lib.elem cfg.mailProxy.configFile (otherCapabilityConfigFiles "mailProxy");
              message = "services.pi-durable.mailProxy.configFile must differ from the other capability host proxies' configFile paths";
            }
            {
              assertion = !lib.elem cfg.mailProxy.port (nonCapabilityReservedPorts ++ otherCapabilityProxyPorts "mailProxy");
              message = "services.pi-durable.mailProxy.port must differ from every other host proxy's, page's, sandbox proxy's and port forwarder's port";
            }
          ];

          launchd.user.agents.pi-durable-mail-proxy.serviceConfig = {
            ProgramArguments = [
              node
              "${checkout}/dist/workspaces/proxies/src/mail-main.js"
              "serve"
              "--config"
              cfg.mailProxy.configFile
            ];
            EnvironmentVariables.HOME = home;
            RunAtLoad = true;
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-mail-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-mail-proxy.error.log";
          };
        })

        # The Reminders proxy (durable-pi-workspace#495, #555): signed Swift
        # EventKit binary executed directly by launchd (never through Node or a
        # shell wrapper, so macOS TCC keeps the Reminders grant bound to this
        # exact signed binary path), with its own application firewall
        # exception.
        (lib.mkIf cfg.remindersProxy.enable {
          assertions = [
            {
              assertion = cfg.enable;
              message = "services.pi-durable.remindersProxy requires services.pi-durable.enable";
            }
            {
              assertion = isSafeAbsolutePath cfg.remindersProxy.binary;
              message = "services.pi-durable.remindersProxy.binary must be a normalized absolute path without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !cfg.calendarProxy.enable || cfg.remindersProxy.binary != cfg.calendarProxy.binary;
              message = "services.pi-durable.remindersProxy.binary must differ from services.pi-durable.calendarProxy.binary: each signed EventKit binary holds its own TCC grant";
            }
            {
              assertion = isSafeAbsolutePath cfg.remindersProxy.configFile;
              message = "services.pi-durable.remindersProxy.configFile must be a normalized absolute path without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !lib.elem cfg.remindersProxy.configFile (otherCapabilityConfigFiles "remindersProxy");
              message = "services.pi-durable.remindersProxy.configFile must differ from the other capability host proxies' configFile paths";
            }
            {
              assertion = !lib.elem cfg.remindersProxy.port (nonCapabilityReservedPorts ++ otherCapabilityProxyPorts "remindersProxy");
              message = "services.pi-durable.remindersProxy.port must differ from every other host proxy's, page's, sandbox proxy's and port forwarder's port";
            }
          ];

          launchd.user.agents.pi-durable-reminders-proxy.serviceConfig = {
            ProgramArguments = [
              cfg.remindersProxy.binary
              "serve"
              "--config"
              cfg.remindersProxy.configFile
            ];
            EnvironmentVariables.HOME = home;
            RunAtLoad = true;
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-reminders-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-reminders-proxy.error.log";
          };

          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === pi-durable Reminders proxy firewall ===
            /usr/libexec/ApplicationFirewall/socketfilterfw --add ${lib.escapeShellArg cfg.remindersProxy.binary} >/dev/null 2>&1 || true
            /usr/libexec/ApplicationFirewall/socketfilterfw --unblock ${lib.escapeShellArg cfg.remindersProxy.binary} >/dev/null 2>&1 || true
          '';
        })

        # The Calendar proxy (durable-pi-workspace#495, #555): signed Swift
        # EventKit binary executed directly by launchd (never through Node or a
        # shell wrapper, so macOS TCC keeps the Calendar grant bound to this
        # exact signed binary path), with its own application firewall
        # exception.
        (lib.mkIf cfg.calendarProxy.enable {
          assertions = [
            {
              assertion = cfg.enable;
              message = "services.pi-durable.calendarProxy requires services.pi-durable.enable";
            }
            {
              assertion = isSafeAbsolutePath cfg.calendarProxy.binary;
              message = "services.pi-durable.calendarProxy.binary must be a normalized absolute path without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !cfg.remindersProxy.enable || cfg.calendarProxy.binary != cfg.remindersProxy.binary;
              message = "services.pi-durable.calendarProxy.binary must differ from services.pi-durable.remindersProxy.binary: each signed EventKit binary holds its own TCC grant";
            }
            {
              assertion = isSafeAbsolutePath cfg.calendarProxy.configFile;
              message = "services.pi-durable.calendarProxy.configFile must be a normalized absolute path without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !lib.elem cfg.calendarProxy.configFile (otherCapabilityConfigFiles "calendarProxy");
              message = "services.pi-durable.calendarProxy.configFile must differ from the other capability host proxies' configFile paths";
            }
            {
              assertion = !lib.elem cfg.calendarProxy.port (nonCapabilityReservedPorts ++ otherCapabilityProxyPorts "calendarProxy");
              message = "services.pi-durable.calendarProxy.port must differ from every other host proxy's, page's, sandbox proxy's and port forwarder's port";
            }
          ];

          launchd.user.agents.pi-durable-calendar-proxy.serviceConfig = {
            ProgramArguments = [
              cfg.calendarProxy.binary
              "serve"
              "--config"
              cfg.calendarProxy.configFile
            ];
            EnvironmentVariables.HOME = home;
            RunAtLoad = true;
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-calendar-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-calendar-proxy.error.log";
          };

          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === pi-durable Calendar proxy firewall ===
            /usr/libexec/ApplicationFirewall/socketfilterfw --add ${lib.escapeShellArg cfg.calendarProxy.binary} >/dev/null 2>&1 || true
            /usr/libexec/ApplicationFirewall/socketfilterfw --unblock ${lib.escapeShellArg cfg.calendarProxy.binary} >/dev/null 2>&1 || true
          '';
        })

        # The Routines proxy (durable-pi-workspace vault
        # 2026-12-20-routine-runner-app-and-second-brain-sync-plan.md): on the
        # proxies' Nix Node (sharing its one application firewall exception),
        # binding every service network gateway named in its config file. It
        # reads and writes Routine Runner's iCloud Drive container itself, so
        # launchd starts it through its hardened launcher (TCC, above); the
        # exec'd Node still owns the socket, hence `nodeListens`. HOME only, no
        # secret.
        (lib.mkIf cfg.routinesProxy.enable {
          assertions = [
            {
              assertion = cfg.enable;
              message = "services.pi-durable.routinesProxy requires services.pi-durable.enable";
            }
            {
              assertion = isSafeAbsolutePath cfg.routinesProxy.configFile;
              message = "services.pi-durable.routinesProxy.configFile must be a normalized absolute path without whitespace, newlines or shell metacharacters";
            }
            {
              assertion = !lib.elem cfg.routinesProxy.configFile (otherCapabilityConfigFiles "routinesProxy");
              message = "services.pi-durable.routinesProxy.configFile must differ from the other capability host proxies' configFile paths";
            }
            {
              assertion = !lib.elem cfg.routinesProxy.port (nonCapabilityReservedPorts ++ otherCapabilityProxyPorts "routinesProxy");
              message = "services.pi-durable.routinesProxy.port must differ from every other host proxy's, page's, sandbox proxy's and port forwarder's port";
            }
          ];

          launchd.user.agents.pi-durable-routines-proxy.serviceConfig = {
            ProgramArguments = [ routinesProxyLauncher.launcherPath ];
            RunAtLoad = true;
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-routines-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-routines-proxy.error.log";
          };

          environment.etc."pi-durable-routines-proxy/run.sh".source = routinesProxyRunScript;

          system.activationScripts.extraActivation.text = routinesProxyLauncher.activation;
        })

        # The host side of planning on VMs: the planning network's pf anchor,
        # the content probe and the Serve route to the VM supervisor's port
        # forwarder for its page. The VM supervisor starts the service VM;
        # the service fetches and pushes through the forge broker.
        (lib.mkIf cfg.planning.enable (lib.mkMerge [
          {
            assertions = [
              {
                assertion = cfg.enable && cfg.forgeBroker.enable;
                message = "services.pi-durable.planning requires services.pi-durable.enable and forgeBroker: the service VM fetches and pushes through the forge broker";
              }
              {
                assertion = cfg.planning.listenAddress != null && isAddress cfg.planning.listenAddress;
                message = "services.pi-durable.planning.listenAddress must be the planning service network's gateway as one canonical IPv4 address, not a wildcard, name or anything else";
              }
              {
                assertion = cfg.planning.allowedClients != [ ] && lib.all isClient cfg.planning.allowedClients;
                message = "services.pi-durable.planning.allowedClients must name the planning service network's subnet as canonical IPv4 addresses or CIDR ranges with a /1 to /32 prefix";
              }
              {
                assertion = cfg.planning.ipv6Subnet != null && isIpv6Subnet cfg.planning.ipv6Subnet;
                message = "services.pi-durable.planning.ipv6Subnet must name the planning service network's IPv6 prefix (`container network inspect`: ipv6Subnet) in lowercase hex with a /1 to /128 prefix, so pf can confine the network";
              }
              {
                assertion = !(networkCollidesWith cfg.planning (otherVmNetworks "planning"));
                message = "services.pi-durable.planning's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's (proxy.*, planningSandbox.*, sggServiceNetwork.*, sggSandboxNetwork.*, secondBrainServiceNetwork.*, secondBrainSandboxNetwork.*): the planning service network is its own";
              }
              {
                assertion = cfg.planning.relayPort != cfg.page.port && (!cfg.sampler.enable || cfg.planning.relayPort != cfg.sampler.port);
                message = "services.pi-durable.planning.relayPort must differ from the pages' ports (page.port and sampler.port)";
              }
              {
                assertion = !lib.any (port: lib.elem port gatewayPorts) cfg.planning.workspaceRelayPorts;
                message = "services.pi-durable.planning.workspaceRelayPorts must never be passed by the sandbox network's pf anchor (proxy.port, modelProxy.port, githubProxy.port, replayProxy.port and forgeBroker.port): a sandbox must have no path to a relay";
              }
              {
                assertion = !lib.any (port: lib.elem port (planningBrokerPorts ++ capabilityProxyPorts ++ [ cfg.githubProxy.serviceListener.port cfg.githubProxy.readListener.port ] ++ pagePorts)) cfg.planning.workspaceRelayPorts
                  && lib.allUnique cfg.planning.workspaceRelayPorts;
                message = "services.pi-durable.planning.workspaceRelayPorts must differ from the ports already passed on the planning gateway (forgeBroker.port and each other), capability host proxy ports (searchProxy, mailProxy, remindersProxy, calendarProxy, routinesProxy), GitHub service/read listener ports and page ports";
              }
              {
                assertion = cfg.planning.tailscaleHttpsPort == null || config.services.tailscale.enable;
                message = "services.pi-durable.planning.tailscaleHttpsPort requires services.tailscale";
              }
              {
                assertion = cfg.planning.tailscaleHttpsPort == null
                  || (cfg.planning.tailscaleHttpsPort != cfg.page.tailscaleHttpsPort
                  && (!cfg.sampler.enable || cfg.planning.tailscaleHttpsPort != cfg.sampler.tailscaleHttpsPort));
                message = "services.pi-durable.planning.tailscaleHttpsPort must differ from the other pages' Serve ports (page.tailscaleHttpsPort and sampler.tailscaleHttpsPort)";
              }
            ];

            system.activationScripts.extraActivation.text = lib.mkAfter ''
              # === pi-durable planning service network isolation (pf) ===
              if ! ${lib.escapeShellArgs planningPfLoader}; then
                echo "Failed to load the Pi Durable planning service network's pf anchor ${planningPfAnchor}" >&2
                exit 1
              fi
            '';

            launchd.daemons.pi-durable-planning-pf.serviceConfig =
              pfBootDaemon planningPfLoader "/var/log/pi-durable-planning-pf.log";
          }

          # Planning's /metrics, through the VM supervisor's port forwarder,
          # needs no login; a serving planning service reports itself up.
          (lib.optionalAttrs (options.services ? monitoring) {
            services.monitoring.blackbox.contentProbes.Planning = {
              url = "http://127.0.0.1:${toString cfg.planning.relayPort}/metrics";
              bodyMatches = "(?m)^pi_planning_up 1$";
            };
          })

          # After every mkAfter block (1500), so the planning network's pf
          # anchor is loaded before its page is routed.
          (lib.mkIf (cfg.planning.tailscaleHttpsPort != null) {
            system.activationScripts.extraActivation.text =
              lib.mkOrder 1600 (pageRoute "planning page" cfg.planning.tailscaleHttpsPort cfg.planning.relayPort);
          })
        ]))

        # Planning's sandbox network (durable-pi-workspace#535): its sandbox
        # proxy and its pf anchor. Its anchor VM comes with the others, below.
        (lib.mkIf cfg.planningSandbox.enable {
          assertions = [
            {
              assertion = cfg.enable && cfg.planning.enable && cfg.forgeBroker.enable;
              message = "services.pi-durable.planningSandbox requires services.pi-durable.enable, planning and forgeBroker: its sandbox VMs are planning's, and they push through the Forgejo proxy on this network's gateway";
            }
            {
              assertion = cfg.planningSandbox.listenAddress != null && isAddress cfg.planningSandbox.listenAddress;
              message = "services.pi-durable.planningSandbox.listenAddress must be planning's sandbox network's gateway as one canonical IPv4 address, not a wildcard, name or anything else";
            }
            {
              assertion = cfg.planningSandbox.allowedClients != [ ] && lib.all isClient cfg.planningSandbox.allowedClients;
              message = "services.pi-durable.planningSandbox.allowedClients must name planning's sandbox network's subnet as canonical IPv4 addresses or CIDR ranges with a /1 to /32 prefix";
            }
            {
              assertion = cfg.planningSandbox.ipv6Subnet != null && isIpv6Subnet cfg.planningSandbox.ipv6Subnet;
              message = "services.pi-durable.planningSandbox.ipv6Subnet must name planning's sandbox network's IPv6 prefix (`container network inspect`: ipv6Subnet) in lowercase hex with a /1 to /128 prefix, so pf can confine the network";
            }
            {
              assertion = !(networkCollidesWith cfg.planningSandbox (otherVmNetworks "planningSandbox"));
              message = "services.pi-durable.planningSandbox's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's (proxy.*, planning.*, sggServiceNetwork.*, sggSandboxNetwork.*, secondBrainServiceNetwork.*, secondBrainSandboxNetwork.*): planning's sandbox network is its own";
            }
            {
              assertion = lib.all (domain: builtins.match "[a-z0-9.-]+" domain != null) cfg.planningSandbox.sandboxProxy.allowedDomains;
              message = "services.pi-durable.planningSandbox.sandboxProxy.allowedDomains takes exact lowercase hostnames, no wildcards";
            }
            {
              assertion = !lib.any isGithubHost cfg.planningSandbox.sandboxProxy.allowedDomains;
              message = "services.pi-durable.planningSandbox.sandboxProxy.allowedDomains must hold no GitHub host (github.com, *.github.com, *githubusercontent.com): planning's sandbox VMs push through the Forgejo proxy and reach GitHub not at all";
            }
            {
              # Its port is the anchor's only pass besides the Forgejo proxy's,
              # so it must never be one this network must not reach.
              assertion = !lib.elem cfg.planningSandbox.sandboxProxy.port planningSandboxNever;
              message = "services.pi-durable.planningSandbox.sandboxProxy.port must differ from forgeBroker.port, modelProxy.port, githubProxy.*, capability host proxy ports (searchProxy, mailProxy, remindersProxy, calendarProxy, routinesProxy), page ports and planning.workspaceRelayPorts: the network reaches its sandbox proxy and the Forgejo proxy, and never the model proxy, capability proxies, GitHub proxy, pages or a port forwarder";
            }
          ];

          launchd.user.agents.pi-durable-planning-sandbox-proxy.serviceConfig = {
            ProgramArguments = [ tinyproxy "-d" "-c" "${planningSandboxProxyConfig}" ];
            RunAtLoad = true;
            # As the sandbox proxy: until a VM brings the gateway up the bind
            # fails, tinyproxy exits and launchd retries.
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-planning-sandbox-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-planning-sandbox-proxy.error.log";
          };

          # tinyproxy's firewall exception is managed once via tinyproxyListens.
          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === pi-durable planning sandbox network isolation (pf) ===
            if ! ${lib.escapeShellArgs planningSandboxPfLoader}; then
              echo "Failed to load the Pi Durable planning sandbox network's pf anchor ${planningSandboxPfAnchor}" >&2
              exit 1
            fi
          '';

          launchd.daemons.pi-durable-planning-sandbox-pf.serviceConfig =
            pfBootDaemon planningSandboxPfLoader "/var/log/pi-durable-planning-sandbox-pf.log";
        })

        # SGG's service network (durable-pi-workspace#555): its pf anchor. Its
        # anchor VM comes with the others, below. The model proxy, the GitHub
        # proxy's service listener and the Forgejo proxy bind its gateway once
        # their configs' `listen` name it; the SSH port forwarders are the VM
        # supervisor's. Nothing here listens on it.
        (lib.mkIf cfg.sggServiceNetwork.enable {
          assertions = [
            {
              assertion = cfg.enable && cfg.modelProxy.enable && cfg.githubProxy.enable && cfg.forgeBroker.enable;
              message = "services.pi-durable.sggServiceNetwork requires services.pi-durable.enable, modelProxy, githubProxy and forgeBroker: its service VM reaches the model proxy, the GitHub proxy's service listener and the Forgejo proxy on this network's gateway";
            }
            {
              assertion = cfg.sggServiceNetwork.listenAddress != null && isAddress cfg.sggServiceNetwork.listenAddress;
              message = "services.pi-durable.sggServiceNetwork.listenAddress must be SGG's service network's gateway as one canonical IPv4 address, not a wildcard, name or anything else";
            }
            {
              assertion = cfg.sggServiceNetwork.allowedClients != [ ] && lib.all isClient cfg.sggServiceNetwork.allowedClients;
              message = "services.pi-durable.sggServiceNetwork.allowedClients must name SGG's service network's subnet as canonical IPv4 addresses or CIDR ranges with a /1 to /32 prefix";
            }
            {
              assertion = cfg.sggServiceNetwork.ipv6Subnet != null && isIpv6Subnet cfg.sggServiceNetwork.ipv6Subnet;
              message = "services.pi-durable.sggServiceNetwork.ipv6Subnet must name SGG's service network's IPv6 prefix (`container network inspect`: ipv6Subnet) in lowercase hex with a /1 to /128 prefix, so pf can confine the network";
            }
            {
              assertion = !(networkCollidesWith cfg.sggServiceNetwork (otherVmNetworks "sggServiceNetwork"));
              message = "services.pi-durable.sggServiceNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's (proxy.*, planning.*, planningSandbox.*, sggSandboxNetwork.*, secondBrainServiceNetwork.*, secondBrainSandboxNetwork.*): SGG's service network is its own";
            }
            {
              # The anchor passes exactly these; one listed twice, or a
              # port forwarder on a host proxy's port (or Search/Reminders,
              # disabled Mail/Calendar, or a page port), is a mistake.
              assertion = lib.allUnique sggServicePorts
                && !lib.any (port: lib.elem port sggServiceNever) sggServicePorts;
              message = "services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once (plus mailProxy.port and calendarProxy.port when enabled on it), and never a sandbox proxy's, the push route's (githubProxy.port), the read listener's, a replay proxy's, page ports, searchProxy.port, remindersProxy.port, routinesProxy.port or disabled mailProxy.port/calendarProxy.port";
            }
          ];

          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === pi-durable SGG service network isolation (pf) ===
            if ! ${lib.escapeShellArgs sggServicePfLoader}; then
              echo "Failed to load the Pi Durable SGG service network's pf anchor ${sggServicePfAnchor}" >&2
              exit 1
            fi
          '';

          launchd.daemons.pi-durable-sgg-service-pf.serviceConfig =
            pfBootDaemon sggServicePfLoader "/var/log/pi-durable-sgg-service-pf.log";
        })

        # SGG's sandbox network (durable-pi-workspace#555): its sandbox proxy
        # (with the read hostname's upstream), its replay proxy and its pf
        # anchor. Its anchor VM comes with the others, below.
        (lib.mkIf cfg.sggSandboxNetwork.enable {
          assertions = [
            {
              assertion = cfg.enable && cfg.githubProxy.enable && cfg.forgeBroker.enable;
              message = "services.pi-durable.sggSandboxNetwork requires services.pi-durable.enable, githubProxy and forgeBroker: its sandbox proxy forwards the read hostname to the GitHub proxy's read listener, and its sandbox VMs push through the Forgejo proxy on this network's gateway";
            }
            {
              assertion = cfg.sggSandboxNetwork.listenAddress != null && isAddress cfg.sggSandboxNetwork.listenAddress;
              message = "services.pi-durable.sggSandboxNetwork.listenAddress must be SGG's sandbox network's gateway as one canonical IPv4 address, not a wildcard, name or anything else";
            }
            {
              assertion = cfg.sggSandboxNetwork.allowedClients != [ ] && lib.all isClient cfg.sggSandboxNetwork.allowedClients;
              message = "services.pi-durable.sggSandboxNetwork.allowedClients must name SGG's sandbox network's subnet as canonical IPv4 addresses or CIDR ranges with a /1 to /32 prefix";
            }
            {
              assertion = cfg.sggSandboxNetwork.ipv6Subnet != null && isIpv6Subnet cfg.sggSandboxNetwork.ipv6Subnet;
              message = "services.pi-durable.sggSandboxNetwork.ipv6Subnet must name SGG's sandbox network's IPv6 prefix (`container network inspect`: ipv6Subnet) in lowercase hex with a /1 to /128 prefix, so pf can confine the network";
            }
            {
              assertion = !(networkCollidesWith cfg.sggSandboxNetwork (otherVmNetworks "sggSandboxNetwork"));
              message = "services.pi-durable.sggSandboxNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's (proxy.*, planning.*, planningSandbox.*, sggServiceNetwork.*, secondBrainServiceNetwork.*, secondBrainSandboxNetwork.*): SGG's sandbox network is its own";
            }
            {
              assertion = lib.all (domain: builtins.match "[a-z0-9.-]+" domain != null)
                (cfg.sggSandboxNetwork.sandboxProxy.allowedDomains ++ [ cfg.sggSandboxNetwork.sandboxProxy.readHostname ]);
              message = "services.pi-durable.sggSandboxNetwork.sandboxProxy.allowedDomains and readHostname take exact lowercase hostnames, no wildcards";
            }
            {
              # The read hostname reaches the read listener alone; a GitHub
              # host as the read hostname would send GitHub's own name there.
              assertion = !isGithubHost cfg.sggSandboxNetwork.sandboxProxy.readHostname;
              message = "services.pi-durable.sggSandboxNetwork.sandboxProxy.readHostname must not be a GitHub host: it names the GitHub proxy's read listener";
            }
            {
              assertion = lib.all (domain: builtins.match "[a-z0-9.-]+" domain != null) cfg.sggSandboxNetwork.replayProxy.allowedDomains;
              message = "services.pi-durable.sggSandboxNetwork.replayProxy.allowedDomains takes exact lowercase hostnames, no wildcards";
            }
            {
              assertion = !lib.any (domain: isGithubHost domain || domain == cfg.sggSandboxNetwork.sandboxProxy.readHostname) cfg.sggSandboxNetwork.replayProxy.allowedDomains;
              message = "services.pi-durable.sggSandboxNetwork.replayProxy.allowedDomains must hold no GitHub host (github.com, *.github.com, *githubusercontent.com) and not the read hostname: a replay's GitHub context comes only from its case's bundle";
            }
            {
              # The anchor's passes, once each, and never a port this
              # network must not reach (the read listener's, capability host
              # proxies' and page ports included).
              assertion = lib.allUnique sggSandboxPorts && !lib.any (port: lib.elem port sggSandboxNever) sggSandboxPorts;
              message = "services.pi-durable.sggSandboxNetwork.sandboxProxy.port, replayProxy.port, forgeBroker.port and githubProxy.port must differ from each other and from modelProxy.port, githubProxy.serviceListener.port, githubProxy.readListener.port, capability host proxy ports (searchProxy, mailProxy, remindersProxy, calendarProxy, routinesProxy), page ports and sggServiceNetwork.portForwarderPorts: the network reaches its two proxies, the Forgejo proxy and the GitHub proxy's push listener, and nothing else";
            }
          ];

          launchd.user.agents.pi-durable-sgg-sandbox-proxy.serviceConfig = {
            ProgramArguments = [ tinyproxy "-d" "-c" "${sggSandboxProxyConfig}" ];
            RunAtLoad = true;
            # As the sandbox proxy: until a VM brings the gateway up the bind
            # fails, tinyproxy exits and launchd retries.
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-sgg-sandbox-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-sgg-sandbox-proxy.error.log";
          };

          launchd.user.agents.pi-durable-sgg-sandbox-replay-proxy.serviceConfig = {
            ProgramArguments = [ tinyproxy "-d" "-c" "${sggSandboxReplayProxyConfig}" ];
            RunAtLoad = true;
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-sgg-sandbox-replay-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-sgg-sandbox-replay-proxy.error.log";
          };

          # tinyproxy's firewall exception is managed once via tinyproxyListens.
          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === pi-durable SGG sandbox network isolation (pf) ===
            if ! ${lib.escapeShellArgs sggSandboxPfLoader}; then
              echo "Failed to load the Pi Durable SGG sandbox network's pf anchor ${sggSandboxPfAnchor}" >&2
              exit 1
            fi
          '';

          launchd.daemons.pi-durable-sgg-sandbox-pf.serviceConfig =
            pfBootDaemon sggSandboxPfLoader "/var/log/pi-durable-sgg-sandbox-pf.log";
        })

        # SGG's service network capability proxy passes (Mail and Calendar
        # only; SGG never receives Search or Reminders).
        (lib.mkIf cfg.sggServiceNetwork.mailProxy {
          assertions = [
            {
              assertion = cfg.mailProxy.enable && cfg.sggServiceNetwork.enable;
              message = "services.pi-durable.sggServiceNetwork.mailProxy requires services.pi-durable.mailProxy.enable and sggServiceNetwork.enable: it passes SGG's service network to the Mail proxy in the SGG service pf anchor";
            }
          ];
        })

        (lib.mkIf cfg.sggServiceNetwork.calendarProxy {
          assertions = [
            {
              assertion = cfg.calendarProxy.enable && cfg.sggServiceNetwork.enable;
              message = "services.pi-durable.sggServiceNetwork.calendarProxy requires services.pi-durable.calendarProxy.enable and sggServiceNetwork.enable: it passes SGG's service network to the Calendar proxy in the SGG service pf anchor";
            }
          ];
        })

        # Second-brain's service network (durable-pi-workspace#480, #495): its
        # pf anchor (`105`). Its anchor VM comes with the others, below. The
        # model proxy, Forgejo proxy and enabled capability host proxies bind
        # its gateway once their configs' `listen` name it; the SSH port
        # forwarder is the VM supervisor's. Nothing here listens on it.
        (lib.mkIf cfg.secondBrainServiceNetwork.enable {
          assertions = [
            {
              assertion = cfg.enable && cfg.modelProxy.enable && cfg.forgeBroker.enable;
              message = "services.pi-durable.secondBrainServiceNetwork requires services.pi-durable.enable, modelProxy and forgeBroker: its service VM reaches the model proxy and the Forgejo proxy on this network's gateway";
            }
            {
              assertion = cfg.secondBrainServiceNetwork.listenAddress != null && isAddress cfg.secondBrainServiceNetwork.listenAddress;
              message = "services.pi-durable.secondBrainServiceNetwork.listenAddress must be second-brain's service network's gateway as one canonical IPv4 address, not a wildcard, name or anything else";
            }
            {
              assertion = cfg.secondBrainServiceNetwork.allowedClients != [ ] && lib.all isClient cfg.secondBrainServiceNetwork.allowedClients;
              message = "services.pi-durable.secondBrainServiceNetwork.allowedClients must name second-brain's service network's subnet as canonical IPv4 addresses or CIDR ranges with a /1 to /32 prefix";
            }
            {
              assertion = cfg.secondBrainServiceNetwork.ipv6Subnet != null && isIpv6Subnet cfg.secondBrainServiceNetwork.ipv6Subnet;
              message = "services.pi-durable.secondBrainServiceNetwork.ipv6Subnet must name second-brain's service network's IPv6 prefix (`container network inspect`: ipv6Subnet) in lowercase hex with a /1 to /128 prefix, so pf can confine the network";
            }
            {
              assertion = !(networkCollidesWith cfg.secondBrainServiceNetwork (otherVmNetworks "secondBrainServiceNetwork"));
              message = "services.pi-durable.secondBrainServiceNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's (proxy.*, planning.*, planningSandbox.*, sggServiceNetwork.*, sggSandboxNetwork.*, secondBrainSandboxNetwork.*): second-brain's service network is its own";
            }
            {
              assertion = lib.allUnique secondBrainServicePorts
                && !lib.any (port: lib.elem port secondBrainServiceNever) secondBrainServicePorts;
              message = "services.pi-durable.secondBrainServiceNetwork passes modelProxy.port, forgeBroker.port, portForwarderPorts and enabled capability proxy ports, each once, and never a sandbox proxy's, replay proxy's, GitHub proxy's, page's or disabled capability proxy's port";
            }
          ];

          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === pi-durable second-brain service network isolation (pf) ===
            if ! ${lib.escapeShellArgs secondBrainServicePfLoader}; then
              echo "Failed to load the Pi Durable second-brain service network's pf anchor ${secondBrainServicePfAnchor}" >&2
              exit 1
            fi
          '';

          launchd.daemons.pi-durable-second-brain-service-pf.serviceConfig =
            pfBootDaemon secondBrainServicePfLoader "/var/log/pi-durable-second-brain-service-pf.log";
        })

        (lib.mkIf cfg.secondBrainServiceNetwork.searchProxy {
          assertions = [
            {
              assertion = cfg.searchProxy.enable && cfg.secondBrainServiceNetwork.enable;
              message = "services.pi-durable.secondBrainServiceNetwork.searchProxy requires services.pi-durable.searchProxy.enable and secondBrainServiceNetwork.enable: it passes second-brain's service network to the Search proxy in the second-brain service pf anchor";
            }
          ];
        })

        (lib.mkIf cfg.secondBrainServiceNetwork.mailProxy {
          assertions = [
            {
              assertion = cfg.mailProxy.enable && cfg.secondBrainServiceNetwork.enable;
              message = "services.pi-durable.secondBrainServiceNetwork.mailProxy requires services.pi-durable.mailProxy.enable and secondBrainServiceNetwork.enable: it passes second-brain's service network to the Mail proxy in the second-brain service pf anchor";
            }
          ];
        })

        (lib.mkIf cfg.secondBrainServiceNetwork.remindersProxy {
          assertions = [
            {
              assertion = cfg.remindersProxy.enable && cfg.secondBrainServiceNetwork.enable;
              message = "services.pi-durable.secondBrainServiceNetwork.remindersProxy requires services.pi-durable.remindersProxy.enable and secondBrainServiceNetwork.enable: it passes second-brain's service network to the Reminders proxy in the second-brain service pf anchor";
            }
          ];
        })

        (lib.mkIf cfg.secondBrainServiceNetwork.calendarProxy {
          assertions = [
            {
              assertion = cfg.calendarProxy.enable && cfg.secondBrainServiceNetwork.enable;
              message = "services.pi-durable.secondBrainServiceNetwork.calendarProxy requires services.pi-durable.calendarProxy.enable and secondBrainServiceNetwork.enable: it passes second-brain's service network to the Calendar proxy in the second-brain service pf anchor";
            }
          ];
        })

        (lib.mkIf cfg.secondBrainServiceNetwork.routinesProxy {
          assertions = [
            {
              assertion = cfg.routinesProxy.enable && cfg.secondBrainServiceNetwork.enable;
              message = "services.pi-durable.secondBrainServiceNetwork.routinesProxy requires services.pi-durable.routinesProxy.enable and secondBrainServiceNetwork.enable: it passes second-brain's service network to the Routines proxy in the second-brain service pf anchor";
            }
          ];
        })

        # Second-brain's sandbox network (durable-pi-workspace#480): its
        # sandbox proxy (package registries only) and its pf anchor (`106`).
        # Its anchor VM comes with the others, below.
        (lib.mkIf cfg.secondBrainSandboxNetwork.enable {
          assertions = [
            {
              assertion = cfg.enable && cfg.secondBrainServiceNetwork.enable && cfg.forgeBroker.enable;
              message = "services.pi-durable.secondBrainSandboxNetwork requires services.pi-durable.enable, secondBrainServiceNetwork and forgeBroker: its sandbox VM is second-brain's, and it pushes through the Forgejo proxy on this network's gateway";
            }
            {
              assertion = cfg.secondBrainSandboxNetwork.listenAddress != null && isAddress cfg.secondBrainSandboxNetwork.listenAddress;
              message = "services.pi-durable.secondBrainSandboxNetwork.listenAddress must be second-brain's sandbox network's gateway as one canonical IPv4 address, not a wildcard, name or anything else";
            }
            {
              assertion = cfg.secondBrainSandboxNetwork.allowedClients != [ ] && lib.all isClient cfg.secondBrainSandboxNetwork.allowedClients;
              message = "services.pi-durable.secondBrainSandboxNetwork.allowedClients must name second-brain's sandbox network's subnet as canonical IPv4 addresses or CIDR ranges with a /1 to /32 prefix";
            }
            {
              assertion = cfg.secondBrainSandboxNetwork.ipv6Subnet != null && isIpv6Subnet cfg.secondBrainSandboxNetwork.ipv6Subnet;
              message = "services.pi-durable.secondBrainSandboxNetwork.ipv6Subnet must name second-brain's sandbox network's IPv6 prefix (`container network inspect`: ipv6Subnet) in lowercase hex with a /1 to /128 prefix, so pf can confine the network";
            }
            {
              assertion = !(networkCollidesWith cfg.secondBrainSandboxNetwork (otherVmNetworks "secondBrainSandboxNetwork"));
              message = "services.pi-durable.secondBrainSandboxNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's (proxy.*, planning.*, planningSandbox.*, sggServiceNetwork.*, sggSandboxNetwork.*, secondBrainServiceNetwork.*): second-brain's sandbox network is its own";
            }
            {
              assertion = lib.all (domain: builtins.match "[a-z0-9.-]+" domain != null) cfg.secondBrainSandboxNetwork.sandboxProxy.allowedDomains;
              message = "services.pi-durable.secondBrainSandboxNetwork.sandboxProxy.allowedDomains takes exact lowercase hostnames, no wildcards";
            }
            {
              assertion = !lib.any isGithubHost cfg.secondBrainSandboxNetwork.sandboxProxy.allowedDomains;
              message = "services.pi-durable.secondBrainSandboxNetwork.sandboxProxy.allowedDomains must hold no GitHub host (github.com, *.github.com, *githubusercontent.com): second-brain's sandbox VM pushes through the Forgejo proxy and reaches GitHub not at all";
            }
            {
              assertion = lib.allUnique secondBrainSandboxPorts
                && !lib.any (port: lib.elem port secondBrainSandboxNever) secondBrainSandboxPorts;
              message = "services.pi-durable.secondBrainSandboxNetwork.sandboxProxy.port and forgeBroker.port must differ from each other and from modelProxy.port, githubProxy.*, capability host proxy ports (searchProxy, mailProxy, remindersProxy, calendarProxy, routinesProxy), page ports and secondBrainServiceNetwork.portForwarderPorts: the network reaches its sandbox proxy and the Forgejo proxy, and nothing else";
            }
          ];

          launchd.user.agents.pi-durable-second-brain-sandbox-proxy.serviceConfig = {
            ProgramArguments = [ tinyproxy "-d" "-c" "${secondBrainSandboxProxyConfig}" ];
            RunAtLoad = true;
            # As the other sandbox proxies: until a VM brings the gateway up
            # the bind fails, tinyproxy exits and launchd retries.
            KeepAlive = true;
            StandardOutPath = "/tmp/pi-durable-second-brain-sandbox-proxy.log";
            StandardErrorPath = "/tmp/pi-durable-second-brain-sandbox-proxy.error.log";
          };

          # tinyproxy's firewall exception is managed once via tinyproxyListens.
          system.activationScripts.extraActivation.text = lib.mkAfter ''
            # === pi-durable second-brain sandbox network isolation (pf) ===
            if ! ${lib.escapeShellArgs secondBrainSandboxPfLoader}; then
              echo "Failed to load the Pi Durable second-brain sandbox network's pf anchor ${secondBrainSandboxPfAnchor}" >&2
              exit 1
            fi
          '';

          launchd.daemons.pi-durable-second-brain-sandbox-pf.serviceConfig =
            pfBootDaemon secondBrainSandboxPfLoader "/var/log/pi-durable-second-brain-sandbox-pf.log";
        })

        # The planning service network's pass to the model proxy: only with
        # the proxy running and the planning anchor loaded.
        (lib.mkIf cfg.planning.modelProxy {
          assertions = [
            {
              assertion = cfg.modelProxy.enable && cfg.planning.enable;
              message = "services.pi-durable.planning.modelProxy requires services.pi-durable.modelProxy.enable and planning.enable: it passes the planning service network to the model proxy in the planning pf anchor";
            }
          ];
        })

        # The workspace supervisor (proxies runbook §11). On the proxies' Nix
        # Node. Its page relays listen on loopback only (each workspace's
        # page, planning's on `planning.relayPort`), so it needs no firewall
        # exception, and a store path is never re-pinned (restarted) by
        # base/homebrew.nix on every activation, as the Homebrew-node agents
        # are. Its VMs are detached and a new supervisor adopts them, so a
        # restart is harmless, but nothing gains from one. Without
        # supervisor.json, `run` exits 1 and KeepAlive retries it at launchd's
        # throttle, as the proxies do; a second supervisor exits 1 too.
        (lib.mkIf cfg.supervisor.enable (lib.mkMerge [
          {
            launchd.user.agents.pi-durable-supervisor.serviceConfig = {
              ProgramArguments = [
                node
                "${checkout}/dist/workspaces/proxies/src/vm-supervisor-main.js"
                "run"
                "--config"
                "${home}/.config/pi-durable/supervisor.json"
              ];
              # HOME for its config, state, grants and sockets. PATH: the same
              # Node first (nix/load-image.sh runs a bare `node` for its
              # Mac-binary check and digest read), then the full nodejs_24's
              # bin for `npm` and `npx`, which the slim Node lacks, plus
              # `pnpm` for `apply`'s `build_commands` (`pnpm install
              # --frozen-lockfile` / `npm ci` during transition and `pnpm run
              # build` / `npm run build`; nodejs_24's `node` links to the same
              # slim binary, so a bare `node` is that Mac Node 24 either way).
              # Then Determinate Nix (`nix eval`, `nix build`), Apple's
              # `container` (/usr/local/bin), then the system tools
              # load-image.sh uses (bash, mktemp, dirname, rm, cat). No
              # Homebrew. No secret: placeholders reach `container` by its
              # environment, never this plist.
              EnvironmentVariables = {
                HOME = home;
                PATH = "${lib.makeBinPath [ pkgs.nodejs-slim_24 pkgs.nodejs_24 pkgs.pnpm ]}:/nix/var/nix/profiles/default/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
              };
              RunAtLoad = true;
              KeepAlive = true;
              StandardOutPath = "/tmp/pi-durable-supervisor.log";
              StandardErrorPath = "/tmp/pi-durable-supervisor.error.log";
            };
          }

          # The follower's signature verifier (durable-pi-workspace#443 task
          # 9; proxies runbook §11.8). A store script naming every tool by
          # store path, linked into /run/current-system/sw/bin, a path that is
          # stable across activations: supervisor.json names it there, so the
          # agent's PATH stays as it is.
          {
            environment.systemPackages = [
              # git's gpg.program for the follower: exactly git's verify
              # invocation, then gpgv against the one keyring (only its keys),
              # with an empty private GNUPGHOME removed after, so ~/.gnupg,
              # gpg-agent and keyboxd are never touched. Anything else exits 2.
              (pkgs.writeShellScriptBin "pi-durable-verify-commit-signature" ''
                keyring=${lib.escapeShellArg cfg.supervisor.follower.keyring}
                if [ "$#" -ne 5 ] || [ "$1" != --keyid-format=long ] || [ "$2" != --status-fd=1 ] \
                  || [ "$3" != --verify ] || [ "$5" != - ]; then
                  echo "pi-durable-verify-commit-signature: only git's --keyid-format=long --status-fd=1 --verify <file> - is accepted" >&2
                  exit 2
                fi
                case $4 in
                  "" | -*)
                    echo "pi-durable-verify-commit-signature: only git's --keyid-format=long --status-fd=1 --verify <file> - is accepted" >&2
                    exit 2
                    ;;
                esac
                if [ ! -f "$keyring" ] || [ ! -r "$keyring" ]; then
                  echo "pi-durable-verify-commit-signature: keyring $keyring is missing or unreadable" >&2
                  exit 1
                fi
                GNUPGHOME=$(${pkgs.coreutils}/bin/mktemp -d) || exit 1
                export GNUPGHOME
                trap '${pkgs.coreutils}/bin/rm -rf -- "$GNUPGHOME"' EXIT
                trap 'exit 129' HUP
                trap 'exit 130' INT
                trap 'exit 143' TERM
                ${pkgs.gnupg}/bin/gpgv --keyring "$keyring" --status-fd=1 "$4" -
              '')
            ];
          }

          (lib.optionalAttrs (options.services ? monitoring) {
            services.monitoring = {
              nodeExporter.textfileDirectories = [ cfg.supervisor.metricsDir ];
              extraAlertRules = supervisorRules;
            };
          })
        ]))

        # One agent per named network, watching a detached anchor VM: it
        # adopts a running one, starts one only when none runs (after the
        # earlier networks' gateways are up, one network at a time), and exits
        # 1 when it ends, for launchd to start a fresh one. It runs `container
        # system start` itself if the runtime isn't answering, bounds every
        # `container` call, and reports its gateway; a missing gateway is
        # alerted on, never acted on. Restarting the agent
        # (KeepAlive, an activation that changes its plist) never touches a
        # running VM, so the bridge stays up. HOME and the system PATH only
        # (Apple's `container`, /usr/local/bin): no secret, mount, volume or
        # grant. The agent runs while its network's service runs: the
        # sandbox's with `enable`, the planning network's with `planning` too.
        # Turning a service off removes the agent but leaves its VM running;
        # `container delete --force net-anchor-<network>` removes it and takes
        # that network's bridge down.
        (lib.mkIf (netAnchorNetworks != [ ]) (lib.mkMerge [
          {
            assertions = [
              {
                assertion = !(cfg.enable && cfg.proxy.network != null) || cfg.proxy.listenAddress != null;
                message = "services.pi-durable.proxy.network requires proxy.listenAddress (and so allowedClients and ipv6Subnet): its anchor holds up that network's gateway";
              }
              {
                assertion = lib.all isNetworkName netAnchorNetworks;
                message = "services.pi-durable.proxy.network, planning.network, planningSandbox.network, sggServiceNetwork.network, sggSandboxNetwork.network, secondBrainServiceNetwork.network and secondBrainSandboxNetwork.network must be container network names: lowercase letters, digits and inner hyphens";
              }
              {
                assertion = lib.length (lib.unique netAnchorNetworks) == lib.length netAnchorNetworks;
                message = "services.pi-durable.planning.network, planningSandbox.network, sggServiceNetwork.network, sggSandboxNetwork.network, secondBrainServiceNetwork.network and secondBrainSandboxNetwork.network must differ from proxy.network and each other: each network has its own gateway and its own anchor";
              }
              {
                assertion = cfg.netAnchor.image != null && isImageRef cfg.netAnchor.image;
                message = "services.pi-durable.netAnchor.image must name an image in the local container store (name[:tag][@sha256:digest]) while any network's anchor runs";
              }
            ];

            launchd.user.agents = lib.listToAttrs (map
              (anchor: lib.nameValuePair (netAnchorAgent anchor.network) {
                serviceConfig = {
                  # Its network, the image, the metrics directory, its own
                  # gateway, then the earlier networks' gateways it waits for
                  # before starting a VM.
                  ProgramArguments = [
                    "/bin/sh"
                    "${./pi-durable-net-anchor.sh}"
                    anchor.network
                    (toString cfg.netAnchor.image)
                    cfg.netAnchor.metricsDir
                    (toString anchor.gateway)
                  ] ++ map toString anchor.earlier;
                  EnvironmentVariables = {
                    HOME = home;
                    PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
                  };
                  RunAtLoad = true;
                  KeepAlive = true;
                  # SIGTERM ends the agent at once and leaves the VM running.
                  ExitTimeOut = 30;
                  StandardOutPath = "/tmp/${netAnchorAgent anchor.network}.log";
                  StandardErrorPath = "/tmp/${netAnchorAgent anchor.network}.error.log";
                };
              })
              netAnchors);
          }

          (lib.optionalAttrs (options.services ? monitoring) {
            services.monitoring = {
              nodeExporter.textfileDirectories = [ cfg.netAnchor.metricsDir ];
              extraAlertRules = netAnchorRules;
            };
          })
        ]))

        # The VM networks' recovery (durable-pi-workspace#418; the proxies
        # runbook §9): when two networks collide, or a network helper is left
        # unable to create its network, the fix is to restart InternetSharing.
        # This lets the primary user (and so Bryan's agents) run exactly that
        # one command line as root without a password: no other process name,
        # signal or binary. Its cost: anything running as that user can drop
        # every VM network at will. It merges with the other sudoers rules
        # (Hermes's operator lines) rather than replacing them.
        # It goes with the service: with `enable` off it adds nothing.
        (lib.mkIf (cfg.enable && cfg.netAnchor.recoverySudo.enable) {
          security.sudo.extraConfig = ''
            # Pi Durable VM network recovery (durable-pi-workspace#418): ${config.system.primaryUser} may restart InternetSharing, which drops every VM network
            ${config.system.primaryUser} ALL=(root) NOPASSWD: /usr/bin/killall InternetSharing
          '';
        })

        # The sampler runs on its own: it reads the workspaces' state
        # directories and its own config, and needs nothing above enabled.
        (lib.mkIf cfg.sampler.enable (lib.mkMerge [
          {
            assertions = [
              {
                assertion = cfg.sampler.tailscaleHttpsPort == null || config.services.tailscale.enable;
                message = "services.pi-durable.sampler.tailscaleHttpsPort requires services.tailscale";
              }
              {
                assertion = !cfg.enable || cfg.sampler.port != cfg.page.port;
                message = "services.pi-durable.sampler.port must differ from services.pi-durable.page.port";
              }
              {
                assertion = !cfg.enable || cfg.sampler.tailscaleHttpsPort == null || cfg.sampler.tailscaleHttpsPort != cfg.page.tailscaleHttpsPort;
                message = "services.pi-durable.sampler.tailscaleHttpsPort must differ from services.pi-durable.page.tailscaleHttpsPort";
              }
            ];

          }

          # Without sampler.json, `run` prints "<file>: does not exist" and
          # exits 1; KeepAlive then retries it at launchd's throttle.
          # `hostAgent = false` removes this agent alone: everything below
          # stays, since the supervisor's relay serves the same port.
          (lib.mkIf cfg.sampler.hostAgent {
            launchd.user.agents.pi-durable-sampler.serviceConfig = {
              ProgramArguments = [
                "${config.homebrew.prefix}/bin/node"
                "${checkout}/dist/workspaces/sampler/src/main.js"
                "run"
                "--config"
                "${home}/.config/pi-durable/sampler.json"
              ];
              EnvironmentVariables = agentEnvironment;
              RunAtLoad = true;
              KeepAlive = true;
              StandardOutPath = "/tmp/pi-durable-sampler.log";
              StandardErrorPath = "/tmp/pi-durable-sampler.error.log";
            };
          })

          (lib.mkIf (cfg.sampler.tailscaleHttpsPort != null) {
            system.activationScripts.extraActivation.text =
              lib.mkAfter (pageRoute "usage sampler's page" cfg.sampler.tailscaleHttpsPort cfg.sampler.port);
          })

          # The sampler's /metrics answers on loopback without the page's
          # Tailscale login; a live sampler exports its readings counter.
          # Prometheus also scrapes it, for OpenCode Go's allowance alerts
          # (durable-pi-workspace#399, #699): the sampler reads each Go
          # window's share from OpenCode's own usage endpoint.
          (lib.optionalAttrs (options.services ? monitoring) {
            services.monitoring.blackbox.contentProbes."Claude usage" = {
              url = "http://127.0.0.1:${toString cfg.sampler.port}/metrics";
              bodyMatches = "(?m)^pi_durable_sampler_readings_total";
            };
            services.monitoring.extraScrapeConfigs = [{
              job_name = "pi-durable-sampler";
              metrics_path = "/metrics";
              static_configs = [{ targets = [ "127.0.0.1:${toString cfg.sampler.port}" ]; }];
            }];
            services.monitoring.extraAlertRules = goAlertRules;
          })
        ]))

        (lib.mkIf (cfg.enable && cfg.sggPrep.enable) {
          assertions = [
            {
              assertion = cfg.sggPrep.intervalSeconds >= 60;
              message = "services.pi-durable.sggPrep.intervalSeconds must be at least 60 seconds";
            }
            {
              assertion = isSafeAbsolutePath cfg.sggPrep.prepDir;
              message = "services.pi-durable.sggPrep.prepDir must be a normalized absolute path without whitespace";
            }
            {
              assertion = isSafeAbsolutePath cfg.sggPrep.privateDir;
              message = "services.pi-durable.sggPrep.privateDir must be a normalized absolute path without whitespace";
            }
            {
              assertion = cfg.sggPrep.privateDir != cfg.sggPrep.prepDir;
              message = "services.pi-durable.sggPrep.privateDir must differ from services.pi-durable.sggPrep.prepDir so cache and drill-down context never enter pi-sgg-vm";
            }
          ];

          launchd.user.agents.pi-durable-sgg-prep.serviceConfig = {
            ProgramArguments = [
              node
              "${checkout}/dist/workspaces/sgg/src/prep/host/main.js"
              "run"
              "--all"
              "--prep-dir"
              cfg.sggPrep.prepDir
              "--private-dir"
              cfg.sggPrep.privateDir
            ];
            EnvironmentVariables = {
              HOME = home;
              PATH = "/opt/homebrew/bin:/run/current-system/sw/bin:/usr/bin:/bin";
              # gws 0.22.5 deletes credentials.enc on Keychain-vs-file mismatch (see hermes.nix).
              GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND = "file";
            };
            StartInterval = cfg.sggPrep.intervalSeconds;
            RunAtLoad = true;
            StandardOutPath = "/tmp/pi-durable-sgg-prep.log";
            StandardErrorPath = "/tmp/pi-durable-sgg-prep.error.log";
          };
        })

        # Independent of `enable` (the paused host SGG service): a nightly
        # host job on Nix's Node. PATH carries git and gpg (signed vault
        # commits), sqlite3 and the `supernote` CLI (uv tool). Nothing secret.
        (lib.mkIf cfg.sggMantaSynthesis.enable (lib.mkMerge [
          {
            assertions = [
              {
                assertion = lib.all isSafeAbsolutePath [
                  cfg.sggMantaSynthesis.vaultDir
                  cfg.sggMantaSynthesis.stateDir
                  cfg.sggMantaSynthesis.metricsDir
                ];
                message = "services.pi-durable.sggMantaSynthesis.vaultDir, stateDir and metricsDir must be normalized absolute paths without whitespace, newlines or shell metacharacters";
              }
            ];

            launchd.user.agents.pi-durable-sgg-manta-synthesis.serviceConfig = {
              ProgramArguments = [
                node
                "${checkout}/dist/workspaces/sgg/src/manta-synthesis/main.js"
                "run"
                "--vault-dir"
                cfg.sggMantaSynthesis.vaultDir
                "--state-dir"
                cfg.sggMantaSynthesis.stateDir
                "--metrics-dir"
                cfg.sggMantaSynthesis.metricsDir
              ];
              EnvironmentVariables = {
                HOME = home;
                PATH = "${home}/.local/share/uv/tools/supernote/bin:${config.homebrew.prefix}/bin:/run/current-system/sw/bin:/usr/bin:/bin";
              };
              StartCalendarInterval = [{
                Hour = cfg.sggMantaSynthesis.hour;
                Minute = cfg.sggMantaSynthesis.minute;
              }];
              ProcessType = "Background";
              LowPriorityIO = true;
              Nice = 10;
              ExitTimeOut = 180;
              StandardOutPath = "/tmp/pi-durable-sgg-manta-synthesis.log";
              StandardErrorPath = "/tmp/pi-durable-sgg-manta-synthesis.error.log";
            };
          }

          (lib.optionalAttrs (options.services ? monitoring) {
            services.monitoring = {
              nodeExporter.textfileDirectories = [ cfg.sggMantaSynthesis.metricsDir ];
              extraAlertRules = sggMantaSynthesisRules;
            };
          })
        ]))

        # A nightly host job on Nix's Node, like the SGG synthesis above but
        # writing into the personal vault. Nothing secret.
        (lib.mkIf cfg.secondBrainMantaSynthesis.enable (lib.mkMerge [
          {
            assertions = [
              {
                assertion = lib.all isSafeAbsolutePath [
                  cfg.secondBrainMantaSynthesis.vaultDir
                  cfg.secondBrainMantaSynthesis.stateDir
                  cfg.secondBrainMantaSynthesis.metricsDir
                ];
                message = "services.pi-durable.secondBrainMantaSynthesis.vaultDir, stateDir and metricsDir must be normalized absolute paths without whitespace, newlines or shell metacharacters";
              }
            ];

            launchd.user.agents.pi-durable-second-brain-manta-synthesis.serviceConfig = {
              ProgramArguments = [
                node
                "${checkout}/dist/workspaces/second-brain/src/manta-synthesis/main.js"
                "run"
                "--vault-dir"
                cfg.secondBrainMantaSynthesis.vaultDir
                "--state-dir"
                cfg.secondBrainMantaSynthesis.stateDir
                "--metrics-dir"
                cfg.secondBrainMantaSynthesis.metricsDir
              ];
              EnvironmentVariables = {
                HOME = home;
                PATH = "${home}/.local/share/uv/tools/supernote/bin:${config.homebrew.prefix}/bin:/run/current-system/sw/bin:/usr/bin:/bin";
              };
              StartCalendarInterval = [{
                Hour = cfg.secondBrainMantaSynthesis.hour;
                Minute = cfg.secondBrainMantaSynthesis.minute;
              }];
              ProcessType = "Background";
              LowPriorityIO = true;
              Nice = 10;
              ExitTimeOut = 180;
              StandardOutPath = "/tmp/pi-durable-second-brain-manta-synthesis.log";
              StandardErrorPath = "/tmp/pi-durable-second-brain-manta-synthesis.error.log";
            };
          }

          (lib.optionalAttrs (options.services ? monitoring) {
            services.monitoring = {
              nodeExporter.textfileDirectories = [ cfg.secondBrainMantaSynthesis.metricsDir ];
              extraAlertRules = secondBrainMantaSynthesisRules;
            };
          })
        ]))

        # Independent of `enable` (the paused host SGG service): a host job on
        # Nix's Node every intervalSeconds, plus the `sgg-agent-tabs` command
        # sgg-tui, sgg-rex-host.sh and interactive shells call. PATH carries
        # ~/.local/bin (manta-review, agy), Homebrew (pi and its node), the Rex
        # Server app bundle's Contents/MacOS (rex) and the system profile (gh,
        # git, sgg-agent-tabs). Nothing secret in the plist, the wrapper or the
        # store.
        (lib.mkIf cfg.sggAgentTabs.enable (lib.mkMerge [
          {
            assertions = [
              {
                assertion = cfg.sggAgentTabs.intervalSeconds >= 60 && cfg.sggAgentTabs.intervalSeconds <= 300;
                message = "services.pi-durable.sggAgentTabs.intervalSeconds must be between 60 and 300 seconds (so SggAgentTabsOverdue's 900 s threshold always spans at least three passes)";
              }
              {
                assertion = builtins.match "[^[:cntrl:]]+" cfg.sggAgentTabs.sessionLabel != null
                  && !lib.hasPrefix "-" cfg.sggAgentTabs.sessionLabel;
                message = "services.pi-durable.sggAgentTabs.sessionLabel must be non-empty, must not start with `-` and must not contain control characters or newlines";
              }
              {
                assertion = lib.all isSafeAbsolutePath [
                  cfg.sggAgentTabs.rexSocketPath
                  cfg.sggAgentTabs.prepDir
                  cfg.sggAgentTabs.privateDir
                  cfg.sggAgentTabs.stateDir
                  cfg.sggAgentTabs.vaultDir
                  cfg.sggAgentTabs.sggCheckoutDir
                  cfg.sggAgentTabs.agentConfigPath
                  cfg.sggAgentTabs.metricsDir
                ];
                message = "services.pi-durable.sggAgentTabs.rexSocketPath, prepDir, privateDir, stateDir, vaultDir, sggCheckoutDir, agentConfigPath and metricsDir must be normalized absolute paths without whitespace, newlines or shell metacharacters";
              }
            ];

            # /run/current-system/sw/bin/sgg-agent-tabs: each default applies
            # only when the caller has not set the variable, and flags win.
            environment.systemPackages = [
              (pkgs.writeShellScriptBin "sgg-agent-tabs" (
                let
                  defaults = {
                    SGG_REX_SERVER = "unix://${cfg.sggAgentTabs.rexSocketPath}";
                    SGG_AGENT_TABS_SESSION = cfg.sggAgentTabs.sessionLabel;
                    SGG_PREP_DIR = cfg.sggAgentTabs.prepDir;
                    SGG_PREP_PRIVATE_DIR = cfg.sggAgentTabs.privateDir;
                    SGG_AGENT_TABS_STATE_DIR = cfg.sggAgentTabs.stateDir;
                    SGG_VAULT_DIR = cfg.sggAgentTabs.vaultDir;
                    SGG_CHECKOUT_DIR = cfg.sggAgentTabs.sggCheckoutDir;
                    AGENT_CONFIG_PATH = cfg.sggAgentTabs.agentConfigPath;
                  };
                in
                lib.concatStrings
                  (lib.mapAttrsToList
                    (name: value: ''
                      default=${lib.escapeShellArg value}
                      export ${name}="''${${name}:-$default}"
                    '')
                    defaults)
                + ''
                  unset default
                  exec ${node} ${lib.escapeShellArg "${checkout}/dist/workspaces/sgg/src/agent-tabs/main.js"} "$@"
                ''
              ))
            ];

            launchd.user.agents.pi-durable-sgg-agent-tabs.serviceConfig = {
              ProgramArguments = [
                node
                "${checkout}/dist/workspaces/sgg/src/agent-tabs/main.js"
                "reconcile"
                "--session"
                cfg.sggAgentTabs.sessionLabel
                "--rex-server"
                "unix://${cfg.sggAgentTabs.rexSocketPath}"
                "--prep-dir"
                cfg.sggAgentTabs.prepDir
                "--private-dir"
                cfg.sggAgentTabs.privateDir
                "--state-dir"
                cfg.sggAgentTabs.stateDir
                "--vault-dir"
                cfg.sggAgentTabs.vaultDir
                "--sgg-dir"
                cfg.sggAgentTabs.sggCheckoutDir
                "--agent-config"
                cfg.sggAgentTabs.agentConfigPath
                "--metrics-dir"
                cfg.sggAgentTabs.metricsDir
              ];
              EnvironmentVariables = {
                HOME = home;
                PATH = lib.concatStringsSep ":" [
                  "${home}/.local/bin"
                  "${config.homebrew.prefix}/bin"
                  "${home}/Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS"
                  "/run/current-system/sw/bin"
                  "/usr/bin"
                  "/bin"
                ];
              };
              StartInterval = cfg.sggAgentTabs.intervalSeconds;
              RunAtLoad = true;
              ProcessType = "Background";
              LowPriorityIO = true;
              Nice = 10;
              ExitTimeOut = 60;
              StandardOutPath = "/tmp/pi-durable-sgg-agent-tabs.log";
              StandardErrorPath = "/tmp/pi-durable-sgg-agent-tabs.error.log";
            };
          }

          (lib.optionalAttrs (options.services ? monitoring) {
            services.monitoring = {
              nodeExporter.textfileDirectories = [ cfg.sggAgentTabs.metricsDir ];
              extraAlertRules = sggAgentTabsRules;
            };
          })
        ]))

        # Independent of `enable` (the paused host SGG service): Routine
        # Runner's one-way vault projection, a pass every intervalSeconds on
        # Nix's Node, started through its hardened launcher (TCC, above). Its
        # run script's PATH carries the system profile's git, Homebrew's gpg
        # (signed vault commits), /usr/bin's ssh (the push) and brctl
        # (downloading evicted iCloud Drive files). Nothing secret.
        (lib.mkIf cfg.routinesSync.enable (lib.mkMerge [
          {
            assertions = [
              {
                assertion = cfg.routinesSync.intervalSeconds >= 60;
                message = "services.pi-durable.routinesSync.intervalSeconds must be at least 60 seconds";
              }
              {
                assertion = isSafeAbsoluteDirWithSpaces cfg.routinesSync.sourceDir;
                message = "services.pi-durable.routinesSync.sourceDir must be a normalized absolute path without newlines or shell metacharacters (spaces and `~` inside a segment are allowed)";
              }
              {
                assertion = lib.all isSafeAbsolutePath [
                  cfg.routinesSync.vaultDir
                  cfg.routinesSync.metricsFile
                ];
                message = "services.pi-durable.routinesSync.vaultDir and metricsFile must be normalized absolute paths without whitespace, newlines or shell metacharacters";
              }
              {
                assertion = lib.hasSuffix ".prom" cfg.routinesSync.metricsFile;
                message = "services.pi-durable.routinesSync.metricsFile must end in `.prom`: node_exporter's textfile collector reads only those";
              }
              {
                assertion = !lib.hasPrefix "${cfg.routinesSync.vaultDir}/" cfg.routinesSync.sourceDir
                  && !lib.hasPrefix "${cfg.routinesSync.sourceDir}/" cfg.routinesSync.vaultDir
                  && cfg.routinesSync.sourceDir != cfg.routinesSync.vaultDir;
                message = "services.pi-durable.routinesSync.sourceDir and vaultDir must not contain each other: the projection reads one and commits the other";
              }
            ];

            # Through its hardened launcher (TCC, above); HOME and PATH come
            # from its run script.
            launchd.user.agents.pi-durable-routines-sync.serviceConfig = {
              ProgramArguments = [ routinesSyncLauncher.launcherPath ];
              StartInterval = cfg.routinesSync.intervalSeconds;
              RunAtLoad = true;
              ProcessType = "Background";
              LowPriorityIO = true;
              Nice = 10;
              ExitTimeOut = 120;
              StandardOutPath = "/tmp/pi-durable-routines-sync.log";
              StandardErrorPath = "/tmp/pi-durable-routines-sync.error.log";
            };

            environment.etc."pi-durable-routines-sync/run.sh".source = routinesSyncRunScript;

            system.activationScripts.extraActivation.text = routinesSyncLauncher.activation;
          }

          (lib.optionalAttrs (options.services ? monitoring) {
            services.monitoring = {
              nodeExporter.textfileDirectories = [ (dirOf cfg.routinesSync.metricsFile) ];
              extraAlertRules = routinesSyncRules;
            };
          })
        ]))
      ];
    };

  # NixOS stub per repository convention: the pilot runs on Studio only.
  flake.modules.nixos.pi-durable = { };
}
