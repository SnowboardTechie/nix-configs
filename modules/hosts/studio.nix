# Host configuration: studio (Home Server and Personal Desktop Mac)
#
# Features: fonts, nix-settings, zsh, homebrew, editors, git, cli-tools, personal desktop
# Services: Hermes (with a nightly NAS backup), the bot service's encrypted NAS
# backup, the voice service, NAS share mounts, ollama, open-webui, monitoring, fseventsd
# watchdog, scheduled Nix GC, smb-mount, iCloud backup, Artifact Shelf, SGG Rex host,
# Studio Ops Rex host, Planning Rex host, Manta bridge, Supernote Private Cloud,
# the snowboardtechie.com quote sync
# (Dashy and supernote-nas-backup retired, kept imported and disabled for rollback.)
# (Pi Durable SGG pre-review enabled for commissioning 2026-10-16; now commissioned.)
# (oMLX imported for an isolated GLM-5.3-Flash trial; disabled until commissioning.)
# (Obsidian Headless Sync and the vault Git backup were retired 2026-09-16. Since 2026-10-31
# ~/second-brain is the personal second brain again, synced only by agents committing to
# Forgejo; neither service is re-enabled.)
# Host-specific: Media server tools (cloudflared, etc.)
{ inputs, ... }:
{
  flake.modules.darwin.studio = { config, lib, pkgs, ... }: {
    imports = with inputs.self.modules.darwin; [
      # Base features
      fonts
      nix-settings
      zsh
      homebrew
      editors
      git
      cli-tools
      personal-desktop
      element
      # Service modules
      ollama
      open-webui
      monitoring
      fseventsd-watchdog
      nix-gc
      nas-storage-health
      nas-mounts
      smb-mount
      superwhisper
      icloud-backup
      hermes
      hermes-nas-backup
      pi-bots
      pi-bots-backup
      pi-bots-voice
      dashy
      artifact-shelf
      summit-point-gallery
      pi-durable
      sgg-rex
      studio-rex
      planning-rex
      manta-bridge
      supernote-private-cloud
      supernote-nas-backup
      snowboardtechie-said-sync
      omlx
    ];

    # === Core System Settings ===

    # Set primary user for homebrew and other user-specific options
    system.primaryUser = "bryan";

    # Platform
    nixpkgs.hostPlatform = "aarch64-darwin";

    # System state version
    system.stateVersion = 4;

    # Allow unfree packages
    nixpkgs.config.allowUnfree = true;

    # Add Homebrew to system PATH
    environment.systemPath = [ "/opt/homebrew/bin" ];

    # `adb`, for sideloading Tailscale and the `.snplg` plugin onto the
    # Supernote Manta over USB-C (the Manta bridge plan, 2026-12-14).
    environment.systemPackages = [ pkgs.android-tools ];

    # === Enable Services ===

    services.ollama = {
      enable = true;
      contextLength = 1048576;
      numParallel = 1;
      tailscaleServe = true;
    };
    services.open-webui = {
      enable = true;
      # Through the Cloudflare Tunnel, as people reach it.
      publicUrl = "https://ai.thompson.codes";
    };
    services.monitoring.enable = true;
    services.smb-mount.enable = true;
    services.superwhisper.enable = true;
    services.tailscale.enable = true;
    services.icloud-backup.enable = true;
    services.hermes = {
      enable = true;
      secureHome = true;
      # Bryan's Hermes is retired after second-brain (Bob-only) went live
      # (durable-pi-workspace#421, 2026-12-08); headlessInstances.traci remains.
      gateway.enable = false;
      desktop.enable = false;
      autoUpdate = {
        enable = false;
        calendar = { Hour = 4; Minute = 0; };
        # Automated Matrix notifications retired in durable-pi-workspace#645.
        notifications = {
          enable = false;
          target = "matrix";
          mention = "@bryan:snowboardtechie.com";
        };
      };
      dashboard = {
        enable = false;
        host = "100.121.238.48";
        port = 9119;
        tailscale = {
          enable = false;
          httpsPort = 443;
          proxyPort = 9122;
        };
      };
      headlessInstances.traci = {
        user = "traci";
        homeDirectory = "/Users/traci";
        # Bryan's agents repair this instance without a sudo password.
        operator = "bryan";
        gateway.enable = true;
        autoUpdate = {
          enable = true;
          calendar = { Weekday = 0; Hour = 5; Minute = 0; };
          # Automated Matrix notifications retired in durable-pi-workspace#645.
          notifications = {
            enable = false;
            target = "matrix";
            mention = "@bryan:snowboardtechie.com";
          };
        };
        serve = {
          enable = true;
          host = "127.0.0.1";
          port = 9120;
          tailscale = {
            enable = true;
            httpsPort = 9120;
            proxyPort = 9121;
          };
        };
      };
    };

    # Bryan's NAS share, mounted by Nix for the backups and the write probe
    # (smb-mount owns only the media share). The password comes from the login
    # keychain.
    services.nas-mounts = {
      enable = true;
      shares.Bryan = {
        url = "//bryan@192.168.1.3/Bryan";
        mountPoint = "/Users/bryan/NAS/Bryan";
      };
    };

    # The bot service (bryan/pi-bots), run from its checkout. Its health file
    # feeds node_exporter and the PiBots* alert rules.
    services.pi-bots = {
      enable = true;
      homeserver = "https://matrix.snowboardtechie.com";
      # The SGG preview watchdog runs as one of its jobs here.
      alerts.sggPreviewWatchdog = true;
    };

    # The voice service (bryan/pi-bots-voice), run from its checkout
    # ~/code/pi-bots-voice on the venv's own interpreter, which activation
    # allows through the application firewall (WebRTC audio is UDP). Loopback
    # 7860 (its config's server.port), published tailnet-only over HTTPS on the
    # same port; that Serve entry was made by hand on 2026-11-16.
    services.pi-bots-voice = {
      enable = true;
      tailscaleHttpsPort = 7860;
    };

    # Nightly encrypted (age) archive of the bot service's state and secrets on
    # the NAS. Only the public key is here; the identity stays in ~/.secrets on
    # the Studio, never on the NAS.
    services.pi-bots-backup = {
      enable = true;
      ageRecipients = [ "age1cw3x6qq5lnhr2wkxu5z6u5wcr8kcvmz3weprxp9934pzh7jvndlsxrrh4s" ];
      ageIdentity = "/Users/bryan/.secrets/pi-bots-backup/age-identity.txt";
      mountPoint = "/Users/bryan/NAS/Bryan";
      destDir = "/Users/bryan/NAS/Bryan/Backups/pi-bots";
      # 01:30, before the nightly 02:00-05:30 media traffic that fills the NAS's
      # 1 Gbps link and timed out the read-back from 2026-12-04 to 12-16.
      hour = 1;
      minute = 30;
    };

    # Retired 2026-12-16 for services.supernote-private-cloud; kept imported for rollback.
    services.supernote-nas-backup = {
      enable = false;
      mountPoint = "/Users/bryan/NAS/Bryan";
      destDir = "/Users/bryan/NAS/Bryan/Backups/supernote";
    };

    # Nightly copy of Bryan's Hermes state (disabled with Bryan's Hermes
    # retirement on 2026-12-08, durable-pi-workspace#421).
    services.hermes-nas-backup = {
      enable = false;
      mountPoint = "/Users/bryan/NAS/Bryan";
      destDir = "/Users/bryan/NAS/Bryan/Backups/hermes";
      keep = 7;
      hour = 3;
      notifications = {
        enable = false;
        target = "matrix";
        mention = "@bryan:snowboardtechie.com";
      };
    };

    services.dashy =
      let
        monitoring = config.services.monitoring;
        tailnetUrl = port: "https://${monitoring.tailscaleServe.hostName}:${toString port}";
      in
      {
        # Dashy (:8088/:8089) is retired on Studio in favor of the dedicated
        # `studio-rex` Rex host's Home tab (durable-pi-workspace#642). Keep the
        # module imported and configured with `enable = false` as the rollback path.
        enable = false;
        # Loopback only; Tailscale Serve publishes it tailnet-only over HTTPS on
        # the same port number (it listened on the tailnet address over plain
        # HTTP until 2026-11-03).
        host = "127.0.0.1";
        tailscaleHttpsPort = 8088;
        # Derived so the portal links follow the authoritative monitoring ports,
        # which Tailscale Serve publishes tailnet-only over HTTPS.
        grafanaBaseUrl = tailnetUrl monitoring.grafana.port;
        prometheusUrl = tailnetUrl monitoring.prometheus.port;
        alloyUrl = tailnetUrl monitoring.alloy.port;
        # All Pi Durable web UIs — SGG (#632), Sampler (#642), and Planning
        # (#645) — are retired in favor of `sgg-rex`, `studio-rex`, and
        # `planning-rex`, while :8790, :8791, and :8792 stay served for
        # `/api/*` and Prometheus's `/metrics` probes.
        piDurableLinks = [ ];
        dailyLinks = [
          {
            title = "Artifact Shelf";
            description = "Pages and visuals Hermes made for you";
            url = "${tailnetUrl config.services.artifact-shelf.tailscaleHttpsPort}/";
            icon = "🗂️";
            statusName = "Artifact Shelf";
          }
          {
            title = "Pi Bots Voice";
            description = "Talk to a bot out loud (the test page)";
            url = "${tailnetUrl config.services.pi-bots-voice.tailscaleHttpsPort}/client/";
            icon = "🎙️";
            statusName = "Pi Bots Voice";
          }
        ];
      };

    # Artifact Shelf: one page holding every visual artifact Hermes prepares,
    # each at a stable URL (publish with `artifact-shelf publish`). Loopback
    # Caddy on 8092, published tailnet-only over HTTPS on the same port. On
    # 2026-11-06 Serve held 443, 8088, 8790, 8791, 9090, 9120, 10443-10445
    # (previews), 11434, 12345 and 33000; nothing listened on 8092.
    services.artifact-shelf = {
      enable = true;
      tailscaleHttpsPort = 8092;
      baseUrl = "https://${config.services.monitoring.tailscaleServe.hostName}:${toString config.services.artifact-shelf.tailscaleHttpsPort}";
    };

    # Loopback-only static review service for the Summit Point website
    # concept preview. Only summitpoint.thompson.codes reaches it, through the
    # existing remotely managed Cloudflare Tunnel; other hosts get a 404.
    # Content is published by the site repo's scripts/publish-review.sh into
    # an immutable releases/<sha>/ directory, never from a working tree.
    services.summit-point-gallery.enable = true;

    # Pi Durable SGG pre-review (dedicated ~/.local/share/pi-durable/sgg-deployment checkout). Enabled
    # 2026-10-16 for commissioning, after Apple `container` 1.5.0 was approved
    # and installed from Apple's signed installer (pinned; upgrades are
    # deliberate). The agent starts paused and holds every side effect until
    # its own gates are recorded; see modules/services/AGENTS.md.
    services.pi-durable = {
      enable = true;
      # SGG's cut-over (durable-pi-workspace#555, step 4): the host SGG
      # service's agent is gone; SGG runs in its VMs under the VM supervisor,
      # whose port forwarder serves the page on the same loopback 8790, so the
      # Serve route on 8790 and the `SGG pre-review` probe stay. The sandbox
      # network's anchor no longer passes the model proxy (8892) or the push
      # listener (8893): it keeps tinyproxy, the replay proxy and the Forgejo
      # proxy for the host's leftovers until they are deleted. No rollback
      # from here (the slice plan's "The rollback").
      hostAgent = false;
      # `container network create --internal pi-durable-sgg`: its gateway and
      # subnets. The gateway exists only while a VM is attached; tinyproxy
      # retries until the first one, then keeps its socket across VM churn.
      # pf confines both subnets to the proxy.
      proxy.network = "pi-durable-sgg";
      proxy.listenAddress = "192.168.128.1";
      proxy.allowedClients = [ "192.168.128.0/24" ];
      proxy.ipv6Subnet = "fd85:1c07:74fb:2dc7::/64";
      # Free tailnet HTTPS port (Serve held 443, 9120, 10443 and 11434).
      page.tailscaleHttpsPort = 8790;
      # Model-provider proxy (durable-pi-workspace#268; the application's
      # workspaces/proxies/OPERATIONS.md) on the gateway at the default 8892,
      # which must equal `listen.port` in ~/.config/pi-durable/model-proxy.json.
      # It exits 1 until that file exists; launchd retries.
      modelProxy.enable = true;
      # GitHub write proxy (durable-pi-workspace#268; OPERATIONS.md §7): its
      # API route on a Unix socket, and (slice 3) case VMs' pushes and
      # signature requests on the gateway at the default 8893, which must
      # equal `push.listen.port` in ~/.config/pi-durable/github-proxy.json.
      # Without that `push` block it opens no port. It exits 1 until the file
      # exists; launchd retries.
      githubProxy.enable = true;
      # The VM networks' anchors (durable-pi-workspace#418): with
      # `proxy.network` and `planning.network` set, one agent per network
      # keeps an idle, detached VM (`net-anchor-<network>`) attached, so
      # neither bridge goes down and the two never share a bridge unit. The
      # sandbox network's anchor comes first: the planning anchor starts a VM
      # only once the sandbox gateway is on the host. Each reports its
      # gateway, and an attached anchor without one raises an alert for a
      # person (never an automatic restart). The VM outlives its agent:
      # restarting or disabling the agent leaves it running, and `container delete --force net-anchor-<network>` removes
      # it, taking that network's bridge down. The image must already be in
      # Studio's local `container` image store (`container image list`); the
      # anchors never build or pull it. It is the planning agent image the
      # deployment builds. Changing it does not replace a running anchor: the
      # new image is used only once that VM is gone (removed by hand, or a
      # restart of Studio). Before the image is removed from the store, set
      # this to an image that is present and run update-system, so no anchor
      # is left needing an image that is gone.
      netAnchor.image = "pi-durable-planning-agent:30bade4";
      # Passwordless `sudo /usr/bin/killall InternetSharing` only, the VM networks' recovery (durable-pi-workspace#418).
      netAnchor.recoverySudo.enable = true;
      # Replay proxy (durable-pi-workspace#21) for the evaluation's replay VMs,
      # on the gateway at the default 8889, which must equal `sandbox.proxy`'s
      # port in ~/.config/pi-durable/replay.json. Its allowlist is the package
      # hosts only: GitHub is denied by design.
      replayProxy.enable = true;
      # Forge broker (durable-pi-workspace#48; OPERATIONS.md §8) on both
      # gateways at the default 8894, which must equal `listen.port` in
      # ~/.config/pi-durable/forge-broker.json (its `listen.hosts` both
      # gateways). It exits 1 until the file exists; launchd retries.
      forgeBroker.enable = true;
      # Capability host proxies (durable-pi-workspace#495, #496, #555): Search
      # (8901, keyless `exa-mcp` for `second-brain`, zero new secrets) and Mail
      # (8902) on Nix's Node, and Reminders (8903) and Calendar (8904) as signed
      # Swift binaries started directly by launchd
      # (~/.local/bin/reminders-proxy and ~/.local/bin/calendar-proxy) so macOS
      # TCC binds each EventKit grant to its binary path. Mail proxy stays
      # disabled on Studio to minimize secrets (no IMAP app password).
      searchProxy.enable = true;
      mailProxy.enable = false;
      remindersProxy.enable = true;
      calendarProxy.enable = true;
      # Routines proxy (8905, durable-pi-workspace vault
      # 2026-12-20-routine-runner-app-and-second-brain-sync-plan.md): Bob's
      # MCP view of Routine Runner's iCloud Drive container, on Nix's Node, no
      # secret. It exits 1 until ~/.config/pi-durable/routines-proxy.json exists.
      routinesProxy.enable = true;
      # Planning on VMs (durable-pi-workspace#48, #535): `container network
      # create --internal --subnet 192.168.129.0/24 pi-durable-planning`, its
      # gateway and subnets. The VM supervisor runs planning's VMs; its port
      # forwarder for planning's page binds the default loopback 8792. pf
      # confines the network to the forge broker, the model proxy and the SSH
      # port forwarders. Free tailnet HTTPS
      # port 8792 (2026-11-10 Serve held 443, 8088, 8092, 8790, 8791, 9090,
      # 9120, 10443, 12345 and 33000; nothing listened on 8792).
      planning = {
        enable = true;
        network = "pi-durable-planning";
        listenAddress = "192.168.129.1";
        allowedClients = [ "192.168.129.0/24" ];
        ipv6Subnet = "fdd2:4a0c:729f:fb6::/64";
        tailscaleHttpsPort = 8792;
        # The SSH port forwarders' ports on the planning gateway, one per
        # planning sandbox VM: 8896 (the relay leg's probe port for
        # durable-pi-workspace#421, then pi-planning-work's) and 8897
        # (pi-planning-judge's; durable-pi-workspace#535).
        workspaceRelayPorts = [ 8896 8897 ];
        # The planning network reaches the model proxy (8892) on its gateway,
        # for the sampler's VM (durable-pi-workspace#443). The proxy binds it
        # once model-proxy.json's `listen` names 192.168.129.1.
        modelProxy = true;
      };
      # Planning's sandbox network (durable-pi-workspace#535): `container
      # network create --internal --subnet 192.168.130.0/24
      # pi-durable-planning-sandbox` (made 2026-11-18, no VM on it), for
      # pi-planning-work and pi-planning-judge alone. Its anchor VM comes
      # third, after the other two networks' gateways are up. pf passes it to
      # its sandbox proxy (8888 on 192.168.130.1) and the Forgejo proxy
      # (8894), which binds this gateway once forge-broker.json's
      # `listen.hosts` names it, and nothing else.
      planningSandbox = {
        enable = true;
        network = "pi-durable-planning-sandbox";
        listenAddress = "192.168.130.1";
        allowedClients = [ "192.168.130.0/24" ];
        ipv6Subnet = "fd17:b92:207f:9aa0::/64";
      };
      # SGG's service network (durable-pi-workspace#555): `container network
      # create --internal --subnet 192.168.131.0/24 pi-durable-sgg-service`
      # (made 2026-11-19, no VM on it), for SGG's service VM `pi-sgg-vm`. Its
      # anchor VM comes fourth. pf passes it to the model proxy (8892), the
      # GitHub proxy's service listener (8899), the Forgejo proxy (8894) and the
      # SSH port forwarders for SGG's sandbox VMs (8896 pi-sgg-work, 8897
      # pi-sgg-judge, 8898 pi-sgg-replay for its window), and nothing else.
      # Each host proxy binds 192.168.131.1 once its config's `listen` names
      # it. The existing `pi-durable-sgg` network was the host SGG service's;
      # since the cut-over it serves only the host's leftovers.
      sggServiceNetwork = {
        enable = true;
        network = "pi-durable-sgg-service";
        listenAddress = "192.168.131.1";
        allowedClients = [ "192.168.131.0/24" ];
        ipv6Subnet = "fdea:1c81:a6f0:ec26::/64";
        portForwarderPorts = [ 8896 8897 8898 ];
        # SGG has no Matrix bot (Bob-only Matrix policy, 2026-12-08); Mail (8902)
        # and Calendar (8904) passes stay off on SGG's service network.
        mailProxy = false;
        calendarProxy = false;
      };
      # SGG's sandbox network (durable-pi-workspace#555): `container network
      # create --internal --subnet 192.168.132.0/24 pi-durable-sgg-sandbox`
      # (made 2026-11-19, no VM on it), for pi-sgg-work, pi-sgg-judge and
      # pi-sgg-replay. Its anchor VM comes fifth. Its sandbox proxy
      # (192.168.132.1:8888) has today's allowlist and forwards
      # github-read.sgg.internal to the GitHub proxy's read listener
      # (192.168.132.1:8900); its replay proxy (8889) has the package hosts
      # alone. pf passes it to those two and the Forgejo proxy (8894), never
      # the read listener.
      sggSandboxNetwork = {
        enable = true;
        network = "pi-durable-sgg-sandbox";
        listenAddress = "192.168.132.1";
        allowedClients = [ "192.168.132.0/24" ];
        ipv6Subnet = "fd37:8205:5db:3582::/64";
      };
      # Second-brain's service network (durable-pi-workspace#480, #495, #496):
      # `container network create --internal --subnet 192.168.133.0/24
      # pi-durable-second-brain-service` (made 2026-12-06), for
      # `pi-second-brain-vm`. Its anchor VM comes sixth. pf passes it to the
      # model proxy (8892), the Forgejo proxy (8894), the SSH port forwarder
      # for `pi-second-brain-work` (8896), and the active capability host
      # proxies (keyless Search 8901, Reminders 8903, Calendar 8904, Routines
      # 8905), and nothing else (Mail 8902 stays off to minimize secrets; never
      # a sandbox proxy, replay proxy or GitHub proxy).
      secondBrainServiceNetwork = {
        enable = true;
        network = "pi-durable-second-brain-service";
        listenAddress = "192.168.133.1";
        allowedClients = [ "192.168.133.0/24" ];
        ipv6Subnet = "fd4a:c330:c4cd:c1c::/64";
        portForwarderPorts = [ 8896 ];
        searchProxy = true;
        mailProxy = false;
        remindersProxy = true;
        calendarProxy = true;
        routinesProxy = true;
      };
      # Second-brain's sandbox network (durable-pi-workspace#480): `container
      # network create --internal --subnet 192.168.134.0/24
      # pi-durable-second-brain-sandbox` (made 2026-12-06), for
      # `pi-second-brain-work`. Its anchor VM comes seventh. pf passes it only
      # to its sandbox proxy (8888, package registries only) and the Forgejo
      # proxy (8894), never the model proxy, capability proxies, GitHub proxy
      # or port forwarder.
      secondBrainSandboxNetwork = {
        enable = true;
        network = "pi-durable-second-brain-sandbox";
        listenAddress = "192.168.134.1";
        allowedClients = [ "192.168.134.0/24" ];
        ipv6Subnet = "fd3d:2650:bbac:dd36::/64";
      };
      # The workspace supervisor (durable-pi-workspace#443; the proxies
      # runbook §11): starts the sampler's VM from its definition and relays
      # its page. It exits 1 until ~/.config/pi-durable/supervisor.json exists;
      # launchd retries.
      supervisor.enable = true;
    };

    # Shared Claude usage sampler (#236; the application's
    # workspaces/sampler/OPERATIONS.md). Runs from the same deployment
    # checkout and refuses to start until the coordinator has written
    # ~/.config/pi-durable/sampler.json, whose page.port must be 8791.
    # The host agent is off since the cut-over (durable-pi-workspace#443):
    # the sampler runs in its VM under the supervisor, whose relay serves
    # its page on the same port. The route, probe, scrape and alerts stay.
    # Turning it back on (the slice's rollback) needs the relay's port
    # free: see the application's workspaces/proxies/OPERATIONS.md §11.
    services.pi-durable.sampler = {
      enable = true;
      hostAgent = false;
      port = 8791;
      # Free tailnet HTTPS port (2026-11-01 Serve held 443, 8790, 9090, 9120,
      # 10443, 11434, 12345 and 33000; nothing listened on 8791).
      tailscaleHttpsPort = 8791;
    };

    # Supernote Manta bridge: loopback 8794, tailnet HTTPS on the same port
    # (8794 free on 2026-12-14), and vault sync: curated sgg and second-brain
    # PDFs uploaded to the Private Cloud every 15 minutes. See
    # modules/services/AGENTS.md.
    services.manta-bridge = {
      enable = true;
      port = 8794;
      tailscaleHttpsPort = 8794;
      vaultSync.enable = true;
      # X bookmarks and Share Sheet clips into ~/second-brain/Readings/Queue/
      # (durable-pi-workspace vault 2026-12-17-reading-queue-and-x-bookmarks-plan.md).
      readingQueue.enable = true;
    };

    # Supernote Open Private Cloud: loopback 8795, tailnet HTTPS on the same port
    # (8795 free on 2026-12-16), local VFS mirror for `manta-review notes`,
    # and verified daily iCloud Drive backup (`~/Documents/Supernote Private Cloud`).
    services.supernote-private-cloud = {
      enable = true;
      port = 8795;
      tailscaleHttpsPort = 8795;
      baseUrl = "https://${config.services.monitoring.tailscaleServe.hostName}:8795";
      icloudBackup.enable = true;
    };

    # Hourly sync of Bryan's X posts to snowboardtechie.com/said.json, run from
    # ~/code/snowboardtechie-site with its own dedicated read-only X Bearer
    # token (~/.secrets/snowboardtechie-site/x-bearer.env, read at run).
    services.snowboardtechie-said-sync.enable = true;

    # Host-side SGG Meeting Prep scheduled job (durable-pi-workspace#665).
    services.pi-durable.sggPrep.enable = true;

    # Overnight SGG Manta synthesis: at 02:00 the day's handwritten notes and
    # marked vault PDFs become a draft in ~/code/sgg/vault/drafts/.
    services.pi-durable.sggMantaSynthesis.enable = true;

    # Overnight second-brain Manta synthesis: at 02:05 the day's personal
    # handwritten notes and marked vault PDFs become a draft in ~/second-brain.
    services.pi-durable.secondBrainMantaSynthesis.enable = true;

    # SGG Rex Agent Tabs reconciler: every 2 minutes it opens or resumes
    # pre-briefed Meeting Prep, PR pre-review, returned Manta markup and
    # Morning Brief agent tabs in the `SGG Agent Tabs` session on sgg-rex,
    # and installs the `sgg-agent-tabs` command sgg-tui's `p` hotkey calls.
    services.pi-durable.sggAgentTabs.enable = true;

    # Routine Runner's vault sync: every 15 minutes the app's iCloud Drive
    # container becomes ~/second-brain/routines/ (one way), committed signed
    # and pushed.
    services.pi-durable.routinesSync.enable = true;

    # Dedicated SGG Rex host (durable-pi-workspace#632): supervises
    # `sgg-rex-host.sh run` under launchd KeepAlive so the `SGG Pre-Review`
    # session (Reviews, Dependencies, Audit Fixes, Feed & Metrics tabs running
    # `~/.local/bin/sgg-tui`) stays online across reboots at `sgg-rex`.
    services.sgg-rex.enable = true;

    # Dedicated Studio Ops Rex host (durable-pi-workspace#642): supervises
    # `studio-rex-host.sh run` under launchd KeepAlive so the `Studio Ops`
    # session (Home, Alerts, Updates, Usage tabs running `~/.local/bin/studio-tui`)
    # stays online across reboots at `studio-rex`, replacing Dashy (:8088),
    # the Sampler HTML UI (:8791), and Steve's alert-only Matrix rooms.
    services.studio-rex.enable = true;

    # Dedicated Planning Rex host (durable-pi-workspace#645): supervises
    # `planning-rex-host.sh run` under launchd KeepAlive so the `Planning`
    # session (Plans, Decisions, Threads, Activity tabs running
    # `~/.local/bin/planning-tui`) stays online across reboots at
    # `planning-rex`, replacing the retired Planning web UI (:8792) and
    # Planning Matrix outbox.
    services.planning-rex.enable = true;

    # oMLX trial server (docs/omlx-glm53-trial.md): an on-demand, loopback-only
    # second inference runtime for GLM-5.3-Flash with SSD expert offload.
    # Disabled until the reviewed runtime and checkpoint are approved,
    # installed and verified; Ollama, its routes and every client stay as they
    # are. Port 8000 had no listener on 2026-10-16.
    services.omlx = {
      enable = false;
      port = 8000;
      stateDir = "/Users/${config.system.primaryUser}/.local/share/omlx-trial";
      memoryGuard = "safe";
      ssdCacheGB = 20;
    };

    # === Service Health & UNRAID NAS Monitoring ===

    # Alert delivery: Prometheus evaluates rules → Alertmanager (real, on
    # localhost:9093) dedups/routes → email via smtp2go. Requires one secret:
    #   ~/.secrets/grafana-smtp-password   (smtp2go password, shared with Grafana)
    # The retired `studio-alerts` Matrix webhook (pi-bots/Steve) was removed in
    # durable-pi-workspace#642 in favor of the `studio-rex` Alerts tab; email
    # remains the out-of-band pager and `services.monitoring.alertWebhook` stays
    # available in `monitoring.nix` if another webhook is ever needed.
    services.monitoring.alertEmail = "bryan@snowboardtechie.com";

    # Studio host policy: keep Grafana clear of the 3000/3001 development-server
    # range. The monitoring module's reusable default stays 3000.
    services.monitoring.grafana.port = 33000;

    # Every monitoring listener is loopback-only. Grafana (33000), Prometheus
    # (9090) and the Alloy UI (12345) are published tailnet-only over HTTPS on
    # the same port numbers (Serve also holds 443, 8790, 9120, 10443 and TCP
    # 11434).
    services.monitoring.tailscaleServe = {
      enable = true;
      hostName = "bryans-mac-studio.tail5ba690.ts.net";
    };

    # Status-only probes. Every service with a Studio Home tile has a content
    # probe instead, which its dot reads.
    services.monitoring.blackbox.targets = [
      "http://192.168.1.3/login" # UNRAID Web UI (avoids / → /Main → /login redirects)
    ];

    # Probes that must also see the right content. Each service's module adds
    # its own (Dashy, Artifact Shelf, the Pi Durable pages, Hermes, Ollama,
    # Open WebUI and the monitoring stack); Jellyfin and Plex are Studio-only
    # casks and Tailscale comes from nix-darwin's built-in module, so theirs
    # are here.
    services.monitoring.blackbox.contentProbes = {
      Jellyfin = {
        url = "http://127.0.0.1:8096/health";
        bodyMatches = "^Healthy\\s*$";
      };
      # On the tailnet address Studio Home links to; /web/index.html avoids
      # the /web redirect.
      Plex = {
        url = "http://100.121.238.48:32400/web/index.html";
        bodyMatches = "[Pp]lex";
      };
      # Local Quad100 status API; proves tailscaled is answering on
      # 100.100.100.100 and its backend state is Running (not stopped or
      # logged out).
      Tailscale = {
        url = "http://100.100.100.100/api/data";
        bodyMatches = "\"Status\":\\s*\"Running\"";
      };
    };

    services.monitoring.extraScrapeConfigs = [
      {
        job_name = "unraid-node";
        static_configs = [{
          targets = [ "192.168.1.3:9100" ];
          labels = { host = "unraid"; };
        }];
      }
      {
        job_name = "unraid-cadvisor";
        static_configs = [{
          targets = [ "192.168.1.3:6666" ];
          labels = { host = "unraid"; };
        }];
      }
    ];

    # fseventsd grew to 12 GB and a full core over 32 days of uptime
    # (2026-11-02), freezing Claude Code and other file watchers. The watchdog
    # exports its memory and CPU, alerts through the pipeline above (email via
    # Alertmanager and the `studio-rex` Alerts tab), adds an "fseventsd" Grafana
    # dashboard and restarts it after 15 minutes over a limit, at most hourly.
    # Defaults: restart above 2 GiB or 90% of a core, warn above 1 GiB or 80%.
    services.fseventsd-watchdog.enable = true;

    # Weekly Nix garbage collection (Sunday 04:30): prunes nix-darwin system
    # generations beyond the newest 10 and runs `nix store gc` so unreferenced
    # store paths and old rollbacks do not grow without bound under Determinate Nix.
    services.nix-gc.enable = true;

    # NAS storage health: alert on new btrfs device errors from the NAS's
    # node_exporter (the unraid-node job above) and when the backup share stops
    # taking writes, checked by writing a small file every 10 minutes. It probes
    # the directory pi-bots-backup is configured to publish to (its destDir).
    services.nas-storage-health = {
      enable = true;
      shares.Bryan = {
        mountPoint = "/Users/bryan/NAS/Bryan";
        directory = config.services.pi-bots-backup.destDir;
      };
    };

    # === Host-specific Homebrew Configuration ===

    homebrew = {
      taps = [
        "steipete/tap"
      ];
      brews = [
        "cloudflared"
        "grafana"
        "loki"
        "node_exporter"
        "ollama"

        "grafana-alloy"
        "python@3.11" # Kept for legacy use; open-webui now lives in a uv tool venv
        "steipete/tap/remindctl"
        "uv" # Isolated venvs + lockfiles for python tools (open-webui)
      ];
      casks = [
        "jellyfin"
        "zen"
      ];
    };
  };
}
