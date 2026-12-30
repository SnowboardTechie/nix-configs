#!/usr/bin/env python3
"""services.pi-durable: Studio as commissioned; every other setting fails closed.

Evaluates through a `path:` flake reference so an uncommitted module is
evaluated as it is on disk (a git flake hides untracked files).
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from functools import cache
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ROUTE_SCRIPT = REPO / "modules" / "services" / "pi-durable-page-route.sh"
PF_SCRIPT = REPO / "modules" / "services" / "pi-durable-pf.sh"
HOME = "/Users/bryan"
PF_ANCHOR = "com.apple/100.pi-durable-sgg"
BRIDGES = [f"bridge{n}" for n in range(100, 116)]
# Studio's anchor, as measured on 2026-10-16: the sandbox network reached every
# service bound to all interfaces, over IPv4 and IPv6, and the tailnet-only ones.
# Its gateway ports: tinyproxy (8888), the model proxy (8892, #268) and the
# GitHub write proxy's push and signing listener (8893, #268 slice 3) and the
# replay proxy (8889, durable-pi-workspace#21) and the forge broker (8894,
# durable-pi-workspace#48), last.
WRITE_PROXY_PF_RULE = "pass in quick inet proto tcp from { 192.168.128.0/24 } to 192.168.128.1 port 8893 flags S/SA keep state\n"
REPLAY_PROXY_PF_RULE = "pass in quick inet proto tcp from { 192.168.128.0/24 } to 192.168.128.1 port 8889 flags S/SA keep state\n"
FORGE_BROKER_PF_RULE = "pass in quick inet proto tcp from { 192.168.128.0/24 } to 192.168.128.1 port 8894 flags S/SA keep state\n"
MODEL_PROXY_PF_RULE = "pass in quick inet proto tcp from { 192.168.128.0/24 } to 192.168.128.1 port 8892 flags S/SA keep state\n"
# The anchor while the host SGG service runs (`hostAgent = true`, before SGG's
# cut-over, durable-pi-workspace#555).
HOST_SGG_PF_RULES = (
    "# Pi Durable SGG sandbox isolation: nix-configs modules/services/pi-durable.nix\n"
    "pass in quick inet proto tcp from { 192.168.128.0/24 } to 192.168.128.1 port 8888 flags S/SA keep state\n"
    + MODEL_PROXY_PF_RULE
    + WRITE_PROXY_PF_RULE
    + REPLAY_PROXY_PF_RULE
    + FORGE_BROKER_PF_RULE +
    "block return in quick on ! lo0 inet from { 192.168.128.0/24 } to any\n"
    "block return in quick on ! lo0 inet6 from fd85:1c07:74fb:2dc7::/64 to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)
# Studio's anchor since SGG's cut-over (`hostAgent = false`): the model proxy
# and the push listener serve SGG's VMs through SGG's service and sandbox
# anchors, so this one keeps only the host's leftovers: tinyproxy, the replay
# proxy and the forge broker.
STUDIO_PF_RULES = HOST_SGG_PF_RULES.replace(MODEL_PROXY_PF_RULE, "").replace(WRITE_PROXY_PF_RULE, "")
# The host SGG service back on, for the scenarios about the model proxy's and
# write proxy's ports in this anchor.
HOST_AGENT = "hostAgent = lib.mkForce true;"
# The sandbox anchor before planning on VMs (durable-pi-workspace#48): with the
# forge broker and planning disabled it is exactly this.
SANDBOX_PF_RULES_WITHOUT_PLANNING = STUDIO_PF_RULES.replace(FORGE_BROKER_PF_RULE, "")
# The planning service network's anchor (durable-pi-workspace#48): the network
# reaches the forge broker (8894) on its gateway, then the model proxy (8892, `planning.modelProxy`, durable-pi-workspace#443), then
# the SSH port forwarders' ports (8896 and 8897, durable-pi-workspace#421 and
# #535), and nothing else.
PLANNING_PF_ANCHOR = "com.apple/101.pi-durable-planning"
PLANNING_MODEL_PROXY_PF_RULE = "pass in quick inet proto tcp from { 192.168.129.0/24 } to 192.168.129.1 port 8892 flags S/SA keep state\n"
WORKSPACE_RELAY_PF_RULE = "pass in quick inet proto tcp from { 192.168.129.0/24 } to 192.168.129.1 port 8896 flags S/SA keep state\n"
SECOND_RELAY_PF_RULE = WORKSPACE_RELAY_PF_RULE.replace("port 8896 ", "port 8897 ")
WORKSPACE_RELAY_PF_RULES = WORKSPACE_RELAY_PF_RULE + SECOND_RELAY_PF_RULE
PLANNING_PF_RULES = (
    "# Pi Durable planning service network isolation: nix-configs modules/services/pi-durable.nix\n"
    "pass in quick inet proto tcp from { 192.168.129.0/24 } to 192.168.129.1 port 8894 flags S/SA keep state\n"
    + PLANNING_MODEL_PROXY_PF_RULE
    + WORKSPACE_RELAY_PF_RULES +
    "block return in quick on ! lo0 inet from { 192.168.129.0/24 } to any\n"
    "block return in quick on ! lo0 inet6 from fdd2:4a0c:729f:fb6::/64 to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)
# Planning's sandbox network's anchor (durable-pi-workspace#535): its sandbox
# VMs reach their sandbox proxy (8888 on their own gateway) and the Forgejo
# proxy (8894), and nothing else: not the model proxy or the SSH port
# forwarders (8896, 8897).
PLANNING_SANDBOX_PF_ANCHOR = "com.apple/102.pi-durable-planning-sandbox"
PLANNING_SANDBOX_PF_RULES = (
    "# Pi Durable planning sandbox network isolation: nix-configs modules/services/pi-durable.nix\n"
    "pass in quick inet proto tcp from { 192.168.130.0/24 } to 192.168.130.1 port 8888 flags S/SA keep state\n"
    "pass in quick inet proto tcp from { 192.168.130.0/24 } to 192.168.130.1 port 8894 flags S/SA keep state\n"
    "block return in quick on ! lo0 inet from { 192.168.130.0/24 } to any\n"
    "block return in quick on ! lo0 inet6 from fd17:b92:207f:9aa0::/64 to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)
# SGG's service network's anchor (durable-pi-workspace#555, #495): its service
# VM reaches the model proxy (8892), the GitHub proxy's service listener (8899),
# SGG's service network's anchor: on Studio, SGG has no Matrix bot (2026-12-08),
# so its anchor passes ONLY the model proxy (8892), GitHub's service listener
# (8899), the Forgejo proxy (8894), and SSH port forwarders (8896, 8897, 8898);
# Mail (8902) and Calendar (8904) stay off by default on Studio.
SGG_SERVICE_PF_ANCHOR = "com.apple/103.pi-durable-sgg-service"
SGG_SERVICE_MAIL_PF_RULE = "pass in quick inet proto tcp from { 192.168.131.0/24 } to 192.168.131.1 port 8902 flags S/SA keep state\n"
SGG_SERVICE_CALENDAR_PF_RULE = "pass in quick inet proto tcp from { 192.168.131.0/24 } to 192.168.131.1 port 8904 flags S/SA keep state\n"
SGG_SERVICE_BASE_PF_RULES = (
    "# Pi Durable SGG service network isolation: nix-configs modules/services/pi-durable.nix\n"
    + "".join(f"pass in quick inet proto tcp from {{ 192.168.131.0/24 }} to 192.168.131.1 port {p} flags S/SA keep state\n"
              for p in (8892, 8899, 8894, 8896, 8897, 8898)) +
    "block return in quick on ! lo0 inet from { 192.168.131.0/24 } to any\n"
    "block return in quick on ! lo0 inet6 from fdea:1c81:a6f0:ec26::/64 to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)
SGG_SERVICE_PF_RULES = SGG_SERVICE_BASE_PF_RULES
SGG_SERVICE_ALL_CAPS_PF_RULES = (
    "# Pi Durable SGG service network isolation: nix-configs modules/services/pi-durable.nix\n"
    + "".join(f"pass in quick inet proto tcp from {{ 192.168.131.0/24 }} to 192.168.131.1 port {p} flags S/SA keep state\n"
              for p in (8892, 8899, 8894, 8896, 8897, 8898, 8902, 8904)) +
    "block return in quick on ! lo0 inet from { 192.168.131.0/24 } to any\n"
    "block return in quick on ! lo0 inet6 from fdea:1c81:a6f0:ec26::/64 to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)
# SGG's sandbox network's anchor: its sandbox VMs reach their sandbox proxy
# (8888), the replay proxy (8889), the Forgejo proxy (8894) and the GitHub
# proxy's push listener (8893, our command's mirror refresh and publish) on
# their own gateway, and nothing else: never the GitHub proxy's read listener
# (8900), which only the sandbox proxy on the host connects to.
SGG_SANDBOX_PF_ANCHOR = "com.apple/104.pi-durable-sgg-sandbox"
SGG_SANDBOX_PF_RULES = (
    "# Pi Durable SGG sandbox network isolation: nix-configs modules/services/pi-durable.nix\n"
    + "".join(f"pass in quick inet proto tcp from {{ 192.168.132.0/24 }} to 192.168.132.1 port {p} flags S/SA keep state\n"
              for p in (8888, 8889, 8894, 8893)) +
    "block return in quick on ! lo0 inet from { 192.168.132.0/24 } to any\n"
    "block return in quick on ! lo0 inet6 from fd37:8205:5db:3582::/64 to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)
# Second-brain's service network's anchor (durable-pi-workspace#480, #495, #496):
# its service VM (`pi-second-brain-vm`) reaches the model proxy (8892), the
# Forgejo proxy (8894), the SSH port forwarder for `pi-second-brain-work`
# (8896), and the capability host proxies (Search 8901, Mail 8902,
# Reminders 8903, Calendar 8904, Routines 8905) on its own gateway, and nothing
# else. Studio passes all of them but Mail.
SECOND_BRAIN_SERVICE_PF_ANCHOR = "com.apple/105.pi-durable-second-brain-service"
SECOND_BRAIN_SERVICE_IPV6 = "fd4a:c330:c4cd:c1c::/64"
SECOND_BRAIN_SERVICE_BASE_PF_RULES = (
    "# Pi Durable second-brain service network isolation: nix-configs modules/services/pi-durable.nix\n"
    + "".join(f"pass in quick inet proto tcp from {{ 192.168.133.0/24 }} to 192.168.133.1 port {p} flags S/SA keep state\n"
              for p in (8892, 8894, 8896)) +
    "block return in quick on ! lo0 inet from { 192.168.133.0/24 } to any\n"
    f"block return in quick on ! lo0 inet6 from {SECOND_BRAIN_SERVICE_IPV6} to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)
SECOND_BRAIN_SERVICE_PF_RULES = (
    "# Pi Durable second-brain service network isolation: nix-configs modules/services/pi-durable.nix\n"
    + "".join(f"pass in quick inet proto tcp from {{ 192.168.133.0/24 }} to 192.168.133.1 port {p} flags S/SA keep state\n"
              for p in (8892, 8894, 8896, 8901, 8903, 8904, 8905)) +
    "block return in quick on ! lo0 inet from { 192.168.133.0/24 } to any\n"
    f"block return in quick on ! lo0 inet6 from {SECOND_BRAIN_SERVICE_IPV6} to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)
SECOND_BRAIN_SERVICE_ALL_CAPS_PF_RULES = (
    "# Pi Durable second-brain service network isolation: nix-configs modules/services/pi-durable.nix\n"
    + "".join(f"pass in quick inet proto tcp from {{ 192.168.133.0/24 }} to 192.168.133.1 port {p} flags S/SA keep state\n"
              for p in (8892, 8894, 8896, 8901, 8902, 8903, 8904, 8905)) +
    "block return in quick on ! lo0 inet from { 192.168.133.0/24 } to any\n"
    f"block return in quick on ! lo0 inet6 from {SECOND_BRAIN_SERVICE_IPV6} to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)
# Second-brain's sandbox network's anchor (durable-pi-workspace#480): its
# sandbox VM (`pi-second-brain-work`) reaches only its own sandbox proxy
# (8888, package registries only) and the Forgejo proxy (8894), never the model
# proxy, capability proxies, GitHub proxy or port forwarder.
SECOND_BRAIN_SANDBOX_PF_ANCHOR = "com.apple/106.pi-durable-second-brain-sandbox"
SECOND_BRAIN_SANDBOX_IPV6 = "fd3d:2650:bbac:dd36::/64"
SECOND_BRAIN_SANDBOX_PF_RULES = (
    "# Pi Durable second-brain sandbox network isolation: nix-configs modules/services/pi-durable.nix\n"
    + "".join(f"pass in quick inet proto tcp from {{ 192.168.134.0/24 }} to 192.168.134.1 port {p} flags S/SA keep state\n"
              for p in (8888, 8894)) +
    "block return in quick on ! lo0 inet from { 192.168.134.0/24 } to any\n"
    f"block return in quick on ! lo0 inet6 from {SECOND_BRAIN_SANDBOX_IPV6} to any\n"
    f"block return in quick on {{ {' '.join(BRIDGES)} }} inet6 proto {{ tcp udp }} from fe80::/10 to any\n"
)


def nix(*args):
    result = subprocess.run(
        ["nix", *args], cwd=REPO, text=True, capture_output=True
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr[-4000:])
    return result.stdout


def studio_expr(settings, expr):
    """`expr` with `config` and `pkgs` bound to Studio plus `services.pi-durable = settings`."""
    return f"""
      let
        studio = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio;
        pkgs = studio.pkgs;
        inherit (pkgs) lib;
        config = (studio.extendModules {{
          modules = [ {{ services.pi-durable = {settings}; }} ];
        }}).config;
      in {expr}
    """


@cache
def studio(settings, expr):
    return json.loads(nix("eval", "--json", "--impure", "--expr", studio_expr(settings, expr)))


FAILED = "map (a: a.message) (builtins.filter (a: !a.assertion) config.assertions)"
SUMMARY = f"""{{
  enable = config.services.pi-durable.enable;
  agents = builtins.attrNames config.launchd.user.agents;
  system = builtins.attrNames config.launchd.agents ++ builtins.attrNames config.launchd.daemons;
  brews = map (b: b.name or b) config.homebrew.brews;
  casks = map (c: c.name or c) config.homebrew.casks;
  packages = map (p: p.name or "") config.environment.systemPackages;
  activation = config.system.activationScripts.extraActivation.text
    + config.system.activationScripts.postActivation.text;
  failed = {FAILED};
}}"""
# Studio's pi-durable agents, every one (keyless Search proxy on, Mail proxy off on Studio, 2026-12-08). Planning's VMs and its page's port forwarder are the VM supervisor's.
STUDIO_AGENTS = sorted([
    "pi-durable-calendar-proxy", "pi-durable-forge-broker", "pi-durable-github-proxy",
    "pi-durable-model-proxy", "pi-durable-net-anchor-pi-durable-planning",
    "pi-durable-net-anchor-pi-durable-planning-sandbox", "pi-durable-net-anchor-pi-durable-second-brain-sandbox",
    "pi-durable-net-anchor-pi-durable-second-brain-service", "pi-durable-net-anchor-pi-durable-sgg",
    "pi-durable-net-anchor-pi-durable-sgg-sandbox", "pi-durable-net-anchor-pi-durable-sgg-service",
    "pi-durable-planning-sandbox-proxy", "pi-durable-proxy", "pi-durable-reminders-proxy", "pi-durable-replay-proxy",
    "pi-durable-routines-proxy", "pi-durable-routines-sync",
    "pi-durable-search-proxy", "pi-durable-second-brain-manta-synthesis", "pi-durable-second-brain-sandbox-proxy",
    "pi-durable-sgg-agent-tabs",
    "pi-durable-sgg-manta-synthesis", "pi-durable-sgg-prep",
    "pi-durable-sgg-sandbox-proxy", "pi-durable-sgg-sandbox-replay-proxy", "pi-durable-supervisor",
])
PF_DAEMON = "config.launchd.daemons.pi-durable-pf.serviceConfig"
PF_RULES = f'(builtins.head (builtins.filter (lib.hasSuffix "-pi-durable-sgg.pf") {PF_DAEMON}.ProgramArguments))'
PLANNING_PF_DAEMON = "config.launchd.daemons.pi-durable-planning-pf.serviceConfig"
PLANNING_PF_RULES_FILE = f'(builtins.head (builtins.filter (lib.hasSuffix "-pi-durable-planning.pf") {PLANNING_PF_DAEMON}.ProgramArguments))'
PLANNING_SANDBOX_PF_DAEMON = "config.launchd.daemons.pi-durable-planning-sandbox-pf.serviceConfig"
PLANNING_SANDBOX_PF_RULES_FILE = f'(builtins.head (builtins.filter (lib.hasSuffix "-pi-durable-planning-sandbox.pf") {PLANNING_SANDBOX_PF_DAEMON}.ProgramArguments))'
SECOND_BRAIN_SERVICE_PF_DAEMON = "config.launchd.daemons.pi-durable-second-brain-service-pf.serviceConfig"
SECOND_BRAIN_SERVICE_PF_RULES_FILE = f'(builtins.head (builtins.filter (lib.hasSuffix "-pi-durable-second-brain-service.pf") {SECOND_BRAIN_SERVICE_PF_DAEMON}.ProgramArguments))'
SECOND_BRAIN_SANDBOX_PF_DAEMON = "config.launchd.daemons.pi-durable-second-brain-sandbox-pf.serviceConfig"
SECOND_BRAIN_SANDBOX_PF_RULES_FILE = f'(builtins.head (builtins.filter (lib.hasSuffix "-pi-durable-second-brain-sandbox.pf") {SECOND_BRAIN_SANDBOX_PF_DAEMON}.ProgramArguments))'
# Capability host proxies (durable-pi-workspace#495, #496, #555).
ALL_CAPABILITY_PROXIES = (
    "searchProxy.enable = lib.mkForce true; mailProxy.enable = lib.mkForce true; "
    "remindersProxy.enable = lib.mkForce true; calendarProxy.enable = lib.mkForce true; "
    "routinesProxy.enable = lib.mkForce true;"
)
ALL_SGG_CAPABILITIES = (
    "sggServiceNetwork.mailProxy = lib.mkForce true; sggServiceNetwork.calendarProxy = lib.mkForce true;"
)
ALL_SECOND_BRAIN_CAPABILITIES = (
    "secondBrainServiceNetwork.searchProxy = lib.mkForce true; secondBrainServiceNetwork.mailProxy = lib.mkForce true; "
    "secondBrainServiceNetwork.remindersProxy = lib.mkForce true; secondBrainServiceNetwork.calendarProxy = lib.mkForce true; "
    "secondBrainServiceNetwork.routinesProxy = lib.mkForce true;"
)
NO_CAPABILITY_PROXIES = (
    "searchProxy.enable = lib.mkForce false; mailProxy.enable = lib.mkForce false; "
    "remindersProxy.enable = lib.mkForce false; calendarProxy.enable = lib.mkForce false; "
    "routinesProxy.enable = lib.mkForce false;"
)
NO_SGG_CAPABILITIES = (
    "sggServiceNetwork.mailProxy = lib.mkForce false; sggServiceNetwork.calendarProxy = lib.mkForce false;"
)
NO_SECOND_BRAIN_CAPABILITIES = (
    "secondBrainServiceNetwork.searchProxy = lib.mkForce false; secondBrainServiceNetwork.mailProxy = lib.mkForce false; "
    "secondBrainServiceNetwork.remindersProxy = lib.mkForce false; secondBrainServiceNetwork.calendarProxy = lib.mkForce false; "
    "secondBrainServiceNetwork.routinesProxy = lib.mkForce false;"
)
# Planning on VMs off: the forge broker and the planning service.
# SGG's and second-brain's service and sandbox networks (durable-pi-workspace#555, #480)
# off too: they require forgeBroker/modelProxy, and the scenarios that turn the forge
# broker off predate them.
NO_SGG_NETWORKS = (
    f"sggServiceNetwork.enable = lib.mkForce false; {NO_SGG_CAPABILITIES} "
    "sggSandboxNetwork.enable = lib.mkForce false;"
)
NO_SECOND_BRAIN_NETWORKS = (
    f"secondBrainServiceNetwork.enable = lib.mkForce false; {NO_SECOND_BRAIN_CAPABILITIES} "
    "secondBrainSandboxNetwork.enable = lib.mkForce false;"
)
NO_PLANNING = (
    "forgeBroker.enable = lib.mkForce false; planning.enable = lib.mkForce false; "
    f"planning.modelProxy = lib.mkForce false; planningSandbox.enable = lib.mkForce false; "
    f"{NO_SGG_NETWORKS} {NO_SECOND_BRAIN_NETWORKS}"
)
# Studio sets the commissioning inputs, so a scenario forces the ones it is about.
ENABLED = (
    f"{{ enable = lib.mkForce true; {HOST_AGENT} proxy = {{ network = lib.mkForce null; listenAddress = lib.mkForce null; allowedClients = lib.mkForce [ ]; }}; "
    "page.tailscaleHttpsPort = lib.mkForce null; sampler.enable = lib.mkForce false; sggPrep.enable = lib.mkForce false; modelProxy.enable = lib.mkForce false; "
    f"githubProxy.enable = lib.mkForce false; replayProxy.enable = lib.mkForce false; {NO_PLANNING} {NO_CAPABILITY_PROXIES} supervisor.enable = lib.mkForce false; }}"
)
PROXY = (
    '{ enable = lib.mkForce true; proxy = { listenAddress = lib.mkForce "192.168.128.1"; '
    'allowedClients = lib.mkForce [ "192.168.128.0/24" ]; }; }'
)


class StudioAsCommissioned(unittest.TestCase):
    """Studio runs the paused agent, its proxy on the sandbox network's gateway and the page route, and installs nothing."""

    def test_enabled_with_its_commissioning_inputs(self):
        s = studio("{ }", SUMMARY)
        self.assertTrue(s["enable"])
        self.assertEqual([], s["failed"])
        # The host SGG service's agent is gone since the cut-over (durable-pi-workspace#555).
        self.assertNotIn("pi-durable-sgg", s["agents"])
        self.assertIn("pi-durable-proxy", s["agents"])
        self.assertIn("pi-durable-model-proxy", s["agents"])
        self.assertIn("pi-durable-github-proxy", s["agents"])
        self.assertIn("pi-durable-replay-proxy", s["agents"])
        for agent in ("pi-durable-forge-broker", "pi-durable-planning-sandbox-proxy"):
            self.assertIn(agent, s["agents"])
        # Exactly these agents: the VM supervisor runs planning's VMs and its page's port forwarder, so no other
        # agent of this module starts a planning VM or binds 127.0.0.1:8792 (durable-pi-workspace#535).
        self.assertEqual(STUDIO_AGENTS, sorted(a for a in s["agents"] if a.startswith("pi-durable")))
        # The only root jobs: the boot-time pf loaders, one per anchor.
        self.assertEqual(
            [
                "pi-durable-pf",
                "pi-durable-planning-pf",
                "pi-durable-planning-sandbox-pf",
                "pi-durable-second-brain-sandbox-pf",
                "pi-durable-second-brain-service-pf",
                "pi-durable-sgg-sandbox-pf",
                "pi-durable-sgg-service-pf",
            ],
            [name for name in s["system"] if "pi-durable" in name],
        )
        for agent in (
            "pi-durable-sgg-sandbox-proxy", "pi-durable-sgg-sandbox-replay-proxy",
            "pi-durable-search-proxy", "pi-durable-reminders-proxy", "pi-durable-calendar-proxy",
            "pi-durable-second-brain-sandbox-proxy",
        ):
            self.assertIn(agent, s["agents"])
        for off_agent in ("pi-durable-mail-proxy",):
            self.assertNotIn(off_agent, s["agents"])
        self.assertIn(f"/sbin/pfctl {SGG_SERVICE_PF_ANCHOR} ", s["activation"])
        self.assertIn(f"/sbin/pfctl {SGG_SANDBOX_PF_ANCHOR} ", s["activation"])
        self.assertIn(f"/sbin/pfctl {SECOND_BRAIN_SERVICE_PF_ANCHOR} ", s["activation"])
        self.assertIn(f"/sbin/pfctl {SECOND_BRAIN_SANDBOX_PF_ANCHOR} ", s["activation"])
        self.assertIn(f"/sbin/pfctl {PLANNING_PF_ANCHOR} ", s["activation"])
        self.assertIn(f"/sbin/pfctl {PLANNING_SANDBOX_PF_ANCHOR} ", s["activation"])
        self.assertIn(REMINDERS_FIREWALL, s["activation"])
        self.assertIn(CALENDAR_FIREWALL, s["activation"])
        self.assertIn("8792 http://127.0.0.1:8792", s["activation"])
        self.assertIn(f"/sbin/pfctl {PF_ANCHOR} ", s["activation"])
        # Apple container is installed by hand from its signed installer; nothing here installs it or tinyproxy.
        for item in s["brews"] + s["casks"] + s["packages"]:
            self.assertNotIn("tinyproxy", item)
            self.assertNotIn("container", item)
        self.assertIn("8790 http://127.0.0.1:8790", s["activation"])
        # The host sampler's agent is off since the cut-over (#443); its route stays for the supervisor's relay.
        self.assertNotIn("pi-durable-sampler", s["agents"])
        self.assertIn("8791 http://127.0.0.1:8791", s["activation"])
        self.assertIn("pi-durable-supervisor", s["agents"])
        proxy_config = studio("{ }", "builtins.readFile (builtins.elemAt config.launchd.user.agents.pi-durable-proxy.serviceConfig.ProgramArguments 3)")
        self.assertIn("Listen 192.168.128.1\n", proxy_config)
        self.assertIn("Allow 192.168.128.0/24\n", proxy_config)
        self.assertEqual(STUDIO_PF_RULES, studio("{ }", f"builtins.readFile {PF_RULES}"))
        self.assertEqual(PLANNING_PF_RULES, studio("{ }", f"builtins.readFile {PLANNING_PF_RULES_FILE}"))
        self.assertEqual(PLANNING_SANDBOX_PF_RULES, studio("{ }", f"builtins.readFile {PLANNING_SANDBOX_PF_RULES_FILE}"))
        self.assertEqual(SECOND_BRAIN_SERVICE_PF_RULES, studio("{ }", f"builtins.readFile {SECOND_BRAIN_SERVICE_PF_RULES_FILE}"))
        self.assertEqual(SECOND_BRAIN_SANDBOX_PF_RULES, studio("{ }", f"builtins.readFile {SECOND_BRAIN_SANDBOX_PF_RULES_FILE}"))
        # SGG's networks' listeners and the capability host proxies never reach the old sandbox network.
        for port in ("8899", "8900", "8901", "8902", "8903", "8904"):
            self.assertNotIn(port, STUDIO_PF_RULES)


class EnabledWithoutCommissioningInputs(unittest.TestCase):
    """Enabled alone: the paused workspace agent, and no proxy, firewall hole or route."""

    def test_agent_runs_the_contract_command_without_secrets(self):
        agent = studio(ENABLED, "config.launchd.user.agents.pi-durable-sgg.serviceConfig")
        self.assertEqual(
            [
                "/opt/homebrew/bin/node",
                f"{HOME}/.local/share/pi-durable/sgg-deployment/dist/workspaces/sgg/src/main.js",
                "run",
                "--config",
                f"{HOME}/.config/pi-durable/sgg.json",
            ],
            agent["ProgramArguments"],
        )
        # No secret reaches the plist: the service reads its 0600 secrets file itself.
        self.assertEqual({"HOME", "PATH"}, set(agent["EnvironmentVariables"]))
        path = agent["EnvironmentVariables"]["PATH"].split(":")
        for directory in (f"{HOME}/.local/bin", "/run/current-system/sw/bin", "/opt/homebrew/bin", "/usr/local/bin"):
            self.assertIn(directory, path)
        self.assertTrue(agent["RunAtLoad"])
        self.assertTrue(agent["KeepAlive"])
        self.assertGreaterEqual(agent["ExitTimeOut"], 30)
        self.assertEqual("/tmp/pi-durable-sgg.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-sgg.error.log", agent["StandardErrorPath"])

    def test_no_proxy_firewall_or_route_until_their_inputs_exist(self):
        s = studio(ENABLED, SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertIn("pi-durable-sgg", s["agents"])
        self.assertNotIn("pi-durable-proxy", s["agents"])
        self.assertNotIn("pi-durable-model-proxy", s["agents"])
        self.assertNotIn("pi-durable-github-proxy", s["agents"])
        self.assertNotIn("pi-durable-replay-proxy", s["agents"])
        for agent in (
            "pi-durable-search-proxy", "pi-durable-mail-proxy",
            "pi-durable-reminders-proxy", "pi-durable-calendar-proxy",
            "pi-durable-second-brain-sandbox-proxy",
        ):
            self.assertNotIn(agent, s["agents"])
        self.assertEqual([], [name for name in s["agents"] if "net-anchor" in name])
        self.assertNotIn(NODE_FIREWALL, s["activation"])
        self.assertNotIn(REMINDERS_FIREWALL, s["activation"])
        self.assertNotIn(CALENDAR_FIREWALL, s["activation"])
        self.assertEqual([], [name for name in s["system"] if "pi-durable" in name])
        self.assertNotIn("tinyproxy", s["activation"])
        self.assertNotIn("pfctl", s["activation"])
        self.assertNotIn("pi-durable-page-route", s["activation"])


def failures(*settings):
    """Failed assertion messages for each `services.pi-durable` setting, in one evaluation."""
    each = " ".join(f"({s})" for s in settings)
    return json.loads(nix("eval", "--json", "--impure", "--expr", f"""
      let
        studio = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio;
        inherit (studio.pkgs) lib;
        failed = settings: let config = (studio.extendModules {{
          modules = [ {{ services.pi-durable = settings; }} ];
        }}).config; in {FAILED};
      in map failed [ {each} ]
    """))


def proxy(listen='"192.168.128.1"', clients='[ "192.168.128.0/24" ]', ipv6='"fd85:1c07:74fb:2dc7::/64"'):
    return (
        f"{{ enable = lib.mkForce true; proxy = {{ listenAddress = lib.mkForce {listen}; "
        f"allowedClients = lib.mkForce {clients}; ipv6Subnet = lib.mkForce {ipv6}; }}; }}"
    )


# Address cases as Nix source, accepted and refused; the planning service
# network's addresses take the same ones (Planning, below).
LISTEN_REFUSED = (
    '"0.0.0.0"', '"999.1.1.1"', '"192.168.128.256"', '"192.168.128.01"', '"192.168.128"',
    '"192.168.128.1 "', r'"192.168.128.1\nListen 0.0.0.0"', '"studio.local"', '"::"', '""',
)
CLIENTS_ACCEPTED = (
    '[ "192.168.128.0/24" ]',
    '[ "192.168.128.0/24" "192.168.128.5" ]',
    '[ "10.0.0.0/8" "192.168.128.7/32" ]',
)
CLIENTS_REFUSED = (
    "[ ]", '[ "0.0.0.0/0" ]', '[ "0.0.0.0/00" ]', '[ "0.0.0.1/0" ]', '[ "192.168.128.0/33" ]',
    '[ "192.168.128.0/024" ]', '[ "256.168.128.0/24" ]', '[ "010.0.0.0/8" ]', '[ "192.168.128.0/" ]',
    r'[ "192.168.128.0/24\nConnectPort 22" ]', '[ "192.168.128.0/24 0.0.0.0/0" ]',
    '[ " 192.168.128.0/24" ]', '[ "192.168.128.0/24" "0.0.0.0" ]', '[ "::/0" ]', '[ "localhost" ]', '[ "" ]',
)
IPV6_ACCEPTED = ('"fd85:1c07:74fb:2dc7::/64"', '"fd00::/8"', '"fd85:1c07:74fb:2dc7:0:0:0:0/128"')
IPV6_REFUSED = (
    "null", '""', '"fd85:1c07:74fb:2dc7::"', '"fd85:1c07:74fb:2dc7::/0"', '"fd85:1c07:74fb:2dc7::/129"',
    '"fd85:1c07:74fb:2dc7::/064"', '"FD85:1C07:74FB:2DC7::/64"', '"192.168.128.0/24"', '"fd85::/64 to any"',
    r'"fd85::/64\npass quick all"', '"fd85::/64 }"', '"{ fd85::/64 }"', '"any"',
)


class FailClosedAssertions(unittest.TestCase):
    """Values are Nix source, so `\\n` reaches the module as a real newline.

    These validate configuration syntax only, not the VM's network isolation.
    """

    def assertOnlyRefuses(self, field, accepted, refused):
        results = failures(*accepted, *refused)
        for settings, failed in zip(accepted, results):
            with self.subTest(accepted=settings):
                self.assertEqual([], failed)
        for settings, failed in zip(refused, results[len(accepted):]):
            with self.subTest(refused=settings):
                self.assertTrue(any(field in message for message in failed), failed)

    def test_listen_address_is_one_canonical_ipv4_address(self):
        self.assertOnlyRefuses(
            "proxy.listenAddress",
            [proxy()],
            [proxy(listen=value) for value in LISTEN_REFUSED],
        )

    def test_clients_are_canonical_ipv4_addresses_or_cidrs(self):
        self.assertOnlyRefuses(
            "proxy.allowedClients",
            [proxy(clients=clients) for clients in CLIENTS_ACCEPTED],
            [proxy(clients=clients) for clients in CLIENTS_REFUSED],
        )

    def test_ipv6_subnet_is_required_lowercase_hex_with_a_prefix(self):
        self.assertOnlyRefuses(
            "proxy.ipv6Subnet",
            [proxy(ipv6=value) for value in IPV6_ACCEPTED],
            [proxy(ipv6=value) for value in IPV6_REFUSED],
        )

    def test_allowlist_takes_exact_hostnames_only(self):
        self.assertOnlyRefuses(
            "proxy.allowedDomains",
            [proxy()],
            [f"{{ enable = lib.mkForce true; proxy.allowedDomains = [ {domain} ]; }}" for domain in (
                '"*.github.com"', '"GitHub.com"', r'"github.com\nConnectPort 22"', '"github.com evil.example"',
            )],
        )

    def test_page_route_requires_tailscale(self):
        failed = json.loads(nix("eval", "--json", "--impure", "--expr", f"""
          let
            studio = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio;
            inherit (studio.pkgs) lib;
            config = (studio.extendModules {{ modules = [ {{
              services.pi-durable = {{ enable = lib.mkForce true; page.tailscaleHttpsPort = lib.mkForce 8443; }};
              services.tailscale.enable = lib.mkForce false;
            }} ]; }}).config;
          in {FAILED}
        """))
        self.assertTrue(any("services.tailscale" in m for m in failed), failed)


class CommissionedWiring(unittest.TestCase):
    def test_proxy_agent_and_firewall_registration(self):
        s = studio(PROXY, SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertIn("pi-durable-proxy", s["agents"])
        self.assertIn("socketfilterfw --unblock", s["activation"])
        self.assertIn("tinyproxy", s["activation"])

    def test_page_route_goes_through_the_guard(self):
        activation = studio(
            "{ enable = lib.mkForce true; page.tailscaleHttpsPort = lib.mkForce 8443; }",
            "config.system.activationScripts.extraActivation.text",
        )
        self.assertIn("pi-durable-page-route.sh", activation)
        self.assertIn("8443 http://127.0.0.1:8790", activation)


class ModelProxy(unittest.TestCase):
    """The model-provider proxy (#268): Nix's Node on the gateway, its firewall exception and pf port."""

    def test_agent_runs_the_contract_command_on_nix_node_without_secrets(self):
        agent = studio("{ }", "config.launchd.user.agents.pi-durable-model-proxy.serviceConfig")
        node = agent["ProgramArguments"][0]
        self.assertTrue(node.startswith("/nix/store/") and node.endswith("/bin/node"), node)
        self.assertNotIn("homebrew", node)
        self.assertEqual(
            [
                f"{HOME}/.local/share/pi-durable/sgg-deployment/dist/workspaces/proxies/src/model-main.js",
                "run",
                "--config",
                f"{HOME}/.config/pi-durable/model-proxy.json",
            ],
            agent["ProgramArguments"][1:],
        )
        # HOME only: no PATH that could find Homebrew's node, and no secret.
        self.assertEqual({"HOME": HOME}, agent["EnvironmentVariables"])
        self.assertTrue(agent["RunAtLoad"])
        self.assertTrue(agent["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-model-proxy.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-model-proxy.error.log", agent["StandardErrorPath"])
        # The firewall exception names exactly that binary, which is a file, not a symlink.
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text")
        self.assertIn(f"socketfilterfw --add {node} ", activation)
        self.assertIn(f"socketfilterfw --unblock {node} ", activation)
        self.assertNotRegex(activation, r"socketfilterfw --add /opt/homebrew/\S*node")

    def test_disabled_declares_no_agent_or_pf_port(self):
        s = studio(f"{{ modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; {NO_SGG_NETWORKS} {NO_SECOND_BRAIN_NETWORKS} }}", SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertNotIn("pi-durable-model-proxy", s["agents"])
        # The Node exception stays for the write proxy (GithubProxy covers it).
        rules = studio(f"{{ {HOST_AGENT} modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; }}", f"builtins.readFile {PF_RULES}")
        self.assertEqual(HOST_SGG_PF_RULES.replace(MODEL_PROXY_PF_RULE, ""), rules)

    def test_port_follows_the_option_into_pf(self):
        rules = studio(f"{{ {HOST_AGENT} modelProxy.port = lib.mkForce 9892; }}", f"builtins.readFile {PF_RULES}")
        self.assertIn("to 192.168.128.1 port 9892 flags S/SA keep state\n", rules)
        self.assertNotIn("port 8892", rules)

    def test_refuses_without_the_sandbox_proxy_or_on_a_clashing_port(self):
        accepted, no_listen, disabled, tiny, page, sampler = failures(
            "{ }",
            "{ proxy.listenAddress = lib.mkForce null; }",
            "{ enable = lib.mkForce false; }",
            "{ modelProxy.port = lib.mkForce 8888; }",
            "{ modelProxy.port = lib.mkForce 8790; }",
            "{ modelProxy.port = lib.mkForce 8791; }",
        )
        self.assertEqual([], accepted)
        for failed in (no_listen, disabled):
            self.assertTrue(any("modelProxy requires" in m for m in failed), failed)
        self.assertTrue(any("modelProxy.port must differ from services.pi-durable.proxy.port" in m for m in tiny), tiny)
        for failed in (page, sampler):
            self.assertTrue(any("modelProxy.port must differ from the pages' ports" in m for m in failed), failed)


NODE_FIREWALL = "# === pi-durable proxies' Node firewall ==="


class GithubProxy(unittest.TestCase):
    """The GitHub write proxy (#268): Nix's Node, Nix's git and openssh, its gateway port in pf, the shared exception."""

    def test_agent_runs_the_contract_command_with_only_nix_git_and_openssh_on_path(self):
        agent = studio("{ }", "config.launchd.user.agents.pi-durable-github-proxy.serviceConfig")
        node = agent["ProgramArguments"][0]
        self.assertTrue(node.startswith("/nix/store/") and node.endswith("/bin/node"), node)
        self.assertEqual(node, studio("{ }", "builtins.head config.launchd.user.agents.pi-durable-model-proxy.serviceConfig.ProgramArguments"))
        self.assertEqual(
            [
                f"{HOME}/.local/share/pi-durable/sgg-deployment/dist/workspaces/proxies/src/github-main.js",
                "run",
                "--config",
                f"{HOME}/.config/pi-durable/github-proxy.json",
            ],
            agent["ProgramArguments"][1:],
        )
        # HOME and PATH only: no secret. PATH is Nix's git and openssh, nothing
        # else (no Homebrew, /usr/local or system directory).
        self.assertEqual({"HOME", "PATH"}, set(agent["EnvironmentVariables"]))
        self.assertEqual(HOME, agent["EnvironmentVariables"]["HOME"])
        path = agent["EnvironmentVariables"]["PATH"].split(":")
        self.assertEqual(2, len(path), path)
        self.assertRegex(path[0], r"^/nix/store/[0-9a-z]{32}-git-[0-9.]+/bin$")
        self.assertRegex(path[1], r"^/nix/store/[0-9a-z]{32}-openssh-[0-9.p]+/bin$")
        self.assertEqual(
            path,
            studio("{ }", 'map (p: "${p}/bin") [ pkgs.git pkgs.openssh ]'),
        )
        self.assertTrue(agent["RunAtLoad"])
        self.assertTrue(agent["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-github-proxy.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-github-proxy.error.log", agent["StandardErrorPath"])

    def node_firewall(self, settings):
        activation = studio(settings, "config.system.activationScripts.extraActivation.text")
        node = studio("{ }", "builtins.head config.launchd.user.agents.pi-durable-github-proxy.serviceConfig.ProgramArguments")
        return activation, node

    def test_one_firewall_exception_for_the_shared_node_while_either_proxy_runs(self):
        for name, settings in {
            "both": "{ }",
            "write proxy only": "{ modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; }",
            "model proxy only": "{ githubProxy.enable = lib.mkForce false; }",
        }.items():
            with self.subTest(name):
                activation, node = self.node_firewall(settings)
                self.assertEqual(1, activation.count(NODE_FIREWALL))
                self.assertEqual(1, activation.count(f"socketfilterfw --add {node} "))
                self.assertEqual(1, activation.count(f"socketfilterfw --unblock {node} "))
                self.assertNotRegex(activation, r"socketfilterfw --add /opt/homebrew/\S*node")
        activation, node = self.node_firewall(f"{{ modelProxy.enable = lib.mkForce false; githubProxy.enable = lib.mkForce false; {NO_PLANNING} {NO_CAPABILITY_PROXIES} }}")
        self.assertNotIn(NODE_FIREWALL, activation)
        self.assertNotIn(node, activation)

    def test_disabled_leaves_todays_anchor_byte_identical(self):
        s = studio(f"{{ githubProxy.enable = lib.mkForce false; {NO_SGG_NETWORKS} }}", SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertNotIn("pi-durable-github-proxy", s["agents"])
        rules = studio(f"{{ {HOST_AGENT} githubProxy.enable = lib.mkForce false; }}", f"builtins.readFile {PF_RULES}")
        self.assertEqual(HOST_SGG_PF_RULES.replace(WRITE_PROXY_PF_RULE, ""), rules)
        self.assertNotIn("8893", rules)

    def test_port_follows_the_option_into_pf_alone(self):
        rules = studio(f"{{ {HOST_AGENT} githubProxy.port = lib.mkForce 9893; }}", f"builtins.readFile {PF_RULES}")
        self.assertEqual(HOST_SGG_PF_RULES.replace("port 8893 ", "port 9893 "), rules)
        # Only the write proxy: the anchor passes its port alone beside tinyproxy's.
        rules = studio(f"{{ {HOST_AGENT} modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; }}", f"builtins.readFile {PF_RULES}")
        self.assertEqual(HOST_SGG_PF_RULES.replace(MODEL_PROXY_PF_RULE, ""), rules)

    def test_refuses_without_the_sandbox_proxy_or_on_a_clashing_port(self):
        accepted, model_off_same_port, no_listen, disabled, tiny, model, page, sampler = failures(
            "{ }",
            f"{{ modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; githubProxy.port = lib.mkForce 8892; {NO_SGG_NETWORKS} {NO_SECOND_BRAIN_NETWORKS} }}",
            "{ proxy.listenAddress = lib.mkForce null; modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; }",
            "{ enable = lib.mkForce false; modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; }",
            "{ githubProxy.port = lib.mkForce 8888; }",
            "{ githubProxy.port = lib.mkForce 8892; }",
            "{ githubProxy.port = lib.mkForce 8790; }",
            "{ githubProxy.port = lib.mkForce 8791; }",
        )
        self.assertEqual([], accepted)
        self.assertEqual([], model_off_same_port)
        for failed in (no_listen, disabled):
            self.assertTrue(any("githubProxy requires" in m for m in failed), failed)
        for failed in (tiny, model):
            self.assertTrue(any("githubProxy.port must differ from services.pi-durable.proxy.port" in m for m in failed), failed)
        for failed in (page, sampler):
            self.assertTrue(any("githubProxy.port must differ from the pages' ports" in m for m in failed), failed)


TINYPROXY_FIREWALL = "# === pi-durable proxy firewall ==="
PACKAGE_HOSTS = ["registry.npmjs.org", "pypi.org", "files.pythonhosted.org"]


class ReplayProxy(unittest.TestCase):
    """The replay proxy (durable-pi-workspace#21): a second tinyproxy on the gateway, package hosts only, never GitHub."""

    AGENT = "config.launchd.user.agents.pi-durable-replay-proxy.serviceConfig"
    SANDBOX = "config.launchd.user.agents.pi-durable-proxy.serviceConfig"

    def test_agent_runs_the_nix_tinyproxy_like_the_sandbox_proxy(self):
        agent = studio("{ }", self.AGENT)
        sandbox = studio("{ }", self.SANDBOX)
        tinyproxy = agent["ProgramArguments"][0]
        self.assertRegex(tinyproxy, r"^/nix/store/[0-9a-z]{32}-tinyproxy-[0-9.]+/bin/tinyproxy$")
        self.assertEqual(sandbox["ProgramArguments"][0], tinyproxy)
        self.assertEqual(["-d", "-c"], agent["ProgramArguments"][1:3])
        self.assertTrue(agent["ProgramArguments"][3].endswith("-pi-durable-replay-tinyproxy.conf"))
        self.assertEqual(4, len(agent["ProgramArguments"]))
        # No environment beyond the sandbox proxy's (none): no secret, nothing to find.
        self.assertEqual(sandbox.get("EnvironmentVariables"), agent.get("EnvironmentVariables"))
        self.assertTrue(agent["RunAtLoad"])
        self.assertTrue(agent["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-replay-proxy.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-replay-proxy.error.log", agent["StandardErrorPath"])

    def test_config_is_the_sandbox_proxys_listener_with_its_own_port_and_package_hosts_only(self):
        config = studio("{ }", f"builtins.readFile (builtins.elemAt {self.AGENT}.ProgramArguments 3)")
        sandbox = studio("{ }", f"builtins.readFile (builtins.elemAt {self.SANDBOX}.ProgramArguments 3)")
        lines = config.splitlines()
        def directives(text, name):
            return [line for line in text.splitlines() if line.startswith(name + " ")]
        self.assertEqual(directives(sandbox, "Listen"), directives(config, "Listen"))
        self.assertEqual(["Listen 192.168.128.1"], directives(config, "Listen"))
        self.assertEqual(directives(sandbox, "Allow"), directives(config, "Allow"))
        self.assertEqual(["Allow 192.168.128.0/24"], directives(config, "Allow"))
        for line in ("Port 8889", "ConnectPort 443", "FilterType fnmatch", "FilterDefaultDeny Yes"):
            self.assertEqual(1, lines.count(line), line)
        self.assertEqual([], directives(config, "Port")[1:])
        [filter_line] = directives(config, "Filter")
        path = filter_line.split('"')[1]
        self.assertTrue(path.endswith("-pi-durable-replay-proxy-allowlist"), path)
        self.assertEqual(PACKAGE_HOSTS, studio("{ }", f'lib.splitString "\\n" (lib.removeSuffix "\\n" (builtins.readFile "{path}"))'))

    def test_disabled_leaves_the_anchor_byte_identical_and_declares_no_agent(self):
        off = "{ replayProxy.enable = lib.mkForce false; }"
        s = studio(off, SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertNotIn("pi-durable-replay-proxy", s["agents"])
        self.assertIn("pi-durable-proxy", s["agents"])
        rules = studio(off, f"builtins.readFile {PF_RULES}")
        self.assertEqual(STUDIO_PF_RULES.replace(REPLAY_PROXY_PF_RULE, ""), rules)
        self.assertNotIn("8889", rules)

    def test_port_follows_the_option_into_pf(self):
        rules = studio("{ replayProxy.port = lib.mkForce 9889; }", f"builtins.readFile {PF_RULES}")
        self.assertEqual(STUDIO_PF_RULES.replace("port 8889 ", "port 9889 "), rules)
        config = studio("{ replayProxy.port = lib.mkForce 9889; }", f"builtins.readFile (builtins.elemAt {self.AGENT}.ProgramArguments 3)")
        self.assertIn("Port 9889\n", config)

    def test_refuses_github_hosts_inexact_names_clashing_ports_and_a_missing_sandbox_proxy(self):
        github = ["github.com", "api.github.com", "raw.githubusercontent.com", "objects.githubusercontent.com"]
        inexact = ["*.npmjs.org", "Registry.npmjs.org"]
        clashing = [8888, 8892, 8893]
        results = failures(
            "{ }",
            *[f'{{ replayProxy.allowedDomains = lib.mkForce [ "registry.npmjs.org" "{d}" ]; }}' for d in github + inexact],
            *[f"{{ replayProxy.port = lib.mkForce {port}; }}" for port in clashing],
            "{ proxy.listenAddress = lib.mkForce null; modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; githubProxy.enable = lib.mkForce false; }",
            "{ enable = lib.mkForce false; modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; githubProxy.enable = lib.mkForce false; }",
        )
        self.assertEqual([], results[0])
        results = iter(results[1:])
        for domain in github:
            with self.subTest(domain=domain):
                failed = next(results)
                self.assertTrue(any("replayProxy.allowedDomains must hold no GitHub host" in m for m in failed), failed)
        for domain in inexact:
            with self.subTest(domain=domain):
                failed = next(results)
                self.assertTrue(any("replayProxy.allowedDomains takes exact lowercase hostnames" in m for m in failed), failed)
        for port in clashing:
            with self.subTest(port=port):
                failed = next(results)
                self.assertTrue(any("replayProxy.port must differ" in m for m in failed), failed)
        for name in ("no listenAddress", "not enabled"):
            with self.subTest(name):
                failed = next(results)
                self.assertTrue(any("replayProxy requires" in m for m in failed), failed)

    def test_one_firewall_exception_for_the_shared_tinyproxy(self):
        tinyproxy = studio("{ }", f"builtins.head {self.AGENT}.ProgramArguments")
        for name, settings in {
            "with the replay proxy": "{ }",
            "without it": "{ replayProxy.enable = lib.mkForce false; }",
        }.items():
            with self.subTest(name):
                activation = studio(settings, "config.system.activationScripts.extraActivation.text")
                self.assertEqual(1, activation.count(TINYPROXY_FIREWALL))
                self.assertEqual(1, activation.count(f"socketfilterfw --add {tinyproxy} "))
                self.assertEqual(1, activation.count(f"socketfilterfw --unblock {tinyproxy} "))


SAMPLER_ONLY = (
    "{ enable = lib.mkForce false; modelProxy.enable = lib.mkForce false; githubProxy.enable = lib.mkForce false; "
    f"replayProxy.enable = lib.mkForce false; {NO_PLANNING} {NO_CAPABILITY_PROXIES} supervisor.enable = lib.mkForce false; "
    "sggMantaSynthesis.enable = lib.mkForce false; secondBrainMantaSynthesis.enable = lib.mkForce false; sggAgentTabs.enable = lib.mkForce false; routinesSync.enable = lib.mkForce false; sampler = { enable = lib.mkForce true; hostAgent = lib.mkForce true; tailscaleHttpsPort = lib.mkForce null; }; }"
)


class Sampler(unittest.TestCase):
    """The shared usage sampler: its own agent and route, independent of the SGG agent."""

    def test_agent_runs_the_contract_command_without_secrets(self):
        agent = studio(SAMPLER_ONLY, "config.launchd.user.agents.pi-durable-sampler.serviceConfig")
        self.assertEqual(
            [
                "/opt/homebrew/bin/node",
                f"{HOME}/.local/share/pi-durable/sgg-deployment/dist/workspaces/sampler/src/main.js",
                "run",
                "--config",
                f"{HOME}/.config/pi-durable/sampler.json",
            ],
            agent["ProgramArguments"],
        )
        self.assertEqual({"HOME", "PATH"}, set(agent["EnvironmentVariables"]))
        sgg = studio(ENABLED, "config.launchd.user.agents.pi-durable-sgg.serviceConfig.EnvironmentVariables")
        self.assertEqual(sgg, agent["EnvironmentVariables"])
        self.assertTrue(agent["RunAtLoad"])
        self.assertTrue(agent["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-sampler.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-sampler.error.log", agent["StandardErrorPath"])

    def test_runs_without_the_sgg_agent_and_routes_nothing_until_a_port_is_set(self):
        s = studio(SAMPLER_ONLY, SUMMARY)
        self.assertFalse(s["enable"])
        self.assertEqual([], s["failed"])
        self.assertEqual(["pi-durable-sampler"], [name for name in s["agents"] if "pi-durable" in name])
        self.assertEqual([], [name for name in s["system"] if "pi-durable" in name])
        self.assertNotIn("pi-durable-page-route", s["activation"])

    def test_disabled_declares_nothing(self):
        s = studio("{ sampler.enable = lib.mkForce false; }", SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertNotIn("pi-durable-sampler", s["agents"])
        self.assertNotIn("http://127.0.0.1:8791", s["activation"])
        self.assertIn("8790 http://127.0.0.1:8790", s["activation"])

    def test_route_goes_through_the_guard_on_its_own_port(self):
        activation = studio(
            "{ sampler = { enable = lib.mkForce true; port = lib.mkForce 8793; tailscaleHttpsPort = lib.mkForce 8444; }; planning.tailscaleHttpsPort = lib.mkForce null; }",
            "config.system.activationScripts.extraActivation.text",
        )
        self.assertEqual(2, activation.count("pi-durable-page-route.sh"))
        self.assertIn("8444 http://127.0.0.1:8793", activation)
        self.assertIn("8790 http://127.0.0.1:8790", activation)

    def test_refuses_the_sgg_page_ports_and_a_route_without_tailscale(self):
        accepted, same_port, same_route = failures(
            "{ }",
            "{ sampler.port = lib.mkForce 8790; }",
            "{ sampler.tailscaleHttpsPort = lib.mkForce 8790; }",
        )
        self.assertEqual([], accepted)
        self.assertTrue(any("sampler.port" in m for m in same_port), same_port)
        self.assertTrue(any("sampler.tailscaleHttpsPort" in m for m in same_route), same_route)
        # Without the SGG agent, its ports are not the sampler's concern.
        self.assertEqual([], failures(f"{{ enable = lib.mkForce false; modelProxy.enable = lib.mkForce false; githubProxy.enable = lib.mkForce false; replayProxy.enable = lib.mkForce false; {NO_PLANNING} {NO_CAPABILITY_PROXIES} sampler.port = lib.mkForce 8790; }}")[0])
        failed = json.loads(nix("eval", "--json", "--impure", "--expr", f"""
          let
            studio = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio;
            inherit (studio.pkgs) lib;
            config = (studio.extendModules {{ modules = [ {{
              services.pi-durable = {{ enable = lib.mkForce false; sampler.tailscaleHttpsPort = lib.mkForce 8791; }};
              services.tailscale.enable = lib.mkForce false;
            }} ]; }}).config;
          in {FAILED}
        """))
        self.assertTrue(any("sampler.tailscaleHttpsPort requires services.tailscale" in m for m in failed), failed)


DEPLOYMENT = f"{HOME}/.local/share/pi-durable/sgg-deployment"
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
AGENTS = "config.launchd.user.agents"


def planning_network(value):
    """A sandbox-network address case moved onto the planning service network's addresses."""
    return value.replace("192.168.128", "192.168.129").replace("fd85:1c07:74fb:2dc7", "fdd2:4a0c:729f:fb6")


def planning(listen='"192.168.129.1"', clients='[ "192.168.129.0/24" ]', ipv6='"fdd2:4a0c:729f:fb6::/64"'):
    return (
        f"{{ planning = {{ listenAddress = lib.mkForce {listen}; "
        f"allowedClients = lib.mkForce {clients}; ipv6Subnet = lib.mkForce {ipv6}; }}; }}"
    )


class PlanningOff(unittest.TestCase):
    """With the forge broker and planning disabled, everything is as before durable-pi-workspace#48."""

    OFF = f"{{ {NO_PLANNING} }}"

    def test_disabled_leaves_the_sandbox_anchor_byte_identical_and_declares_nothing_new(self):
        s = studio(self.OFF, SUMMARY)
        self.assertEqual([], s["failed"])
        for agent in ("pi-durable-forge-broker", "pi-durable-planning-sandbox-proxy"):
            self.assertNotIn(agent, s["agents"])
        self.assertEqual(["pi-durable-pf"], [name for name in s["system"] if "pi-durable" in name])
        self.assertEqual(SANDBOX_PF_RULES_WITHOUT_PLANNING, studio(self.OFF, f"builtins.readFile {PF_RULES}"))
        self.assertNotIn("8894", SANDBOX_PF_RULES_WITHOUT_PLANNING)
        self.assertNotIn(PLANNING_PF_ANCHOR, s["activation"])
        self.assertNotIn("planning", s["activation"])
        self.assertNotIn("http://127.0.0.1:8792", s["activation"])
        self.assertEqual(2, s["activation"].count("pi-durable-page-route.sh"))

    def test_enabled_adds_exactly_the_forge_brokers_line_to_the_sandbox_anchor(self):
        self.assertEqual(
            SANDBOX_PF_RULES_WITHOUT_PLANNING.splitlines(True),
            [line for line in STUDIO_PF_RULES.splitlines(True) if line != FORGE_BROKER_PF_RULE],
        )
        self.assertEqual(1, STUDIO_PF_RULES.count(FORGE_BROKER_PF_RULE))


class ForgeBroker(unittest.TestCase):
    """The forge broker (durable-pi-workspace#48): Nix's Node, Nix's git and openssh, 8894 on both gateways."""

    AGENT = f"{AGENTS}.pi-durable-forge-broker.serviceConfig"

    def test_agent_runs_the_contract_command_with_only_nix_git_and_openssh_on_path(self):
        agent = studio("{ }", self.AGENT)
        node = studio("{ }", "builtins.head config.launchd.user.agents.pi-durable-model-proxy.serviceConfig.ProgramArguments")
        self.assertTrue(node.startswith("/nix/store/") and node.endswith("/bin/node"), node)
        self.assertEqual(
            [node, f"{DEPLOYMENT}/dist/workspaces/proxies/src/forgejo-proxy-main.js", "run", "--config", f"{HOME}/.config/pi-durable/forge-broker.json"],
            agent["ProgramArguments"],
        )
        # HOME and PATH only, no secret; PATH exactly the write proxy's.
        self.assertEqual({"HOME", "PATH"}, set(agent["EnvironmentVariables"]))
        self.assertEqual(HOME, agent["EnvironmentVariables"]["HOME"])
        self.assertEqual(
            ":".join(studio("{ }", 'map (p: "${p}/bin") [ pkgs.git pkgs.openssh ]')),
            agent["EnvironmentVariables"]["PATH"],
        )
        self.assertEqual(
            studio("{ }", f"{AGENTS}.pi-durable-github-proxy.serviceConfig.EnvironmentVariables"),
            agent["EnvironmentVariables"],
        )
        self.assertIs(True, agent["RunAtLoad"])
        self.assertIs(True, agent["KeepAlive"])
        self.assertIsNone(agent.get("ExitTimeOut"))
        self.assertEqual("/tmp/pi-durable-forge-broker.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-forge-broker.error.log", agent["StandardErrorPath"])

    def test_port_follows_the_option_into_both_anchors(self):
        settings = "{ forgeBroker.port = lib.mkForce 9894; }"
        self.assertEqual(STUDIO_PF_RULES.replace("port 8894 ", "port 9894 "), studio(settings, f"builtins.readFile {PF_RULES}"))
        self.assertEqual(PLANNING_PF_RULES.replace("port 8894 ", "port 9894 "), studio(settings, f"builtins.readFile {PLANNING_PF_RULES_FILE}"))

    def test_refuses_without_the_sandbox_proxy_or_on_a_clashing_port(self):
        clashing = {8888: "proxy.port", 8892: "proxy.port", 8893: "proxy.port", 8889: "proxy.port",
                    8790: "pages' ports", 8791: "pages' ports", 8792: "pages' ports"}
        accepted, model_off_same_port, no_listen, disabled, *ports = failures(
            "{ }",
            f"{{ modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; forgeBroker.port = lib.mkForce 8892; {NO_SGG_NETWORKS} {NO_SECOND_BRAIN_NETWORKS} }}",
            "{ proxy.listenAddress = lib.mkForce null; }",
            "{ enable = lib.mkForce false; }",
            *[f"{{ forgeBroker.port = lib.mkForce {port}; }}" for port in clashing],
        )
        self.assertEqual([], accepted)
        self.assertEqual([], model_off_same_port)
        for failed in (no_listen, disabled):
            self.assertTrue(any("forgeBroker requires services.pi-durable.enable and proxy.listenAddress" in m for m in failed), failed)
        for (port, what), failed in zip(clashing.items(), ports):
            with self.subTest(port=port):
                self.assertTrue(any(m.startswith("services.pi-durable.forgeBroker.port must differ") and what in m for m in failed), failed)


class Planning(unittest.TestCase):
    """Planning on VMs (durable-pi-workspace#48, #535): its network's pf anchor and its page's route."""


    def test_anchor_passes_the_forge_broker_its_model_proxy_and_relays_and_refuses_everything_else(self):
        self.assertEqual(PLANNING_PF_RULES, studio("{ }", f"builtins.readFile {PLANNING_PF_RULES_FILE}"))

    def test_this_macs_pfctl_parses_the_planning_anchor_as_intended(self):
        rules = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr("{ }", f'pkgs.writeText "pi-durable-planning.pf" (builtins.readFile {PLANNING_PF_RULES_FILE})'),
        ).strip().splitlines()[-1]
        parsed = subprocess.run(["/sbin/pfctl", "-nvf", rules], text=True, capture_output=True)
        self.assertEqual(0, parsed.returncode, parsed.stderr)
        lines = parsed.stdout.splitlines()
        forge = "pass in quick inet proto tcp from 192.168.129.0/24 to 192.168.129.1 port = 8894 flags S/SA keep state"
        model = "pass in quick inet proto tcp from 192.168.129.0/24 to 192.168.129.1 port = 8892 flags S/SA keep state"
        relay = "pass in quick inet proto tcp from 192.168.129.0/24 to 192.168.129.1 port = 8896 flags S/SA keep state"
        second = relay.replace("8896", "8897")
        blocking = "block return in quick on ! lo0 inet from 192.168.129.0/24 to any"
        link_local = {
            f"block return in quick on {bridge} inet6 proto {proto} from fe80::/10 to any"
            for bridge in BRIDGES for proto in ("tcp", "udp")
        }
        self.assertEqual(
            {forge, model, relay, second, blocking, "block return in quick on ! lo0 inet6 from fdd2:4a0c:729f:fb6::/64 to any"} | link_local,
            set(lines),
        )
        self.assertEqual(len(lines), len(set(lines)))
        self.assertLess(lines.index(forge), lines.index(blocking))
        self.assertLess(lines.index(model), lines.index(blocking))
        self.assertLess(lines.index(relay), lines.index(blocking))
        self.assertLess(lines.index(second), lines.index(blocking))

    def test_activation_and_a_root_daemon_load_it_with_its_own_token(self):
        daemon = studio("{ }", PLANNING_PF_DAEMON)
        sandbox = studio("{ }", PF_DAEMON)
        args = daemon["ProgramArguments"]
        # Shaped exactly like the sandbox anchor's daemon: the same wrapper and loader.
        self.assertEqual(sandbox["ProgramArguments"][:7], args[:7])
        self.assertEqual(PLANNING_PF_ANCHOR, args[7])
        self.assertTrue(args[8].endswith("-pi-durable-planning.pf"))
        self.assertEqual("/var/run/pi-durable-planning-pf.token", args[9])
        self.assertEqual(10, len(args))
        unshared = {"Label": None, "ProgramArguments": None, "StandardOutPath": None, "StandardErrorPath": None}
        self.assertEqual({**sandbox, **unshared}, {**daemon, **unshared})
        self.assertEqual("org.nixos.pi-durable-planning-pf", daemon["Label"])
        self.assertEqual("/var/log/pi-durable-planning-pf.log", daemon["StandardOutPath"])
        self.assertEqual("/var/log/pi-durable-planning-pf.log", daemon["StandardErrorPath"])
        self.assertIsNone(daemon["UserName"], "runs as root")
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text")
        self.assertIn(f"/sbin/pfctl {PLANNING_PF_ANCHOR} ", activation)
        self.assertIn("/var/run/pi-durable-planning-pf.token", activation)
        self.assertEqual(1, activation.count("# === pi-durable planning service network isolation (pf) ==="))

    def test_route_goes_through_the_guard_on_8792_only_when_set(self):
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text")
        self.assertEqual(3, activation.count("pi-durable-page-route.sh"))
        self.assertEqual(1, activation.count("# === pi-durable planning page via Tailscale Serve ==="))
        self.assertIn(" 8792 http://127.0.0.1:8792;", activation)
        # The planning network's pf anchor is loaded before its page is routed.
        self.assertLess(
            activation.index("# === pi-durable planning service network isolation (pf) ==="),
            activation.index(" 8792 http://127.0.0.1:8792;"),
        )
        unrouted = studio("{ planning.tailscaleHttpsPort = lib.mkForce null; }", SUMMARY)
        self.assertEqual([], unrouted["failed"])
        self.assertEqual(2, unrouted["activation"].count("pi-durable-page-route.sh"))
        self.assertNotIn("http://127.0.0.1:8792", unrouted["activation"])
        moved = studio("{ planning = { relayPort = lib.mkForce 8793; tailscaleHttpsPort = lib.mkForce 8445; }; }",
                       "config.system.activationScripts.extraActivation.text")
        self.assertIn(" 8445 http://127.0.0.1:8793;", moved)

    def test_addresses_take_the_sandbox_proxys_cases(self):
        for field, accepted, refused in (
            ("planning.listenAddress", [planning()], [planning(listen=planning_network(v)) for v in LISTEN_REFUSED]),
            ("planning.allowedClients", [planning(clients=planning_network(v)) for v in CLIENTS_ACCEPTED],
             [planning(clients=planning_network(v)) for v in CLIENTS_REFUSED]),
            ("planning.ipv6Subnet", [planning(ipv6=planning_network(v)) for v in IPV6_ACCEPTED],
             [planning(ipv6=planning_network(v)) for v in IPV6_REFUSED]),
        ):
            results = failures(*accepted, *refused)
            for settings, failed in zip(accepted, results):
                with self.subTest(accepted=settings):
                    self.assertEqual([], failed)
            for settings, failed in zip(refused, results[len(accepted):]):
                with self.subTest(refused=settings):
                    self.assertTrue(any(f"services.pi-durable.{field} must" in m for m in failed), failed)
        # Required: nothing set is refused as each field.
        [failed] = failures("{ planning = { listenAddress = lib.mkForce null; allowedClients = lib.mkForce [ ]; ipv6Subnet = lib.mkForce null; }; }")
        for field in ("planning.listenAddress", "planning.allowedClients", "planning.ipv6Subnet"):
            self.assertTrue(any(f"services.pi-durable.{field} must" in m for m in failed), (field, failed))

    def test_refuses_the_sandbox_networks_addresses(self):
        cases = [
            planning(listen='"192.168.128.1"'),
            planning(clients='[ "192.168.129.0/24" "192.168.128.0/24" ]'),
            planning(ipv6='"fd85:1c07:74fb:2dc7::/64"'),
        ]
        for settings, failed in zip(cases, failures(*cases)):
            with self.subTest(settings):
                self.assertTrue(any("services.pi-durable.planning's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's" in m for m in failed), failed)

    def test_refuses_without_the_forge_broker_or_on_clashing_ports(self):
        no_forge, disabled, relay_page, relay_sampler, serve_page, serve_sampler = failures(
            "{ forgeBroker.enable = lib.mkForce false; }",
            "{ enable = lib.mkForce false; }",
            "{ planning.relayPort = lib.mkForce 8790; }",
            "{ planning.relayPort = lib.mkForce 8791; }",
            "{ planning.tailscaleHttpsPort = lib.mkForce 8790; }",
            "{ planning.tailscaleHttpsPort = lib.mkForce 8791; }",
        )
        for failed in (no_forge, disabled):
            self.assertTrue(any("planning requires services.pi-durable.enable and forgeBroker" in m for m in failed), failed)
        for failed in (relay_page, relay_sampler):
            self.assertTrue(any("planning.relayPort must differ from the pages' ports" in m for m in failed), failed)
        for failed in (serve_page, serve_sampler):
            self.assertTrue(any("planning.tailscaleHttpsPort must differ from the other pages' Serve ports" in m for m in failed), failed)
        failed = json.loads(nix("eval", "--json", "--impure", "--expr", f"""
          let
            studio = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio;
            inherit (studio.pkgs) lib;
            config = (studio.extendModules {{ modules = [ {{
              services.pi-durable = {{ page.tailscaleHttpsPort = lib.mkForce null; sampler.tailscaleHttpsPort = lib.mkForce null; }};
              services.tailscale.enable = lib.mkForce false;
            }} ]; }}).config;
          in {FAILED}
        """))
        self.assertIn("services.pi-durable.planning.tailscaleHttpsPort requires services.tailscale", failed)


class WorkspaceRelayPorts(unittest.TestCase):
    """Workspace relay ports (durable-pi-workspace#421, #535): passed on the planning gateway, never a sandbox network's."""

    def test_studio_passes_both_ssh_port_forwarders_ports_in_the_planning_anchor_alone(self):
        self.assertEqual([8896, 8897], studio("{ }", "config.services.pi-durable.planning.workspaceRelayPorts"))
        planning_rules = studio("{ }", f"builtins.readFile {PLANNING_PF_RULES_FILE}")
        self.assertEqual(1, planning_rules.count(WORKSPACE_RELAY_PF_RULE))
        self.assertEqual(1, planning_rules.count(SECOND_RELAY_PF_RULE))
        # After the forge broker's and the model proxy's passes, in order, before every block.
        lines = planning_rules.splitlines(True)
        self.assertEqual([WORKSPACE_RELAY_PF_RULE, SECOND_RELAY_PF_RULE], lines[3:5])
        self.assertTrue(lines[5].startswith("block return "))
        for rules_file in (PF_RULES, PLANNING_SANDBOX_PF_RULES_FILE):
            rules = studio("{ }", f"builtins.readFile {rules_file}")
            self.assertNotIn("8896", rules)
            self.assertNotIn("8897", rules)
        self.assertEqual(STUDIO_PF_RULES, studio("{ }", f"builtins.readFile {PF_RULES}"))

    def test_empty_leaves_both_anchors_byte_identical_to_before(self):
        settings = "{ planning.workspaceRelayPorts = lib.mkForce [ ]; }"
        s = studio(settings, SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertEqual(PLANNING_PF_RULES.replace(WORKSPACE_RELAY_PF_RULES, ""), studio(settings, f"builtins.readFile {PLANNING_PF_RULES_FILE}"))
        self.assertEqual(STUDIO_PF_RULES, studio(settings, f"builtins.readFile {PF_RULES}"))
        self.assertNotIn("8896", PLANNING_PF_RULES.replace(WORKSPACE_RELAY_PF_RULES, ""))

    def test_each_port_follows_the_option_into_the_planning_anchor_in_order(self):
        settings = "{ planning.workspaceRelayPorts = lib.mkForce [ 9901 9900 ]; }"
        rule = WORKSPACE_RELAY_PF_RULE.replace
        self.assertEqual(
            PLANNING_PF_RULES.replace(WORKSPACE_RELAY_PF_RULES, rule("port 8896 ", "port 9901 ") + rule("port 8896 ", "port 9900 ")),
            studio(settings, f"builtins.readFile {PLANNING_PF_RULES_FILE}"),
        )
        self.assertEqual(STUDIO_PF_RULES, studio(settings, f"builtins.readFile {PF_RULES}"))

    def test_refuses_a_sandbox_anchor_port_or_one_already_passed_on_the_planning_gateway(self):
        in_sandbox = [f"{{ planning.workspaceRelayPorts = lib.mkForce [ 8896 {port} ]; }}" for port in (8888, 8892, 8893, 8889, 8894)]
        # A sandbox listener moved onto the relay port would put it in the sandbox anchor.
        moved = ["{ modelProxy.port = lib.mkForce 8896; }", "{ replayProxy.port = lib.mkForce 8896; }", "{ forgeBroker.port = lib.mkForce 8896; }"]
        # Every other port the planning gateway passes is the sandbox anchor's too, so a port listed twice is the
        # one refusal that is the planning gateway's alone.
        on_planning = ["{ planning.workspaceRelayPorts = lib.mkForce [ 8896 8896 ]; }"]
        accepted, *results = failures("{ }", *in_sandbox, *moved, *on_planning)
        self.assertEqual([], accepted)
        sandbox_message = "services.pi-durable.planning.workspaceRelayPorts must never be passed by the sandbox network's pf anchor"
        planning_message = "services.pi-durable.planning.workspaceRelayPorts must differ from the ports already passed on the planning gateway"
        for settings, failed in zip(in_sandbox + moved, results):
            with self.subTest(settings):
                self.assertTrue(any(m.startswith(sandbox_message) for m in failed), failed)
        for settings, failed in zip(on_planning, results[len(in_sandbox) + len(moved):]):
            with self.subTest(settings):
                self.assertTrue(any(m.startswith(planning_message) for m in failed), failed)
                self.assertFalse(any(m.startswith(sandbox_message) for m in failed), failed)


PLANNING_SANDBOX_PROXY = f"{AGENTS}.pi-durable-planning-sandbox-proxy.serviceConfig"
PLANNING_SANDBOX_OFF = "{ planningSandbox.enable = lib.mkForce false; }"


def planning_sandbox(listen='"192.168.130.1"', clients='[ "192.168.130.0/24" ]', ipv6='"fd17:b92:207f:9aa0::/64"'):
    return (
        f"{{ planningSandbox = {{ listenAddress = lib.mkForce {listen}; "
        f"allowedClients = lib.mkForce {clients}; ipv6Subnet = lib.mkForce {ipv6}; }}; }}"
    )


def planning_sandbox_network(value):
    """A sandbox-network address case moved onto planning's sandbox network's addresses."""
    return value.replace("192.168.128", "192.168.130").replace("fd85:1c07:74fb:2dc7", "fd17:b92:207f:9aa0")


class PlanningSandbox(unittest.TestCase):
    """Planning's sandbox network (durable-pi-workspace#535): its pf anchor, its sandbox proxy and its anchor VM."""

    def test_studio_names_the_network_the_orchestrator_created(self):
        self.assertEqual(
            {"enable": True, "network": "pi-durable-planning-sandbox", "listenAddress": "192.168.130.1",
             "allowedClients": ["192.168.130.0/24"], "ipv6Subnet": "fd17:b92:207f:9aa0::/64"},
            studio("{ }", "{ inherit (config.services.pi-durable.planningSandbox) enable network listenAddress allowedClients ipv6Subnet; }"),
        )

    def test_anchor_passes_its_sandbox_proxy_and_the_forgejo_proxy_and_nothing_else(self):
        rules = studio("{ }", f"builtins.readFile {PLANNING_SANDBOX_PF_RULES_FILE}")
        self.assertEqual(PLANNING_SANDBOX_PF_RULES, rules)
        # Not the model proxy, the write proxy, the replay proxy or the SSH port forwarders.
        for port in ("8892", "8893", "8889", "8896", "8897"):
            self.assertNotIn(port, rules)
        # And the other two anchors never pass this network.
        for other in (PF_RULES, PLANNING_PF_RULES_FILE):
            self.assertNotIn("192.168.130", studio("{ }", f"builtins.readFile {other}"))

    def test_this_macs_pfctl_parses_it_as_intended(self):
        rules = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr("{ }", f'pkgs.writeText "pi-durable-planning-sandbox.pf" (builtins.readFile {PLANNING_SANDBOX_PF_RULES_FILE})'),
        ).strip().splitlines()[-1]
        parsed = subprocess.run(["/sbin/pfctl", "-nvf", rules], text=True, capture_output=True)
        self.assertEqual(0, parsed.returncode, parsed.stderr)
        lines = parsed.stdout.splitlines()
        proxy = "pass in quick inet proto tcp from 192.168.130.0/24 to 192.168.130.1 port = 8888 flags S/SA keep state"
        forge = "pass in quick inet proto tcp from 192.168.130.0/24 to 192.168.130.1 port = 8894 flags S/SA keep state"
        blocking = "block return in quick on ! lo0 inet from 192.168.130.0/24 to any"
        link_local = {
            f"block return in quick on {bridge} inet6 proto {proto} from fe80::/10 to any"
            for bridge in BRIDGES for proto in ("tcp", "udp")
        }
        self.assertEqual(
            {proxy, forge, blocking, "block return in quick on ! lo0 inet6 from fd17:b92:207f:9aa0::/64 to any"} | link_local,
            set(lines),
        )
        self.assertEqual(len(lines), len(set(lines)))
        self.assertLess(lines.index(proxy), lines.index(blocking))
        self.assertLess(lines.index(forge), lines.index(blocking))

    def test_activation_and_a_root_daemon_load_it_with_its_own_token(self):
        daemon = studio("{ }", PLANNING_SANDBOX_PF_DAEMON)
        sandbox = studio("{ }", PF_DAEMON)
        args = daemon["ProgramArguments"]
        self.assertEqual(sandbox["ProgramArguments"][:7], args[:7])
        self.assertEqual(PLANNING_SANDBOX_PF_ANCHOR, args[7])
        self.assertTrue(args[8].endswith("-pi-durable-planning-sandbox.pf"))
        self.assertEqual("/var/run/pi-durable-planning-sandbox-pf.token", args[9])
        self.assertEqual(10, len(args))
        unshared = {"Label": None, "ProgramArguments": None, "StandardOutPath": None, "StandardErrorPath": None}
        self.assertEqual({**sandbox, **unshared}, {**daemon, **unshared})
        self.assertEqual("org.nixos.pi-durable-planning-sandbox-pf", daemon["Label"])
        self.assertEqual("/var/log/pi-durable-planning-sandbox-pf.log", daemon["StandardOutPath"])
        self.assertEqual("/var/log/pi-durable-planning-sandbox-pf.log", daemon["StandardErrorPath"])
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text")
        self.assertIn(f"/sbin/pfctl {PLANNING_SANDBOX_PF_ANCHOR} ", activation)
        self.assertIn("/var/run/pi-durable-planning-sandbox-pf.token", activation)
        self.assertEqual(1, activation.count("# === pi-durable planning sandbox network isolation (pf) ==="))

    def test_sandbox_proxy_is_tinyproxy_on_its_own_gateway_with_the_package_hosts_and_no_github(self):
        agent = studio("{ }", PLANNING_SANDBOX_PROXY)
        sgg = studio("{ }", f"{AGENTS}.pi-durable-proxy.serviceConfig")
        self.assertEqual("org.nixos.pi-durable-planning-sandbox-proxy", agent["Label"])
        self.assertEqual(sgg["ProgramArguments"][:3], agent["ProgramArguments"][:3])
        self.assertTrue(agent["ProgramArguments"][3].endswith("-pi-durable-planning-sandbox-tinyproxy.conf"))
        self.assertEqual(4, len(agent["ProgramArguments"]))
        self.assertEqual(sgg.get("EnvironmentVariables"), agent.get("EnvironmentVariables"))
        self.assertIs(True, agent["RunAtLoad"])
        self.assertIs(True, agent["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-planning-sandbox-proxy.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-planning-sandbox-proxy.error.log", agent["StandardErrorPath"])
        config = studio("{ }", f"builtins.readFile (builtins.elemAt {PLANNING_SANDBOX_PROXY}.ProgramArguments 3)")
        directives = [line for line in config.splitlines() if line.strip()]
        [filter_line] = [line for line in directives if line.startswith("Filter ")]
        self.assertEqual(
            ["Listen 192.168.130.1", "Port 8888", "Allow 192.168.130.0/24", "ConnectPort 443", "FilterType fnmatch",
             "FilterDefaultDeny Yes", filter_line],
            directives,
        )
        path = filter_line.split('"')[1]
        self.assertTrue(path.endswith("-pi-durable-planning-sandbox-proxy-allowlist"), path)
        hosts = studio("{ }", f'lib.splitString "\\n" (lib.removeSuffix "\\n" (builtins.readFile "{path}"))')
        self.assertEqual(PACKAGE_HOSTS, hosts)
        self.assertFalse([h for h in hosts if "github" in h])

    def test_one_firewall_exception_for_the_shared_tinyproxy(self):
        tinyproxy = studio("{ }", f"builtins.head {PLANNING_SANDBOX_PROXY}.ProgramArguments")
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text")
        self.assertEqual(1, activation.count(f"socketfilterfw --add {tinyproxy} "))

    def test_the_forgejo_proxys_and_sandbox_proxys_ports_follow_the_options(self):
        moved = studio("{ forgeBroker.port = lib.mkForce 9894; planningSandbox.sandboxProxy.port = lib.mkForce 9888; }",
                       f"builtins.readFile {PLANNING_SANDBOX_PF_RULES_FILE}")
        self.assertEqual(PLANNING_SANDBOX_PF_RULES.replace("port 8894 ", "port 9894 ").replace("port 8888 ", "port 9888 "), moved)
        config = studio("{ planningSandbox.sandboxProxy.port = lib.mkForce 9888; }",
                        f"builtins.readFile (builtins.elemAt {PLANNING_SANDBOX_PROXY}.ProgramArguments 3)")
        self.assertIn("Port 9888\n", config)

    def test_off_declares_nothing_and_leaves_the_other_anchors_as_they_were(self):
        on, off = studio("{ }", SUMMARY), studio(PLANNING_SANDBOX_OFF, SUMMARY)
        self.assertEqual([], off["failed"])
        self.assertEqual(sorted(set(on["agents"]) - {"pi-durable-planning-sandbox-proxy", NET_ANCHORS["pi-durable-planning-sandbox"]}),
                         sorted(off["agents"]))
        self.assertEqual(
            [
                "pi-durable-pf",
                "pi-durable-planning-pf",
                "pi-durable-second-brain-sandbox-pf",
                "pi-durable-second-brain-service-pf",
                "pi-durable-sgg-sandbox-pf",
                "pi-durable-sgg-service-pf",
            ],
            [n for n in off["system"] if "pi-durable" in n],
        )
        self.assertNotIn(PLANNING_SANDBOX_PF_ANCHOR, off["activation"])
        self.assertNotIn("192.168.130", off["activation"])
        self.assertEqual(STUDIO_PF_RULES, studio(PLANNING_SANDBOX_OFF, f"builtins.readFile {PF_RULES}"))
        self.assertEqual(PLANNING_PF_RULES, studio(PLANNING_SANDBOX_OFF, f"builtins.readFile {PLANNING_PF_RULES_FILE}"))

    def test_addresses_take_the_sandbox_proxys_cases(self):
        for field, accepted, refused in (
            ("planningSandbox.listenAddress", [planning_sandbox()], [planning_sandbox(listen=planning_sandbox_network(v)) for v in LISTEN_REFUSED]),
            ("planningSandbox.allowedClients", [planning_sandbox(clients=planning_sandbox_network(v)) for v in CLIENTS_ACCEPTED],
             [planning_sandbox(clients=planning_sandbox_network(v)) for v in CLIENTS_REFUSED]),
            ("planningSandbox.ipv6Subnet", [planning_sandbox(ipv6=planning_sandbox_network(v)) for v in IPV6_ACCEPTED],
             [planning_sandbox(ipv6=planning_sandbox_network(v)) for v in IPV6_REFUSED]),
        ):
            results = failures(*accepted, *refused)
            for settings, failed in zip(accepted, results):
                with self.subTest(accepted=settings):
                    self.assertEqual([], failed)
            for settings, failed in zip(refused, results[len(accepted):]):
                with self.subTest(refused=settings):
                    self.assertTrue(any(f"services.pi-durable.{field} must" in m for m in failed), failed)

    def test_refuses_the_other_networks_addresses(self):
        cases = [
            planning_sandbox(listen='"192.168.128.1"'),
            planning_sandbox(listen='"192.168.129.1"'),
            planning_sandbox(clients='[ "192.168.130.0/24" "192.168.128.0/24" ]'),
            planning_sandbox(clients='[ "192.168.129.0/24" ]'),
            planning_sandbox(ipv6='"fd85:1c07:74fb:2dc7::/64"'),
            planning_sandbox(ipv6='"fdd2:4a0c:729f:fb6::/64"'),
            '{ planningSandbox.network = lib.mkForce "pi-durable-planning"; }',
            '{ planningSandbox.network = lib.mkForce "pi-durable-sgg"; }',
        ]
        results = failures(*cases)
        for settings, failed in zip(cases[:6], results):
            with self.subTest(settings):
                self.assertTrue(any("services.pi-durable.planningSandbox's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's" in m for m in failed), failed)
        for settings, failed in zip(cases[6:], results[6:]):
            with self.subTest(settings):
                self.assertTrue(any("must differ from proxy.network" in m for m in failed), failed)

    def test_refuses_without_planning_or_the_forgejo_proxy(self):
        message = "services.pi-durable.planningSandbox requires services.pi-durable.enable, planning and forgeBroker"
        accepted, no_planning, no_forge, disabled = failures(
            "{ }",
            "{ planning.enable = lib.mkForce false; }",
            "{ forgeBroker.enable = lib.mkForce false; }",
            "{ enable = lib.mkForce false; }",
        )
        self.assertEqual([], accepted)
        for failed in (no_planning, no_forge, disabled):
            self.assertTrue(any(m.startswith(message) for m in failed), failed)

    def test_refuses_github_hosts_inexact_names_and_ports_it_must_never_pass(self):
        github = ["github.com", "api.github.com", "raw.githubusercontent.com", "objects.githubusercontent.com"]
        inexact = ["*.npmjs.org", "Registry.npmjs.org"]
        # The Forgejo proxy's port, the model proxy's and the SSH port forwarders'.
        never = [8894, 8892, 8896, 8897]
        results = failures(
            *[f'{{ planningSandbox.sandboxProxy.allowedDomains = lib.mkForce [ "registry.npmjs.org" "{d}" ]; }}' for d in github + inexact],
            *[f"{{ planningSandbox.sandboxProxy.port = lib.mkForce {port}; }}" for port in never],
        )
        results = iter(results)
        for domain in github:
            with self.subTest(domain=domain):
                failed = next(results)
                self.assertTrue(any("planningSandbox.sandboxProxy.allowedDomains must hold no GitHub host" in m for m in failed), failed)
        for domain in inexact:
            with self.subTest(domain=domain):
                failed = next(results)
                self.assertTrue(any("planningSandbox.sandboxProxy.allowedDomains takes exact lowercase hostnames" in m for m in failed), failed)
        for port in never:
            with self.subTest(port=port):
                failed = next(results)
                self.assertTrue(any("planningSandbox.sandboxProxy.port must differ" in m for m in failed), failed)


SGG_SERVICE_PF_DAEMON = "config.launchd.daemons.pi-durable-sgg-service-pf.serviceConfig"
SGG_SERVICE_PF_RULES_FILE = f'(builtins.head (builtins.filter (lib.hasSuffix "-pi-durable-sgg-service.pf") {SGG_SERVICE_PF_DAEMON}.ProgramArguments))'
SGG_SANDBOX_PF_DAEMON = "config.launchd.daemons.pi-durable-sgg-sandbox-pf.serviceConfig"
SGG_SANDBOX_PF_RULES_FILE = f'(builtins.head (builtins.filter (lib.hasSuffix "-pi-durable-sgg-sandbox.pf") {SGG_SANDBOX_PF_DAEMON}.ProgramArguments))'
SGG_SANDBOX_PROXY = f"{AGENTS}.pi-durable-sgg-sandbox-proxy.serviceConfig"
SGG_SANDBOX_REPLAY_PROXY = f"{AGENTS}.pi-durable-sgg-sandbox-replay-proxy.serviceConfig"
SGG_SERVICE_OFF = f"{{ sggServiceNetwork.enable = lib.mkForce false; {NO_SGG_CAPABILITIES} }}"
SGG_SANDBOX_OFF = "{ sggSandboxNetwork.enable = lib.mkForce false; }"
# The application contract's allowlist for SGG's task VMs (`proxy.allowedDomains`' default).
SGG_TASK_HOSTS = [
    "github.com", "api.github.com", "codeload.github.com", "objects.githubusercontent.com",
    "registry.npmjs.org", "pypi.org", "files.pythonhosted.org", "raw.githubusercontent.com",
    "results-receiver.actions.githubusercontent.com", "release-assets.githubusercontent.com",
    "data.ca.gov",
]
READ_HOSTNAME = "github-read.sgg.internal"
# Every other pf anchor the module loads, with its rules file expression.
ALL_PF_RULES = {
    PF_ANCHOR: PF_RULES,
    PLANNING_PF_ANCHOR: PLANNING_PF_RULES_FILE,
    PLANNING_SANDBOX_PF_ANCHOR: PLANNING_SANDBOX_PF_RULES_FILE,
    SECOND_BRAIN_SERVICE_PF_ANCHOR: SECOND_BRAIN_SERVICE_PF_RULES_FILE,
    SECOND_BRAIN_SANDBOX_PF_ANCHOR: SECOND_BRAIN_SANDBOX_PF_RULES_FILE,
}


def sgg_network(option, listen, clients, ipv6):
    return (
        f"{{ {option} = {{ listenAddress = lib.mkForce {listen}; "
        f"allowedClients = lib.mkForce {clients}; ipv6Subnet = lib.mkForce {ipv6}; }}; }}"
    )


def sgg_service(listen='"192.168.131.1"', clients='[ "192.168.131.0/24" ]', ipv6='"fdea:1c81:a6f0:ec26::/64"'):
    return sgg_network("sggServiceNetwork", listen, clients, ipv6)


def sgg_sandbox(listen='"192.168.132.1"', clients='[ "192.168.132.0/24" ]', ipv6='"fd37:8205:5db:3582::/64"'):
    return sgg_network("sggSandboxNetwork", listen, clients, ipv6)


def moved_to(prefix, ipv6):
    """A sandbox-network address case moved onto another network's addresses."""
    return lambda value: value.replace("192.168.128", prefix).replace("fd85:1c07:74fb:2dc7", ipv6)


class SggNetworksCommon:
    """What both of SGG's new networks share: Studio's settings, the anchor's text, pfctl's parse, the loader, the refusals."""

    OPTION = ANCHOR = RULES = RULES_FILE = DAEMON = TITLE = OFF = None
    SUBNET = GATEWAY = IPV6 = NETWORK = None
    PORTS = ()

    def test_studio_names_the_network_the_orchestrator_created(self):
        self.assertEqual(
            {"enable": True, "network": self.NETWORK, "listenAddress": self.GATEWAY,
             "allowedClients": [self.SUBNET], "ipv6Subnet": self.IPV6},
            studio("{ }", f"{{ inherit (config.services.pi-durable.{self.OPTION}) enable network listenAddress allowedClients ipv6Subnet; }}"),
        )

    def test_anchor_is_exactly_its_passes_then_the_blocks(self):
        rules = studio("{ }", f"builtins.readFile {self.RULES_FILE}")
        self.assertEqual(self.RULES, rules)
        # No other anchor mentions this network.
        for anchor, other in ALL_PF_RULES.items():
            with self.subTest(anchor):
                self.assertNotIn(self.GATEWAY.rsplit(".", 1)[0] + ".", studio("{ }", f"builtins.readFile {other}"))

    def test_this_macs_pfctl_parses_it_as_intended(self):
        rules = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr("{ }", f'pkgs.writeText "{self.NETWORK}.pf" (builtins.readFile {self.RULES_FILE})'),
        ).strip().splitlines()[-1]
        parsed = subprocess.run(["/sbin/pfctl", "-nvf", rules], text=True, capture_output=True)
        self.assertEqual(0, parsed.returncode, parsed.stderr)
        lines = parsed.stdout.splitlines()
        passes = [f"pass in quick inet proto tcp from {self.SUBNET} to {self.GATEWAY} port = {p} flags S/SA keep state" for p in self.PORTS]
        blocking = f"block return in quick on ! lo0 inet from {self.SUBNET} to any"
        link_local = {
            f"block return in quick on {bridge} inet6 proto {proto} from fe80::/10 to any"
            for bridge in BRIDGES for proto in ("tcp", "udp")
        }
        self.assertEqual(set(passes) | {blocking, f"block return in quick on ! lo0 inet6 from {self.IPV6} to any"} | link_local, set(lines))
        self.assertEqual(len(lines), len(set(lines)))
        for line in passes:
            self.assertLess(lines.index(line), lines.index(blocking))

    def test_activation_and_a_root_daemon_load_it_with_its_own_token(self):
        daemon = studio("{ }", self.DAEMON)
        sandbox = studio("{ }", PF_DAEMON)
        args = daemon["ProgramArguments"]
        self.assertEqual(sandbox["ProgramArguments"][:7], args[:7])
        self.assertEqual(self.ANCHOR, args[7])
        self.assertTrue(args[8].endswith(f"-{self.NETWORK}.pf"))
        self.assertEqual(f"/var/run/{self.NETWORK}-pf.token", args[9])
        self.assertEqual(10, len(args))
        unshared = {"Label": None, "ProgramArguments": None, "StandardOutPath": None, "StandardErrorPath": None}
        self.assertEqual({**sandbox, **unshared}, {**daemon, **unshared})
        self.assertEqual(f"org.nixos.{self.NETWORK}-pf", daemon["Label"])
        self.assertEqual(f"/var/log/{self.NETWORK}-pf.log", daemon["StandardOutPath"])
        self.assertEqual(f"/var/log/{self.NETWORK}-pf.log", daemon["StandardErrorPath"])
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text")
        self.assertIn(f"/sbin/pfctl {self.ANCHOR} ", activation)
        self.assertIn(f"/var/run/{self.NETWORK}-pf.token", activation)
        self.assertEqual(1, activation.count(f"# === pi-durable {self.TITLE} network isolation (pf) ==="))

    def test_off_leaves_every_other_anchor_and_agent_as_it_was(self):
        on, off = studio("{ }", SUMMARY), studio(self.OFF, SUMMARY)
        self.assertEqual([], off["failed"])
        self.assertEqual(sorted(set(on["agents"]) - set(self.AGENTS_ADDED) - {NET_ANCHORS[self.NETWORK]}), sorted(off["agents"]))
        self.assertEqual(sorted(set(on["system"]) - {f"{self.NETWORK}-pf"}), sorted(off["system"]))
        self.assertNotIn(self.ANCHOR, off["activation"])
        self.assertNotIn(self.GATEWAY, off["activation"])
        self.assertEqual(STUDIO_PF_RULES, studio(self.OFF, f"builtins.readFile {PF_RULES}"))
        self.assertEqual(PLANNING_PF_RULES, studio(self.OFF, f"builtins.readFile {PLANNING_PF_RULES_FILE}"))
        self.assertEqual(PLANNING_SANDBOX_PF_RULES, studio(self.OFF, f"builtins.readFile {PLANNING_SANDBOX_PF_RULES_FILE}"))
        self.assertEqual(SECOND_BRAIN_SERVICE_PF_RULES, studio(self.OFF, f"builtins.readFile {SECOND_BRAIN_SERVICE_PF_RULES_FILE}"))
        self.assertEqual(SECOND_BRAIN_SANDBOX_PF_RULES, studio(self.OFF, f"builtins.readFile {SECOND_BRAIN_SANDBOX_PF_RULES_FILE}"))

    def test_addresses_take_the_sandbox_proxys_cases(self):
        make, move = self.make, moved_to(self.GATEWAY.rsplit(".", 1)[0], self.IPV6.split("::")[0])
        for field, accepted, refused in (
            (f"{self.OPTION}.listenAddress", [make()], [make(listen=move(v)) for v in LISTEN_REFUSED]),
            (f"{self.OPTION}.allowedClients", [make(clients=move(v)) for v in CLIENTS_ACCEPTED], [make(clients=move(v)) for v in CLIENTS_REFUSED]),
            (f"{self.OPTION}.ipv6Subnet", [make(ipv6=move(v)) for v in IPV6_ACCEPTED], [make(ipv6=move(v)) for v in IPV6_REFUSED]),
        ):
            results = failures(*accepted, *refused)
            for settings, failed in zip(accepted, results):
                with self.subTest(accepted=settings):
                    self.assertEqual([], failed)
            for settings, failed in zip(refused, results[len(accepted):]):
                with self.subTest(refused=settings):
                    self.assertTrue(any(f"services.pi-durable.{field} must" in m for m in failed), failed)

    def test_refuses_every_other_networks_addresses(self):
        others = [
            ("192.168.128", "fd85:1c07:74fb:2dc7"),
            ("192.168.129", "fdd2:4a0c:729f:fb6"),
            ("192.168.130", "fd17:b92:207f:9aa0"),
            self.OTHER_SGG,
            ("192.168.133", "fd4a:c330:c4cd:c1c"),
            ("192.168.134", "fd3d:2650:bbac:dd36"),
        ]
        cases = []
        for prefix, ipv6 in others:
            cases += [self.make(listen=f'"{prefix}.1"'), self.make(clients=f'[ "{self.SUBNET}" "{prefix}.0/24" ]'),
                      self.make(ipv6=f'"{ipv6}::/64"')]
        names = [
            f'{{ {self.OPTION}.network = lib.mkForce "{n}"; }}'
            for n in (
                "pi-durable-sgg", "pi-durable-planning", "pi-durable-planning-sandbox",
                self.OTHER_NETWORK, "pi-durable-second-brain-service", "pi-durable-second-brain-sandbox",
            )
        ]
        results = failures(*cases, *names)
        for settings, failed in zip(cases, results):
            with self.subTest(settings):
                self.assertTrue(any(f"services.pi-durable.{self.OPTION}'s listenAddress, allowedClients and ipv6Subnet must never equal another VM network's" in m
                                    for m in failed), failed)
        for settings, failed in zip(names, results[len(cases):]):
            with self.subTest(settings):
                self.assertTrue(any("must differ from proxy.network and each other" in m for m in failed), failed)


class SggServiceNetwork(SggNetworksCommon, unittest.TestCase):
    """SGG's service network (durable-pi-workspace#555): its pf anchor and its anchor VM; no proxy of its own."""

    OPTION, NETWORK, TITLE = "sggServiceNetwork", "pi-durable-sgg-service", "SGG service"
    ANCHOR, RULES, RULES_FILE, DAEMON = SGG_SERVICE_PF_ANCHOR, SGG_SERVICE_PF_RULES, SGG_SERVICE_PF_RULES_FILE, SGG_SERVICE_PF_DAEMON
    SUBNET, GATEWAY, IPV6 = "192.168.131.0/24", "192.168.131.1", "fdea:1c81:a6f0:ec26::/64"
    PORTS = (8892, 8899, 8894, 8896, 8897, 8898)
    OFF, AGENTS_ADDED = SGG_SERVICE_OFF, ()
    OTHER_SGG, OTHER_NETWORK = ("192.168.132", "fd37:8205:5db:3582"), "pi-durable-sgg-sandbox"
    make = staticmethod(sgg_service)

    def test_passes_the_host_proxies_and_port_forwarders_and_never_a_sandbox_listener(self):
        self.assertEqual([8896, 8897, 8898], studio("{ }", "config.services.pi-durable.sggServiceNetwork.portForwarderPorts"))
        rules = studio("{ }", f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}")
        # No sandbox proxy, replay proxy, push route, read listener, Search proxy, Mail proxy, Reminders proxy, or Calendar proxy on Studio.
        for port in ("8888", "8889", "8893", "8900", "8901", "8902", "8903", "8904"):
            self.assertNotIn(f"port {port} ", rules)

    def test_ports_follow_the_options(self):
        settings = (f"{{ {ALL_CAPABILITY_PROXIES} {ALL_SGG_CAPABILITIES} "
                    "modelProxy.port = lib.mkForce 9892; githubProxy.serviceListener.port = lib.mkForce 9899; "
                    "forgeBroker.port = lib.mkForce 9894; sggServiceNetwork.portForwarderPorts = lib.mkForce [ 9901 9900 ]; "
                    "mailProxy.port = lib.mkForce 9902; calendarProxy.port = lib.mkForce 9904; }")
        expected = SGG_SERVICE_ALL_CAPS_PF_RULES
        for old, new in (("8892", "9892"), ("8899", "9899"), ("8894", "9894"), ("8896", "9901"), ("8897", "9900"),
                         ("8902", "9902"), ("8904", "9904")):
            expected = expected.replace(f"port {old} ", f"port {new} ")
        expected = expected.replace("pass in quick inet proto tcp from { 192.168.131.0/24 } to 192.168.131.1 port 8898 flags S/SA keep state\n", "")
        self.assertEqual(expected, studio(settings, f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}"))

    def test_refuses_without_its_host_proxies(self):
        message = "services.pi-durable.sggServiceNetwork requires services.pi-durable.enable, modelProxy, githubProxy and forgeBroker"
        results = failures(
            "{ }",
            "{ modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; }",
            "{ githubProxy.enable = lib.mkForce false; sggSandboxNetwork.enable = lib.mkForce false; }",
            "{ forgeBroker.enable = lib.mkForce false; }",
            "{ enable = lib.mkForce false; }",
        )
        self.assertEqual([], results[0])
        for failed in results[1:]:
            self.assertTrue(any(m.startswith(message) for m in failed), failed)

    def test_refuses_a_port_listed_twice_or_a_listener_it_must_never_pass(self):
        message = "services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once"
        cases = [f"{{ sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 {p} ]; }}" for p in (8896, 8892, 8899, 8894, 8888, 8889, 8893, 8900)]
        cases += ["{ githubProxy.serviceListener.port = lib.mkForce 8900; }", "{ githubProxy.serviceListener.port = lib.mkForce 8893; }"]
        for settings, failed in zip(cases, failures(*cases)):
            with self.subTest(settings):
                self.assertTrue(any(m.startswith(message) for m in failed), failed)


class SggSandboxNetwork(SggNetworksCommon, unittest.TestCase):
    """SGG's sandbox network (durable-pi-workspace#555): its pf anchor, its sandbox proxy with the read upstream, its replay proxy."""

    OPTION, NETWORK, TITLE = "sggSandboxNetwork", "pi-durable-sgg-sandbox", "SGG sandbox"
    ANCHOR, RULES, RULES_FILE, DAEMON = SGG_SANDBOX_PF_ANCHOR, SGG_SANDBOX_PF_RULES, SGG_SANDBOX_PF_RULES_FILE, SGG_SANDBOX_PF_DAEMON
    SUBNET, GATEWAY, IPV6 = "192.168.132.0/24", "192.168.132.1", "fd37:8205:5db:3582::/64"
    PORTS = (8888, 8889, 8894, 8893)
    OFF, AGENTS_ADDED = SGG_SANDBOX_OFF, ("pi-durable-sgg-sandbox-proxy", "pi-durable-sgg-sandbox-replay-proxy")
    OTHER_SGG, OTHER_NETWORK = ("192.168.131", "fdea:1c81:a6f0:ec26"), "pi-durable-sgg-service"
    make = staticmethod(sgg_sandbox)

    def test_never_the_read_listener_or_another_host_listener(self):
        rules = studio("{ }", f"builtins.readFile {SGG_SANDBOX_PF_RULES_FILE}")
        for port in ("8900", "8899", "8892", "8896", "8897", "8898", "8901", "8902", "8903", "8904"):
            self.assertNotIn(f"port {port} ", rules)

    def config(self, agent, settings="{ }"):
        return studio(settings, f"builtins.readFile (builtins.elemAt {agent}.ProgramArguments 3)")

    def hosts(self, filter_line):
        path = filter_line.split('"')[1]
        return path, studio("{ }", f'lib.splitString "\\n" (lib.removeSuffix "\\n" (builtins.readFile "{path}"))')

    def assert_tinyproxy_agent(self, agent, name):
        config = studio("{ }", agent)
        sgg = studio("{ }", f"{AGENTS}.pi-durable-proxy.serviceConfig")
        self.assertEqual(f"org.nixos.{name}", config["Label"])
        self.assertEqual(sgg["ProgramArguments"][:3], config["ProgramArguments"][:3])
        self.assertTrue(config["ProgramArguments"][3].endswith("-" + name.replace("-proxy", "-tinyproxy.conf")), config["ProgramArguments"][3])
        self.assertEqual(4, len(config["ProgramArguments"]))
        self.assertEqual(sgg.get("EnvironmentVariables"), config.get("EnvironmentVariables"))
        self.assertIs(True, config["RunAtLoad"])
        self.assertIs(True, config["KeepAlive"])
        self.assertEqual(f"/tmp/{name}.log", config["StandardOutPath"])
        self.assertEqual(f"/tmp/{name}.error.log", config["StandardErrorPath"])

    def test_sandbox_proxy_has_todays_allowlist_and_the_read_hostnames_upstream(self):
        self.assert_tinyproxy_agent(SGG_SANDBOX_PROXY, "pi-durable-sgg-sandbox-proxy")
        directives = [line for line in self.config(SGG_SANDBOX_PROXY).splitlines() if line.strip()]
        [filter_line] = [line for line in directives if line.startswith("Filter ")]
        self.assertEqual(
            ["Listen 192.168.132.1", "Port 8888", "Allow 192.168.132.0/24", "ConnectPort 443", "FilterType fnmatch",
             "FilterDefaultDeny Yes", filter_line, f'Upstream http 192.168.132.1:8900 "{READ_HOSTNAME}"'],
            directives,
        )
        path, hosts = self.hosts(filter_line)
        self.assertTrue(path.endswith("-pi-durable-sgg-sandbox-proxy-allowlist"), path)
        self.assertEqual(SGG_TASK_HOSTS + [READ_HOSTNAME], hosts)
        # Today's allowlist is the sandbox proxy's, unchanged.
        self.assertEqual(SGG_TASK_HOSTS, studio("{ }", "config.services.pi-durable.proxy.allowedDomains"))

    def test_replay_proxy_has_the_package_hosts_alone(self):
        self.assert_tinyproxy_agent(SGG_SANDBOX_REPLAY_PROXY, "pi-durable-sgg-sandbox-replay-proxy")
        directives = [line for line in self.config(SGG_SANDBOX_REPLAY_PROXY).splitlines() if line.strip()]
        [filter_line] = [line for line in directives if line.startswith("Filter ")]
        self.assertEqual(
            ["Listen 192.168.132.1", "Port 8889", "Allow 192.168.132.0/24", "ConnectPort 443", "FilterType fnmatch",
             "FilterDefaultDeny Yes", filter_line],
            directives,
        )
        path, hosts = self.hosts(filter_line)
        self.assertTrue(path.endswith("-pi-durable-sgg-sandbox-replay-proxy-allowlist"), path)
        self.assertEqual(PACKAGE_HOSTS, hosts)

    def test_one_firewall_exception_for_the_shared_tinyproxy(self):
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text")
        for agent in (SGG_SANDBOX_PROXY, SGG_SANDBOX_REPLAY_PROXY):
            tinyproxy = studio("{ }", f"builtins.head {agent}.ProgramArguments")
            self.assertEqual(1, activation.count(f"socketfilterfw --add {tinyproxy} "))

    def test_ports_and_the_upstream_follow_the_options(self):
        settings = ("{ forgeBroker.port = lib.mkForce 9894; githubProxy.port = lib.mkForce 9893; "
                    "sggSandboxNetwork.sandboxProxy.port = lib.mkForce 9888; "
                    "sggSandboxNetwork.replayProxy.port = lib.mkForce 9889; githubProxy.readListener.port = lib.mkForce 9900; "
                    'sggSandboxNetwork.sandboxProxy.readHostname = lib.mkForce "read.example.internal"; }')
        expected = SGG_SANDBOX_PF_RULES
        for old, new in (("8888", "9888"), ("8889", "9889"), ("8894", "9894"), ("8893", "9893")):
            expected = expected.replace(f"port {old} ", f"port {new} ")
        self.assertEqual(expected, studio(settings, f"builtins.readFile {SGG_SANDBOX_PF_RULES_FILE}"))
        config = self.config(SGG_SANDBOX_PROXY, settings)
        self.assertIn("Port 9888\n", config)
        self.assertIn('Upstream http 192.168.132.1:9900 "read.example.internal"\n', config)
        self.assertIn("Port 9889\n", self.config(SGG_SANDBOX_REPLAY_PROXY, settings))

    def test_refuses_without_the_github_or_forgejo_proxy(self):
        message = "services.pi-durable.sggSandboxNetwork requires services.pi-durable.enable, githubProxy and forgeBroker"
        results = failures(
            "{ }",
            f"{{ githubProxy.enable = lib.mkForce false; sggServiceNetwork.enable = lib.mkForce false; {NO_SGG_CAPABILITIES} }}",
            "{ forgeBroker.enable = lib.mkForce false; }",
            "{ enable = lib.mkForce false; }",
        )
        self.assertEqual([], results[0])
        for failed in results[1:]:
            self.assertTrue(any(m.startswith(message) for m in failed), failed)

    def test_refuses_inexact_names_github_in_the_replay_proxy_and_ports_it_must_never_pass(self):
        cases = {
            "exact lowercase hostnames, no wildcards": [
                '{ sggSandboxNetwork.sandboxProxy.allowedDomains = lib.mkForce [ "*.github.com" ]; }',
                '{ sggSandboxNetwork.sandboxProxy.allowedDomains = lib.mkForce [ "GitHub.com" ]; }',
                '{ sggSandboxNetwork.sandboxProxy.readHostname = lib.mkForce "read host"; }',
                '{ sggSandboxNetwork.replayProxy.allowedDomains = lib.mkForce [ "*.npmjs.org" ]; }',
            ],
            "readHostname must not be a GitHub host": [
                '{ sggSandboxNetwork.sandboxProxy.readHostname = lib.mkForce "api.github.com"; }',
            ],
            "replayProxy.allowedDomains must hold no GitHub host": [
                f'{{ sggSandboxNetwork.replayProxy.allowedDomains = lib.mkForce [ "registry.npmjs.org" "{d}" ]; }}'
                for d in ("github.com", "api.github.com", "raw.githubusercontent.com", READ_HOSTNAME)
            ],
            "must differ from each other and from modelProxy.port": [
                f"{{ sggSandboxNetwork.sandboxProxy.port = lib.mkForce {p}; }}" for p in (8889, 8894, 8893, 8892, 8899, 8900, 8896, 8897, 8898)
            ] + ["{ sggSandboxNetwork.replayProxy.port = lib.mkForce 8900; }", "{ githubProxy.readListener.port = lib.mkForce 8889; }", "{ githubProxy.port = lib.mkForce 8900; }"],
        }
        flat = [(words, settings) for words, settings_list in cases.items() for settings in settings_list]
        for (words, settings), failed in zip(flat, failures(*(s for _, s in flat))):
            with self.subTest(settings):
                self.assertTrue(any(words in m for m in failed), failed)


class PlanningPage(unittest.TestCase):
    """Planning's page on loopback 8792, the VM supervisor's port forwarder (durable-pi-workspace#535): its route and probe."""

    PROBE = 'config.services.monitoring.blackbox.contentProbes.Planning'

    def test_route_and_probe_reach_8792_and_no_agent_of_this_module_serves_it(self):
        extra = "config.system.activationScripts.extraActivation.text"
        self.assertIn(" 8792 http://127.0.0.1:8792;", studio("{ }", extra))
        self.assertEqual({"url": "http://127.0.0.1:8792/metrics", "bodyMatches": "(?m)^pi_planning_up 1$", "timeout": "5s"}, studio("{ }", self.PROBE))
        # The VM supervisor binds 127.0.0.1:8792 from its own configuration; no agent here starts the service VM or
        # a port forwarder for planning's page.
        programs = studio("{ }", f'lib.mapAttrsToList (_: a: toString (a.serviceConfig.ProgramArguments or [ ])) {AGENTS}')
        self.assertFalse([p for p in programs if "port-forwarder-main.js" in p or "workspaces/planning/" in p], programs)

    def test_no_probe_or_route_without_planning(self):
        s = studio(f"{{ {NO_PLANNING} }}", SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertNotIn("http://127.0.0.1:8792", s["activation"])
        self.assertIsNone(studio(f"{{ {NO_PLANNING} }}", f"{self.PROBE} or null"))

    def test_probe_matches_the_new_services_metrics_after_the_service_series(self):
        # The planning service in its VM opens /metrics with the two series every supervised service exports
        # (durable-pi-workspace packages/foundation/src/service-metrics.ts), then its own (page/http.ts metricsText).
        # Blackbox's regexp is RE2, where (?m) makes ^ and $ match at each line, as Python's re.M does.
        pattern = studio("{ }", self.PROBE)["bodyMatches"]
        body = (
            "# HELP pi_durable_service_build_info The build this service runs.\n"
            "# TYPE pi_durable_service_build_info gauge\n"
            'pi_durable_service_build_info{commit="d73f8fd",build="verified"} 1\n'
            "# HELP pi_durable_service_ready 1 once the service has done its work once since it started.\n"
            "# TYPE pi_durable_service_ready gauge\n"
            "pi_durable_service_ready 1\n"
            "# HELP pi_planning_up The planning service is serving.\n"
            "# TYPE pi_planning_up gauge\n"
            "pi_planning_up 1\n"
            "# HELP pi_planning_streams Open milestone streams.\n"
            "# TYPE pi_planning_streams gauge\n"
            "pi_planning_streams 0\n"
        )
        self.assertRegex(body, pattern)
        self.assertNotRegex(body.replace("pi_planning_up 1", "pi_planning_up 0"), pattern)


class PlanningNodeFirewall(unittest.TestCase):
    """One application firewall exception for the proxies' Node, whichever of its listeners run."""

    def test_one_exception_while_any_gateway_listener_runs(self):
        node = studio("{ }", "builtins.head config.launchd.user.agents.pi-durable-forge-broker.serviceConfig.ProgramArguments")
        for name, settings in {
            "all": "{ }",
            "the forge broker only": (
                f"{{ modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; "
                f"githubProxy.enable = lib.mkForce false; {NO_SGG_NETWORKS} {NO_SECOND_BRAIN_NETWORKS} {NO_CAPABILITY_PROXIES} }}"
            ),
            "the proxies only": f"{{ {NO_PLANNING} {NO_CAPABILITY_PROXIES} }}",
        }.items():
            with self.subTest(name):
                activation = studio(settings, "config.system.activationScripts.extraActivation.text")
                self.assertEqual(1, activation.count(NODE_FIREWALL))
                self.assertEqual(1, activation.count(f"socketfilterfw --add {node} "))
                self.assertEqual(1, activation.count(f"socketfilterfw --unblock {node} "))
                self.assertNotRegex(activation, r"socketfilterfw --add /opt/homebrew/\S*node")


class PageRouteGuard(unittest.TestCase):
    """The activation guard never replaces a Tailscale Serve route it does not own."""

    TARGET = "http://127.0.0.1:8790"
    HOST = "studio.example.ts.net"

    def route(self, status, port="8443", status_fails=False):
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp, "calls")
            fake = Path(tmp, "tailscale")
            answer = "exit 1" if status_fails else 'cat "$STATUS"; exit 0'
            fake.write_text(f'#!/bin/sh\nif [ "$2" = status ]; then {answer}; fi\necho "$*" >> {calls}\n')
            fake.chmod(0o755)
            Path(tmp, "status.json").write_text(status if isinstance(status, str) else json.dumps(status))
            result = subprocess.run(
                ["/bin/bash", str(ROUTE_SCRIPT), str(fake), shutil.which("jq") or "jq", port, self.TARGET],
                env={**os.environ, "STATUS": str(Path(tmp, "status.json"))},
                text=True,
                capture_output=True,
            )
            return result, calls.read_text() if calls.exists() else ""

    def live_shape(self):
        # The shape Studio reported on 2026-10-16, including a route Nix does not declare.
        return {
            "TCP": {"443": {"HTTPS": True}, "9120": {"HTTPS": True}, "10443": {"HTTPS": True}, "11434": {"TCPForward": "127.0.0.1:11434"}},
            "Web": {
                f"{self.HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9122"}}},
                f"{self.HOST}:9120": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:9121"}}},
                f"{self.HOST}:10443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:14305"}}},
            },
        }

    def owned(self, status):
        """`status` plus exactly this route on 8443: an HTTPS listener and one "/" proxy."""
        return {
            **status,
            "TCP": {**status.get("TCP", {}), "8443": {"HTTPS": True}},
            "Web": {**status.get("Web", {}), f"{self.HOST}:8443": {"Handlers": {"/": {"Proxy": self.TARGET}}}},
        }

    def assertRefused(self, status, port="8443", status_fails=False):
        result, calls = self.route(status, port, status_fails)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("pi-durable:", result.stderr)
        self.assertEqual("", calls)

    def test_refuses_every_port_another_route_holds(self):
        for port in ("443", "9120", "10443", "11434"):
            with self.subTest(port=port):
                self.assertRefused(self.live_shape(), port)

    def test_refuses_when_serve_status_is_unreadable(self):
        self.assertRefused({}, status_fails=True)

    def test_routes_only_a_free_or_exactly_owned_port(self):
        cases = {
            "nothing served": {},
            "other ports served, Funnel on another port": {**self.live_shape(), "AllowFunnel": {f"{self.HOST}:443": True}},
            "already exactly this route (idempotent)": self.owned(self.live_shape()),
        }
        for name, status in cases.items():
            with self.subTest(name):
                result, calls = self.route(status)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(f"serve --bg --yes --https=8443 {self.TARGET}\n", calls)

    def test_refuses_funnel_and_conflicting_or_stale_config_on_the_port(self):
        ours = {"/": {"Proxy": self.TARGET}}

        def on_8443(tcp=None, handlers=None):
            status = {}
            if tcp is not None:
                status["TCP"] = {"8443": tcp}
            if handlers is not None:
                status["Web"] = {f"{self.HOST}:8443": {"Handlers": handlers}}
            return status

        cases = {
            "Funnel on this exact route": {**self.owned({}), "AllowFunnel": {f"{self.HOST}:8443": True}},
            "Funnel on the otherwise free port": {"AllowFunnel": {f"{self.HOST}:8443": True}},
            "Funnel on the port under another hostname": {**self.owned({}), "AllowFunnel": {"other.example.ts.net:8443": True}},
            "TCP forward with this handler": on_8443({"TCPForward": "127.0.0.1:8790"}, ours),
            "plain HTTP listener with this handler": on_8443({"HTTP": True}, ours),
            "HTTPS listener that also forwards TCP": on_8443({"HTTPS": True, "TCPForward": "127.0.0.1:1"}, ours),
            "HTTPS listener with no handler": on_8443({"HTTPS": True}),
            "stale handler with no listener": on_8443(handlers=ours),
            "another target": on_8443({"HTTPS": True}, {"/": {"Proxy": "http://127.0.0.1:9000"}}),
            "an extra handler": on_8443({"HTTPS": True}, {**ours, "/other": {"Proxy": "http://127.0.0.1:9000"}}),
            "a foreground session on the port": {"Foreground": {"session": on_8443({"HTTPS": True}, ours)}},
            "unparseable status": "not json",
            "empty status": "",
        }
        for name, status in cases.items():
            with self.subTest(name):
                self.assertRefused(status)


class SandboxPf(unittest.TestCase):
    """The pf anchor that confines the sandbox network to the proxy, and how it is loaded.

    Proves the rules this Mac's pfctl accepts and how the loader behaves against
    a stand-in pfctl. Whether the VM can still reach anything is the live
    sandbox gate's question, not this test's.
    """

    def test_this_macs_pfctl_parses_the_anchor_as_intended(self):
        rules = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr("{ }", f'pkgs.writeText "pi-durable-sgg.pf" (builtins.readFile {PF_RULES})'),
        ).strip().splitlines()[-1]
        parsed = subprocess.run(["/sbin/pfctl", "-nvf", rules], text=True, capture_output=True)
        self.assertEqual(0, parsed.returncode, parsed.stderr)
        lines = parsed.stdout.splitlines()
        passing = "pass in quick inet proto tcp from 192.168.128.0/24 to 192.168.128.1 port = 8888 flags S/SA keep state"
        replay = "pass in quick inet proto tcp from 192.168.128.0/24 to 192.168.128.1 port = 8889 flags S/SA keep state"
        forge = "pass in quick inet proto tcp from 192.168.128.0/24 to 192.168.128.1 port = 8894 flags S/SA keep state"
        blocking = "block return in quick on ! lo0 inet from 192.168.128.0/24 to any"
        link_local = {
            f"block return in quick on {bridge} inet6 proto {proto} from fe80::/10 to any"
            for bridge in BRIDGES for proto in ("tcp", "udp")
        }
        self.assertEqual(
            {passing, replay, forge, blocking, "block return in quick on ! lo0 inet6 from fd85:1c07:74fb:2dc7::/64 to any"} | link_local,
            set(lines),
        )
        self.assertEqual(len(lines), len(set(lines)))
        # pfctl may reorder rules that cannot both match; the proxy's pass must still come first.
        self.assertLess(lines.index(passing), lines.index(blocking))
        self.assertLess(lines.index(replay), lines.index(blocking))
        self.assertLess(lines.index(forge), lines.index(blocking))

    def test_a_root_daemon_reloads_it_at_every_boot(self):
        daemon = studio("{ }", PF_DAEMON)
        args = daemon["ProgramArguments"]
        # Through /bin/sh until the Nix store is mounted, as every boot-time daemon here.
        self.assertEqual(["/bin/sh", "-c"], args[:2])
        self.assertIn('exec "$@"', args[2])
        self.assertEqual(["/sbin/pfctl", PF_ANCHOR], args[6:8])
        self.assertTrue(args[5].endswith("-pi-durable-pf.sh"))
        self.assertEqual("/var/run/pi-durable-pf.token", args[9])
        self.assertIsNone(daemon["UserName"], "runs as root")
        self.assertTrue(daemon["RunAtLoad"])
        self.assertIs(False, daemon["KeepAlive"]["SuccessfulExit"], "retried until it succeeds, then left alone")
        self.assertEqual("/var/log/pi-durable-pf.log", daemon["StandardErrorPath"])

    # The loader, against a stand-in pfctl that keeps its state in files.
    FAKE_PFCTL = r"""#!/bin/bash
printf '%s\n' "$*" >> "$STATE/calls"
case "$*" in
  "-nvf "*) printf '%s\n' "$EXPECTED" ;;
  "-a $ANCHOR -f "*) [ -z "$LOAD_FAILS" ] || { echo "pfctl: Syntax error" >&2; exit 1; }
                     printf '%s\n' "${LOADED:-$EXPECTED}" > "$STATE/loaded" ;;
  "-a $ANCHOR -s rules") cat "$STATE/loaded" 2>/dev/null ;;
  "-s References") echo TOKENS:; cat "$STATE/refs" 2>/dev/null ;;
  "-E") [ -n "$NO_TOKEN" ] && { echo "pf enabled" >&2; exit 0; }
        n=$((RANDOM + 100000)); echo "501  pfctl  $n  0 secs" >> "$STATE/refs"
        printf 'No ALTQ support in kernel\npf enabled\nToken : %s\n' "$n" >&2 ;;
  "-s info") [ -s "$STATE/refs" ] && echo "Status: Enabled for 0 days" || echo "Status: Disabled" ;;
  "-s rules") [ -n "$NO_HOOK" ] || echo 'anchor "com.apple/*" all' ;;
  *) echo "unexpected: $*" >&2; exit 2 ;;
esac
"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.pfctl = self.tmp / "pfctl"
        self.pfctl.write_text(self.FAKE_PFCTL)
        self.pfctl.chmod(0o755)
        self.rules = self.tmp / "rules.pf"
        self.rules.write_text("pass in quick all\n")
        self.token = self.tmp / "token"

    def load(self, **env):
        result = subprocess.run(
            ["/bin/bash", str(PF_SCRIPT), str(self.pfctl), PF_ANCHOR, str(self.rules), str(self.token)],
            env={**os.environ, "STATE": str(self.tmp), "ANCHOR": PF_ANCHOR, "EXPECTED": "pass in quick all",
                 "PI_DURABLE_PF_WAIT": "0", **env},
            text=True,
            capture_output=True,
        )
        calls = (self.tmp / "calls").read_text().splitlines() if (self.tmp / "calls").exists() else []
        return result, calls

    def test_loads_the_anchor_and_holds_one_enable_reference(self):
        result, calls = self.load()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn(f"-a {PF_ANCHOR} -f {self.rules}", calls)
        self.assertEqual(1, calls.count("-E"))
        token = self.token.read_text().strip()
        self.assertIn(token, (self.tmp / "refs").read_text())
        # Activation and the boot daemon both run it: the reference is not taken twice.
        result, calls = self.load()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(1, calls.count("-E"))
        self.assertEqual(token, self.token.read_text().strip())

    def test_a_token_from_before_a_restart_is_replaced(self):
        self.token.write_text("4242\n")
        result, calls = self.load()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(1, calls.count("-E"))
        self.assertNotEqual("4242", self.token.read_text().strip())

    def test_fails_closed(self):
        cases = {
            "pfctl refuses the rules": ({"LOAD_FAILS": "1"}, "refused"),
            "no enable token": ({"NO_TOKEN": "1"}, "no enable token"),
            "nothing evaluates com.apple/*": ({"NO_HOOK": "1"}, 'anchor "com.apple/*"'),
            "the anchor holds other rules": ({"LOADED": "pass all"}, "does not hold exactly"),
        }
        for name, (env, message) in cases.items():
            with self.subTest(name):
                for state in ("calls", "loaded", "refs", "token"):
                    (self.tmp / state).unlink(missing_ok=True)
                result, calls = self.load(**env)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("pi-durable:", result.stderr)
                self.assertIn(message, result.stderr)

    def test_a_refused_load_enables_nothing(self):
        result, calls = self.load(LOAD_FAILS="1")
        self.assertNotEqual(0, result.returncode)
        self.assertNotIn("-E", calls)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ProxyAllowlist(unittest.TestCase):
    """The generated tinyproxy configuration, run by the pinned tinyproxy, on loopback.

    Proves only the filter: hosts outside the exact allowlist and CONNECT to
    ports other than 443 are refused. Whether the VM can bypass the proxy is
    the live sandbox gate's question, not this test's.
    """

    def proxy_settings(self):
        return (
            '{ enable = lib.mkForce true; proxy = { listenAddress = lib.mkForce "127.0.0.1"; port = %d; '
            'allowedClients = lib.mkForce [ "127.0.0.1" ]; '
            'allowedDomains = [ "localhost" "github.com" "pypi.org" ]; }; }' % self.port
        ), "config.launchd.user.agents.pi-durable-proxy.serviceConfig.ProgramArguments"

    def setUp(self):
        class Ok(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"upstream")

            def log_message(self, format, *args):
                pass

        self.upstream = HTTPServer(("127.0.0.1", 0), Ok)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.addCleanup(self.upstream.server_close)
        self.addCleanup(self.upstream.shutdown)

        self.port = free_port()
        settings, arguments = self.proxy_settings()
        built = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr(settings, f'pkgs.writeText "proxy-args" (builtins.toJSON {arguments})'),
        ).strip().splitlines()[-1]
        args = json.loads(Path(built).read_text())
        self.proxy = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.proxy.wait)
        self.addCleanup(self.proxy.terminate)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        self.fail(f"tinyproxy did not listen on {self.port} (exit {self.proxy.poll()})")

    def status(self, request):
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            s.sendall(request.encode())
            reply = s.recv(4096).decode(errors="replace")
        return int(reply.split()[1])

    def test_allowlisted_host_is_proxied(self):
        port = self.upstream.server_address[1]
        self.assertEqual(200, self.status(f"GET http://localhost:{port}/ HTTP/1.0\r\nHost: localhost:{port}\r\n\r\n"))

    def test_other_hosts_are_refused(self):
        for host in ("example.com", "github.com.evil.example", "evilgithub.com", "api.github.com.example", "GITHUB.COM.evil"):
            with self.subTest(host=host):
                self.assertEqual(403, self.status(f"CONNECT {host}:443 HTTP/1.0\r\n\r\n"))
                self.assertEqual(403, self.status(f"GET http://{host}/ HTTP/1.0\r\nHost: {host}\r\n\r\n"))

    def test_connect_only_to_443(self):
        self.assertEqual(403, self.status("CONNECT localhost:22 HTTP/1.0\r\n\r\n"))
        # Port 443 on an allowlisted host passes the filter; nothing listens, so it fails upstream, not as 403.
        self.assertNotEqual(403, self.status("CONNECT localhost:443 HTTP/1.0\r\n\r\n"))


class PlanningSandboxProxyAllowlist(unittest.TestCase):
    """Planning's sandbox proxy's generated configuration, run by the pinned tinyproxy on loopback: only its allowlist."""

    setUp = ProxyAllowlist.setUp
    status = ProxyAllowlist.status

    def proxy_settings(self):
        return (
            '{ planningSandbox = { listenAddress = lib.mkForce "127.0.0.1"; allowedClients = lib.mkForce [ "127.0.0.1" ]; '
            'sandboxProxy = { port = lib.mkForce %d; allowedDomains = lib.mkForce [ "localhost" "registry.npmjs.org" ]; }; }; }' % self.port
        ), "config.launchd.user.agents.pi-durable-planning-sandbox-proxy.serviceConfig.ProgramArguments"

    def test_allowlisted_host_is_proxied(self):
        port = self.upstream.server_address[1]
        self.assertEqual(200, self.status(f"GET http://localhost:{port}/ HTTP/1.0\r\nHost: localhost:{port}\r\n\r\n"))

    def test_github_and_other_hosts_are_refused(self):
        for host in ("github.com", "api.github.com", "codeload.github.com", "example.com", "registry.npmjs.org.evil.example"):
            with self.subTest(host=host):
                self.assertEqual(403, self.status(f"CONNECT {host}:443 HTTP/1.0\r\n\r\n"))

    def test_connect_only_to_443(self):
        self.assertEqual(403, self.status("CONNECT localhost:22 HTTP/1.0\r\n\r\n"))
        self.assertNotEqual(403, self.status("CONNECT localhost:443 HTTP/1.0\r\n\r\n"))


class SggSandboxProxyUpstream(unittest.TestCase):
    """SGG's sandbox proxy, built as Studio's and run by the pinned tinyproxy on loopback, with a stand-in read listener.

    Proves what tinyproxy does with the read hostname: it passes the filter
    without any DNS entry (the name resolves nowhere), and `CONNECT
    <hostname>:443` reaches the upstream unchanged, as the read listener
    expects; other allowed hosts are not sent there, and refused hosts are
    refused before any upstream.
    """

    status = ProxyAllowlist.status

    def setUp(self):
        self.seen = []
        upstream = socket.socket()
        upstream.bind(("127.0.0.1", 0))
        upstream.listen(8)
        self.addCleanup(upstream.close)
        self.upstream_port = upstream.getsockname()[1]

        def serve():
            while True:
                try:
                    conn, _ = upstream.accept()
                except OSError:
                    return
                with conn:
                    data = b""
                    while b"\r\n\r\n" not in data:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    self.seen.append(data.split(b"\r\n", 1)[0].decode())
                    conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

        threading.Thread(target=serve, daemon=True).start()
        self.port = free_port()
        settings = (
            '{ sggSandboxNetwork = { listenAddress = lib.mkForce "127.0.0.1"; allowedClients = lib.mkForce [ "127.0.0.1" ]; '
            'sandboxProxy = { port = lib.mkForce %d; allowedDomains = lib.mkForce [ "localhost" ]; }; }; '
            "githubProxy.readListener.port = lib.mkForce %d; }" % (self.port, self.upstream_port)
        )
        built = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr(settings, f'pkgs.writeText "proxy-args" (builtins.toJSON {SGG_SANDBOX_PROXY}.ProgramArguments)'),
        ).strip().splitlines()[-1]
        args = json.loads(Path(built).read_text())
        self.assertIn(f'Upstream http 127.0.0.1:{self.upstream_port} "{READ_HOSTNAME}"', Path(args[3]).read_text())
        self.proxy = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.proxy.wait)
        self.addCleanup(self.proxy.terminate)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        self.fail(f"tinyproxy did not listen on {self.port} (exit {self.proxy.poll()})")

    def test_the_read_hostname_needs_no_dns_and_reaches_the_upstream_as_connect_host_443(self):
        with self.assertRaises(socket.gaierror):
            socket.getaddrinfo(READ_HOSTNAME, 443)
        self.assertEqual(200, self.status(f"CONNECT {READ_HOSTNAME}:443 HTTP/1.1\r\nHost: {READ_HOSTNAME}:443\r\n\r\n"))
        self.assertEqual([f"CONNECT {READ_HOSTNAME}:443 HTTP/1.1"], self.seen)

    def test_other_hosts_never_reach_the_upstream(self):
        for host in ("github-read.sgg.internal.evil.example", "x.github-read.sgg.internal", "example.com"):
            with self.subTest(host=host):
                self.assertEqual(403, self.status(f"CONNECT {host}:443 HTTP/1.0\r\n\r\n"))
        self.assertEqual(403, self.status(f"CONNECT {READ_HOSTNAME}:22 HTTP/1.0\r\n\r\n"))
        # An allowed host without an upstream is fetched directly: nothing listens on localhost:443, so not 200, not 403.
        self.assertNotIn(self.status("CONNECT localhost:443 HTTP/1.0\r\n\r\n"), (200, 403))
        self.assertEqual([], self.seen)


class SggSandboxReplayProxyAllowlist(unittest.TestCase):
    """SGG's sandbox network's replay proxy, run by the pinned tinyproxy on loopback: GitHub and the read hostname refused."""

    setUp = ProxyAllowlist.setUp
    status = ProxyAllowlist.status

    def proxy_settings(self):
        return (
            '{ sggSandboxNetwork = { listenAddress = lib.mkForce "127.0.0.1"; allowedClients = lib.mkForce [ "127.0.0.1" ]; '
            'replayProxy = { port = lib.mkForce %d; allowedDomains = lib.mkForce [ "localhost" "registry.npmjs.org" ]; }; }; }' % self.port
        ), f"{SGG_SANDBOX_REPLAY_PROXY}.ProgramArguments"

    def test_allowlisted_host_is_proxied(self):
        port = self.upstream.server_address[1]
        self.assertEqual(200, self.status(f"GET http://localhost:{port}/ HTTP/1.0\r\nHost: localhost:{port}\r\n\r\n"))

    def test_github_and_the_read_hostname_are_refused(self):
        for host in ("github.com", "api.github.com", "codeload.github.com", READ_HOSTNAME, "example.com"):
            with self.subTest(host=host):
                self.assertEqual(403, self.status(f"CONNECT {host}:443 HTTP/1.0\r\n\r\n"))


NET_ANCHOR_SCRIPT = REPO / "modules" / "services" / "pi-durable-net-anchor.sh"
NET_ANCHOR_IMAGE = "pi-durable-planning-agent:30bade4"
NET_ANCHOR_METRICS = f"{HOME}/.local/state/pi-durable-net-anchors/metrics"
NET_ANCHORS = {
    "pi-durable-sgg": "pi-durable-net-anchor-pi-durable-sgg",
    "pi-durable-planning": "pi-durable-net-anchor-pi-durable-planning",
    "pi-durable-planning-sandbox": "pi-durable-net-anchor-pi-durable-planning-sandbox",
    "pi-durable-sgg-service": "pi-durable-net-anchor-pi-durable-sgg-service",
    "pi-durable-sgg-sandbox": "pi-durable-net-anchor-pi-durable-sgg-sandbox",
    "pi-durable-second-brain-service": "pi-durable-net-anchor-pi-durable-second-brain-service",
    "pi-durable-second-brain-sandbox": "pi-durable-net-anchor-pi-durable-second-brain-sandbox",
}
NET_ANCHOR_ALERTS = {"PiDurableNetAnchorRestarted": "warning", "PiDurableNetAnchorDown": "critical",
                     "PiDurableNetAnchorGatewayMissing": "critical"}
# Each network's own gateway, then the gateways of the networks before it (the
# sandbox's first, then the planning network's, planning's sandbox network's,
# SGG's service network's, SGG's sandbox network's, second-brain's service
# network's and second-brain's sandbox network's: the order they were made).
NET_ANCHOR_GATEWAYS = {
    "pi-durable-sgg": ["192.168.128.1"],
    "pi-durable-planning": ["192.168.129.1", "192.168.128.1"],
    "pi-durable-planning-sandbox": ["192.168.130.1", "192.168.128.1", "192.168.129.1"],
    "pi-durable-sgg-service": ["192.168.131.1", "192.168.128.1", "192.168.129.1", "192.168.130.1"],
    "pi-durable-sgg-sandbox": ["192.168.132.1", "192.168.128.1", "192.168.129.1", "192.168.130.1", "192.168.131.1"],
    "pi-durable-second-brain-service": [
        "192.168.133.1", "192.168.128.1", "192.168.129.1", "192.168.130.1", "192.168.131.1", "192.168.132.1",
    ],
    "pi-durable-second-brain-sandbox": [
        "192.168.134.1", "192.168.128.1", "192.168.129.1", "192.168.130.1", "192.168.131.1", "192.168.132.1", "192.168.133.1",
    ],
}


class NetAnchors(unittest.TestCase):
    """One agent per VM network holds an idle VM attached (durable-pi-workspace#418)."""

    def test_studio_runs_one_anchor_per_network_with_the_contract_command(self):
        script = studio("{ }", f"{AGENTS}.{NET_ANCHORS['pi-durable-sgg']}.serviceConfig.ProgramArguments")[1]
        self.assertRegex(script, r"^/nix/store/[0-9a-z]{32}-pi-durable-net-anchor\.sh$")
        for network, agent in NET_ANCHORS.items():
            with self.subTest(network):
                config = studio("{ }", f"{AGENTS}.{agent}.serviceConfig")
                self.assertEqual(f"org.nixos.{agent}", config["Label"])
                self.assertEqual(["/bin/sh", script, network, NET_ANCHOR_IMAGE, NET_ANCHOR_METRICS, *NET_ANCHOR_GATEWAYS[network]],
                                 config["ProgramArguments"])
                # HOME and the system PATH (Apple's container) only: no secret, mount, volume or grant.
                self.assertEqual({"HOME": HOME, "PATH": SYSTEM_PATH}, config["EnvironmentVariables"])
                self.assertIs(True, config["RunAtLoad"])
                self.assertIs(True, config["KeepAlive"])
                self.assertEqual(30, config["ExitTimeOut"])
                self.assertEqual(f"/tmp/{agent}.log", config["StandardOutPath"])
                self.assertEqual(f"/tmp/{agent}.error.log", config["StandardErrorPath"])
                for key in ("UserName", "WatchPaths", "Sockets", "WorkingDirectory"):
                    self.assertIsNone(config[key], key)
        s = studio("{ }", SUMMARY)
        self.assertEqual(sorted(NET_ANCHORS.values()), sorted(name for name in s["agents"] if "net-anchor" in name))
        # Not brew-backed: activation's re-pin never restarts an anchor, and nothing restarts a network helper.
        self.assertNotIn("net-anchor", s["activation"])
        self.assertNotIn("container-network-vmnet", s["activation"])
        self.assertIn("--collector.textfile.directory=" + NET_ANCHOR_METRICS,
                      studio("{ }", f"{AGENTS}.node-exporter.serviceConfig.ProgramArguments"))

    def test_the_script_runs_exactly_the_anchor_command_and_never_restarts_a_helper(self):
        text = NET_ANCHOR_SCRIPT.read_text()
        self.assertIn('call run --detach --name "$name" --network "$network" --cpus 1 --memory 200M "$image" sleep infinity', text)
        self.assertIn('name="net-anchor-$network"', text)
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("--rm", code)
        # Every `container` call goes through the bounded `call`, but the one inside it.
        self.assertEqual(['  container "$@" >"$work/out" </dev/null &'], [l for l in code.splitlines() if "container " in l and "container $1" not in l and "log " not in l and "give_up" not in l])
        # The only removal is of a stopped leftover; nothing ever stops a VM.
        self.assertEqual(1, code.count("call delete"))
        self.assertNotIn("call stop", code)
        self.assertNotIn("call kill", code)
        self.assertNotIn("kickstart", code)
        self.assertNotIn("launchctl", code)
        self.assertNotIn("container-network-vmnet", code)

    def test_each_anchor_goes_with_its_networks_service(self):
        for name, settings, expected in (
            ("planning off", f"{{ {NO_PLANNING} planning.network = lib.mkForce null; }}", ["pi-durable-sgg"]),
            ("planning off, its networks still named", f"{{ {NO_PLANNING} }}", ["pi-durable-sgg"]),
            ("planning's sandbox network off", "{ planningSandbox.enable = lib.mkForce false; }",
             ["pi-durable-sgg", "pi-durable-planning", "pi-durable-sgg-service", "pi-durable-sgg-sandbox",
              "pi-durable-second-brain-service", "pi-durable-second-brain-sandbox"]),
            ("SGG's service network off", SGG_SERVICE_OFF,
             ["pi-durable-sgg", "pi-durable-planning", "pi-durable-planning-sandbox", "pi-durable-sgg-sandbox",
              "pi-durable-second-brain-service", "pi-durable-second-brain-sandbox"]),
            ("SGG's sandbox network off", "{ sggSandboxNetwork.enable = lib.mkForce false; }",
             ["pi-durable-sgg", "pi-durable-planning", "pi-durable-planning-sandbox", "pi-durable-sgg-service",
              "pi-durable-second-brain-service", "pi-durable-second-brain-sandbox"]),
            ("second-brain's networks off", f"{{ {NO_SECOND_BRAIN_NETWORKS} }}",
             ["pi-durable-sgg", "pi-durable-planning", "pi-durable-planning-sandbox",
              "pi-durable-sgg-service", "pi-durable-sgg-sandbox"]),
            ("second-brain's sandbox network off", "{ secondBrainSandboxNetwork.enable = lib.mkForce false; }",
             ["pi-durable-sgg", "pi-durable-planning", "pi-durable-planning-sandbox",
              "pi-durable-sgg-service", "pi-durable-sgg-sandbox", "pi-durable-second-brain-service"]),
            ("no networks named", "{ proxy.network = lib.mkForce null; planning.network = lib.mkForce null; planningSandbox.network = lib.mkForce null; "
             "sggServiceNetwork.network = lib.mkForce null; sggSandboxNetwork.network = lib.mkForce null; "
             "secondBrainServiceNetwork.network = lib.mkForce null; secondBrainSandboxNetwork.network = lib.mkForce null; }", []),
            ("disabled", "{ enable = lib.mkForce false; }", []),
            ("sandbox network only unnamed", "{ proxy.network = lib.mkForce null; }",
             ["pi-durable-planning", "pi-durable-planning-sandbox", "pi-durable-sgg-service", "pi-durable-sgg-sandbox",
              "pi-durable-second-brain-service", "pi-durable-second-brain-sandbox"]),
        ):
            with self.subTest(name):
                s = studio(settings, SUMMARY)
                self.assertEqual(sorted(NET_ANCHORS[n] for n in expected),
                                 sorted(a for a in s["agents"] if "net-anchor" in a))
                if not expected:
                    self.assertNotIn(NET_ANCHOR_METRICS, studio(settings, f"toString {AGENTS}.node-exporter.serviceConfig.ProgramArguments"))
                    self.assertFalse(set(NET_ANCHOR_ALERTS) & set(studio(settings, "map (r: r.alert or \"\") config.services.monitoring.extraAlertRules")))
                if name == "disabled":
                    # A disabled module may still carry its other assertions; none is the anchors'.
                    self.assertFalse([m for m in s["failed"] if "anchor holds" in m or "network names" in m or "netAnchor" in m], s["failed"])
                else:
                    self.assertEqual([], s["failed"])

    def test_the_planning_anchor_waits_for_the_sandbox_gateway_and_follows_the_addresses(self):
        settings = '{ proxy.listenAddress = lib.mkForce "192.168.130.1"; proxy.allowedClients = lib.mkForce [ "192.168.130.0/24" ]; planning.listenAddress = lib.mkForce "192.168.131.1"; planning.allowedClients = lib.mkForce [ "192.168.131.0/24" ]; }'
        self.assertEqual(["192.168.130.1"], studio(settings, f"{AGENTS}.{NET_ANCHORS['pi-durable-sgg']}.serviceConfig.ProgramArguments")[5:])
        self.assertEqual(["192.168.131.1", "192.168.130.1"], studio(settings, f"{AGENTS}.{NET_ANCHORS['pi-durable-planning']}.serviceConfig.ProgramArguments")[5:])
        # Alone, the planning anchor waits for nothing.
        alone = studio("{ proxy.network = lib.mkForce null; }", f"{AGENTS}.{NET_ANCHORS['pi-durable-planning']}.serviceConfig.ProgramArguments")
        self.assertEqual(["192.168.129.1"], alone[5:])

    def test_names_and_image_follow_the_options(self):
        settings = '{ proxy.network = lib.mkForce "other-sgg"; netAnchor.image = lib.mkForce "example/anchor@sha256:' + "0" * 64 + '"; }'
        config = studio(settings, f"{AGENTS}.pi-durable-net-anchor-other-sgg.serviceConfig.ProgramArguments")
        self.assertEqual(["other-sgg", "example/anchor@sha256:" + "0" * 64], config[2:4])

    def test_refusals(self):
        bad_names = ['"Pi-Durable"', '"pi durable"', '"-sgg"', '"sgg-"', '"pi;rm"', '""', r'"pi\nx"']
        bad_images = ["null", '""', '"has space:1"', '"x:1 --mount=/"', r'"x\ny"', '"Upper:1"', '"x:$(id)"']
        accepted, no_listen, same, *results = failures(
            "{ }",
            "{ proxy = { listenAddress = lib.mkForce null; allowedClients = lib.mkForce [ ]; }; }",
            '{ planning.network = lib.mkForce "pi-durable-sgg"; }',
            *[f"{{ proxy.network = lib.mkForce {v}; }}" for v in bad_names],
            *[f"{{ netAnchor.image = lib.mkForce {v}; }}" for v in bad_images],
        )
        self.assertEqual([], accepted)
        self.assertTrue(any("proxy.network requires proxy.listenAddress" in m for m in no_listen), no_listen)
        self.assertTrue(any("must differ from proxy.network" in m for m in same), same)
        for value, failed in zip(bad_names, results):
            with self.subTest(name=value):
                self.assertTrue(any("must be container network names" in m for m in failed), failed)
        for value, failed in zip(bad_images, results[len(bad_names):]):
            with self.subTest(image=value):
                self.assertTrue(any("netAnchor.image must name an image" in m for m in failed), failed)


@cache
def monitoring_paths():
    out = nix("build", "--no-link", "--print-out-paths", "--impure", "--expr", studio_expr("{ }", """
      let
        flagValue = flag: args: lib.removePrefix flag (lib.findFirst (lib.hasPrefix flag) null args);
      in pkgs.writeText "net-anchor-alert-paths.json" (builtins.toJSON {
        prometheusConfig = flagValue "--config.file=" config.launchd.daemons.prometheus.serviceConfig.ProgramArguments;
        promtool = "${pkgs.prometheus.cli}/bin/promtool";
      })
    """))
    return json.loads(Path(out.strip().splitlines()[-1]).read_text())


class NetAnchorAlerts(unittest.TestCase):
    """The anchors' textfile metrics and their alerts, through Studio's own promtool."""

    TARGET = {"instance": "localhost:9100", "job": "node_exporter"}

    @classmethod
    def rules(cls):
        paths = monitoring_paths()
        rule_file = json.loads(Path(paths["prometheusConfig"]).read_text())["rule_files"][0]
        by_name = {r["alert"]: r for g in json.loads(Path(rule_file).read_text())["groups"] for r in g["rules"]}
        return paths["promtool"], rule_file, by_name

    def series(self, name, values, network):
        labels = ",".join(f'{k}="{v}"' for k, v in {**self.TARGET, "network": network}.items())
        return {"series": f"{name}{{{labels}}}", "values": values}

    def healthy(self, network, minutes=180):
        # The agent stamps its check every poll: the stamp follows time().
        return [self.series("pi_durable_net_anchor_up", f"1x{minutes}", network),
                self.series("pi_durable_net_anchor_gateway_present", f"1x{minutes}", network),
                self.series("pi_durable_net_anchor_runs_since_boot", f"1x{minutes}", network),
                self.series("pi_durable_net_anchor_last_run_timestamp_seconds", f"0x{minutes}", network),
                self.series("pi_durable_net_anchor_last_check_timestamp_seconds", f"0+60x{minutes}", network)]

    def replaced(self, network, name, values):
        return [x for x in self.healthy(network) if f"{name}{{" not in x["series"]] + [self.series(name, values, network)]

    def firing(self, alert, network, value, labels=None):
        _, _, by_name = self.rules()
        annotations = {k: v.replace("{{ $labels.network }}", network).replace("{{ $value }}", value)
                       for k, v in by_name[alert]["annotations"].items()}
        return [{"exp_labels": {**(self.TARGET if labels is None else labels), "network": network,
                                "severity": NET_ANCHOR_ALERTS[alert]},
                 "exp_annotations": annotations}]

    def promtool_test(self, inputs, alert, *expectations):
        promtool, rule_file, _ = self.rules()
        spec = {"rule_files": [rule_file], "evaluation_interval": "1m", "tests": [{
            "interval": "1m", "input_series": inputs, "alert_rule_test": [
                {"eval_time": t, "alertname": alert, "exp_alerts": exp} for t, exp in expectations]}]}
        with tempfile.TemporaryDirectory() as tmp:
            spec_file = Path(tmp) / "t.json"
            spec_file.write_text(json.dumps(spec))
            result = subprocess.run([promtool, "test", "rules", str(spec_file)], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_rules_are_generated_accepted_and_worded_for_a_person(self):
        promtool, rule_file, by_name = self.rules()
        self.assertTrue(set(NET_ANCHOR_ALERTS) <= set(by_name))
        result = subprocess.run([promtool, "check", "rules", rule_file], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        for alert in NET_ANCHOR_ALERTS:
            text = by_name[alert]["annotations"]["summary"] + by_name[alert]["annotations"]["description"]
            self.assertIn("bridge", text)
            self.assertIn("may collide until each is checked", text)
            self.assertIn("Never `launchctl kickstart`", text)
        self.assertIn('absent(pi_durable_net_anchor_up{network="pi-durable-sgg"})', by_name["PiDurableNetAnchorDown"]["expr"])
        self.assertIn('absent(pi_durable_net_anchor_up{network="pi-durable-planning"})', by_name["PiDurableNetAnchorDown"]["expr"])
        self.assertIn('absent(pi_durable_net_anchor_up{network="pi-durable-planning-sandbox"})', by_name["PiDurableNetAnchorDown"]["expr"])
        self.assertIn('absent(pi_durable_net_anchor_up{network="pi-durable-sgg-service"})', by_name["PiDurableNetAnchorDown"]["expr"])
        self.assertIn('absent(pi_durable_net_anchor_up{network="pi-durable-sgg-sandbox"})', by_name["PiDurableNetAnchorDown"]["expr"])
        self.assertIn('absent(pi_durable_net_anchor_up{network="pi-durable-second-brain-service"})', by_name["PiDurableNetAnchorDown"]["expr"])
        self.assertIn('absent(pi_durable_net_anchor_up{network="pi-durable-second-brain-sandbox"})', by_name["PiDurableNetAnchorDown"]["expr"])
        self.assertIn("(time() - pi_durable_net_anchor_last_check_timestamp_seconds) > 300", by_name["PiDurableNetAnchorDown"]["expr"])
        self.assertEqual("pi_durable_net_anchor_up == 1 and pi_durable_net_anchor_gateway_present == 0",
                         by_name["PiDurableNetAnchorGatewayMissing"]["expr"])
        gateway = by_name["PiDurableNetAnchorGatewayMissing"]["annotations"]["description"]
        for words in ("anchor VM has been running and attached", "no host interface", "collision", "killed InternetSharing",
                      "OPERATIONS.md §9", "It needs a person"):
            self.assertIn(words, gateway)

    def test_the_metrics_the_script_writes_are_what_promtool_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = NetAnchorScript.run_script(Path(tmp))
            text = (Path(tmp) / "metrics" / "net-anchor-pi-durable-sgg.prom").read_text()
        self.assertEqual(1, run.returncode)
        self.assertIn('pi_durable_net_anchor_runs_since_boot{network="pi-durable-sgg"} 1', text)
        self.assertIn('pi_durable_net_anchor_gateway_present{network="pi-durable-sgg"} 1', text)
        self.assertIn('pi_durable_net_anchor_last_check_timestamp_seconds{network="pi-durable-sgg"} ', text)
        result = subprocess.run([self.rules()[0], "check", "metrics"], input=text, text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def others(self, *networks):
        """Healthy series for every configured network but those named."""
        return [x for n in NET_ANCHORS if n not in networks for x in self.healthy(n)]

    def test_healthy_anchors_raise_nothing(self):
        inputs = self.others()
        for alert in NET_ANCHOR_ALERTS:
            self.promtool_test(inputs, alert, ("170m", []))

    def test_a_restart_warns_for_an_hour_then_resolves(self):
        # Run 2 began at 30m (epoch seconds 1800).
        inputs = self.others("pi-durable-sgg") + [
            x for x in self.healthy("pi-durable-sgg") if "_up{" not in x["series"] and "runs_since" not in x["series"] and "last_run" not in x["series"]
        ] + [
            self.series("pi_durable_net_anchor_up", "1x29 0 1x150", "pi-durable-sgg"),
            self.series("pi_durable_net_anchor_runs_since_boot", "1x29 1 2x150", "pi-durable-sgg"),
            self.series("pi_durable_net_anchor_last_run_timestamp_seconds", "0x29 0 1800x150", "pi-durable-sgg"),
        ]
        self.promtool_test(inputs, "PiDurableNetAnchorRestarted",
                           ("29m", []),
                           ("31m", self.firing("PiDurableNetAnchorRestarted", "pi-durable-sgg", "2")),
                           ("89m", self.firing("PiDurableNetAnchorRestarted", "pi-durable-sgg", "2")),
                           ("91m", []))
        self.promtool_test(inputs, "PiDurableNetAnchorDown", ("40m", []))

    def test_an_anchor_that_isnt_running_is_critical_after_5_minutes(self):
        inputs = self.others("pi-durable-planning") + self.replaced("pi-durable-planning", "pi_durable_net_anchor_up", "1x10 0x60")
        self.promtool_test(inputs, "PiDurableNetAnchorDown",
                           ("14m", []),
                           ("17m", self.firing("PiDurableNetAnchorDown", "pi-durable-planning", "0")))
        # Not attached, its missing gateway is the Down alert's, not GatewayMissing's.
        inputs = self.others("pi-durable-planning") + [
            x for x in self.replaced("pi-durable-planning", "pi_durable_net_anchor_up", "1x10 0x60") if "gateway_present" not in x["series"]
        ] + [self.series("pi_durable_net_anchor_gateway_present", "1x10 0x60", "pi-durable-planning")]
        self.promtool_test(inputs, "PiDurableNetAnchorGatewayMissing", ("40m", []))

    def test_a_stale_check_is_down_even_when_the_file_says_up(self):
        # A hung agent, or a file left from before a reboot: up 1, but the
        # check stamp stops at 0. Stale from 6m (> 300 s), firing 5m later.
        inputs = self.others("pi-durable-planning") + self.replaced("pi-durable-planning", "pi_durable_net_anchor_last_check_timestamp_seconds", "0x60")
        self.promtool_test(inputs, "PiDurableNetAnchorDown",
                           ("10m", []),
                           ("12m", self.firing("PiDurableNetAnchorDown", "pi-durable-planning", "720")))
        # A stamp that follows time() never fires.
        self.promtool_test(self.others(), "PiDurableNetAnchorDown", ("170m", []))

    def test_an_attached_anchor_without_its_gateway_is_critical_after_3_minutes(self):
        inputs = self.others("pi-durable-sgg") + self.replaced("pi-durable-sgg", "pi_durable_net_anchor_gateway_present", "1x10 0x30 1x20")
        self.promtool_test(inputs, "PiDurableNetAnchorGatewayMissing",
                           ("13m", []),
                           ("15m", self.firing("PiDurableNetAnchorGatewayMissing", "pi-durable-sgg", "1")),
                           ("45m", []))
        self.promtool_test(inputs, "PiDurableNetAnchorDown", ("15m", []))

    def test_an_anchor_that_never_reported_is_critical(self):
        inputs = self.others("pi-durable-planning")
        self.promtool_test(inputs, "PiDurableNetAnchorDown",
                           ("4m", []),
                           ("6m", self.firing("PiDurableNetAnchorDown", "pi-durable-planning", "1", labels={})))


class NetAnchorScript(unittest.TestCase):
    """The anchor script against a stand-in `container`, `ifconfig` and `sleep`: nothing real is started.

    No test waits on a clock. A poll of 300 s (CONTROLLED) is the stand-in
    `sleep`'s cue to hand control to the test: it writes to the `ready` FIFO
    and blocks reading `go`, so the test inspects the agent mid-watch and then
    lets it continue (`step`) or signals it.
    """

    NETWORK = "pi-durable-sgg"
    NAME = "net-anchor-pi-durable-sgg"
    LABEL = '{network="pi-durable-sgg"}'
    GATEWAY = "192.168.128.1"
    CONTROLLED = "300"

    # The stand-in keeps the VMs that are running and present in files under
    # its state directory. Each `container list --quiet` (running VMs) takes
    # the next line of `lists`: `ok` lists, `fail` exits 1, `hang` never
    # answers, `promote` makes the anchor running first (a VM that was still
    # starting), and `gone` (also once `lists` is empty) stops the anchor
    # first, as if it ended. `run`, `delete` and `system` fail when their
    # `fail-*` file exists. The first call copies the metrics file as it was.
    FAKE = """#!{python}
import shutil, sys, time
from pathlib import Path
state = Path({state!r})
args = sys.argv[1:]
first = state / "first-seen"
if not first.exists():
    metrics = Path({metrics!r})
    shutil.copy(metrics, first) if metrics.exists() else first.write_text("")
with open(state / "calls", "a") as f:
    f.write(" ".join(args) + "\\n")
def names(kind):
    p = state / kind
    return [l for l in p.read_text().splitlines() if l] if p.exists() else []
def put(kind, values):
    (state / kind).write_text("".join(v + "\\n" for v in values))
if args[0] == "list":
    if "--all" in args:
        print("\\n".join(names("present")))
        sys.exit(0)
    queue = names("lists")
    step = queue.pop(0) if queue else "gone"
    put("lists", queue)
    if step == "fail":
        sys.exit(1)
    if step == "hang":
        time.sleep(600)
    if step == "gone":
        put("running", [n for n in names("running") if n != {name!r}])
    if step == "promote":
        put("running", names("running") + [{name!r}])
    print("\\n".join(names("running")))
elif args[0] in ("delete", "system"):
    if (state / f"fail-{{args[0]}}").exists():
        sys.exit(1)
    if args[0] == "delete":
        put("present", [n for n in names("present") if n != args[-1]])
        put("running", [n for n in names("running") if n != args[-1]])
elif args[0] == "run":
    if (state / "fail-run").exists():
        sys.exit(1)
    name = args[args.index("--name") + 1]
    put("present", names("present") + [name])
    put("running", names("running") + [name])
"""
    IFCONFIG = """#!/bin/sh
while read -r address; do
  [ -n "$address" ] && printf '\\tinet %s netmask 0xffffff00 broadcast 0.0.0.0\\n' "$address"
done < {addresses}
exit 0
"""
    SLEEP = """#!/bin/sh
if [ "$1" = {controlled} ]; then
  printf x > {ready}
  read -r _ < {go}
  exit 0
fi
exec /bin/sleep "$@"
"""

    @classmethod
    def setup(cls, tmp, running=(), present=(), lists=(), fail=(), addresses=None):
        state = tmp / "state"
        state.mkdir(exist_ok=True)
        bin_dir = tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        files = {
            "container": cls.FAKE.format(python=sys.executable, state=str(state), name=cls.NAME,
                                         metrics=str(tmp / "metrics" / f"net-anchor-{cls.NETWORK}.prom")),
            "ifconfig": cls.IFCONFIG.format(addresses=state / "addresses"),
            "sleep": cls.SLEEP.format(controlled=cls.CONTROLLED, ready=state / "ready", go=state / "go"),
        }
        for tool, text in files.items():
            (bin_dir / tool).write_text(text)
            (bin_dir / tool).chmod(0o755)
        for fifo in ("ready", "go"):
            if not (state / fifo).exists():
                os.mkfifo(state / fifo)
        for kind, values in (("running", running), ("present", tuple(present) + tuple(running)), ("lists", lists),
                             ("addresses", [cls.GATEWAY] if addresses is None else addresses)):
            (state / kind).write_text("".join(v + "\n" for v in values))
        for what in fail:
            (state / f"fail-{what}").touch()
        return {"PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp), "TMPDIR": str(tmp),
                "PI_DURABLE_NET_ANCHOR_POLL_SECONDS": "0", "PI_DURABLE_NET_ANCHOR_SETTLE_SECONDS": "0"}

    @classmethod
    def command(cls, tmp, earlier=()):
        return ["/bin/sh", str(NET_ANCHOR_SCRIPT), cls.NETWORK, NET_ANCHOR_IMAGE, str(tmp / "metrics"), cls.GATEWAY, *earlier]

    @classmethod
    def run_script(cls, tmp, timeout=60, env=None, earlier=(), **kwargs):
        environment = {**cls.setup(tmp, **kwargs), **(env or {})}
        return subprocess.run(cls.command(tmp, earlier), env=environment, text=True, capture_output=True, timeout=timeout)

    def start_controlled(self, tmp, earlier=(), env=None, **kwargs):
        env = {**self.setup(tmp, **kwargs), **(env or {}), "PI_DURABLE_NET_ANCHOR_POLL_SECONDS": self.CONTROLLED}
        # restore_signals resets only SIGPIPE, SIGXFZ and SIGXFSZ. A non-interactive shell starts its background jobs
        # with SIGINT and SIGQUIT ignored, and /bin/sh can't trap a signal that was ignored when it started, so the
        # agent would never see the test's SIGINT: these tests would then pass in the foreground and time out when
        # the suite is run with `&`. Give the agent the default dispositions launchd gives it.
        proc = subprocess.Popen(self.command(tmp, earlier), env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                preexec_fn=self.default_signals)
        self.addCleanup(self.release, tmp)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    @staticmethod
    def default_signals():
        import signal
        for number in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_DFL)

    @staticmethod
    def release(tmp):
        """Let a stand-in sleep still blocked on `go` end (a reader exists only if one is)."""
        try:
            fd = os.open(tmp / "state" / "go", os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            return
        os.write(fd, b"\n")
        os.close(fd)

    def await_pause(self, tmp, proc):
        """Block until the agent is in a controlled pause (a safety bound only, not a timing assumption)."""
        done = threading.Event()
        def read():
            with open(tmp / "state" / "ready") as ready:
                ready.read()
            done.set()
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        if not done.wait(60):
            proc.kill()
            self.fail(f"the agent never paused: {proc.communicate()}")

    @staticmethod
    def step(tmp):
        with open(tmp / "state" / "go", "w") as go:
            go.write("\n")

    @staticmethod
    def state(tmp, kind):
        path = tmp / "state" / kind
        return [line for line in path.read_text().splitlines() if line] if path.exists() else []

    @staticmethod
    def parse(text):
        values = {}
        for line in text.splitlines():
            if line and not line.startswith("#"):
                key, value = line.rsplit(" ", 1)
                values[key] = int(value)
        return values

    @classmethod
    def metrics(cls, tmp):
        return cls.parse((tmp / "metrics" / f"net-anchor-{cls.NETWORK}.prom").read_text())

    def test_help_and_type_lines_are_the_same_for_every_network(self):
        # node_exporter's textfile collector reads every network's file into one family per metric, and refuses
        # them all (node_textfile_scrape_error 1) when two files give the same metric different HELP or TYPE text.
        comments = {}
        for network, (gateway, *earlier) in NET_ANCHOR_GATEWAYS.items():
            as_network = type("AsNetwork", (NetAnchorScript,), {
                "NETWORK": network, "NAME": f"net-anchor-{network}", "LABEL": f'{{network="{network}"}}', "GATEWAY": gateway})
            with tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                run = as_network.run_script(tmp, earlier=earlier, addresses=[gateway, *earlier])
                self.assertEqual(1, run.returncode, run.stdout + run.stderr)
                text = (tmp / "metrics" / f"net-anchor-{network}.prom").read_text()
            self.assertIn(f'pi_durable_net_anchor_up{{network="{network}"}} 0', text)
            comments[network] = [line for line in text.splitlines() if line.startswith("#")]
        self.assertEqual(10, len(comments["pi-durable-sgg"]))
        for network, lines in comments.items():
            with self.subTest(network):
                self.assertEqual(comments["pi-durable-sgg"], lines)

    def calls(self, tmp, verb=None):
        calls = self.state(tmp, "calls")
        return calls if verb is None else [c for c in calls if c.split(" ", 1)[0] == verb]

    def value(self, tmp, metric):
        return self.metrics(tmp)[f"pi_durable_net_anchor_{metric}{self.LABEL}"]

    def runs(self, tmp):
        return self.value(tmp, "runs_since_boot")

    def up(self, tmp):
        return self.value(tmp, "up")

    def test_absent_starts_one_detached_and_counts_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            before = int(time.time())
            run = self.run_script(tmp, present=["pi-sgg-case1"], running=["other"])
            self.assertEqual([f"run --detach --name {self.NAME} --network pi-durable-sgg --cpus 1 --memory 200M {NET_ANCHOR_IMAGE} sleep infinity"],
                             self.calls(tmp, "run"))
            self.assertEqual([], self.calls(tmp, "delete"))
            self.assertEqual(1, self.runs(tmp))
            self.assertGreaterEqual(self.value(tmp, "last_run_timestamp_seconds"), before)
            self.assertGreaterEqual(self.value(tmp, "last_check_timestamp_seconds"), before)
            self.assertEqual(0o644, (tmp / "metrics" / "net-anchor-pi-durable-sgg.prom").stat().st_mode & 0o777)
            self.assertEqual([], [p.name for p in (tmp / "metrics").iterdir() if p.name.startswith(".")])
            # It watched until the VM ended: up 0 and exit 1, for launchd to start the agent again.
            self.assertEqual(1, run.returncode, run.stdout + run.stderr)
            self.assertEqual(0, self.up(tmp))
            self.assertIn("no longer running", run.stdout)
            # The next agent starts a fresh VM and counts it.
            self.run_script(tmp)
            self.assertEqual(2, self.runs(tmp))
            self.assertEqual([], [p.name for p in tmp.iterdir() if p.name.startswith("pi-durable-net-anchor.")], "its work directory is removed")

    def test_running_is_adopted_nothing_deleted_started_or_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "metrics").mkdir()
            started = int(time.time()) - 60
            (tmp / "metrics" / "net-anchor-pi-durable-sgg.prom").write_text(
                f'pi_durable_net_anchor_up{self.LABEL} 1\n'
                f'pi_durable_net_anchor_runs_since_boot{self.LABEL} 1\n'
                f'pi_durable_net_anchor_last_run_timestamp_seconds{self.LABEL} {started}\n')
            proc = self.start_controlled(tmp, running=[self.NAME], lists=["ok", "ok"])
            self.await_pause(tmp, proc)
            self.assertEqual(1, self.up(tmp))
            self.assertEqual(1, self.runs(tmp))
            self.assertEqual(started, self.value(tmp, "last_run_timestamp_seconds"))
            self.assertEqual([], self.calls(tmp, "run") + self.calls(tmp, "delete"))
            self.step(tmp)  # one poll: still running
            self.await_pause(tmp, proc)
            self.assertEqual(1, self.up(tmp))
            self.step(tmp)  # the next: gone
            out, _ = proc.communicate(timeout=60)
            self.assertIn("adopting", out)
            self.assertEqual(1, proc.returncode)
            self.assertEqual([], self.calls(tmp, "run") + self.calls(tmp, "delete"))
            self.assertEqual(1, self.runs(tmp))

    def test_up_0_is_written_before_the_first_container_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "metrics").mkdir()
            # A file left from before a reboot, reading up.
            (tmp / "metrics" / "net-anchor-pi-durable-sgg.prom").write_text(
                f'pi_durable_net_anchor_up{self.LABEL} 1\n'
                f'pi_durable_net_anchor_runs_since_boot{self.LABEL} 1\n'
                f'pi_durable_net_anchor_last_run_timestamp_seconds{self.LABEL} 1000\n')
            self.run_script(tmp, running=[self.NAME])
            first = self.parse(self.state_text(tmp, "first-seen"))
            self.assertEqual(0, first[f"pi_durable_net_anchor_up{self.LABEL}"])
            self.assertIn(f"pi_durable_net_anchor_last_check_timestamp_seconds{self.LABEL}", first)

    @staticmethod
    def state_text(tmp, kind):
        return (tmp / "state" / kind).read_text()

    def test_a_stopped_leftover_is_looked_at_again_then_removed_and_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            others = ["net-anchor-pi-durable-planning", "net-anchor-pi-durable-sggx", "pi-planning-service"]
            self.run_script(tmp, present=[self.NAME, *others], lists=["ok", "ok", "ok"])
            self.assertEqual([f"delete --force {self.NAME}"], self.calls(tmp, "delete"))
            self.assertEqual(1, len(self.calls(tmp, "run")))
            calls = self.calls(tmp)
            delete = calls.index(f"delete --force {self.NAME}")
            # Read three times (at start, after any wait, after the settle) before the delete.
            self.assertEqual(3, len([c for c in calls[:delete] if c == "list --quiet"]))
            self.assertLess(delete, next(i for i, c in enumerate(calls) if c.startswith("run ")))
            for other in others:
                self.assertIn(other, self.state(tmp, "present"))
            self.assertEqual(1, self.runs(tmp))

    def test_a_vm_still_starting_is_never_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # Present but not running, then running at the second look: it was still starting.
            run = self.run_script(tmp, present=[self.NAME], lists=["ok", "ok", "promote"])
            self.assertIn("still starting", run.stdout)
            self.assertEqual([], self.calls(tmp, "delete") + self.calls(tmp, "run"))
            self.assertEqual(0, self.runs(tmp))

    def test_starts_nothing_when_it_cannot_list_remove_or_start(self):
        for name, kwargs in {"list": {"lists": ["fail", "fail"]},
                             "delete": {"present": [self.NAME], "fail": ["delete"]},
                             "run": {"fail": ["run"]}}.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                run = self.run_script(tmp, **kwargs)
                self.assertEqual(1, run.returncode)
                self.assertEqual([], self.state(tmp, "running"))
                self.assertEqual(0, self.up(tmp))
                self.assertEqual(0, self.runs(tmp))

    def test_a_runtime_that_isnt_answering_is_started_then_listed_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run = self.run_script(tmp, lists=["fail", "ok"])
            self.assertEqual(["system start"], self.calls(tmp, "system"))
            calls = self.calls(tmp)
            self.assertLess(calls.index("system start"), next(i for i, c in enumerate(calls) if c.startswith("run ")))
            self.assertEqual(1, self.runs(tmp))
            self.assertIn("running container system start", run.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # A runtime that answers needs no start; one that fails to start is still listed again.
            self.run_script(tmp, running=[self.NAME], lists=["ok"])
            self.assertEqual([], self.calls(tmp, "system"))
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run = self.run_script(tmp, lists=["fail", "ok"], fail=["system"])
            self.assertIn("container system start failed", run.stdout)
            self.assertEqual(1, len(self.calls(tmp, "run")))

    def test_a_hung_call_is_killed_and_counts_as_that_calls_failure(self):
        bound = {"PI_DURABLE_NET_ANCHOR_CALL_SECONDS": "1"}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # The first list hangs: a failed list, so the runtime is started and listed again.
            run = self.run_script(tmp, running=[self.NAME], lists=["hang", "ok"], env=bound)
            self.assertIn("container list did not finish within 1s", run.stdout)
            self.assertEqual(["system start"], self.calls(tmp, "system"))
            self.assertIn("adopting", run.stdout)
            self.assertEqual([], self.calls(tmp, "delete") + self.calls(tmp, "run"))
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # A list that hangs while watching is one failed poll, not the VM gone.
            run = self.run_script(tmp, running=[self.NAME], lists=["ok", "hang", "ok"], env=bound)
            self.assertIn("container list failed (1 in a row); still watching", run.stdout)
            self.assertIn("no longer running", run.stdout)
            self.assertEqual([], self.calls(tmp, "delete") + self.calls(tmp, "run"))

    def test_one_failed_list_while_watching_is_not_the_vm_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run = self.run_script(tmp, running=[self.NAME], lists=["ok", "fail", "ok", "fail", "ok"])
            self.assertIn("container list failed (1 in a row); still watching", run.stdout)
            self.assertNotIn("(2 in a row)", run.stdout)
            # It kept watching past each failure and left only when the VM ended.
            self.assertIn("no longer running", run.stdout)
            self.assertEqual(6, len(self.calls(tmp, "list")) - len([c for c in self.calls(tmp) if "--all" in c]))
            self.assertEqual([], self.calls(tmp, "delete") + self.calls(tmp, "run"))

    def test_repeated_failed_lists_exit_without_touching_the_vm(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run = self.run_script(tmp, running=[self.NAME], lists=["ok", "fail", "fail", "fail", "fail", "ok"])
            self.assertEqual(1, run.returncode)
            self.assertIn("failed 4 times in a row; exiting without touching the anchor VM", run.stdout)
            # Four failed polls in a row, and no poll after them.
            self.assertEqual(["ok"], self.state(tmp, "lists"))
            self.assertEqual([self.NAME], self.state(tmp, "running"))
            self.assertEqual([], self.calls(tmp, "delete") + self.calls(tmp, "run"))
            self.assertEqual(0, self.up(tmp))
        # The threshold is injectable too.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run = self.run_script(tmp, running=[self.NAME], lists=["ok", "fail", "fail", "ok"],
                                  env={"PI_DURABLE_NET_ANCHOR_LIST_FAILURES": "2"})
            self.assertIn("failed 2 times in a row", run.stdout)

    def test_the_gateway_is_reported_and_never_acted_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            proc = self.start_controlled(tmp, running=[self.NAME], lists=["ok", "ok", "ok"], addresses=["192.168.1.4"])
            self.await_pause(tmp, proc)
            self.assertEqual(1, self.up(tmp))
            self.assertEqual(0, self.value(tmp, "gateway_present"))
            # The gateway comes back: the next poll reports it.
            (tmp / "state" / "addresses").write_text(f"192.168.1.4\n{self.GATEWAY}\n")
            self.step(tmp)
            self.await_pause(tmp, proc)
            self.assertEqual(1, self.value(tmp, "gateway_present"))
            # And goes again.
            (tmp / "state" / "addresses").write_text("")
            self.step(tmp)
            self.await_pause(tmp, proc)
            self.assertEqual(0, self.value(tmp, "gateway_present"))
            self.assertEqual(1, self.up(tmp))
            proc.terminate()
            out, _ = proc.communicate(timeout=60)
            self.assertIn(f"attached but gateway {self.GATEWAY} is on no host interface", out)
            # Nothing deleted, started or restarted for it.
            self.assertEqual([], self.calls(tmp, "delete") + self.calls(tmp, "run") + self.calls(tmp, "system"))
            self.assertEqual([self.NAME], self.state(tmp, "running"))

    def test_a_start_waits_for_the_earlier_networks_gateways_reporting_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            earlier = ("192.168.200.1", "192.168.201.1")
            proc = self.start_controlled(tmp, earlier=earlier, addresses=[self.GATEWAY, "192.168.201.1"])
            self.await_pause(tmp, proc)
            # Waiting: nothing started, up 0 (so a wait that never ends is the Down alert's).
            self.assertEqual([], self.calls(tmp, "run"))
            self.assertEqual(0, self.up(tmp))
            self.step(tmp)
            self.await_pause(tmp, proc)
            self.assertEqual([], self.calls(tmp, "run"), "still waiting while one earlier gateway is missing")
            (tmp / "state" / "addresses").write_text(f"{self.GATEWAY}\n192.168.200.1\n192.168.201.1\n")
            self.step(tmp)
            # The next pause is the watch's, after the start.
            self.await_pause(tmp, proc)
            self.assertEqual(1, len(self.calls(tmp, "run")))
            self.assertEqual(1, self.up(tmp))
            self.assertEqual(1, self.runs(tmp))
            proc.terminate()
            out, _ = proc.communicate(timeout=60)
            self.assertIn("waiting for the earlier networks' gateways: 192.168.200.1", out)
            self.assertIn("the earlier networks' gateways are up", out)

    def test_adoption_does_not_wait_for_earlier_gateways(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            run = self.run_script(tmp, earlier=("192.168.200.1",), running=[self.NAME], lists=["ok"])
            self.assertIn("adopting", run.stdout)
            self.assertNotIn("waiting", run.stdout)
            self.assertEqual([], self.calls(tmp, "run") + self.calls(tmp, "delete"))

    def test_a_signal_ends_the_agent_and_leaves_the_vm_running(self):
        import signal
        for signal_name in ("SIGTERM", "SIGINT", "SIGHUP"):
            with self.subTest(signal_name), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                proc = self.start_controlled(tmp)
                # In the watch's pause, after the start: no clock involved.
                self.await_pause(tmp, proc)
                self.assertEqual(1, self.up(tmp))
                proc.send_signal(getattr(signal, signal_name))
                out, _ = proc.communicate(timeout=60)
                self.assertEqual(0, proc.returncode, out)
                self.assertIn("the anchor VM is left running", out)
                self.assertEqual([self.NAME], self.state(tmp, "running"))
                self.assertEqual([], self.calls(tmp, "delete"))
                self.assertEqual(1, len(self.calls(tmp, "run")))

    def test_a_start_before_this_boot_is_not_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "metrics").mkdir()
            (tmp / "metrics" / "net-anchor-pi-durable-sgg.prom").write_text(
                f'pi_durable_net_anchor_up{self.LABEL} 1\n'
                f'pi_durable_net_anchor_runs_since_boot{self.LABEL} 7\n'
                f'pi_durable_net_anchor_last_run_timestamp_seconds{self.LABEL} 1000\n')
            self.run_script(tmp)
            self.assertEqual(1, self.runs(tmp))

    # The runtime stop marker: a file that says the container runtime was stopped on purpose, so that nothing starts
    # it again. Written after the host booted, it holds the agent before `container system start` and before it starts
    # an anchor VM; from before the boot it is ignored.
    MARKER_LINE = "2026-11-18T12:00:00.000Z the container 1.7.1 upgrade (#534)"

    def set_marker(self, path, before_boot=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.MARKER_LINE + "\n")
        if before_boot:
            os.utime(path, (1000, 1000))
        return path

    def test_a_runtime_stopped_on_purpose_is_not_started_until_the_marker_goes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            marker = self.set_marker(tmp / "elsewhere" / "stopped")
            proc = self.start_controlled(tmp, lists=["fail", "ok"], env={"PI_DURABLE_RUNTIME_STOP_MARKER": str(marker)})
            self.await_pause(tmp, proc)
            # The first list failed, and the marker holds it: no `system start`, up 0.
            self.assertEqual([], self.calls(tmp, "system") + self.calls(tmp, "run"))
            self.assertEqual(0, self.up(tmp))
            self.step(tmp)
            self.await_pause(tmp, proc)
            self.assertEqual([], self.calls(tmp, "system"), "still waiting while the marker is set")
            self.assertEqual(0, self.up(tmp))
            marker.unlink()
            self.step(tmp)
            # The next pause is the watch's: started, listed again, then the VM.
            self.await_pause(tmp, proc)
            calls = self.calls(tmp)
            self.assertEqual(["system start"], self.calls(tmp, "system"))
            self.assertIn("list --quiet", calls[calls.index("system start"):])
            self.assertEqual(1, len(self.calls(tmp, "run")))
            self.assertEqual(1, self.up(tmp))
            proc.terminate()
            out, _ = proc.communicate(timeout=60)
            waiting = f"the container runtime is stopped on purpose ({self.MARKER_LINE}); waiting"
            self.assertEqual(1, out.count(waiting), out)
            self.assertIn("the runtime stop marker is gone", out)

    def test_no_anchor_vm_is_started_while_the_runtime_is_stopped_on_purpose(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            # The default path, under HOME (the stand-in's temporary directory).
            marker = self.set_marker(tmp / ".local" / "state" / "pi-durable" / "container-runtime-stopped")
            proc = self.start_controlled(tmp, lists=["ok", "ok", "ok"])
            self.await_pause(tmp, proc)
            self.assertEqual([], self.calls(tmp, "run") + self.calls(tmp, "system") + self.calls(tmp, "delete"))
            self.assertEqual(0, self.up(tmp))
            self.step(tmp)
            self.await_pause(tmp, proc)
            self.assertEqual([], self.calls(tmp, "run"), "still waiting while the marker is set")
            marker.unlink()
            listed = len(self.calls(tmp, "list"))
            self.step(tmp)
            self.await_pause(tmp, proc)
            # Gone: it looks again (the lists may have changed while it waited), then starts one.
            self.assertGreater(len(self.calls(tmp, "list")), listed)
            self.assertEqual(1, len(self.calls(tmp, "run")))
            self.assertEqual(1, self.up(tmp))
            self.assertEqual(1, self.runs(tmp))
            proc.terminate()
            out, _ = proc.communicate(timeout=60)
            self.assertIn(f"the container runtime is stopped on purpose ({self.MARKER_LINE}); waiting", out)

    def test_a_marker_waited_on_before_a_start_waits_for_the_earlier_gateways_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            marker = self.set_marker(tmp / "stopped")
            earlier = ("192.168.200.1",)
            proc = self.start_controlled(tmp, earlier=earlier, lists=["ok", "ok", "ok"],
                                         addresses=[self.GATEWAY, "192.168.200.1"],
                                         env={"PI_DURABLE_RUNTIME_STOP_MARKER": str(marker)})
            self.await_pause(tmp, proc)
            self.assertEqual([], self.calls(tmp, "run"))
            # The earlier gateway went with the runtime while it waited, and the marker is cleared.
            (tmp / "state" / "addresses").write_text(f"{self.GATEWAY}\n")
            marker.unlink()
            self.step(tmp)
            self.await_pause(tmp, proc)
            self.assertEqual([], self.calls(tmp, "run"), "one network's first attach at a time")
            (tmp / "state" / "addresses").write_text(f"{self.GATEWAY}\n192.168.200.1\n")
            self.step(tmp)
            self.await_pause(tmp, proc)
            self.assertEqual(1, len(self.calls(tmp, "run")))
            proc.terminate()
            proc.communicate(timeout=60)

    def test_a_marker_from_before_the_boot_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            marker = self.set_marker(tmp / "stopped", before_boot=True)
            run = self.run_script(tmp, lists=["fail", "ok"], env={"PI_DURABLE_RUNTIME_STOP_MARKER": str(marker)})
            self.assertEqual(["system start"], self.calls(tmp, "system"))
            self.assertEqual(1, len(self.calls(tmp, "run")))
            self.assertEqual(1, self.runs(tmp))
            self.assertNotIn("stopped on purpose", run.stdout)
            self.assertTrue(marker.exists(), "the agent never removes the marker")

    def test_wrong_arguments_start_nothing(self):
        for args in (["pi-durable-sgg"], ["pi-durable-sgg", NET_ANCHOR_IMAGE, "/tmp/x"]):
            result = subprocess.run(["/bin/sh", str(NET_ANCHOR_SCRIPT), *args], text=True, capture_output=True)
            self.assertEqual(64, result.returncode)


SUDOERS = 'config.environment.etc."sudoers.d/10-nix-darwin-extra-config".text'
RECOVERY_SUDO_RULE = "bryan ALL=(root) NOPASSWD: /usr/bin/killall InternetSharing"
HERMES_SUDO_LINES = [
    "bryan ALL=(traci) NOPASSWD: ALL",
    "bryan ALL=(root) NOPASSWD: /bin/launchctl kickstart -k system/ai.hermes.gateway-traci, "
    "/bin/launchctl kickstart -k system/ai.hermes.serve-traci, /bin/launchctl kickstart system/ai.hermes.update-traci, "
    "/bin/cat /var/log/hermes-updates/traci.log, /bin/cat /var/log/hermes-updates/traci.error.log",
]


class NetAnchorRecoverySudo(unittest.TestCase):
    """The VM networks' recovery: exactly `/usr/bin/killall InternetSharing`, passwordless (durable-pi-workspace#418)."""

    def rules(self, settings):
        return [line for line in studio(settings, SUDOERS).splitlines() if line and not line.startswith("#")]

    def test_studio_gets_exactly_the_rule_beside_the_hermes_lines(self):
        rules = self.rules("{ }")
        # Exactly one line mentions it, and it is exactly the rule.
        self.assertEqual([RECOVERY_SUDO_RULE], [line for line in rules if "killall" in line or "InternetSharing" in line])
        # It merges with Hermes's operator rule rather than replacing it.
        for line in HERMES_SUDO_LINES:
            self.assertIn(line, rules)
        self.assertEqual(sorted([RECOVERY_SUDO_RULE, *HERMES_SUDO_LINES]),
                         sorted(line for line in rules if not line.startswith("Defaults")))

    def test_rule_names_one_command_line_and_no_wildcard(self):
        self.assertNotRegex(RECOVERY_SUDO_RULE, r"[*?\[\]!,\\]")
        self.assertEqual("/usr/bin/killall InternetSharing", RECOVERY_SUDO_RULE.split("NOPASSWD: ", 1)[1])
        rule = next(line for line in self.rules("{ }") if "InternetSharing" in line)
        self.assertNotRegex(rule.split("NOPASSWD: ", 1)[1], r"[*?\[\]!,\\]")

    def test_off_leaves_no_rule_and_the_hermes_lines(self):
        rules = self.rules("{ netAnchor.recoverySudo.enable = lib.mkForce false; }")
        self.assertEqual([], [line for line in rules if "killall" in line or "InternetSharing" in line])
        for line in HERMES_SUDO_LINES:
            self.assertIn(line, rules)

    def test_nothing_without_the_service(self):
        self.assertNotIn("InternetSharing", studio(
            "{ enable = lib.mkForce false; netAnchor.recoverySudo.enable = lib.mkForce true; }", SUDOERS))

    def test_visudo_accepts_studios_built_sudoers_text(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sudoers"
            path.write_text(studio("{ }", SUDOERS))
            result = subprocess.run(["/usr/sbin/visudo", "-c", "-f", str(path)], text=True, capture_output=True)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)



SUPERVISOR = f"{AGENTS}.pi-durable-supervisor.serviceConfig"
SUPERVISOR_METRICS = f"{HOME}/.local/state/pi-durable/supervisor/metrics"
SUPERVISOR_ALERTS = {"PiDurableWorkspaceVmDown": "critical", "PiDurableWorkspaceReconcileFailed": "warning",
                     "PiDurableVmSupervisorSilent": "warning", "PiDurableWorkspaceHeld": "warning",
                     "PiDurableWorkspaceUpdatesHaltedWorst": "critical", "PiDurableWorkspaceDiskHigh": "warning",
                     "PiDurableWorkspaceExportFailing": "warning", "PiDurableWorkspaceExportStale": "warning"}
SUPERVISOR_EXPRS = {
    "PiDurableWorkspaceVmDown": "pi_durable_vm_supervisor_vm_up == 0",
    "PiDurableWorkspaceReconcileFailed": "pi_durable_vm_supervisor_reconcile_ok == 0",
    "PiDurableVmSupervisorSilent": "(time() - pi_durable_vm_supervisor_last_reconcile_timestamp_seconds) > 900",
    "PiDurableWorkspaceHeld": "pi_durable_vm_supervisor_updates_halted == 1",
    "PiDurableWorkspaceUpdatesHaltedWorst": "pi_durable_vm_supervisor_updates_halted_worst == 1",
    "PiDurableWorkspaceDiskHigh": "pi_durable_vm_supervisor_disk_used_bytes / (pi_durable_vm_supervisor_disk_budget_bytes > 0) > 0.8",
    "PiDurableWorkspaceExportFailing": "pi_durable_vm_supervisor_last_export_ok == 0",
    "PiDurableWorkspaceExportStale": "(time() - (pi_durable_vm_supervisor_last_export_timestamp_seconds > 0)) > 180000",
}
SUPERVISOR_FOR = {"PiDurableWorkspaceVmDown": "5m", "PiDurableWorkspaceReconcileFailed": "10m", "PiDurableVmSupervisorSilent": "10m",
                  "PiDurableWorkspaceHeld": "5m", "PiDurableWorkspaceUpdatesHaltedWorst": "5m", "PiDurableWorkspaceDiskHigh": "15m",
                  "PiDurableWorkspaceExportFailing": "2h", "PiDurableWorkspaceExportStale": "10m"}
SUPERVISOR_OFF = "{ supervisor.enable = lib.mkForce false; }"


class Supervisor(unittest.TestCase):
    """The workspace supervisor (durable-pi-workspace#443): one agent on the proxies' Node, its metrics scraped."""

    def test_agent_runs_the_contract_command_on_nix_node_with_nix_and_container_on_path(self):
        agent = studio("{ }", SUPERVISOR)
        node = studio("{ }", "builtins.head config.launchd.user.agents.pi-durable-model-proxy.serviceConfig.ProgramArguments")
        self.assertRegex(node, r"^/nix/store/[0-9a-z]{32}-nodejs-slim-24\.[0-9.]+/bin/node$")
        self.assertEqual("org.nixos.pi-durable-supervisor", agent["Label"])
        self.assertEqual(
            [node, f"{DEPLOYMENT}/dist/workspaces/proxies/src/vm-supervisor-main.js", "run", "--config", f"{HOME}/.config/pi-durable/supervisor.json"],
            agent["ProgramArguments"],
        )
        # HOME and PATH only, no secret. PATH: the same Node (load-image.sh's
        # bare `node`), then the full Node 24's bin (`npm`, `npx`) and pnpm for
        # apply's build_commands (`pnpm install --frozen-lockfile` / `npm ci`,
        # `run build`), Determinate Nix, Apple's container, the system tools.
        full = studio("{ }", "pkgs.nodejs_24.outPath")
        self.assertRegex(full, r"^/nix/store/[0-9a-z]{32}-nodejs-24\.[0-9.]+$")
        pnpm = studio("{ }", "pkgs.pnpm.outPath")
        self.assertRegex(pnpm, r"^/nix/store/[0-9a-z]{32}-pnpm-[0-9.]+$")
        self.assertEqual(
            {"HOME": HOME, "PATH": f"{node.removesuffix('/node')}:{full}/bin:{pnpm}/bin:/nix/var/nix/profiles/default/bin:{SYSTEM_PATH}"},
            agent["EnvironmentVariables"],
        )
        self.assertNotIn("homebrew", agent["EnvironmentVariables"]["PATH"])
        # A bare `node` is the slim Node's (the first entry); npm and npx are
        # only in the full Node's bin, whose own node links to the same binary,
        # and pnpm is in pkgs.pnpm's bin.
        entries = agent["EnvironmentVariables"]["PATH"].split(":")
        self.assertEqual(node, entries[0] + "/node")
        if Path(full).exists():
            self.assertEqual(Path(node).resolve(), (Path(full) / "bin" / "node").resolve())
            for tool in ("npm", "npx"):
                self.assertTrue((Path(full) / "bin" / tool).exists(), tool)
                self.assertFalse((Path(node).parent / tool).exists(), tool)
        if Path(pnpm).exists():
            self.assertTrue((Path(pnpm) / "bin" / "pnpm").exists(), "pnpm")
            self.assertFalse((Path(node).parent / "pnpm").exists(), "pnpm")
        self.assertIs(True, agent["RunAtLoad"])
        self.assertIs(True, agent["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-supervisor.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-supervisor.error.log", agent["StandardErrorPath"])
        for key in ("UserName", "WatchPaths", "Sockets", "WorkingDirectory", "ExitTimeOut"):
            self.assertIsNone(agent[key], key)

    def test_loopback_only_so_no_firewall_exception_or_repin_of_its_own(self):
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text + config.system.activationScripts.postActivation.text")
        self.assertNotIn("pi-durable-supervisor", activation)
        self.assertNotIn("supervisor-main", activation)
        # Alone (no gateway listener), the shared Node gets no exception.
        alone = f"{{ modelProxy.enable = lib.mkForce false; githubProxy.enable = lib.mkForce false; {NO_PLANNING} {NO_CAPABILITY_PROXIES} }}"
        s = studio(alone, SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertIn("pi-durable-supervisor", s["agents"])
        self.assertNotIn(NODE_FIREWALL, s["activation"])

    def test_disabled_declares_no_agent_scrape_or_rules(self):
        s = studio(SUPERVISOR_OFF, SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertNotIn("pi-durable-supervisor", s["agents"])
        self.assertNotIn(SUPERVISOR_METRICS, studio(SUPERVISOR_OFF, f"toString {AGENTS}.node-exporter.serviceConfig.ProgramArguments"))
        self.assertFalse(set(SUPERVISOR_ALERTS) & set(studio(SUPERVISOR_OFF, 'map (r: r.alert or "") config.services.monitoring.extraAlertRules')))
        # Nothing else moves: both anchors as with it on.
        self.assertEqual(STUDIO_PF_RULES, studio(SUPERVISOR_OFF, f"builtins.readFile {PF_RULES}"))
        self.assertEqual(PLANNING_PF_RULES, studio(SUPERVISOR_OFF, f"builtins.readFile {PLANNING_PF_RULES_FILE}"))

    def test_its_metrics_directory_is_scraped_and_follows_the_option(self):
        args = studio("{ }", f"{AGENTS}.node-exporter.serviceConfig.ProgramArguments")
        self.assertEqual(1, args.count(f"--collector.textfile.directory={SUPERVISOR_METRICS}"))
        self.assertEqual(SUPERVISOR_METRICS, studio("{ }", "config.services.pi-durable.supervisor.metricsDir"))
        moved = studio('{ supervisor.metricsDir = lib.mkForce "/Users/bryan/sup-metrics"; }', f"{AGENTS}.node-exporter.serviceConfig.ProgramArguments")
        self.assertIn("--collector.textfile.directory=/Users/bryan/sup-metrics", moved)
        self.assertNotIn(f"--collector.textfile.directory={SUPERVISOR_METRICS}", moved)


FOLLOWER_TOOLS = ("pi-durable-verify-commit-signature",)
VERIFY_ARGS = ("--keyid-format=long", "--status-fd=1", "--verify")


@cache
def follower_tool(name, settings="{ }"):
    """Build the follower's command as Studio declares it; its bin path."""
    out = nix("build", "--impure", "--no-link", "--print-out-paths", "--expr", studio_expr(
        settings, f'builtins.head (builtins.filter (p: (p.name or "") == "{name}") config.environment.systemPackages)'))
    return Path(out.strip().splitlines()[-1]) / "bin" / name


class SupervisorFollowerTools(unittest.TestCase):
    """The follower's signature verifier (durable-pi-workspace#443 task 9): linked into the system path with the supervisor."""

    PACKAGES = 'map (p: p.name or "") config.environment.systemPackages'

    def test_linked_into_the_system_path_with_the_supervisor_only(self):
        on = studio("{ }", self.PACKAGES)
        for tool in FOLLOWER_TOOLS:
            self.assertEqual(1, on.count(tool), tool)
            self.assertNotIn(tool, studio(SUPERVISOR_OFF, self.PACKAGES))
        # The agent's own PATH is unchanged: the configuration names the tools by path.
        self.assertNotIn("/run/current-system/sw/bin", studio("{ }", SUPERVISOR)["EnvironmentVariables"]["PATH"])
        # The commit-status command went with the CI (2026-11-17): the auto-deployer reads no status.
        self.assertNotIn("pi-durable-commit-status", on)
        self.assertEqual({"keyring": f"{HOME}/.config/pi-durable/follower-keyring.gpg"},
                         studio("{ }", "config.services.pi-durable.supervisor.follower"))

    def test_refuses_malformed_options(self):
        for settings in ('{ supervisor.follower.keyring = lib.mkForce "relative/keyring.gpg"; }',
                         '{ supervisor.follower.keyring = lib.mkForce "/a b/keyring.gpg"; }'):
            with self.subTest(settings), self.assertRaisesRegex(AssertionError, "is not of type"):
                studio(settings, "config.services.pi-durable.supervisor.follower")


class VerifyCommitSignature(unittest.TestCase):
    """`pi-durable-verify-commit-signature` as git's gpg.program: real gpgv against throwaway keys in a scratch GNUPGHOME."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls.scratch.name).resolve()
        gnupg = studio("{ }", "pkgs.gnupg.outPath")
        cls.gpg, cls.gpgconf = f"{gnupg}/bin/gpg", f"{gnupg}/bin/gpgconf"
        cls.homes = {}
        for who in ("trusted", "other"):
            home = cls.tmp / f"gnupg-{who}"
            home.mkdir(mode=0o700)
            cls.homes[who] = home
            cls.gpg_run(who, "--quick-gen-key", f"{who} <{who}@example.invalid>", "ed25519", "sign", "never")
        cls.keyring = cls.tmp / "keyring.gpg"
        cls.keyring.write_bytes(cls.gpg_run("trusted", "--export", text=False).stdout)
        cls.payload = b"tree 0000\n\npayload\n"
        for who in cls.homes:
            (cls.tmp / f"{who}.sig").write_bytes(cls.gpg_run(who, "--armor", "--detach-sign", input=cls.payload, text=False).stdout)
        cls.wrapper = follower_tool("pi-durable-verify-commit-signature", f'{{ supervisor.follower.keyring = lib.mkForce "{cls.keyring}"; }}')

    @classmethod
    def tearDownClass(cls):
        for home in cls.homes.values():
            subprocess.run([cls.gpgconf, "--homedir", str(home), "--kill", "all"], capture_output=True)
        cls.scratch.cleanup()

    @classmethod
    def gpg_run(cls, who, *args, input=None, text=True):
        result = subprocess.run([cls.gpg, "--homedir", str(cls.homes[who]), "--batch", "--pinentry-mode", "loopback",
                                 "--passphrase", "", *args], input=input, capture_output=True, text=text, timeout=120)
        assert result.returncode == 0, result.stderr
        return result

    def verify(self, *args, payload=None, wrapper=None):
        home, temp = self.tmp / "caller-home", self.tmp / "caller-tmp"
        for d in (home, temp):
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir()
        result = subprocess.run([str(wrapper or self.wrapper), *args], input=self.payload if payload is None else payload,
                                env={"HOME": str(home), "TMPDIR": str(temp), "PATH": "/usr/bin:/bin"}, capture_output=True, timeout=60)
        # Never ~/.gnupg, and its private GNUPGHOME (with anything an agent would leave) is gone.
        self.assertEqual([], os.listdir(home))
        self.assertEqual([], os.listdir(temp))
        return result

    def test_a_good_signature_by_the_keyring_key_passes(self):
        result = self.verify(*VERIFY_ARGS, str(self.tmp / "trusted.sig"), "-")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn(b"[GNUPG:] GOODSIG ", result.stdout)
        self.assertIn(b"[GNUPG:] VALIDSIG ", result.stdout)

    def test_a_changed_payload_or_another_key_fails(self):
        changed = self.verify(*VERIFY_ARGS, str(self.tmp / "trusted.sig"), "-", payload=self.payload + b"x")
        self.assertNotEqual(0, changed.returncode)
        self.assertIn(b"[GNUPG:] BADSIG ", changed.stdout)
        self.assertNotIn(b"GOODSIG", changed.stdout)
        other = self.verify(*VERIFY_ARGS, str(self.tmp / "other.sig"), "-")
        self.assertNotEqual(0, other.returncode)
        self.assertNotIn(b"GOODSIG", other.stdout)
        self.assertNotIn(b"VALIDSIG", other.stdout)

    def test_refuses_any_other_invocation(self):
        sig = str(self.tmp / "trusted.sig")
        refused = [(), (*VERIFY_ARGS, sig), (*VERIFY_ARGS, sig, "-", "-"), ("--status-fd=1", "--keyid-format=long", "--verify", sig, "-"),
                   ("--keyid-format=short", "--status-fd=1", "--verify", sig, "-"), ("--keyid-format=long", "--status-fd=2", "--verify", sig, "-"),
                   ("--keyid-format=long", "--status-fd=1", "-bsau", sig, "-"), (*VERIFY_ARGS, "", "-"), (*VERIFY_ARGS, "--keyring=/x", "-"),
                   (*VERIFY_ARGS, sig, sig), ("--version",)]
        for args in refused:
            with self.subTest(args):
                result = self.verify(*args)
                self.assertEqual(2, result.returncode)
                self.assertEqual(b"", result.stdout)

    def test_a_missing_or_unreadable_keyring_fails_closed_with_one_line(self):
        missing = follower_tool("pi-durable-verify-commit-signature", f'{{ supervisor.follower.keyring = lib.mkForce "{self.tmp}/absent.gpg"; }}')
        unreadable = self.tmp / "unreadable.gpg"
        unreadable.write_bytes(self.keyring.read_bytes())
        unreadable.chmod(0)
        locked = follower_tool("pi-durable-verify-commit-signature", f'{{ supervisor.follower.keyring = lib.mkForce "{unreadable}"; }}')
        for wrapper in (missing, locked):
            with self.subTest(str(wrapper)):
                result = self.verify(*VERIFY_ARGS, str(self.tmp / "trusted.sig"), "-", wrapper=wrapper)
                self.assertNotEqual(0, result.returncode)
                self.assertEqual(b"", result.stdout)
                self.assertEqual(1, len(result.stderr.decode().splitlines()), result.stderr)

    def test_git_verify_commit_accepts_it_as_gpg_program(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        git = ["/usr/bin/git", "-C", str(repo), "-c", "user.name=trusted", "-c", "user.email=trusted@example.invalid"]
        env = {"HOME": str(self.tmp / "caller-home"), "PATH": "/usr/bin:/bin", "GNUPGHOME": str(self.homes["trusted"])}
        (self.tmp / "caller-home").mkdir(exist_ok=True)
        subprocess.run([*git, "init", "-q"], env=env, check=True)
        signer = self.tmp / "sign.sh"
        signer.write_text(f'#!/bin/sh\nexec {self.gpg} --batch --pinentry-mode loopback --passphrase "" "$@"\n')
        signer.chmod(0o755)
        subprocess.run([*git, "-c", f"gpg.program={signer}", "commit", "-q", "-S", "--allow-empty", "-m", "signed"], env=env, check=True)
        env.pop("GNUPGHOME")
        result = subprocess.run([*git, "-c", f"gpg.program={self.wrapper}", "verify-commit", "--raw", "HEAD"], env=env, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("[GNUPG:] GOODSIG ", result.stderr)


GIB = 1024 ** 3
EXPORT_METRICS = ("pi_durable_vm_supervisor_last_export_ok", "pi_durable_vm_supervisor_last_export_timestamp_seconds")


class SupervisorAlerts(unittest.TestCase):
    """The supervisor's alerts, through Studio's own promtool, on series shaped like its metrics file."""

    TARGET = {"instance": "localhost:9100", "job": "node_exporter"}
    VM = "pi-sampler-service"

    def series(self, name, values, vm=False):
        labels = {**self.TARGET, "workspace": "sampler", **({"vm": self.VM} if vm else {})}
        return {"series": name + "{" + ",".join(f'{k}="{v}"' for k, v in labels.items()) + "}", "values": values}

    def healthy(self, minutes=120):
        # A reconcile stamps every 5 minutes; the stamp tracks time() in steps.
        # Updates not halted, half the disk budget used, and an export that succeeded at
        # the start (a day's exports would move it on; it never goes stale here).
        stamps = " ".join(str(60 * (m - m % 5)) for m in range(minutes))
        return [self.series("pi_durable_vm_supervisor_vm_up", f"1x{minutes}", vm=True),
                self.series("pi_durable_vm_supervisor_reconcile_ok", f"1x{minutes}"),
                self.series("pi_durable_vm_supervisor_last_reconcile_timestamp_seconds", stamps),
                self.series("pi_durable_vm_supervisor_updates_halted", f"0x{minutes}"),
                self.series("pi_durable_vm_supervisor_updates_halted_worst", f"0x{minutes}"),
                self.series("pi_durable_vm_supervisor_disk_used_bytes", f"{GIB}x{minutes}"),
                self.series("pi_durable_vm_supervisor_disk_budget_bytes", f"{2 * GIB}x{minutes}"),
                self.series("pi_durable_vm_supervisor_last_export_ok", f"1x{minutes}"),
                self.series("pi_durable_vm_supervisor_last_export_timestamp_seconds", f"60x{minutes}")]

    def replaced(self, name, values):
        return [x for x in self.healthy() if not x["series"].startswith(name + "{")] + [self.series(name, values, vm=name.endswith("vm_up"))]

    def firing(self, alert, value, labels=None, vm=False, shown=None):
        # `shown`: how a `{{ $value | <humanize> }}` renders, for a rule that formats its value.
        _, _, by_name = NetAnchorAlerts.rules()
        def fill(text):
            text = re.sub(r"\{\{ \$value \| \w+ \}\}", lambda _: shown, text) if shown is not None else text
            return text.replace("{{ $labels.workspace }}", "sampler").replace("{{ $labels.vm }}", self.VM).replace("{{ $value }}", value)
        own = {"workspace": "sampler", **({"vm": self.VM} if vm else {})}
        return [{"exp_labels": {**(self.TARGET if labels is None else labels), **({} if labels == {} else own), "severity": SUPERVISOR_ALERTS[alert]},
                 "exp_annotations": {k: fill(v) for k, v in by_name[alert]["annotations"].items()}}]

    def promtool_test(self, inputs, alert, *expectations):
        promtool, rule_file, _ = NetAnchorAlerts.rules()
        spec = {"rule_files": [rule_file], "evaluation_interval": "1m", "tests": [{
            "interval": "1m", "input_series": inputs, "alert_rule_test": [
                {"eval_time": t, "alertname": alert, "exp_alerts": exp} for t, exp in expectations]}]}
        with tempfile.TemporaryDirectory() as tmp:
            spec_file = Path(tmp) / "t.json"
            spec_file.write_text(json.dumps(spec))
            result = subprocess.run([promtool, "test", "rules", str(spec_file)], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_rules_are_generated_as_intended_and_worded_for_a_person(self):
        promtool, rule_file, by_name = NetAnchorAlerts.rules()
        result = subprocess.run([promtool, "check", "rules", rule_file], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        for alert, severity in SUPERVISOR_ALERTS.items():
            with self.subTest(alert):
                rule = by_name[alert]
                self.assertEqual(SUPERVISOR_EXPRS[alert], rule["expr"])
                self.assertEqual(SUPERVISOR_FOR[alert], rule["for"])
                self.assertEqual({"severity": severity}, rule["labels"])
                text = rule["annotations"]["summary"] + rule["annotations"]["description"]
                self.assertIn("{{ $labels.workspace }}", text)
                self.assertIn("OPERATIONS.md §11", text)
                self.assertIn("vm-supervisor-main.js status", text)
        self.assertIn("{{ $labels.vm }}", by_name["PiDurableWorkspaceVmDown"]["annotations"]["summary"])
        # Since durable-pi-workspace#568 the next commit that passes its post-deploy check ends the halt by itself,
        # and `release` still does: the text names both ways out, never fixing the cause as the only one.
        held = by_name["PiDurableWorkspaceHeld"]["annotations"]["description"]
        self.assertIn("vm-supervisor-main.js release {{ $labels.workspace }}", held)
        self.assertIn("next commit on main", held)
        self.assertIn("never applied again", held)
        self.assertNotIn("fix the cause, then release", held)
        self.assertIn("release", by_name["PiDurableWorkspaceUpdatesHaltedWorst"]["annotations"]["description"])
        self.assertIn("{{ $value", by_name["PiDurableWorkspaceDiskHigh"]["annotations"]["summary"])
        # Every rule reading the supervisor's metrics is one of these.
        names = [r["alert"] for g in json.loads(Path(rule_file).read_text())["groups"] for r in g["rules"]
                 if "pi_durable_vm_supervisor_" in r["expr"]]
        self.assertEqual(sorted(SUPERVISOR_ALERTS), sorted(names))

    def test_a_metrics_file_shaped_like_the_supervisors_passes_promtool(self):
        # metricsText (durable-pi-workspace packages/foundation/src/supervisor/supervisor.ts, e2a1b22).
        text = "\n".join([
            "# HELP pi_durable_vm_supervisor_vm_up 1 while the VM's page socket answered its last /metrics health check, else 0.",
            "# TYPE pi_durable_vm_supervisor_vm_up gauge",
            'pi_durable_vm_supervisor_vm_up{workspace="sampler",vm="pi-sampler-service"} 1',
            "# HELP pi_durable_vm_supervisor_vm_restarts_total Restarts of the VM by this VM supervisor process (failed health, found not running or absent).",
            "# TYPE pi_durable_vm_supervisor_vm_restarts_total counter",
            'pi_durable_vm_supervisor_vm_restarts_total{workspace="sampler",vm="pi-sampler-service"} 0',
            "# HELP pi_durable_vm_supervisor_reconcile_ok 1 when the last reconcile read the definition and brought every VM to it, else 0.",
            "# TYPE pi_durable_vm_supervisor_reconcile_ok gauge",
            'pi_durable_vm_supervisor_reconcile_ok{workspace="sampler"} 1',
            "# HELP pi_durable_vm_supervisor_last_reconcile_timestamp_seconds When the last complete reconcile ended (0: none yet).",
            "# TYPE pi_durable_vm_supervisor_last_reconcile_timestamp_seconds gauge",
            'pi_durable_vm_supervisor_last_reconcile_timestamp_seconds{workspace="sampler"} 1762900000',
        ]) + "\n"
        result = subprocess.run([NetAnchorAlerts.rules()[0], "check", "metrics"], input=text, text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_healthy_raises_nothing(self):
        for alert in SUPERVISOR_ALERTS:
            self.promtool_test(self.healthy(), alert, ("110m", []))

    def test_a_vm_down_is_critical_after_5_minutes(self):
        inputs = self.replaced("pi_durable_vm_supervisor_vm_up", "1x10 0x30 1x79")
        self.promtool_test(inputs, "PiDurableWorkspaceVmDown",
                           ("14m", []),
                           ("16m", self.firing("PiDurableWorkspaceVmDown", "0", vm=True)),
                           ("45m", []))

    def test_a_failed_reconcile_warns_only_when_it_stays_failed(self):
        # One failed reconcile the next fixes: nothing.
        self.promtool_test(self.replaced("pi_durable_vm_supervisor_reconcile_ok", "1x10 0x5 1x104"),
                           "PiDurableWorkspaceReconcileFailed", ("16m", []), ("30m", []))
        inputs = self.replaced("pi_durable_vm_supervisor_reconcile_ok", "1x10 0x40 1x69")
        self.promtool_test(inputs, "PiDurableWorkspaceReconcileFailed",
                           ("19m", []),
                           ("21m", self.firing("PiDurableWorkspaceReconcileFailed", "0")),
                           ("55m", []))

    def test_a_supervisor_that_stops_reconciling_warns(self):
        # The stamp stops at 10m (600 s): stale past 25m (> 900 s), firing 10 minutes later.
        stamps = " ".join(str(60 * (m - m % 5)) if m <= 10 else "600" for m in range(120))
        inputs = self.replaced("pi_durable_vm_supervisor_last_reconcile_timestamp_seconds", stamps)
        self.promtool_test(inputs, "PiDurableVmSupervisorSilent",
                           ("30m", []),
                           ("36m", self.firing("PiDurableVmSupervisorSilent", "1560")))

    def test_halted_updates_warn_and_the_worst_state_is_critical(self):
        halted = self.replaced("pi_durable_vm_supervisor_updates_halted", "0x10 1x40 0x69")
        self.promtool_test(halted, "PiDurableWorkspaceHeld",
                           ("14m", []),
                           ("16m", self.firing("PiDurableWorkspaceHeld", "1")),
                           ("55m", []))
        self.promtool_test(halted, "PiDurableWorkspaceUpdatesHaltedWorst", ("16m", []), ("40m", []))
        worst = [x for x in halted if not x["series"].startswith("pi_durable_vm_supervisor_updates_halted_worst{")] + [
            self.series("pi_durable_vm_supervisor_updates_halted_worst", "0x10 1x40 0x69")]
        self.promtool_test(worst, "PiDurableWorkspaceUpdatesHaltedWorst",
                           ("14m", []),
                           ("16m", self.firing("PiDurableWorkspaceUpdatesHaltedWorst", "1")),
                           ("55m", []))

    def test_disk_over_80_percent_of_the_budget_warns(self):
        # 1.75 of 2 GiB: 87.5%.
        inputs = self.replaced("pi_durable_vm_supervisor_disk_used_bytes", f"{GIB}x10 {7 * GIB // 4}x40 {GIB}x69")
        self.promtool_test(inputs, "PiDurableWorkspaceDiskHigh",
                           ("24m", []),
                           ("26m", self.firing("PiDurableWorkspaceDiskHigh", "0.875", shown="87.5%")),
                           ("55m", []))
        # Exactly 80% is not over it.
        self.promtool_test(self.replaced("pi_durable_vm_supervisor_disk_used_bytes", f"{8 * GIB // 5}x119"),
                           "PiDurableWorkspaceDiskHigh", ("60m", []))

    def test_disk_unmeasured_or_without_a_budget_raises_nothing(self):
        # -1: not measured. A budget of 0: no definition read yet.
        self.promtool_test(self.replaced("pi_durable_vm_supervisor_disk_used_bytes", "-1x119"), "PiDurableWorkspaceDiskHigh", ("60m", []))
        self.promtool_test(self.replaced("pi_durable_vm_supervisor_disk_budget_bytes", "0x119"), "PiDurableWorkspaceDiskHigh", ("60m", []))

    def test_a_failing_export_warns_after_two_hours(self):
        # One failure the hourly retry fixes: nothing.
        self.promtool_test(self.replaced("pi_durable_vm_supervisor_last_export_ok", "1x10 0x60 1x49"),
                           "PiDurableWorkspaceExportFailing", ("69m", []), ("100m", []))
        inputs = self.replaced("pi_durable_vm_supervisor_last_export_ok", "1x10 0x200")
        self.promtool_test(inputs, "PiDurableWorkspaceExportFailing",
                           ("129m", []),
                           ("131m", self.firing("PiDurableWorkspaceExportFailing", "0")))
        # None yet (-1) is not a failure.
        self.promtool_test(self.replaced("pi_durable_vm_supervisor_last_export_ok", "-1x200"),
                           "PiDurableWorkspaceExportFailing", ("190m", []))

    def test_an_export_over_50_hours_old_warns_only_once_there_has_been_one(self):
        # The last success at 60 s; 50 hours (180000 s) later it is stale, firing 10 minutes after.
        inputs = self.replaced("pi_durable_vm_supervisor_last_export_timestamp_seconds", "60x3100")
        self.promtool_test(inputs, "PiDurableWorkspaceExportStale",
                           ("3000m", []),
                           ("3012m", self.firing("PiDurableWorkspaceExportStale", "180660", shown="2d 2h 11m 0s")))
        # 0: none yet. However long, nothing (no export a day after the VM came up is not alerted).
        self.promtool_test(self.replaced("pi_durable_vm_supervisor_last_export_timestamp_seconds", "0x3100"),
                           "PiDurableWorkspaceExportStale", ("3050m", []))

    def test_a_workspace_without_an_export_raises_no_export_alert(self):
        # A definition with no `export` writes none of the export metrics.
        inputs = [x for x in self.healthy(3100) if not x["series"].startswith(EXPORT_METRICS)]
        for alert in ("PiDurableWorkspaceExportFailing", "PiDurableWorkspaceExportStale"):
            self.promtool_test(inputs, alert, ("200m", []), ("3050m", []))

    def test_no_file_yet_raises_nothing(self):
        # Between update-system and supervisor.json there is no file: expected, not an alert.
        inputs = [x for x in self.healthy() if "pi_durable_vm_supervisor_" not in x["series"]]
        for alert in SUPERVISOR_ALERTS:
            self.promtool_test(inputs + [{"series": "up{job=\"node_exporter\"}", "values": "1x60"}], alert, ("50m", []))


class PlanningModelProxy(unittest.TestCase):
    """`planning.modelProxy`: the planning service network reaches the model proxy's port on its gateway."""

    OFF = "{ planning.modelProxy = lib.mkForce false; }"

    def test_studio_passes_it_after_the_forge_broker_and_before_the_relay_port(self):
        self.assertIs(True, studio("{ }", "config.services.pi-durable.planning.modelProxy"))
        lines = studio("{ }", f"builtins.readFile {PLANNING_PF_RULES_FILE}").splitlines(True)
        self.assertEqual(PLANNING_MODEL_PROXY_PF_RULE, lines[2])
        self.assertEqual(WORKSPACE_RELAY_PF_RULE, lines[3])
        # The sandbox anchor is unchanged by it.
        self.assertEqual(STUDIO_PF_RULES, studio("{ }", f"builtins.readFile {PF_RULES}"))

    def test_off_leaves_the_planning_anchor_as_before(self):
        s = studio(self.OFF, SUMMARY)
        self.assertEqual([], s["failed"])
        rules = studio(self.OFF, f"builtins.readFile {PLANNING_PF_RULES_FILE}")
        self.assertEqual(PLANNING_PF_RULES.replace(PLANNING_MODEL_PROXY_PF_RULE, ""), rules)
        self.assertNotIn("8892", rules)
        self.assertEqual(STUDIO_PF_RULES, studio(self.OFF, f"builtins.readFile {PF_RULES}"))
        self.assertFalse(studio("{ }", "(builtins.getFlake \"path:" + str(REPO) + "\").darwinConfigurations.studio.options.services.pi-durable.planning.modelProxy.default"))

    def test_on_adds_exactly_the_model_proxys_port(self):
        on, off = (studio(s, f"builtins.readFile {PLANNING_PF_RULES_FILE}").splitlines(True) for s in ("{ }", self.OFF))
        added = [line for line in on if line not in off]
        self.assertEqual([PLANNING_MODEL_PROXY_PF_RULE], added)
        self.assertEqual(len(off) + 1, len(on))
        moved = studio("{ modelProxy.port = lib.mkForce 9892; }", f"builtins.readFile {PLANNING_PF_RULES_FILE}")
        self.assertEqual(PLANNING_PF_RULES.replace("port 8892 ", "port 9892 "), moved)

    def test_this_macs_pfctl_parses_it(self):
        rules = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr("{ }", f'pkgs.writeText "pi-durable-planning.pf" (builtins.readFile {PLANNING_PF_RULES_FILE})'),
        ).strip().splitlines()[-1]
        parsed = subprocess.run(["/sbin/pfctl", "-nvf", rules], text=True, capture_output=True)
        self.assertEqual(0, parsed.returncode, parsed.stderr)
        self.assertIn("pass in quick inet proto tcp from 192.168.129.0/24 to 192.168.129.1 port = 8892 flags S/SA keep state", parsed.stdout.splitlines())

    def test_refuses_without_the_model_proxy_or_planning(self):
        message = "services.pi-durable.planning.modelProxy requires services.pi-durable.modelProxy.enable and planning.enable"
        accepted, no_proxy, no_planning, off_without = failures(
            "{ }",
            "{ modelProxy.enable = lib.mkForce false; }",
            f"{{ {NO_PLANNING.replace('planning.modelProxy = lib.mkForce false;', '')} }}",
            f"{{ modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; {NO_SGG_NETWORKS} {NO_SECOND_BRAIN_NETWORKS} }}",
        )
        self.assertEqual([], accepted)
        self.assertEqual([], off_without)
        for failed in (no_proxy, no_planning):
            self.assertTrue(any(m.startswith(message) for m in failed), failed)

    def test_the_proxys_node_firewall_exception_is_unchanged(self):
        node = studio("{ }", "builtins.head config.launchd.user.agents.pi-durable-model-proxy.serviceConfig.ProgramArguments")
        for settings in ("{ }", self.OFF):
            with self.subTest(settings):
                activation = studio(settings, "config.system.activationScripts.extraActivation.text")
                self.assertEqual(1, activation.count(f"socketfilterfw --add {node} "))
                self.assertEqual(1, activation.count(NODE_FIREWALL))


def without_repin(activation, agent):
    """The activation script with `agent` gone from base/homebrew.nix's re-pin list, wherever it stands in it."""
    return re.sub(rf"^(for brew_agent in.*?) {re.escape(agent)}(?=[ ;])(.*; do)$", r"\1\2", activation, flags=re.M)


class WithoutRepin(unittest.TestCase):
    def test_drops_the_agent_first_in_the_middle_and_last_and_nothing_else(self):
        for before, after in (
            ("gone a b", "a b"),
            ("a gone b", "a b"),
            ("a b gone", "a b"),
            ("gone-too a-gone gone", "gone-too a-gone"),
            ("gone-too a-gone", "gone-too a-gone"),
        ):
            with self.subTest(before):
                script = "echo a gone b\nfor brew_agent in {}; do\n  echo gone\ndone\n"
                self.assertEqual(script.format(after), without_repin(script.format(before), "gone"))


class SamplerHostAgent(unittest.TestCase):
    """`sampler.hostAgent = false` removes the host sampler's agent alone (durable-pi-workspace#443 cut-over)."""

    OFF = "{ sampler.hostAgent = lib.mkForce false; }"
    ON = "{ sampler.hostAgent = lib.mkForce true; }"
    PROBES = "builtins.attrNames config.services.monitoring.blackbox.contentProbes"
    JOBS = "map (j: j.job_name) config.services.monitoring.extraScrapeConfigs"
    RULES = 'map (r: r.alert or "") config.services.monitoring.extraAlertRules'
    GO_RULES = {"OpenCodeGoAllowanceHigh", "OpenCodeGoAllowanceCritical", "OpenCodeGoUsageUnreadable"}

    def test_studio_runs_without_the_host_agent_since_the_cut_over(self):
        self.assertIs(False, studio("{ }", "config.services.pi-durable.sampler.hostAgent"))
        self.assertNotIn("pi-durable-sampler", studio("{ }", SUMMARY)["agents"])
        # Studio as committed is the off case exactly.
        self.assertEqual(studio(self.OFF, SUMMARY), studio("{ }", SUMMARY))

    def test_on_brings_the_agent_back(self):
        self.assertIn("pi-durable-sampler", studio(self.ON, SUMMARY)["agents"])

    def test_off_removes_the_agent_and_keeps_route_probe_scrape_and_rules(self):
        on, off = studio(self.ON, SUMMARY), studio(self.OFF, SUMMARY)
        self.assertEqual([], off["failed"])
        self.assertNotIn("pi-durable-sampler", off["agents"])
        self.assertEqual(sorted(set(on["agents"]) - {"pi-durable-sampler"}), sorted(off["agents"]))
        # Activation: identical but for base/homebrew.nix's re-pin list, which
        # loses the Homebrew-node agent that is gone.
        extra = "config.system.activationScripts.extraActivation.text"
        self.assertEqual(studio(self.ON, extra), studio(self.OFF, extra))
        self.assertEqual(without_repin(on["activation"], "pi-durable-sampler"), off["activation"])
        self.assertNotIn("pi-durable-sampler", off["activation"])
        self.assertIn("8791 http://127.0.0.1:8791", off["activation"])
        probes = studio(self.OFF, f"config.services.monitoring.blackbox.contentProbes.\"Claude usage\"")
        self.assertEqual({"url": "http://127.0.0.1:8791/metrics", "bodyMatches": "(?m)^pi_durable_sampler_readings_total", "timeout": "5s"}, probes)
        self.assertEqual(studio(self.ON, self.PROBES), studio(self.OFF, self.PROBES))
        self.assertIn("pi-durable-sampler", studio(self.OFF, self.JOBS))
        self.assertEqual(studio(self.ON, self.JOBS), studio(self.OFF, self.JOBS))
        self.assertTrue(self.GO_RULES <= set(studio(self.OFF, self.RULES)))
        self.assertEqual(studio(self.ON, self.RULES), studio(self.OFF, self.RULES))
        # Sampler's deprecated HTML UI tile is retired in favor of `studio-rex` (durable-pi-workspace#642).
        link = 'map (l: l.title) config.services.dashy.piDurableLinks'
        self.assertNotIn("Claude usage", studio(self.OFF, link))
        self.assertEqual(studio(self.ON, link), studio(self.OFF, link))

    def test_sampler_disabled_still_declares_nothing(self):
        settings = "{ sampler.enable = lib.mkForce false; sampler.hostAgent = lib.mkForce true; }"
        s = studio(settings, SUMMARY)
        self.assertNotIn("pi-durable-sampler", s["agents"])
        self.assertNotIn("http://127.0.0.1:8791", s["activation"])
        self.assertNotIn("Claude usage", studio(settings, self.PROBES))


class HostAgent(unittest.TestCase):
    """`hostAgent = false` removes the host SGG service's agent (durable-pi-workspace#555 cut-over, step 4).

    The page's route, its probe and Studio Home's link stay for the VM supervisor's port forwarder on 8790; the
    sandbox network's anchor stops passing the model proxy (8892) and the push listener (8893), which keep serving
    SGG's VMs through SGG's service and sandbox anchors.
    """

    OFF = "{ hostAgent = lib.mkForce false; }"
    ON = f"{{ {HOST_AGENT} }}"
    PROBE = 'config.services.monitoring.blackbox.contentProbes."SGG pre-review"'
    LINKS = "map (l: { inherit (l) title url; }) config.services.dashy.piDurableLinks"
    HOST_PROXIES = ("pi-durable-model-proxy", "pi-durable-github-proxy", "pi-durable-forge-broker", "pi-durable-supervisor",
                    "pi-durable-search-proxy", "pi-durable-reminders-proxy", "pi-durable-calendar-proxy",
                    "pi-durable-proxy", "pi-durable-replay-proxy", "pi-durable-sgg-sandbox-proxy",
                    "pi-durable-sgg-sandbox-replay-proxy", "pi-durable-second-brain-sandbox-proxy",
                    "pi-durable-net-anchor-pi-durable-sgg", "pi-durable-net-anchor-pi-durable-second-brain-service",
                    "pi-durable-net-anchor-pi-durable-second-brain-sandbox")

    def test_studio_runs_without_the_host_agent_since_the_cut_over(self):
        self.assertIs(False, studio("{ }", "config.services.pi-durable.hostAgent"))
        self.assertNotIn("pi-durable-sgg", studio("{ }", SUMMARY)["agents"])
        # Studio as committed is the off case exactly.
        self.assertEqual(studio(self.OFF, SUMMARY), studio("{ }", SUMMARY))
        self.assertTrue(studio("{ }", '(builtins.getFlake "path:' + str(REPO) + '").darwinConfigurations.studio.options.services.pi-durable.hostAgent.default'))

    def test_on_brings_the_agent_and_both_pf_ports_back(self):
        s = studio(self.ON, SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertIn("pi-durable-sgg", s["agents"])
        self.assertEqual(HOST_SGG_PF_RULES, studio(self.ON, f"builtins.readFile {PF_RULES}"))

    def test_off_removes_the_agent_alone(self):
        on, off = studio(self.ON, SUMMARY), studio(self.OFF, SUMMARY)
        self.assertEqual([], off["failed"])
        self.assertEqual(sorted(set(on["agents"]) - {"pi-durable-sgg"}), sorted(off["agents"]))
        for agent in self.HOST_PROXIES:
            self.assertIn(agent, off["agents"])
        self.assertEqual(on["system"], off["system"])
        # Activation: base/homebrew.nix's re-pin list loses the Homebrew-node agent that is gone, and the sandbox
        # anchor's rules file is another store path; nothing else changes.
        repin = lambda a: re.search(r"^for brew_agent in (.*); do$", a, re.M).group(1).split()
        self.assertIn("pi-durable-sgg", repin(on["activation"]))
        self.assertEqual([a for a in repin(on["activation"]) if a != "pi-durable-sgg"], repin(off["activation"]))
        rules = lambda settings: studio(settings, f"{PF_RULES}")
        self.assertEqual(
            without_repin(on["activation"], "pi-durable-sgg").replace(rules(self.ON), rules(self.OFF)),
            off["activation"],
        )
        # The host proxies' agents are byte-identical.
        for agent in self.HOST_PROXIES:
            expr = f"config.launchd.user.agents.{agent}.serviceConfig"
            self.assertEqual(studio(self.ON, expr), studio(self.OFF, expr))

    def test_off_keeps_the_route_and_the_probe_on_8790_without_retired_web_tile(self):
        off = studio(self.OFF, SUMMARY)
        self.assertIn("8790 http://127.0.0.1:8790", off["activation"])
        self.assertEqual(1, off["activation"].count("# === pi-durable standing page via Tailscale Serve ==="))
        self.assertEqual({"url": "http://127.0.0.1:8790/metrics", "bodyMatches": "(?m)^sgg_pr_polling_cycles_total", "timeout": "5s"},
                         studio(self.OFF, self.PROBE))
        self.assertEqual(studio(self.ON, self.PROBE), studio(self.OFF, self.PROBE))
        # SGG's deprecated web UI tile is retired in favor of Rex (durable-pi-workspace#632).
        self.assertNotIn("SGG pre-review", [link["title"] for link in studio(self.OFF, self.LINKS)])
        self.assertEqual(studio(self.ON, self.LINKS), studio(self.OFF, self.LINKS))

    def test_off_takes_the_model_proxy_and_push_listener_out_of_the_sandbox_anchor_alone(self):
        rules = studio(self.OFF, f"builtins.readFile {PF_RULES}")
        self.assertEqual(HOST_SGG_PF_RULES.replace(MODEL_PROXY_PF_RULE, "").replace(WRITE_PROXY_PF_RULE, ""), rules)
        self.assertEqual(STUDIO_PF_RULES, rules)
        self.assertNotIn("port 8892 ", rules)
        self.assertNotIn("port 8893 ", rules)
        for port in (8888, 8889, 8894):
            self.assertIn(f"to 192.168.128.1 port {port} flags S/SA keep state\n", rules)
        # SGG's service and sandbox anchors keep them, and every other anchor is as with it on.
        service = studio(self.OFF, f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}")
        sandbox = studio(self.OFF, f"builtins.readFile {SGG_SANDBOX_PF_RULES_FILE}")
        self.assertEqual(SGG_SERVICE_PF_RULES, service)
        self.assertIn("to 192.168.131.1 port 8892 flags S/SA keep state\n", service)
        self.assertEqual(SGG_SANDBOX_PF_RULES, sandbox)
        self.assertIn("to 192.168.132.1 port 8893 flags S/SA keep state\n", sandbox)
        for rules_file in (SGG_SERVICE_PF_RULES_FILE, SGG_SANDBOX_PF_RULES_FILE, PLANNING_PF_RULES_FILE, PLANNING_SANDBOX_PF_RULES_FILE,
                           SECOND_BRAIN_SERVICE_PF_RULES_FILE, SECOND_BRAIN_SANDBOX_PF_RULES_FILE):
            self.assertEqual(studio(self.ON, f"builtins.readFile {rules_file}"), studio(self.OFF, f"builtins.readFile {rules_file}"))

    def test_off_keeps_the_proxies_assertions_and_refusals(self):
        # The model proxy and write proxy still listen on 192.168.128.1, so their ports stay refused for the
        # replay proxy, the forge broker and the planning relay ports.
        accepted, replay, broker, relay = failures(
            self.OFF,
            "{ hostAgent = lib.mkForce false; replayProxy.port = lib.mkForce 8893; }",
            "{ hostAgent = lib.mkForce false; forgeBroker.port = lib.mkForce 8892; }",
            "{ hostAgent = lib.mkForce false; planning.workspaceRelayPorts = lib.mkForce [ 8896 8893 ]; }",
        )
        self.assertEqual([], accepted)
        self.assertTrue(any("replayProxy.port must differ" in m for m in replay), replay)
        self.assertTrue(any("forgeBroker.port must differ" in m for m in broker), broker)
        self.assertTrue(any("workspaceRelayPorts must never be passed" in m for m in relay), relay)

    def test_this_macs_pfctl_parses_the_cut_over_anchor(self):
        rules = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr(self.OFF, f'pkgs.writeText "pi-durable-sgg.pf" (builtins.readFile {PF_RULES})'),
        ).strip().splitlines()[-1]
        parsed = subprocess.run(["/sbin/pfctl", "-nvf", rules], text=True, capture_output=True)
        self.assertEqual(0, parsed.returncode, parsed.stderr)
        passes = [line for line in parsed.stdout.splitlines() if line.startswith("pass ")]
        self.assertEqual(
            [f"pass in quick inet proto tcp from 192.168.128.0/24 to 192.168.128.1 port = {p} flags S/SA keep state" for p in (8888, 8889, 8894)],
            passes,
        )

    def test_disabled_service_still_declares_nothing(self):
        s = studio(f"{{ {HOST_AGENT} }}", SUMMARY)
        disabled = studio(ENABLED.replace("enable = lib.mkForce true; hostAgent", "enable = lib.mkForce false; hostAgent", 1), SUMMARY)
        self.assertIn("pi-durable-sgg", s["agents"])
        self.assertNotIn("pi-durable-sgg", disabled["agents"])
        self.assertNotIn("SGG pre-review", studio(ENABLED.replace("enable = lib.mkForce true; hostAgent", "enable = lib.mkForce false; hostAgent", 1),
                                                   "builtins.attrNames config.services.monitoring.blackbox.contentProbes"))


REMINDERS_FIREWALL = "# === pi-durable Reminders proxy firewall ==="
CALENDAR_FIREWALL = "# === pi-durable Calendar proxy firewall ==="
BAD_PATHS = (
    '""', '"/"', '"reminders-proxy"', '"./reminders-proxy"', '"relative/path.json"',
    '"~/.local/bin/reminders-proxy"', '"/Users/bryan/.local/bin/reminders-proxy/"',
    '"/Users/bryan/.local/bin//reminders-proxy"', '"/Users/bryan/.local/bin/../bin/reminders-proxy"',
    '"/Users/bryan/.local/bin/./reminders-proxy"', '"/Users/bryan/my bin/reminders-proxy"',
    r'"/Users/bryan/.local/bin/reminders-proxy\n--unblock /bin/sh"',
    '"/Users/bryan/.local/bin/reminders-proxy;id"', '"/Users/bryan/.local/bin/$(id)"',
    '"/Users/bryan/.local/bin/`id`"', '"/Users/bryan/.local/bin/a|b"',
    '"/Users/bryan/.local/bin/a&b"', '"/Users/bryan/.local/bin/a\'b"',
    r'"/Users/bryan/.local/bin/a\"b"', '"/Users/bryan/.local/bin/a*b"',
)


class CapabilityProxies(unittest.TestCase):
    """Search (8901), Mail (8902), Reminders (8903) and Calendar (8904) host proxies."""

    def test_commissioned_on_studio_and_off_by_default_in_module(self):
        s = studio("{ }", SUMMARY)
        self.assertEqual([], s["failed"])
        off_settings = f"{{ {NO_CAPABILITY_PROXIES} {NO_SGG_CAPABILITIES} {NO_SECOND_BRAIN_CAPABILITIES} }}"
        s_off = studio(off_settings, SUMMARY)
        self.assertEqual([], s_off["failed"])
        on_settings = f"{{ {ALL_CAPABILITY_PROXIES} }}"
        s_on = studio(on_settings, SUMMARY)
        self.assertEqual([], s_on["failed"])
        for opt, agent, studio_enabled in (
            ("searchProxy", "pi-durable-search-proxy", True),
            ("mailProxy", "pi-durable-mail-proxy", False),
            ("remindersProxy", "pi-durable-reminders-proxy", True),
            ("calendarProxy", "pi-durable-calendar-proxy", True),
        ):
            with self.subTest(opt):
                self.assertIs(studio_enabled, studio("{ }", f"config.services.pi-durable.{opt}.enable"))
                self.assertIs(False, studio("{ }", f'(builtins.getFlake "path:{REPO}").darwinConfigurations.studio.options.services.pi-durable.{opt}.enable.default'))
                if studio_enabled:
                    self.assertIn(agent, s["agents"])
                else:
                    self.assertNotIn(agent, s["agents"])
                self.assertIn(agent, s_on["agents"])
                self.assertNotIn(agent, s_off["agents"])
        self.assertIn(REMINDERS_FIREWALL, s["activation"])
        self.assertIn(CALENDAR_FIREWALL, s["activation"])
        self.assertNotIn(REMINDERS_FIREWALL, s_off["activation"])
        self.assertNotIn(CALENDAR_FIREWALL, s_off["activation"])

    def test_all_four_agents_run_contract_commands_without_secrets(self):
        all_on = f"{{ {ALL_CAPABILITY_PROXIES} }}"
        s = studio(all_on, SUMMARY)
        self.assertEqual([], s["failed"])
        node = studio(all_on, "builtins.head config.launchd.user.agents.pi-durable-model-proxy.serviceConfig.ProgramArguments")
        self.assertRegex(node, r"^/nix/store/[0-9a-z]{32}-nodejs-slim-24\.[0-9.]+/bin/node$")

        # Search proxy: Nix Node, `run --config`, HOME only, no WorkingDirectory.
        search = studio(all_on, f"{AGENTS}.pi-durable-search-proxy.serviceConfig")
        self.assertEqual("org.nixos.pi-durable-search-proxy", search["Label"])
        self.assertEqual(
            [node, f"{DEPLOYMENT}/dist/workspaces/proxies/src/search-main.js", "run", "--config", f"{HOME}/.config/pi-durable/search-proxy.json"],
            search["ProgramArguments"],
        )
        self.assertIsNone(search["WorkingDirectory"])
        self.assertEqual({"HOME": HOME}, search["EnvironmentVariables"])
        self.assertIs(True, search["RunAtLoad"])
        self.assertIs(True, search["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-search-proxy.log", search["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-search-proxy.error.log", search["StandardErrorPath"])

        # Mail proxy: Nix Node, `serve --config`, HOME only, no WorkingDirectory.
        mail = studio(all_on, f"{AGENTS}.pi-durable-mail-proxy.serviceConfig")
        self.assertEqual("org.nixos.pi-durable-mail-proxy", mail["Label"])
        self.assertEqual(
            [node, f"{DEPLOYMENT}/dist/workspaces/proxies/src/mail-main.js", "serve", "--config", f"{HOME}/.config/pi-durable/mail-proxy.json"],
            mail["ProgramArguments"],
        )
        self.assertIsNone(mail["WorkingDirectory"])
        self.assertEqual({"HOME": HOME}, mail["EnvironmentVariables"])
        self.assertIs(True, mail["RunAtLoad"])
        self.assertIs(True, mail["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-mail-proxy.log", mail["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-mail-proxy.error.log", mail["StandardErrorPath"])

        # Reminders & Calendar proxies: signed Swift binaries invoked directly by launchd (never via Node or /bin/sh).
        for name, binary, cfg_file in (
            ("pi-durable-reminders-proxy", f"{HOME}/.local/bin/reminders-proxy", f"{HOME}/.config/pi-durable/reminders-proxy.json"),
            ("pi-durable-calendar-proxy", f"{HOME}/.local/bin/calendar-proxy", f"{HOME}/.config/pi-durable/calendar-proxy.json"),
        ):
            with self.subTest(name):
                agent = studio(all_on, f"{AGENTS}.{name}.serviceConfig")
                self.assertEqual(f"org.nixos.{name}", agent["Label"])
                self.assertEqual([binary, "serve", "--config", cfg_file], agent["ProgramArguments"])
                self.assertNotIn("node", agent["ProgramArguments"][0])
                self.assertNotIn("/bin/sh", agent["ProgramArguments"][0])
                self.assertEqual({"HOME": HOME}, agent["EnvironmentVariables"])
                self.assertIs(True, agent["RunAtLoad"])
                self.assertIs(True, agent["KeepAlive"])
                self.assertEqual(f"/tmp/{name}.log", agent["StandardOutPath"])
                self.assertEqual(f"/tmp/{name}.error.log", agent["StandardErrorPath"])

        # None of the four is brew-backed, so base/homebrew.nix never re-pins them.
        repin = re.search(r"^for brew_agent in (.*); do$", s["activation"], re.M).group(1).split()
        for name in ("pi-durable-search-proxy", "pi-durable-mail-proxy", "pi-durable-reminders-proxy", "pi-durable-calendar-proxy"):
            self.assertNotIn(name, repin)

    def test_firewall_exceptions_for_shared_node_and_signed_eventkit_binaries(self):
        node = studio("{ }", "builtins.head config.launchd.user.agents.pi-durable-model-proxy.serviceConfig.ProgramArguments")
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text")
        self.assertEqual(1, activation.count(NODE_FIREWALL))
        self.assertEqual(1, activation.count(f"socketfilterfw --add {node} "))
        self.assertEqual(1, activation.count(f"socketfilterfw --unblock {node} "))
        self.assertNotRegex(activation, r"socketfilterfw --add /opt/homebrew/\S*node")

        for header, binary in (
            (REMINDERS_FIREWALL, f"{HOME}/.local/bin/reminders-proxy"),
            (CALENDAR_FIREWALL, f"{HOME}/.local/bin/calendar-proxy"),
        ):
            self.assertEqual(1, activation.count(header))
            self.assertEqual(1, activation.count(f"socketfilterfw --add {binary} "))
            self.assertEqual(1, activation.count(f"socketfilterfw --unblock {binary} "))

        # Search or Mail proxy alone (without model/github/forge or the other Node proxy) still grants Nix Node its single firewall exception.
        base_no_node = (
            f"{{ modelProxy.enable = lib.mkForce false; githubProxy.enable = lib.mkForce false; "
            f"{NO_PLANNING} remindersProxy.enable = lib.mkForce false; calendarProxy.enable = lib.mkForce false; "
            f"routinesProxy.enable = lib.mkForce false; }}"
        )
        for opt, other in (("searchProxy", "mailProxy"), ("mailProxy", "searchProxy")):
            with self.subTest(only=opt):
                only = base_no_node[:-1] + f" {opt}.enable = lib.mkForce true; {other}.enable = lib.mkForce false; }}"
                s = studio(only, SUMMARY)
                self.assertEqual([], s["failed"])
                self.assertEqual(1, s["activation"].count(NODE_FIREWALL))
                self.assertEqual(1, s["activation"].count(f"socketfilterfw --add {node} "))

        # Custom binary and configFile paths follow into launchd and socketfilterfw.
        custom = (
            '{ remindersProxy = { binary = lib.mkForce "/opt/signed/reminders-proxy"; '
            'configFile = lib.mkForce "/Users/bryan/.config/pi-durable/custom-reminders.json"; }; '
            'calendarProxy = { binary = lib.mkForce "/opt/signed/calendar-proxy"; '
            'configFile = lib.mkForce "/Users/bryan/.config/pi-durable/custom-calendar.json"; }; }'
        )
        s = studio(custom, SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertEqual(
            ["/opt/signed/reminders-proxy", "serve", "--config", "/Users/bryan/.config/pi-durable/custom-reminders.json"],
            studio(custom, f"{AGENTS}.pi-durable-reminders-proxy.serviceConfig.ProgramArguments"),
        )
        self.assertIn("socketfilterfw --add /opt/signed/reminders-proxy ", s["activation"])
        self.assertIn("socketfilterfw --unblock /opt/signed/calendar-proxy ", s["activation"])

    def test_refuses_malformed_paths_duplicate_configs_or_binaries_and_disabled_service(self):
        cases = []
        for opt in ("searchProxy", "mailProxy", "remindersProxy", "calendarProxy"):
            cases.append((f"services.pi-durable.{opt} requires services.pi-durable.enable",
                          f"{{ enable = lib.mkForce false; {opt}.enable = lib.mkForce true; }}"))
            for bad in BAD_PATHS:
                cases.append((f"services.pi-durable.{opt}.configFile must be a normalized absolute path",
                              f"{{ {opt}.enable = lib.mkForce true; {opt}.configFile = lib.mkForce {bad}; }}"))
        for opt in ("remindersProxy", "calendarProxy"):
            for bad in BAD_PATHS:
                cases.append((f"services.pi-durable.{opt}.binary must be a normalized absolute path",
                              f"{{ {opt}.binary = lib.mkForce {bad}; }}"))
        # Duplicate binary between Reminders and Calendar.
        cases.append((
            "remindersProxy.binary must differ from services.pi-durable.calendarProxy.binary",
            '{ remindersProxy.binary = lib.mkForce "/Users/bryan/.local/bin/same-proxy"; '
            'calendarProxy.binary = lib.mkForce "/Users/bryan/.local/bin/same-proxy"; }',
        ))
        # Duplicate configFile between two enabled capability proxies.
        cases.append((
            "searchProxy.configFile must differ",
            f'{{ {ALL_CAPABILITY_PROXIES} searchProxy.configFile = lib.mkForce "/Users/bryan/.config/pi-durable/shared.json"; '
            'mailProxy.configFile = lib.mkForce "/Users/bryan/.config/pi-durable/shared.json"; }',
        ))

        results = failures(*(settings for _, settings in cases))
        for (expected, settings), failed in zip(cases, results):
            with self.subTest(settings=settings):
                self.assertTrue(any(expected in m for m in failed), failed)

    def test_refuses_port_collisions_across_proxies_pages_and_port_forwarders(self):
        # Colliding with existing proxies (8888, 8889, 8892, 8893, 8894, 8899, 8900),
        # pages (8790, 8791, 8792), port forwarders (8896, 8897, 8898), and each other.
        clashing_existing = (8888, 8889, 8892, 8893, 8894, 8899, 8900, 8790, 8791, 8792, 8896, 8897, 8898)
        cases = [
            (f"services.pi-durable.{opt}.port must differ", f"{{ {ALL_CAPABILITY_PROXIES} {opt}.port = lib.mkForce {p}; }}")
            for opt in ("searchProxy", "mailProxy", "remindersProxy", "calendarProxy")
            for p in clashing_existing
        ] + [
            ("services.pi-durable.mailProxy.port must differ", f"{{ {ALL_CAPABILITY_PROXIES} mailProxy.port = lib.mkForce 8901; }}"),
            ("services.pi-durable.remindersProxy.port must differ", f"{{ {ALL_CAPABILITY_PROXIES} remindersProxy.port = lib.mkForce 8902; }}"),
            ("services.pi-durable.calendarProxy.port must differ", f"{{ {ALL_CAPABILITY_PROXIES} calendarProxy.port = lib.mkForce 8903; }}"),
            ("services.pi-durable.searchProxy.port must differ", f"{{ {ALL_CAPABILITY_PROXIES} searchProxy.port = lib.mkForce 8904; }}"),
        ]
        results = failures(*(settings for _, settings in cases))
        for (expected, settings), failed in zip(cases, results):
            with self.subTest(settings=settings):
                self.assertTrue(any(expected in m for m in failed), failed)


SECOND_BRAIN_SANDBOX_PROXY = f"{AGENTS}.pi-durable-second-brain-sandbox-proxy.serviceConfig"


def second_brain_service(listen='"192.168.133.1"', clients='[ "192.168.133.0/24" ]', ipv6=f'"{SECOND_BRAIN_SERVICE_IPV6}"'):
    return sgg_network("secondBrainServiceNetwork", listen, clients, ipv6)


def second_brain_sandbox(listen='"192.168.134.1"', clients='[ "192.168.134.0/24" ]', ipv6=f'"{SECOND_BRAIN_SANDBOX_IPV6}"'):
    return sgg_network("secondBrainSandboxNetwork", listen, clients, ipv6)


class SecondBrainNetworks(unittest.TestCase):
    """Second-brain's service (105) and sandbox (106) VM networks, pf anchors, tinyproxy and anchor VMs."""

    def test_commissioned_on_studio_with_off_by_default_module_defaults(self):
        self.assertEqual(
            {
                "enable": True,
                "network": "pi-durable-second-brain-service",
                "listenAddress": "192.168.133.1",
                "allowedClients": ["192.168.133.0/24"],
                "ipv6Subnet": SECOND_BRAIN_SERVICE_IPV6,
                "portForwarderPorts": [8896],
                "searchProxy": True,
                "mailProxy": False,
                "remindersProxy": True,
                "calendarProxy": True,
            },
            studio("{ }", "{ inherit (config.services.pi-durable.secondBrainServiceNetwork) enable network listenAddress allowedClients ipv6Subnet portForwarderPorts searchProxy mailProxy remindersProxy calendarProxy; }"),
        )
        self.assertEqual(
            {
                "enable": True,
                "network": "pi-durable-second-brain-sandbox",
                "listenAddress": "192.168.134.1",
                "allowedClients": ["192.168.134.0/24"],
                "ipv6Subnet": SECOND_BRAIN_SANDBOX_IPV6,
                "sandboxProxy": {"port": 8888, "allowedDomains": PACKAGE_HOSTS},
            },
            studio("{ }", "{ inherit (config.services.pi-durable.secondBrainSandboxNetwork) enable network listenAddress allowedClients ipv6Subnet sandboxProxy; }"),
        )
        # Module option defaults remain off-by-default for every other host.
        self.assertEqual(
            {
                "enable": False,
                "network": None,
                "portForwarderPorts": [8896],
                "searchProxy": False,
                "mailProxy": False,
                "remindersProxy": False,
                "calendarProxy": False,
            },
            studio("{ }", f'let o = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio.options.services.pi-durable.secondBrainServiceNetwork; in {{ enable = o.enable.default; network = o.network.default; portForwarderPorts = o.portForwarderPorts.default; searchProxy = o.searchProxy.default; mailProxy = o.mailProxy.default; remindersProxy = o.remindersProxy.default; calendarProxy = o.calendarProxy.default; }}'),
        )
        self.assertEqual(
            {
                "enable": False,
                "network": None,
                "sandboxProxy": {"port": 8888, "allowedDomains": PACKAGE_HOSTS},
            },
            studio("{ }", f'let o = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio.options.services.pi-durable.secondBrainSandboxNetwork; in {{ enable = o.enable.default; network = o.network.default; sandboxProxy = {{ port = o.sandboxProxy.port.default; allowedDomains = o.sandboxProxy.allowedDomains.default; }}; }}'),
        )

        # Forcing both networks off declares none of their agents or pf daemons and leaves other anchors unchanged.
        off = f"{{ {NO_SECOND_BRAIN_NETWORKS} }}"
        s_off = studio(off, SUMMARY)
        self.assertEqual([], s_off["failed"])
        self.assertNotIn("pi-durable-second-brain-sandbox-proxy", s_off["agents"])
        self.assertNotIn("pi-durable-net-anchor-pi-durable-second-brain-service", s_off["agents"])
        self.assertNotIn("pi-durable-net-anchor-pi-durable-second-brain-sandbox", s_off["agents"])
        self.assertNotIn("pi-durable-second-brain-service-pf", s_off["system"])
        self.assertNotIn("pi-durable-second-brain-sandbox-pf", s_off["system"])
        self.assertEqual(STUDIO_PF_RULES, studio(off, f"builtins.readFile {PF_RULES}"))
        self.assertEqual(PLANNING_PF_RULES, studio(off, f"builtins.readFile {PLANNING_PF_RULES_FILE}"))
        self.assertEqual(PLANNING_SANDBOX_PF_RULES, studio(off, f"builtins.readFile {PLANNING_SANDBOX_PF_RULES_FILE}"))
        self.assertEqual(SGG_SERVICE_PF_RULES, studio(off, f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}"))
        self.assertEqual(SGG_SANDBOX_PF_RULES, studio(off, f"builtins.readFile {SGG_SANDBOX_PF_RULES_FILE}"))

        # Enabling without explicit `network` leaves anchor VMs off so `netAnchor.image` is not required.
        no_anchors = (
            "{ proxy.network = lib.mkForce null; planning.network = lib.mkForce null; "
            "planningSandbox.network = lib.mkForce null; sggServiceNetwork.network = lib.mkForce null; "
            "sggSandboxNetwork.network = lib.mkForce null; secondBrainServiceNetwork.network = lib.mkForce null; "
            "secondBrainSandboxNetwork.network = lib.mkForce null; netAnchor.image = lib.mkForce null; }"
        )
        s_no_anchors = studio(no_anchors, SUMMARY)
        self.assertEqual([], s_no_anchors["failed"])
        self.assertEqual([], [a for a in s_no_anchors["agents"] if "net-anchor" in a])

    def test_service_and_sandbox_anchors_pfctl_daemons_and_net_anchors(self):
        base = f"{{ {NO_SECOND_BRAIN_CAPABILITIES} secondBrainSandboxNetwork.enable = lib.mkForce false; }}"
        full = "{ }"
        all_caps = f"{{ {ALL_CAPABILITY_PROXIES} {ALL_SECOND_BRAIN_CAPABILITIES} }}"
        for label, settings, expected_svc in (
            ("without capability proxies", base, SECOND_BRAIN_SERVICE_BASE_PF_RULES),
            ("with Studio Search/EventKit proxies and sandbox", full, SECOND_BRAIN_SERVICE_PF_RULES),
            ("with all four capability proxies and sandbox", all_caps, SECOND_BRAIN_SERVICE_ALL_CAPS_PF_RULES),
        ):
            with self.subTest(label):
                s = studio(settings, SUMMARY)
                self.assertEqual([], s["failed"])
                rules = studio(settings, f"builtins.readFile {SECOND_BRAIN_SERVICE_PF_RULES_FILE}")
                self.assertEqual(expected_svc, rules)
                # Never a sandbox proxy, replay proxy or GitHub proxy on second-brain's service network.
                for forbidden in ("8888", "8889", "8893", "8899", "8900"):
                    self.assertNotIn(f"port {forbidden} ", rules)
                if label.startswith("without"):
                    for cap_port in ("8901", "8902", "8903", "8904"):
                        self.assertNotIn(f"port {cap_port} ", rules)
                elif label.startswith("with Studio"):
                    self.assertIn("port 8901 ", rules)
                    self.assertNotIn("port 8902 ", rules)

        # Sandbox anchor passes ONLY 8888 and 8894 (never model, GitHub, capability proxies or port forwarder).
        sandbox_rules = studio(full, f"builtins.readFile {SECOND_BRAIN_SANDBOX_PF_RULES_FILE}")
        self.assertEqual(SECOND_BRAIN_SANDBOX_PF_RULES, sandbox_rules)
        for forbidden in ("8892", "8893", "8896", "8899", "8900", "8901", "8902", "8903", "8904"):
            self.assertNotIn(f"port {forbidden} ", sandbox_rules)

        # Both anchors parse cleanly under this Mac's /sbin/pfctl -nvf.
        for name, rules_expr, subnet, gateway, ipv6, ports in (
            ("pi-durable-second-brain-service.pf", SECOND_BRAIN_SERVICE_PF_RULES_FILE,
             "192.168.133.0/24", "192.168.133.1", SECOND_BRAIN_SERVICE_IPV6,
             (8892, 8894, 8896, 8901, 8903, 8904, 8905)),
            ("pi-durable-second-brain-sandbox.pf", SECOND_BRAIN_SANDBOX_PF_RULES_FILE,
             "192.168.134.0/24", "192.168.134.1", SECOND_BRAIN_SANDBOX_IPV6,
             (8888, 8894)),
        ):
            with self.subTest(pfctl=name):
                built = nix(
                    "build", "--impure", "--no-link", "--print-out-paths", "--expr",
                    studio_expr(full, f'pkgs.writeText "{name}" (builtins.readFile {rules_expr})'),
                ).strip().splitlines()[-1]
                parsed = subprocess.run(["/sbin/pfctl", "-nvf", built], text=True, capture_output=True)
                self.assertEqual(0, parsed.returncode, parsed.stderr)
                lines = parsed.stdout.splitlines()
                passes = [f"pass in quick inet proto tcp from {subnet} to {gateway} port = {p} flags S/SA keep state" for p in ports]
                blocking = f"block return in quick on ! lo0 inet from {subnet} to any"
                link_local = {
                    f"block return in quick on {bridge} inet6 proto {proto} from fe80::/10 to any"
                    for bridge in BRIDGES for proto in ("tcp", "udp")
                }
                self.assertEqual(set(passes) | {blocking, f"block return in quick on ! lo0 inet6 from {ipv6} to any"} | link_local, set(lines))
                self.assertEqual(len(lines), len(set(lines)))
                for line in passes:
                    self.assertLess(lines.index(line), lines.index(blocking))

        # Boot daemons, tokens, logs and activation hooks match existing networks.
        sgg_pf = studio(full, PF_DAEMON)
        activation = studio(full, "config.system.activationScripts.extraActivation.text")
        for daemon_expr, anchor, slug, title in (
            (SECOND_BRAIN_SERVICE_PF_DAEMON, SECOND_BRAIN_SERVICE_PF_ANCHOR, "pi-durable-second-brain-service", "second-brain service"),
            (SECOND_BRAIN_SANDBOX_PF_DAEMON, SECOND_BRAIN_SANDBOX_PF_ANCHOR, "pi-durable-second-brain-sandbox", "second-brain sandbox"),
        ):
            daemon = studio(full, daemon_expr)
            args = daemon["ProgramArguments"]
            self.assertEqual(sgg_pf["ProgramArguments"][:7], args[:7])
            self.assertEqual(anchor, args[7])
            self.assertTrue(args[8].endswith(f"-{slug}.pf"))
            self.assertEqual(f"/var/run/{slug}-pf.token", args[9])
            self.assertEqual(f"org.nixos.{slug}-pf", daemon["Label"])
            self.assertEqual(f"/var/log/{slug}-pf.log", daemon["StandardOutPath"])
            self.assertEqual(1, activation.count(f"# === pi-durable {title} network isolation (pf) ==="))
            self.assertIn(f"/sbin/pfctl {anchor} ", activation)

        # Anchor VMs come 6th and 7th, waiting on all earlier gateways without altering existing anchors.
        for network, expected_gateways in (
            ("pi-durable-second-brain-service", ["192.168.133.1", "192.168.128.1", "192.168.129.1", "192.168.130.1", "192.168.131.1", "192.168.132.1"]),
            ("pi-durable-second-brain-sandbox", ["192.168.134.1", "192.168.128.1", "192.168.129.1", "192.168.130.1", "192.168.131.1", "192.168.132.1", "192.168.133.1"]),
        ):
            agent = studio(full, f"{AGENTS}.pi-durable-net-anchor-{network}.serviceConfig")
            self.assertEqual(f"org.nixos.pi-durable-net-anchor-{network}", agent["Label"])
            self.assertEqual(network, agent["ProgramArguments"][2])
            self.assertEqual(expected_gateways, agent["ProgramArguments"][5:])
        without_second_brain = f"{{ {NO_SECOND_BRAIN_NETWORKS} }}"
        for existing_net in ("pi-durable-sgg", "pi-durable-planning", "pi-durable-planning-sandbox",
                             "pi-durable-sgg-service", "pi-durable-sgg-sandbox"):
            existing_agent = NET_ANCHORS[existing_net]
            self.assertEqual(
                studio(without_second_brain, f"{AGENTS}.{existing_agent}.serviceConfig.ProgramArguments"),
                studio(full, f"{AGENTS}.{existing_agent}.serviceConfig.ProgramArguments"),
                existing_net,
            )

        # Second-brain networks do NOT require githubProxy.
        no_github = f"{{ githubProxy.enable = lib.mkForce false; {NO_SGG_NETWORKS} }}"
        self.assertEqual([], studio(no_github, SUMMARY)["failed"])

    def test_sandbox_proxy_is_tinyproxy_with_package_hosts_only_and_no_github(self):
        agent = studio("{ }", SECOND_BRAIN_SANDBOX_PROXY)
        sgg = studio("{ }", f"{AGENTS}.pi-durable-proxy.serviceConfig")
        self.assertEqual("org.nixos.pi-durable-second-brain-sandbox-proxy", agent["Label"])
        self.assertEqual(sgg["ProgramArguments"][:3], agent["ProgramArguments"][:3])
        self.assertTrue(agent["ProgramArguments"][3].endswith("-pi-durable-second-brain-sandbox-tinyproxy.conf"))
        self.assertEqual(4, len(agent["ProgramArguments"]))
        self.assertEqual(sgg.get("EnvironmentVariables"), agent.get("EnvironmentVariables"))
        self.assertIs(True, agent["RunAtLoad"])
        self.assertIs(True, agent["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-second-brain-sandbox-proxy.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-second-brain-sandbox-proxy.error.log", agent["StandardErrorPath"])

        config = studio("{ }", f"builtins.readFile (builtins.elemAt {SECOND_BRAIN_SANDBOX_PROXY}.ProgramArguments 3)")
        directives = [line for line in config.splitlines() if line.strip()]
        [filter_line] = [line for line in directives if line.startswith("Filter ")]
        self.assertEqual(
            ["Listen 192.168.134.1", "Port 8888", "Allow 192.168.134.0/24", "ConnectPort 443",
             "FilterType fnmatch", "FilterDefaultDeny Yes", filter_line],
            directives,
        )
        path = filter_line.split('"')[1]
        self.assertTrue(path.endswith("-pi-durable-second-brain-sandbox-proxy-allowlist"), path)
        hosts = studio("{ }", f'lib.splitString "\\n" (lib.removeSuffix "\\n" (builtins.readFile "{path}"))')
        self.assertEqual(PACKAGE_HOSTS, hosts)
        self.assertFalse([h for h in hosts if "github" in h])
        # Shared tinyproxy firewall exception is emitted once, and stays present via tinyproxyListens
        # even when every other tinyproxy listener (legacy, planningSandbox, sggSandboxNetwork) is off.
        tinyproxy = agent["ProgramArguments"][0]
        activation = studio("{ }", "config.system.activationScripts.extraActivation.text")
        self.assertEqual(1, activation.count(TINYPROXY_FIREWALL))
        self.assertEqual(1, activation.count(f"socketfilterfw --add {tinyproxy} "))
        only_second_brain_tinyproxy = (
            "{ proxy.listenAddress = lib.mkForce null; planningSandbox.enable = lib.mkForce false; "
            "sggSandboxNetwork.enable = lib.mkForce false; }"
        )
        no_legacy_act = studio(only_second_brain_tinyproxy, "config.system.activationScripts.extraActivation.text")
        self.assertEqual(1, no_legacy_act.count(TINYPROXY_FIREWALL))
        self.assertEqual(1, no_legacy_act.count(f"socketfilterfw --add {tinyproxy} "))

    def test_refuses_missing_deps_bad_addresses_cross_network_collisions_and_forbidden_ports(self):
        # Missing dependencies & capability toggles without host proxies.
        dep_cases = [
            ("secondBrainServiceNetwork requires services.pi-durable.enable, modelProxy and forgeBroker",
             f"{{ modelProxy.enable = lib.mkForce false; planning.modelProxy = lib.mkForce false; {NO_SGG_NETWORKS} }}"),
            ("secondBrainServiceNetwork requires services.pi-durable.enable, modelProxy and forgeBroker",
             "{ forgeBroker.enable = lib.mkForce false; }"),
            ("secondBrainServiceNetwork requires services.pi-durable.enable, modelProxy and forgeBroker",
             "{ enable = lib.mkForce false; }"),
            ("secondBrainSandboxNetwork requires services.pi-durable.enable, secondBrainServiceNetwork and forgeBroker",
             f"{{ secondBrainServiceNetwork.enable = lib.mkForce false; {NO_SECOND_BRAIN_CAPABILITIES} }}"),
            ("secondBrainServiceNetwork.searchProxy requires services.pi-durable.searchProxy.enable and secondBrainServiceNetwork.enable",
             "{ secondBrainServiceNetwork.searchProxy = lib.mkForce true; searchProxy.enable = lib.mkForce false; }"),
            ("secondBrainServiceNetwork.mailProxy requires services.pi-durable.mailProxy.enable and secondBrainServiceNetwork.enable",
             "{ secondBrainServiceNetwork.mailProxy = lib.mkForce true; mailProxy.enable = lib.mkForce false; }"),
            ("secondBrainServiceNetwork.remindersProxy requires services.pi-durable.remindersProxy.enable and secondBrainServiceNetwork.enable",
             "{ remindersProxy.enable = lib.mkForce false; }"),
            ("secondBrainServiceNetwork.calendarProxy requires services.pi-durable.calendarProxy.enable and secondBrainServiceNetwork.enable",
             "{ calendarProxy.enable = lib.mkForce false; }"),
            ("secondBrainServiceNetwork.remindersProxy requires services.pi-durable.remindersProxy.enable and secondBrainServiceNetwork.enable",
             "{ secondBrainServiceNetwork.enable = lib.mkForce false; }"),
        ]
        # Cross-network IPv4/CIDR/IPv6 collisions against all 6 other networks.
        studio_nets = (
            ("192.168.128", "fd85:1c07:74fb:2dc7"),
            ("192.168.129", "fdd2:4a0c:729f:fb6"),
            ("192.168.130", "fd17:b92:207f:9aa0"),
            ("192.168.131", "fdea:1c81:a6f0:ec26"),
            ("192.168.132", "fd37:8205:5db:3582"),
        )
        collision_cases = []
        for prefix, ipv6 in studio_nets:
            collision_cases += [
                ("secondBrainServiceNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
                 second_brain_service(listen=f'"{prefix}.1"')),
                ("secondBrainServiceNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
                 second_brain_service(clients=f'[ "{prefix}.0/24" ]')),
                ("secondBrainServiceNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
                 second_brain_service(ipv6=f'"{ipv6}::/64"')),
                ("secondBrainSandboxNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
                 second_brain_sandbox(listen=f'"{prefix}.1"')),
                ("secondBrainSandboxNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
                 second_brain_sandbox(clients=f'[ "{prefix}.0/24" ]')),
                ("secondBrainSandboxNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
                 second_brain_sandbox(ipv6=f'"{ipv6}::/64"')),
            ]
        # Service vs sandbox colliding with each other, and network name collisions.
        collision_cases += [
            ("secondBrainSandboxNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             second_brain_sandbox(listen='"192.168.133.1"')),
            ("secondBrainSandboxNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             second_brain_sandbox(clients='[ "192.168.133.0/24" ]')),
            ("secondBrainSandboxNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             second_brain_sandbox(ipv6=f'"{SECOND_BRAIN_SERVICE_IPV6}"')),
            ("secondBrainServiceNetwork's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             second_brain_service(ipv6=f'"{SECOND_BRAIN_SANDBOX_IPV6}"')),
            ("must differ from proxy.network and each other",
             '{ secondBrainSandboxNetwork.network = lib.mkForce "pi-durable-second-brain-service"; }'),
            ("must differ from proxy.network and each other",
             '{ secondBrainServiceNetwork.network = lib.mkForce "pi-durable-sgg"; }'),
        ]
        # Forbidden ports (both with capability passes enabled and disabled) & sandbox allowlist refusals.
        port_and_domain_cases = [
            ("secondBrainServiceNetwork passes modelProxy.port, forgeBroker.port, portForwarderPorts and enabled capability proxy ports",
             f"{{ secondBrainServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 {p} ]; }}")
            for p in (8896, 8888, 8889, 8892, 8893, 8894, 8899, 8900, 8901, 8902, 8903, 8904, 8790)
        ] + [
            ("secondBrainServiceNetwork passes modelProxy.port, forgeBroker.port, portForwarderPorts and enabled capability proxy ports",
             f"{{ {NO_SECOND_BRAIN_CAPABILITIES} secondBrainServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 {p} ]; }}")
            for p in (8901, 8902, 8903, 8904)
        ] + [
            ("secondBrainSandboxNetwork.sandboxProxy.port and forgeBroker.port must differ",
             f"{{ secondBrainSandboxNetwork.sandboxProxy.port = lib.mkForce {p}; }}")
            for p in (8894, 8892, 8893, 8896, 8899, 8900, 8901, 8902, 8903, 8904, 8790)
        ] + [
            ("secondBrainSandboxNetwork.sandboxProxy.allowedDomains must hold no GitHub host",
             f'{{ secondBrainSandboxNetwork.sandboxProxy.allowedDomains = lib.mkForce [ "registry.npmjs.org" "{d}" ]; }}')
            for d in ("github.com", "api.github.com", "raw.githubusercontent.com", "objects.githubusercontent.com")
        ] + [
            ("secondBrainSandboxNetwork.sandboxProxy.allowedDomains takes exact lowercase hostnames",
             f'{{ secondBrainSandboxNetwork.sandboxProxy.allowedDomains = lib.mkForce [ "{d}" ]; }}')
            for d in ("*.npmjs.org", "Registry.npmjs.org")
        ]

        all_cases = dep_cases + collision_cases + port_and_domain_cases
        results = failures(*(settings for _, settings in all_cases))
        for (expected, settings), failed in zip(all_cases, results):
            with self.subTest(settings=settings):
                self.assertTrue(any(expected in m for m in failed), failed)

    def test_addresses_take_the_sandbox_proxys_cases(self):
        move_svc = moved_to("192.168.133", SECOND_BRAIN_SERVICE_IPV6.split("::")[0])
        move_sbx = moved_to("192.168.134", SECOND_BRAIN_SANDBOX_IPV6.split("::")[0])
        for field, accepted, refused in (
            ("secondBrainServiceNetwork.listenAddress", [second_brain_service()], [second_brain_service(listen=move_svc(v)) for v in LISTEN_REFUSED]),
            ("secondBrainServiceNetwork.allowedClients", [second_brain_service(clients=move_svc(v)) for v in CLIENTS_ACCEPTED],
             [second_brain_service(clients=move_svc(v)) for v in CLIENTS_REFUSED]),
            ("secondBrainServiceNetwork.ipv6Subnet", [second_brain_service(ipv6=move_svc(v)) for v in IPV6_ACCEPTED],
             [second_brain_service(ipv6=move_svc(v)) for v in IPV6_REFUSED]),
            ("secondBrainSandboxNetwork.listenAddress", [second_brain_sandbox()], [second_brain_sandbox(listen=move_sbx(v)) for v in LISTEN_REFUSED]),
            ("secondBrainSandboxNetwork.allowedClients", [second_brain_sandbox(clients=move_sbx(v)) for v in CLIENTS_ACCEPTED],
             [second_brain_sandbox(clients=move_sbx(v)) for v in CLIENTS_REFUSED]),
            ("secondBrainSandboxNetwork.ipv6Subnet", [second_brain_sandbox(ipv6=move_sbx(v)) for v in IPV6_ACCEPTED],
             [second_brain_sandbox(ipv6=move_sbx(v)) for v in IPV6_REFUSED]),
        ):
            results = failures(*accepted, *refused)
            for settings, failed in zip(accepted, results):
                with self.subTest(accepted=settings):
                    self.assertEqual([], failed)
            for settings, failed in zip(refused, results[len(accepted):]):
                with self.subTest(refused=settings):
                    self.assertTrue(any(f"services.pi-durable.{field} must" in m for m in failed), failed)


class SecondBrainSandboxProxyAllowlist(unittest.TestCase):
    """Second-brain's sandbox proxy run by pinned tinyproxy on loopback: package hosts only, GitHub refused."""

    setUp = ProxyAllowlist.setUp
    status = ProxyAllowlist.status

    def proxy_settings(self):
        return (
            '{ secondBrainSandboxNetwork = { listenAddress = lib.mkForce "127.0.0.1"; allowedClients = lib.mkForce [ "127.0.0.1" ]; '
            'sandboxProxy = { port = lib.mkForce %d; allowedDomains = lib.mkForce [ "localhost" "registry.npmjs.org" ]; }; }; }' % self.port
        ), f"{SECOND_BRAIN_SANDBOX_PROXY}.ProgramArguments"

    def test_allowlisted_host_is_proxied(self):
        port = self.upstream.server_address[1]
        self.assertEqual(200, self.status(f"GET http://localhost:{port}/ HTTP/1.0\r\nHost: localhost:{port}\r\n\r\n"))

    def test_github_and_other_hosts_are_refused(self):
        for host in ("github.com", "api.github.com", "codeload.github.com", "example.com", "registry.npmjs.org.evil.example"):
            with self.subTest(host=host):
                self.assertEqual(403, self.status(f"CONNECT {host}:443 HTTP/1.0\r\n\r\n"))

    def test_connect_only_to_443(self):
        self.assertEqual(403, self.status("CONNECT localhost:22 HTTP/1.0\r\n\r\n"))
        self.assertNotEqual(403, self.status("CONNECT localhost:443 HTTP/1.0\r\n\r\n"))


class SggServiceCapabilityProxies(unittest.TestCase):
    """Mail (8902) and Calendar (8904) capability proxy passes on SGG's service network."""

    MAIL_RULE = SGG_SERVICE_MAIL_PF_RULE
    CALENDAR_RULE = SGG_SERVICE_CALENDAR_PF_RULE

    def test_commissioned_on_studio_and_off_by_default_in_module(self):
        self.assertEqual(
            {"mailProxy": False, "calendarProxy": False},
            studio("{ }", "{ inherit (config.services.pi-durable.sggServiceNetwork) mailProxy calendarProxy; }"),
        )
        self.assertEqual(
            {"mailProxy": False, "calendarProxy": False},
            studio("{ }", f'let o = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio.options.services.pi-durable.sggServiceNetwork; in {{ mailProxy = o.mailProxy.default; calendarProxy = o.calendarProxy.default; }}'),
        )
        rules = studio("{ }", f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}")
        self.assertEqual(SGG_SERVICE_PF_RULES, rules)
        self.assertEqual(SGG_SERVICE_BASE_PF_RULES, rules)
        # Capability proxies are never passed on Studio's SGG service network.
        for port in ("8901", "8902", "8903", "8904"):
            self.assertNotIn(f"port {port} ", rules)
        # Enabling mailProxy and calendarProxy adds 8902 and 8904.
        all_caps = f"{{ mailProxy.enable = lib.mkForce true; {ALL_SGG_CAPABILITIES} }}"
        self.assertEqual([], studio(all_caps, SUMMARY)["failed"])
        caps_rules = studio(all_caps, f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}")
        self.assertEqual(SGG_SERVICE_ALL_CAPS_PF_RULES, caps_rules)
        for port in ("8901", "8903"):
            self.assertNotIn(f"port {port} ", caps_rules)
        # SGG exposes no searchProxy or remindersProxy toggles.
        attrs = studio("{ }", "builtins.attrNames config.services.pi-durable.sggServiceNetwork")
        self.assertNotIn("searchProxy", attrs)
        self.assertNotIn("remindersProxy", attrs)

    def test_passes_mail_and_calendar_when_enabled_and_parses_with_pfctl(self):
        mail_only = "{ mailProxy.enable = lib.mkForce true; sggServiceNetwork.mailProxy = lib.mkForce true; sggServiceNetwork.calendarProxy = lib.mkForce false; }"
        cal_only = "{ sggServiceNetwork.mailProxy = lib.mkForce false; sggServiceNetwork.calendarProxy = lib.mkForce true; }"
        both = f"{{ mailProxy.enable = lib.mkForce true; {ALL_SGG_CAPABILITIES} }}"
        self.assertEqual([], studio(mail_only, SUMMARY)["failed"])
        self.assertEqual([], studio(cal_only, SUMMARY)["failed"])
        self.assertEqual([], studio(both, SUMMARY)["failed"])

        block_line = "block return in quick on ! lo0 inet from { 192.168.131.0/24 } to any\n"
        self.assertEqual(
            SGG_SERVICE_BASE_PF_RULES.replace(block_line, self.MAIL_RULE + block_line),
            studio(mail_only, f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}"),
        )
        self.assertEqual(
            SGG_SERVICE_BASE_PF_RULES.replace(block_line, self.CALENDAR_RULE + block_line),
            studio(cal_only, f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}"),
        )
        self.assertEqual(
            SGG_SERVICE_BASE_PF_RULES.replace(block_line, self.MAIL_RULE + self.CALENDAR_RULE + block_line),
            studio(both, f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}"),
        )
        # Search and Reminders are never passed on SGG even when enabled globally.
        rules_all = studio(both, f"builtins.readFile {SGG_SERVICE_PF_RULES_FILE}")
        self.assertNotIn("port 8901 ", rules_all)
        self.assertNotIn("port 8903 ", rules_all)

        built = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr(both, f'pkgs.writeText "pi-durable-sgg-service.pf" (builtins.readFile {SGG_SERVICE_PF_RULES_FILE})'),
        ).strip().splitlines()[-1]
        parsed = subprocess.run(["/sbin/pfctl", "-nvf", built], text=True, capture_output=True)
        self.assertEqual(0, parsed.returncode, parsed.stderr)
        lines = parsed.stdout.splitlines()
        self.assertIn("pass in quick inet proto tcp from 192.168.131.0/24 to 192.168.131.1 port = 8902 flags S/SA keep state", lines)
        self.assertIn("pass in quick inet proto tcp from 192.168.131.0/24 to 192.168.131.1 port = 8904 flags S/SA keep state", lines)

    def test_refuses_when_corresponding_proxy_disabled_or_search_reminders_smuggled_in(self):
        cases = [
            ("services.pi-durable.sggServiceNetwork.mailProxy requires services.pi-durable.mailProxy.enable and sggServiceNetwork.enable",
             "{ sggServiceNetwork.mailProxy = lib.mkForce true; mailProxy.enable = lib.mkForce false; }"),
            ("services.pi-durable.sggServiceNetwork.mailProxy requires services.pi-durable.mailProxy.enable and sggServiceNetwork.enable",
             "{ sggServiceNetwork.enable = lib.mkForce false; sggServiceNetwork.mailProxy = lib.mkForce true; sggServiceNetwork.calendarProxy = lib.mkForce false; }"),
            ("services.pi-durable.sggServiceNetwork.calendarProxy requires services.pi-durable.calendarProxy.enable and sggServiceNetwork.enable",
             "{ sggServiceNetwork.calendarProxy = lib.mkForce true; calendarProxy.enable = lib.mkForce false; }"),
            ("services.pi-durable.sggServiceNetwork.calendarProxy requires services.pi-durable.calendarProxy.enable and sggServiceNetwork.enable",
             "{ sggServiceNetwork.enable = lib.mkForce false; sggServiceNetwork.mailProxy = lib.mkForce false; sggServiceNetwork.calendarProxy = lib.mkForce true; }"),
            ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
             "{ sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 8901 ]; }"),
            ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
             "{ sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 8903 ]; }"),
            ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
             "{ sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 8902 ]; }"),
            ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
             "{ sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 8904 ]; }"),
            ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
             f"{{ {NO_SGG_CAPABILITIES} sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 8902 ]; }}"),
            ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
             f"{{ {NO_SGG_CAPABILITIES} sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 8904 ]; }}"),
        ]
        results = failures(*(settings for _, settings in cases))
        for (expected, settings), failed in zip(cases, results):
            with self.subTest(settings=settings):
                self.assertTrue(any(expected in m for m in failed), failed)


class CrossNetworkPortAndAddressInvariants(unittest.TestCase):
    """Symmetric cross-network IP/subnet uniqueness and unconditional forbidden-port refusals across all 7 VM networks."""

    def test_refuses_smuggling_capability_proxy_github_and_page_ports_across_vm_networks(self):
        # Every unrelated VM network refuses capability proxy ports (8901-8904),
        # GitHub service/read listeners (8899, 8900), and page ports (8790-8792) —
        # both as commissioned on Studio and even when all four capability proxies are disabled.
        caps_off = f"{NO_CAPABILITY_PROXIES} {NO_SGG_CAPABILITIES} {NO_SECOND_BRAIN_CAPABILITIES}"
        cases = (
            [
                ("services.pi-durable.planning.workspaceRelayPorts must differ from the ports already passed on the planning gateway",
                 f"{{ planning.workspaceRelayPorts = lib.mkForce [ 8896 {p} ]; }}")
                for p in (8901, 8902, 8903, 8904, 8899, 8900, 8790, 8791, 8792)
            ]
            + [
                ("services.pi-durable.planning.workspaceRelayPorts must differ from the ports already passed on the planning gateway",
                 f"{{ {caps_off} planning.workspaceRelayPorts = lib.mkForce [ 8896 {p} ]; }}")
                for p in (8901, 8902, 8903, 8904)
            ]
            + [
                ("services.pi-durable.planningSandbox.sandboxProxy.port must differ",
                 f"{{ planningSandbox.sandboxProxy.port = lib.mkForce {p}; }}")
                for p in (8901, 8902, 8903, 8904, 8893, 8899, 8900, 8790, 8791, 8792)
            ]
            + [
                ("services.pi-durable.planningSandbox.sandboxProxy.port must differ",
                 f"{{ {caps_off} planningSandbox.sandboxProxy.port = lib.mkForce {p}; }}")
                for p in (8901, 8902, 8903, 8904)
            ]
            + [
                ("must differ from each other and from modelProxy.port",
                 f"{{ sggSandboxNetwork.sandboxProxy.port = lib.mkForce {p}; }}")
                for p in (8901, 8902, 8903, 8904, 8790, 8791, 8792)
            ]
            + [
                ("must differ from each other and from modelProxy.port",
                 f"{{ {caps_off} sggSandboxNetwork.sandboxProxy.port = lib.mkForce {p}; }}")
                for p in (8901, 8902, 8903, 8904)
            ]
            + [
                ("must differ from each other and from modelProxy.port",
                 f"{{ sggSandboxNetwork.replayProxy.port = lib.mkForce {p}; }}")
                for p in (8901, 8902, 8903, 8904, 8790, 8791, 8792)
            ]
            + [
                ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
                 f"{{ sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 {p} ]; }}")
                for p in (8790, 8791, 8792, 8888, 8889, 8901, 8902, 8903, 8904)
            ]
            + [
                ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
                 f"{{ {caps_off} sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 {p} ]; }}")
                for p in (8901, 8902, 8903, 8904)
            ]
            + [
                ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
                 "{ sggSandboxNetwork.sandboxProxy.port = lib.mkForce 9888; sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 9888 ]; }"),
                ("services.pi-durable.sggServiceNetwork passes modelProxy.port, githubProxy.serviceListener.port, forgeBroker.port and portForwarderPorts, each once",
                 "{ sggSandboxNetwork.replayProxy.port = lib.mkForce 9889; sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 9889 ]; }"),
            ]
            + [
                ("secondBrainSandboxNetwork.sandboxProxy.port and forgeBroker.port must differ",
                 f"{{ {caps_off} secondBrainSandboxNetwork.sandboxProxy.port = lib.mkForce {p}; }}")
                for p in (8901, 8902, 8903, 8904)
            ]
        )
        results = failures(*(settings for _, settings in cases))
        for (expected, settings), failed in zip(cases, results):
            with self.subTest(settings=settings):
                self.assertTrue(any(expected in m for m in failed), failed)

    def test_symmetric_cross_network_uniqueness_on_proxy_planning_and_planning_sandbox(self):
        cases = [
            # proxy colliding with planning, sggServiceNetwork, and secondBrainServiceNetwork
            ("services.pi-durable.proxy's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             '{ proxy.listenAddress = lib.mkForce "192.168.129.1"; }'),
            ("services.pi-durable.proxy's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             '{ proxy.allowedClients = lib.mkForce [ "192.168.131.0/24" ]; }'),
            ("services.pi-durable.proxy's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             f'{{ proxy.ipv6Subnet = lib.mkForce "{SECOND_BRAIN_SERVICE_IPV6}"; }}'),
            # planning colliding with sggServiceNetwork and secondBrainServiceNetwork
            ("services.pi-durable.planning's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             '{ planning.listenAddress = lib.mkForce "192.168.131.1"; }'),
            ("services.pi-durable.planning's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             '{ planning.allowedClients = lib.mkForce [ "192.168.133.0/24" ]; }'),
            ("services.pi-durable.planning's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             f'{{ planning.ipv6Subnet = lib.mkForce "{SECOND_BRAIN_SANDBOX_IPV6}"; }}'),
            # planningSandbox colliding with sggSandboxNetwork and secondBrainSandboxNetwork
            ("services.pi-durable.planningSandbox's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             '{ planningSandbox.listenAddress = lib.mkForce "192.168.132.1"; }'),
            ("services.pi-durable.planningSandbox's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             '{ planningSandbox.allowedClients = lib.mkForce [ "192.168.134.0/24" ]; }'),
            ("services.pi-durable.planningSandbox's listenAddress, allowedClients and ipv6Subnet must never equal another VM network's",
             f'{{ planningSandbox.ipv6Subnet = lib.mkForce "{SECOND_BRAIN_SANDBOX_IPV6}"; }}'),
        ]
        results = failures(*(settings for _, settings in cases))
        for (expected, settings), failed in zip(cases, results):
            with self.subTest(settings=settings):
                self.assertTrue(any(expected in m for m in failed), failed)


class SggPrep(unittest.TestCase):
    """Host-side SGG prep scheduled job (durable-pi-workspace#665–#667)."""

    def test_studio_configures_scheduled_meeting_prep_agent(self):
        agent = studio("{ }", "config.launchd.user.agents.pi-durable-sgg-prep.serviceConfig")
        node = agent["ProgramArguments"][0]
        self.assertTrue(node.startswith("/nix/store/") and node.endswith("/bin/node"), node)
        self.assertEqual(
            [
                f"{HOME}/.local/share/pi-durable/sgg-deployment/dist/workspaces/sgg/src/prep/host/main.js",
                "run",
                "--all",
                "--prep-dir",
                f"{HOME}/.local/state/pi-durable/sgg-host/prep",
                "--private-dir",
                f"{HOME}/.local/state/pi-durable/sgg-prep-host",
            ],
            agent["ProgramArguments"][1:],
        )
        self.assertEqual(HOME, agent["EnvironmentVariables"]["HOME"])
        self.assertEqual(
            "/opt/homebrew/bin:/run/current-system/sw/bin:/usr/bin:/bin",
            agent["EnvironmentVariables"]["PATH"],
        )
        self.assertEqual("file", agent["EnvironmentVariables"]["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"])
        self.assertEqual(900, agent["StartInterval"])
        self.assertTrue(agent["RunAtLoad"])
        self.assertEqual("/tmp/pi-durable-sgg-prep.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-sgg-prep.error.log", agent["StandardErrorPath"])

    def test_disabled_or_enable_off_declares_no_agent(self):
        self.assertNotIn("pi-durable-sgg-prep", studio("{ sggPrep.enable = lib.mkForce false; }", SUMMARY)["agents"])
        self.assertNotIn("pi-durable-sgg-prep", studio("{ enable = lib.mkForce false; }", SUMMARY)["agents"])

    def test_refuses_bad_interval_or_same_prep_and_private_dir(self):
        accepted, bad_interval, same_dir = failures(
            "{ }",
            "{ sggPrep.intervalSeconds = lib.mkForce 30; }",
            f'{{ sggPrep.privateDir = lib.mkForce "{HOME}/.local/state/pi-durable/sgg-host/prep"; }}',
        )
        self.assertEqual([], accepted)
        self.assertTrue(any("sggPrep.intervalSeconds must be at least 60" in m for m in bad_interval), bad_interval)
        self.assertTrue(any("sggPrep.privateDir must differ from" in m for m in same_dir), same_dir)


SYNTHESIS = "config.launchd.user.agents.pi-durable-sgg-manta-synthesis.serviceConfig"
SYNTHESIS_METRICS = f"{HOME}/.local/state/supernote-private-cloud/metrics"


class SggMantaSynthesis(unittest.TestCase):
    """The overnight SGG Manta synthesis agent."""

    def test_studio_runs_it_nightly_on_nix_node(self):
        agent = studio("{ }", SYNTHESIS)
        self.assertEqual("org.nixos.pi-durable-sgg-manta-synthesis", agent["Label"])
        node, *rest = agent["ProgramArguments"]
        self.assertRegex(node, r"^/nix/store/[a-z0-9]{32}-nodejs-slim-24[^/]*/bin/node$")
        self.assertEqual([
            f"{DEPLOYMENT}/dist/workspaces/sgg/src/manta-synthesis/main.js", "run",
            "--vault-dir", f"{HOME}/code/sgg/vault",
            "--state-dir", f"{HOME}/.local/state/pi-durable/sgg-prep-host/manta-synthesis",
            "--metrics-dir", SYNTHESIS_METRICS,
        ], rest)
        self.assertEqual({
            "HOME": HOME,
            "PATH": f"{HOME}/.local/share/uv/tools/supernote/bin:/opt/homebrew/bin:/run/current-system/sw/bin:/usr/bin:/bin",
        }, agent["EnvironmentVariables"])
        self.assertEqual([{"Hour": 2, "Minute": 0, "Day": None, "Month": None, "Weekday": None}],
                         agent["StartCalendarInterval"])
        self.assertIsNone(agent["RunAtLoad"])
        self.assertIsNone(agent["KeepAlive"])
        self.assertIsNone(agent["StartInterval"])
        self.assertEqual("Background", agent["ProcessType"])
        self.assertTrue(agent["LowPriorityIO"])
        self.assertEqual(10, agent["Nice"])
        self.assertEqual(180, agent["ExitTimeOut"])
        self.assertEqual("/tmp/pi-durable-sgg-manta-synthesis.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-sgg-manta-synthesis.error.log", agent["StandardErrorPath"])

    def test_schedule_follows_hour_and_minute(self):
        got = studio("{ sggMantaSynthesis.hour = lib.mkForce 23; sggMantaSynthesis.minute = lib.mkForce 45; }",
                     f"map (i: {{ inherit (i) Hour Minute; }}) {SYNTHESIS}.StartCalendarInterval")
        self.assertEqual([{"Hour": 23, "Minute": 45}], got)

    def test_alert_and_metrics_dir_once(self):
        got = studio("{ }", """{
          rules = map (r: { inherit (r) alert expr; for = r."for" or null; })
            (builtins.filter (r: lib.hasPrefix "SggMantaSynthesis" r.alert) config.services.monitoring.extraAlertRules);
          dirs = config.services.monitoring.nodeExporter.textfileDirectories;
        }""")
        self.assertEqual([
            {"alert": "SggMantaSynthesisFailed", "expr": "sgg_manta_synthesis_success == 0", "for": None},
            {"alert": "SggMantaSynthesisOverdue",
             "expr": "time() - sgg_manta_synthesis_last_success_timestamp_seconds > 129600", "for": "15m"},
        ], got["rules"])
        self.assertEqual(1, got["dirs"].count(SYNTHESIS_METRICS))
        moved = studio(f'{{ sggMantaSynthesis.metricsDir = lib.mkForce "{HOME}/synthesis-metrics"; }}',
                       "config.services.monitoring.nodeExporter.textfileDirectories")
        self.assertEqual(1, moved.count(f"{HOME}/synthesis-metrics"))
        # Sharing another exporter's directory (the net anchors') still passes it once.
        shared = studio(f'{{ sggMantaSynthesis.metricsDir = lib.mkForce "{NET_ANCHOR_METRICS}"; }}',
                        "config.services.monitoring.nodeExporter.textfileDirectories")
        self.assertEqual(1, shared.count(NET_ANCHOR_METRICS))
        self.assertEqual(len(set(shared)), len(shared))

    def test_disabled_declares_no_agent_or_alert(self):
        got = studio("{ sggMantaSynthesis.enable = lib.mkForce false; }", """{
          agent = config.launchd.user.agents ? pi-durable-sgg-manta-synthesis;
          alerts = builtins.filter (r: lib.hasPrefix "SggMantaSynthesis" r.alert) config.services.monitoring.extraAlertRules;
        }""")
        self.assertEqual({"agent": False, "alerts": []}, got)

    def test_refuses_unsafe_paths_and_out_of_range_times(self):
        accepted, vault, state = failures(
            "{ }",
            '{ sggMantaSynthesis.vaultDir = lib.mkForce "/Users/bryan/a b"; }',
            '{ sggMantaSynthesis.stateDir = lib.mkForce "relative"; }',
        )
        self.assertEqual([], accepted)
        for failed in (vault, state):
            self.assertTrue(any("sggMantaSynthesis.vaultDir, stateDir and metricsDir must be normalized" in m
                                for m in failed), failed)
        result = subprocess.run(["nix", "eval", "--impure", "--expr",
                                 studio_expr("{ sggMantaSynthesis.hour = lib.mkForce 24; }", SYNTHESIS + ".StartCalendarInterval")],
                                cwd=REPO, text=True, capture_output=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("sggMantaSynthesis.hour", result.stderr)


SB_SYNTHESIS = "config.launchd.user.agents.pi-durable-second-brain-manta-synthesis.serviceConfig"


class SecondBrainMantaSynthesis(unittest.TestCase):
    """The overnight second-brain Manta synthesis agent."""

    def test_studio_runs_it_nightly_on_nix_node(self):
        agent = studio("{ }", SB_SYNTHESIS)
        self.assertEqual("org.nixos.pi-durable-second-brain-manta-synthesis", agent["Label"])
        node, *rest = agent["ProgramArguments"]
        self.assertRegex(node, r"^/nix/store/[a-z0-9]{32}-nodejs-slim-24[^/]*/bin/node$")
        self.assertEqual([
            f"{DEPLOYMENT}/dist/workspaces/second-brain/src/manta-synthesis/main.js", "run",
            "--vault-dir", f"{HOME}/second-brain",
            "--state-dir", f"{HOME}/.local/state/pi-durable/second-brain-host/manta-synthesis",
            "--metrics-dir", SYNTHESIS_METRICS,
        ], rest)
        self.assertEqual({
            "HOME": HOME,
            "PATH": f"{HOME}/.local/share/uv/tools/supernote/bin:/opt/homebrew/bin:/run/current-system/sw/bin:/usr/bin:/bin",
        }, agent["EnvironmentVariables"])
        self.assertEqual([{"Hour": 2, "Minute": 5, "Day": None, "Month": None, "Weekday": None}],
                         agent["StartCalendarInterval"])
        self.assertIsNone(agent["RunAtLoad"])
        self.assertIsNone(agent["KeepAlive"])
        self.assertIsNone(agent["StartInterval"])
        self.assertEqual("Background", agent["ProcessType"])
        self.assertTrue(agent["LowPriorityIO"])
        self.assertEqual(10, agent["Nice"])
        self.assertEqual(180, agent["ExitTimeOut"])
        self.assertEqual("/tmp/pi-durable-second-brain-manta-synthesis.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-second-brain-manta-synthesis.error.log", agent["StandardErrorPath"])

    def test_schedule_follows_hour_and_minute(self):
        got = studio("{ secondBrainMantaSynthesis.hour = lib.mkForce 23; secondBrainMantaSynthesis.minute = lib.mkForce 45; }",
                     f"map (i: {{ inherit (i) Hour Minute; }}) {SB_SYNTHESIS}.StartCalendarInterval")
        self.assertEqual([{"Hour": 23, "Minute": 45}], got)

    def test_alert_and_metrics_dir_once(self):
        got = studio("{ }", """{
          rules = map (r: { inherit (r) alert expr labels; for = r."for" or null; })
            (builtins.filter (r: lib.hasPrefix "SecondBrainMantaSynthesis" r.alert) config.services.monitoring.extraAlertRules);
          dirs = config.services.monitoring.nodeExporter.textfileDirectories;
        }""")
        self.assertEqual([
            {"alert": "SecondBrainMantaSynthesisFailed", "expr": "second_brain_manta_synthesis_success == 0",
             "labels": {"severity": "warning"}, "for": None},
            {"alert": "SecondBrainMantaSynthesisOverdue",
             "expr": "time() - second_brain_manta_synthesis_last_success_timestamp_seconds > 129600",
             "labels": {"severity": "warning"}, "for": "15m"},
        ], got["rules"])
        # Shares the SGG synthesis's (and the Private Cloud's) directory: passed once.
        self.assertEqual(1, got["dirs"].count(SYNTHESIS_METRICS))
        moved = studio(f'{{ secondBrainMantaSynthesis.metricsDir = lib.mkForce "{HOME}/second-brain-synthesis-metrics"; }}',
                       "config.services.monitoring.nodeExporter.textfileDirectories")
        self.assertEqual(1, moved.count(f"{HOME}/second-brain-synthesis-metrics"))
        self.assertEqual(1, moved.count(SYNTHESIS_METRICS))
        self.assertEqual(len(set(moved)), len(moved))

    def test_disabled_declares_no_agent_or_alert(self):
        got = studio("{ secondBrainMantaSynthesis.enable = lib.mkForce false; }", """{
          agent = config.launchd.user.agents ? pi-durable-second-brain-manta-synthesis;
          sgg = config.launchd.user.agents ? pi-durable-sgg-manta-synthesis;
          alerts = builtins.filter (r: lib.hasPrefix "SecondBrainMantaSynthesis" r.alert) config.services.monitoring.extraAlertRules;
        }""")
        self.assertEqual({"agent": False, "sgg": True, "alerts": []}, got)

    def test_refuses_unsafe_paths_and_out_of_range_times(self):
        accepted, vault, state, metrics = failures(
            "{ }",
            '{ secondBrainMantaSynthesis.vaultDir = lib.mkForce "/Users/bryan/a b"; }',
            '{ secondBrainMantaSynthesis.stateDir = lib.mkForce "relative"; }',
            '{ secondBrainMantaSynthesis.metricsDir = lib.mkForce "/Users/bryan/../metrics"; }',
        )
        self.assertEqual([], accepted)
        for failed in (vault, state, metrics):
            self.assertTrue(any("secondBrainMantaSynthesis.vaultDir, stateDir and metricsDir must be normalized" in m
                                for m in failed), failed)
        result = subprocess.run(["nix", "eval", "--impure", "--expr",
                                 studio_expr("{ secondBrainMantaSynthesis.hour = lib.mkForce 24; }",
                                             SB_SYNTHESIS + ".StartCalendarInterval")],
                                cwd=REPO, text=True, capture_output=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("secondBrainMantaSynthesis.hour", result.stderr)


AGENT_TABS = "config.launchd.user.agents.pi-durable-sgg-agent-tabs.serviceConfig"
AGENT_TABS_METRICS = f"{HOME}/.local/state/supernote-private-cloud/metrics"
# `rex` is in the Rex Server app bundle, neither ~/.local/bin nor Homebrew.
REX_SERVER_BIN = f"{HOME}/Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS"
AGENT_TABS_WRAPPER = 'lib.findFirst (p: (p.name or "") == "sgg-agent-tabs") null config.environment.systemPackages'
AGENT_TABS_ALERTS = """map (r: { inherit (r) alert expr labels annotations; for = r."for" or null; })
  (builtins.filter (r: lib.hasPrefix "SggAgentTabs" r.alert) config.services.monitoring.extraAlertRules)"""


@cache
def agent_tabs_wrapper(settings="{ }"):
    """The built `sgg-agent-tabs` wrapper script's text."""
    out = nix("build", "--no-link", "--print-out-paths", "--impure", "--expr", studio_expr(settings, AGENT_TABS_WRAPPER))
    return (Path(out.strip().splitlines()[-1]) / "bin" / "sgg-agent-tabs").read_text()


class SggAgentTabs(unittest.TestCase):
    """The SGG Rex Agent Tabs reconciler, its command and its alerts."""

    DEFAULT_ARGS = [
        f"{DEPLOYMENT}/dist/workspaces/sgg/src/agent-tabs/main.js", "reconcile",
        "--session", "SGG Agent Tabs",
        "--rex-server", f"unix://{HOME}/.local/state/pi-durable/sgg-rex/server.sock",
        "--prep-dir", f"{HOME}/.local/state/pi-durable/sgg-host/prep",
        "--private-dir", f"{HOME}/.local/state/pi-durable/sgg-prep-host",
        "--state-dir", f"{HOME}/.local/state/pi-durable/sgg-prep-host/agent-tabs",
        "--vault-dir", f"{HOME}/code/sgg/vault",
        "--sgg-dir", f"{HOME}/code/sgg",
        "--agent-config", f"{HOME}/code/dotfiles/dot-agents/agent-config.json",
        "--metrics-dir", AGENT_TABS_METRICS,
    ]
    DEFAULT_ENV = {
        "SGG_REX_SERVER": f"unix://{HOME}/.local/state/pi-durable/sgg-rex/server.sock",
        "SGG_AGENT_TABS_SESSION": "SGG Agent Tabs",
        "SGG_PREP_DIR": f"{HOME}/.local/state/pi-durable/sgg-host/prep",
        "SGG_PREP_PRIVATE_DIR": f"{HOME}/.local/state/pi-durable/sgg-prep-host",
        "SGG_AGENT_TABS_STATE_DIR": f"{HOME}/.local/state/pi-durable/sgg-prep-host/agent-tabs",
        "SGG_VAULT_DIR": f"{HOME}/code/sgg/vault",
        "SGG_CHECKOUT_DIR": f"{HOME}/code/sgg",
        "AGENT_CONFIG_PATH": f"{HOME}/code/dotfiles/dot-agents/agent-config.json",
    }

    def test_studio_enables_it(self):
        self.assertTrue(studio("{ }", "config.services.pi-durable.sggAgentTabs.enable"))

    def test_studio_runs_it_every_two_minutes_on_nix_node(self):
        agent = studio("{ }", AGENT_TABS)
        self.assertEqual("org.nixos.pi-durable-sgg-agent-tabs", agent["Label"])
        node, *rest = agent["ProgramArguments"]
        self.assertRegex(node, r"^/nix/store/[a-z0-9]{32}-nodejs-slim-24[^/]*/bin/node$")
        self.assertEqual(self.DEFAULT_ARGS, rest)
        self.assertEqual({
            "HOME": HOME,
            "PATH": ":".join([f"{HOME}/.local/bin", "/opt/homebrew/bin", REX_SERVER_BIN,
                              "/run/current-system/sw/bin", "/usr/bin", "/bin"]),
        }, agent["EnvironmentVariables"])
        self.assertIn(REX_SERVER_BIN, agent["EnvironmentVariables"]["PATH"].split(":"))
        self.assertEqual(120, agent["StartInterval"])
        self.assertIs(True, agent["RunAtLoad"])
        self.assertIsNone(agent["KeepAlive"])
        self.assertIsNone(agent["StartCalendarInterval"])
        self.assertEqual("Background", agent["ProcessType"])
        self.assertIs(True, agent["LowPriorityIO"])
        self.assertEqual(10, agent["Nice"])
        self.assertEqual(60, agent["ExitTimeOut"])
        self.assertEqual("/tmp/pi-durable-sgg-agent-tabs.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-sgg-agent-tabs.error.log", agent["StandardErrorPath"])

    def test_plist_and_wrapper_carry_no_secret(self):
        agent = json.dumps(studio("{ }", AGENT_TABS)).lower()
        wrapper = agent_tabs_wrapper().lower()
        for text in (agent, wrapper):
            for word in ("token", "secret", "password", "api_key", "apikey", ".secrets", ".env"):
                self.assertNotIn(word, text)

    def test_options_reach_the_arguments(self):
        agent = studio(
            '{ sggAgentTabs = { intervalSeconds = lib.mkForce 300; sessionLabel = lib.mkForce "Agent Tabs Two"; '
            f'stateDir = lib.mkForce "{HOME}/agent-tabs-state"; rexSocketPath = lib.mkForce "{HOME}/rex.sock"; }}; }}',
            AGENT_TABS)
        args = agent["ProgramArguments"]
        self.assertEqual(300, agent["StartInterval"])
        self.assertEqual("Agent Tabs Two", args[args.index("--session") + 1])
        self.assertEqual(f"{HOME}/agent-tabs-state", args[args.index("--state-dir") + 1])
        self.assertEqual(f"unix://{HOME}/rex.sock", args[args.index("--rex-server") + 1])

    def test_wrapper_is_on_the_system_path(self):
        got = studio("{ }", """{
          names = map (p: p.name or "") config.environment.systemPackages;
        }""")
        self.assertEqual(1, got["names"].count("sgg-agent-tabs"))
        text = agent_tabs_wrapper()
        self.assertRegex(text, r"(?m)^exec /nix/store/[a-z0-9]{32}-nodejs-slim-24[^/ ]*/bin/node "
                               + re.escape(f"{DEPLOYMENT}/dist/workspaces/sgg/src/agent-tabs/main.js") + r' "\$@"$')

    def run_wrapper(self, env, *args):
        """The wrapper with its `exec node main.js` swapped for a printer of its environment and arguments."""
        text = agent_tabs_wrapper()
        lines = text.rstrip("\n").splitlines()
        self.assertTrue(lines[-1].startswith("exec "), lines[-1])
        probe = "\n".join(lines[:-1] + ['for name in ' + " ".join(self.DEFAULT_ENV) + '; do printf "%s=%s\\n" "$name" "${!name}"; done',
                                         'printf "ARG=%s\\n" "$@"'])
        result = subprocess.run(["bash", "-c", probe, "sgg-agent-tabs", *args], text=True, capture_output=True,
                                env={"PATH": os.environ["PATH"], **env})
        self.assertEqual(0, result.returncode, result.stderr)
        out = result.stdout.splitlines()
        return dict(l.split("=", 1) for l in out if not l.startswith("ARG=")), [l[4:] for l in out if l.startswith("ARG=")]

    def test_wrapper_sets_defaults_and_keeps_callers_values_and_arguments(self):
        got, args = self.run_wrapper({}, "open-pr", "--repo", "HHS/simpler-grants-gov", "a b")
        self.assertEqual(self.DEFAULT_ENV, got)
        self.assertEqual(["open-pr", "--repo", "HHS/simpler-grants-gov", "a b"], args)
        got, _ = self.run_wrapper({"SGG_AGENT_TABS_SESSION": "Other", "SGG_REX_SERVER": "unix:///tmp/x.sock"})
        self.assertEqual("Other", got["SGG_AGENT_TABS_SESSION"])
        self.assertEqual("unix:///tmp/x.sock", got["SGG_REX_SERVER"])
        self.assertEqual(self.DEFAULT_ENV["SGG_VAULT_DIR"], got["SGG_VAULT_DIR"])

    def test_alerts_and_metrics_dir_once(self):
        got = studio("{ }", f"""{{
          rules = {AGENT_TABS_ALERTS};
          dirs = config.services.monitoring.nodeExporter.textfileDirectories;
        }}""")
        rules = {r["alert"]: r for r in got["rules"]}
        self.assertEqual(["SggAgentTabsFailed", "SggAgentTabsOverdue"], [r["alert"] for r in got["rules"]])
        self.assertEqual("sgg_agent_tabs_success == 0", rules["SggAgentTabsFailed"]["expr"])
        self.assertEqual("time() - sgg_agent_tabs_last_success_timestamp_seconds > 900", rules["SggAgentTabsOverdue"]["expr"])
        for r in got["rules"]:
            self.assertEqual("10m", r["for"])
            self.assertEqual({"severity": "warning"}, r["labels"])
        self.assertIn("/tmp/pi-durable-sgg-agent-tabs.error.log", rules["SggAgentTabsFailed"]["annotations"]["description"])
        self.assertIn("sgg-agent-tabs doctor", rules["SggAgentTabsFailed"]["annotations"]["description"])
        self.assertIn("launchctl print gui/$(id -u)/org.nixos.pi-durable-sgg-agent-tabs",
                      rules["SggAgentTabsOverdue"]["annotations"]["description"])
        # Shared with the synthesis and the Private Cloud: passed once.
        self.assertEqual(1, got["dirs"].count(AGENT_TABS_METRICS))
        self.assertEqual(len(set(got["dirs"])), len(got["dirs"]))
        moved = studio(f'{{ sggAgentTabs.metricsDir = lib.mkForce "{HOME}/agent-tabs-metrics"; }}',
                       "config.services.monitoring.nodeExporter.textfileDirectories")
        self.assertEqual(1, moved.count(f"{HOME}/agent-tabs-metrics"))

    def test_rules_pass_promtool_and_fire_as_written(self):
        promtool, rule_file, by_name = NetAnchorAlerts.rules()
        self.assertIn("SggAgentTabsFailed", by_name)
        self.assertIn("SggAgentTabsOverdue", by_name)
        result = subprocess.run([promtool, "check", "rules", rule_file], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        target = 'instance="localhost:9100",job="node_exporter"'
        def series(name, values):
            return {"series": f"{name}{{{target}}}", "values": values}
        # Healthy for 10 minutes, then failing passes; the success stamp stops at 600 s.
        failing = [series("sgg_agent_tabs_success", "1x10 0x40"),
                   series("sgg_agent_tabs_last_success_timestamp_seconds", "0+60x10 600x40")]
        healthy = [series("sgg_agent_tabs_success", "1x50"),
                   series("sgg_agent_tabs_last_success_timestamp_seconds", "0+60x50")]
        def alert(name, *expectations):
            return [{"eval_time": t, "alertname": name, "exp_alerts": e} for t, e in expectations]
        def firing(name, shown=""):
            annotations = {k: v.replace("{{ $value | humanizeDuration }}", shown)
                           for k, v in by_name[name]["annotations"].items()}
            return [{"exp_labels": {"instance": "localhost:9100", "job": "node_exporter", "severity": "warning"},
                     "exp_annotations": annotations}]
        spec = {"rule_files": [rule_file], "evaluation_interval": "1m", "tests": [
            {"interval": "1m", "input_series": failing, "alert_rule_test":
                alert("SggAgentTabsFailed", ("15m", []), ("21m", firing("SggAgentTabsFailed")))
                # 600 s stamp: over 900 s old from 25m, then 10m pending.
                + alert("SggAgentTabsOverdue", ("30m", []), ("36m", firing("SggAgentTabsOverdue", "26m 0s")))},
            {"interval": "1m", "input_series": healthy, "alert_rule_test":
                alert("SggAgentTabsFailed", ("45m", [])) + alert("SggAgentTabsOverdue", ("45m", []))},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            spec_file = Path(tmp) / "t.json"
            spec_file.write_text(json.dumps(spec))
            result = subprocess.run([promtool, "test", "rules", str(spec_file)], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_template_braces_in_session_label_stay_literal(self):
        label = "SGG {{ bad }} Tabs"
        out = nix("build", "--no-link", "--print-out-paths", "--impure", "--expr", studio_expr(
            f'{{ sggAgentTabs.sessionLabel = lib.mkForce "SGG {{{{ bad }}}} Tabs"; }}', """
          let
            flagValue = flag: args: lib.removePrefix flag (lib.findFirst (lib.hasPrefix flag) null args);
          in pkgs.writeText "agent-tabs-alert-paths.json" (builtins.toJSON {
            prometheusConfig = flagValue "--config.file=" config.launchd.daemons.prometheus.serviceConfig.ProgramArguments;
            promtool = "${pkgs.prometheus.cli}/bin/promtool";
            label = config.services.pi-durable.sggAgentTabs.sessionLabel;
          })
        """))
        paths = json.loads(Path(out.strip().splitlines()[-1]).read_text())
        self.assertEqual(label, paths["label"])
        promtool = paths["promtool"]
        rule_file = json.loads(Path(paths["prometheusConfig"]).read_text())["rule_files"][0]
        result = subprocess.run([promtool, "check", "rules", rule_file], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        by_name = {r["alert"]: r for g in json.loads(Path(rule_file).read_text())["groups"] for r in g["rules"]}
        rendered = {k: v.replace('{{ "{{" }}', "{{") for k, v in by_name["SggAgentTabsFailed"]["annotations"].items()}
        self.assertIn(f"`{label}` Rex session", rendered["description"])
        target = 'instance="localhost:9100",job="node_exporter"'
        spec = {"rule_files": [rule_file], "evaluation_interval": "1m", "tests": [{
            "interval": "1m",
            "input_series": [{"series": f"sgg_agent_tabs_success{{{target}}}", "values": "0x20"}],
            "alert_rule_test": [{"eval_time": "15m", "alertname": "SggAgentTabsFailed", "exp_alerts": [{
                "exp_labels": {"instance": "localhost:9100", "job": "node_exporter", "severity": "warning"},
                "exp_annotations": rendered}]}]}]}
        with tempfile.TemporaryDirectory() as tmp:
            spec_file = Path(tmp) / "t.json"
            spec_file.write_text(json.dumps(spec))
            result = subprocess.run([promtool, "test", "rules", str(spec_file)], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_independent_of_the_paused_host_service_and_off_when_disabled(self):
        self.assertIn("pi-durable-sgg-agent-tabs", studio("{ enable = lib.mkForce false; }", SUMMARY)["agents"])
        got = studio("{ sggAgentTabs.enable = lib.mkForce false; }", f"""{{
          agent = config.launchd.user.agents ? pi-durable-sgg-agent-tabs;
          wrapper = {AGENT_TABS_WRAPPER} != null;
          alerts = {AGENT_TABS_ALERTS};
        }}""")
        self.assertEqual({"agent": False, "wrapper": False, "alerts": []}, got)

    def test_refuses_out_of_range_interval_unsafe_paths_and_bad_session_labels(self):
        accepted, interval, space, dotdot, meta, relative, socket_meta, empty, dash, newline = failures(
            "{ }",
            "{ sggAgentTabs.intervalSeconds = lib.mkForce 59; }",
            '{ sggAgentTabs.stateDir = lib.mkForce "/Users/bryan/agent tabs"; }',
            '{ sggAgentTabs.vaultDir = lib.mkForce "/Users/bryan/code/../sgg/vault"; }',
            '{ sggAgentTabs.prepDir = lib.mkForce "/Users/bryan/prep;rm"; }',
            '{ sggAgentTabs.agentConfigPath = lib.mkForce "agent-config.json"; }',
            '{ sggAgentTabs.rexSocketPath = lib.mkForce "/Users/bryan/$(id).sock"; }',
            '{ sggAgentTabs.sessionLabel = lib.mkForce ""; }',
            '{ sggAgentTabs.sessionLabel = lib.mkForce "--help"; }',
            '{ sggAgentTabs.sessionLabel = lib.mkForce "SGG\\nAgent Tabs"; }',
        )
        self.assertEqual([], accepted)
        self.assertTrue(any("sggAgentTabs.intervalSeconds must be between 60 and 300" in m for m in interval), interval)
        for failed in (space, dotdot, meta, relative, socket_meta):
            self.assertTrue(any("sggAgentTabs.rexSocketPath, prepDir, privateDir, stateDir" in m and "normalized absolute paths" in m
                                for m in failed), failed)
        for failed in (empty, dash, newline):
            self.assertTrue(any("sggAgentTabs.sessionLabel must be non-empty" in m for m in failed), failed)
        low_ok, high_ok, too_high = failures(
            "{ sggAgentTabs.intervalSeconds = lib.mkForce 60; }",
            "{ sggAgentTabs.intervalSeconds = lib.mkForce 300; }",
            "{ sggAgentTabs.intervalSeconds = lib.mkForce 301; }",
        )
        self.assertEqual([], low_ok)
        self.assertEqual([], high_ok)
        self.assertTrue(any("sggAgentTabs.intervalSeconds must be between 60 and 300" in m for m in too_high), too_high)


ROUTINES_PROXY = f"{AGENTS}.pi-durable-routines-proxy.serviceConfig"
ROUTINES_SYNC = f"{AGENTS}.pi-durable-routines-sync.serviceConfig"
ROUTINES_SOURCE = f"{HOME}/Library/Mobile Documents/iCloud~com~snowboardtechie~routine-runner/Documents"
ROUTINES_METRICS = f"{HOME}/.local/state/supernote-private-cloud/metrics"
ROUTINES_PROXY_LAUNCHER = "/usr/local/libexec/pi-durable-routines-proxy/launcher"
ROUTINES_SYNC_LAUNCHER = "/usr/local/libexec/pi-durable-routines-sync/launcher"
ROUTINES_PROXY_RUN = 'builtins.readFile config.environment.etc."pi-durable-routines-proxy/run.sh".source'
ROUTINES_SYNC_RUN = 'builtins.readFile config.environment.etc."pi-durable-routines-sync/run.sh".source'
MODEL_PROXY_NODE = f"builtins.head {AGENTS}.pi-durable-model-proxy.serviceConfig.ProgramArguments"
EXTRA_ACTIVATION = "config.system.activationScripts.extraActivation.text"


def routines_launcher_activation(name, label):
    """The `_hardenedLauncher.nix` activation lines that must reach extraActivation for one launcher."""
    return [
        f'/usr/bin/install -d -m 0755 -o root -g wheel "/usr/local/libexec/{name}"',
        f'/usr/bin/codesign --force --sign - --options runtime --identifier com.snowboardtechie.{name}-launcher "/usr/local/libexec/{name}/launcher.tmp"',
        f'{name.replace("-", "_")}_current_rev=$(/bin/cat "/usr/local/libexec/{name}/launcher.rev" 2>/dev/null || true)',
        f'/bin/launchctl bootout "gui/${name.replace("-", "_")}_uid/{label}"',
    ]


# Every pf anchor on Studio, by its rules file expression.
EVERY_PF_RULES_FILE = {
    "sandbox": PF_RULES,
    "planning": PLANNING_PF_RULES_FILE,
    "planningSandbox": PLANNING_SANDBOX_PF_RULES_FILE,
    "sggService": SGG_SERVICE_PF_RULES_FILE,
    "sggSandbox": SGG_SANDBOX_PF_RULES_FILE,
    "secondBrainService": SECOND_BRAIN_SERVICE_PF_RULES_FILE,
    "secondBrainSandbox": SECOND_BRAIN_SANDBOX_PF_RULES_FILE,
}


class Routines(unittest.TestCase):
    """Routine Runner's Routines proxy (8905) and vault sync (durable-pi-workspace vault 2026-12-20 routine-runner plan)."""

    def test_proxy_commissioned_on_studio_and_off_by_default(self):
        self.assertEqual(
            {"enable": True, "port": 8905, "configFile": f"{HOME}/.config/pi-durable/routines-proxy.json", "pass": True},
            studio("{ }", "{ inherit (config.services.pi-durable.routinesProxy) enable port configFile; pass = config.services.pi-durable.secondBrainServiceNetwork.routinesProxy; }"),
        )
        self.assertEqual(
            {"enable": False, "port": 8905, "pass": False, "sync": False, "interval": 900},
            studio("{ }", f'let o = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio.options.services.pi-durable; in {{ enable = o.routinesProxy.enable.default; port = o.routinesProxy.port.default; pass = o.secondBrainServiceNetwork.routinesProxy.default; sync = o.routinesSync.enable.default; interval = o.routinesSync.intervalSeconds.default; }}'),
        )

    def test_proxy_agent_runs_its_hardened_launcher_and_the_run_script_execs_nix_node(self):
        agent = studio("{ }", ROUTINES_PROXY)
        self.assertEqual("org.nixos.pi-durable-routines-proxy", agent["Label"])
        # launchd starts only the stable launcher path that holds the TCC grant; no environment in the plist.
        self.assertEqual([ROUTINES_PROXY_LAUNCHER], agent["ProgramArguments"])
        self.assertIsNone(agent["EnvironmentVariables"])
        self.assertIsNone(agent["WorkingDirectory"])
        self.assertIs(True, agent["RunAtLoad"])
        self.assertIs(True, agent["KeepAlive"])
        self.assertEqual("/tmp/pi-durable-routines-proxy.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-routines-proxy.error.log", agent["StandardErrorPath"])
        node = studio("{ }", MODEL_PROXY_NODE)
        self.assertRegex(node, r"^/nix/store/[0-9a-z]{32}-nodejs-slim-24\.[0-9.]+/bin/node$")
        self.assertEqual(
            "set -euo pipefail\n"
            "cd /\n"
            f"export HOME={HOME}\n"
            f"exec {node} {DEPLOYMENT}/dist/workspaces/proxies/src/routines-main.js serve --config {HOME}/.config/pi-durable/routines-proxy.json\n",
            studio("{ }", ROUTINES_PROXY_RUN),
        )
        custom = '{ routinesProxy.configFile = lib.mkForce "/Users/bryan/.config/pi-durable/custom-routines.json"; }'
        self.assertTrue(studio(custom, ROUTINES_PROXY_RUN).endswith(" serve --config /Users/bryan/.config/pi-durable/custom-routines.json\n"))

    def test_launchers_install_through_extra_activation_beside_the_rest(self):
        activation = studio("{ }", EXTRA_ACTIVATION)
        for name, label in (("pi-durable-routines-proxy", "org.nixos.pi-durable-routines-proxy"),
                            ("pi-durable-routines-sync", "org.nixos.pi-durable-routines-sync")):
            with self.subTest(name):
                for line in routines_launcher_activation(name, label):
                    self.assertEqual(1, activation.count(line), line)
        self.assertIn("re-grant Full Disk Access if the Routines proxy reports Operation not permitted or hangs on iCloud Drive.", activation)
        self.assertIn("re-grant Full Disk Access if Routine Runner vault sync reports Operation not permitted or hangs on iCloud Drive.", activation)
        # The other activation blocks stay: Node's firewall exception and the second-brain service anchor's loader.
        self.assertEqual(1, activation.count(NODE_FIREWALL))
        self.assertIn("# === pi-durable second-brain service network isolation (pf) ===", activation)
        # Off: neither launcher, run script nor agent.
        off = studio(
            "{ routinesProxy.enable = lib.mkForce false; secondBrainServiceNetwork.routinesProxy = lib.mkForce false; routinesSync.enable = lib.mkForce false; }",
            f"""{{
              activation = {EXTRA_ACTIVATION};
              etc = builtins.filter (lib.hasPrefix "pi-durable-routines") (builtins.attrNames config.environment.etc);
              agents = builtins.filter (lib.hasPrefix "pi-durable-routines") (builtins.attrNames config.launchd.user.agents);
            }}""",
        )
        self.assertNotIn("/usr/local/libexec/pi-durable-routines", off["activation"])
        self.assertEqual([], off["etc"])
        self.assertEqual([], off["agents"])
        self.assertEqual(
            ["pi-durable-routines-proxy/run.sh", "pi-durable-routines-sync/run.sh"],
            studio("{ }", 'builtins.filter (lib.hasPrefix "pi-durable-routines") (builtins.attrNames config.environment.etc)'),
        )

    def test_proxy_alone_grants_nix_node_its_one_firewall_exception(self):
        node = studio("{ }", MODEL_PROXY_NODE)
        others_off = NO_CAPABILITY_PROXIES.replace("routinesProxy.enable = lib.mkForce false;", "")
        only = (
            f"{{ modelProxy.enable = lib.mkForce false; githubProxy.enable = lib.mkForce false; {NO_PLANNING} "
            f"{others_off} routinesProxy.enable = lib.mkForce true; }}"
        )
        s = studio(only, SUMMARY)
        self.assertEqual([], s["failed"])
        self.assertIn("pi-durable-routines-proxy", s["agents"])
        self.assertEqual(1, s["activation"].count(NODE_FIREWALL))
        self.assertEqual(1, s["activation"].count(f"socketfilterfw --add {node} "))
        none = only.replace("routinesProxy.enable = lib.mkForce true;", "routinesProxy.enable = lib.mkForce false;")
        s_none = studio(none, SUMMARY)
        self.assertEqual([], s_none["failed"])
        self.assertNotIn("pi-durable-routines-proxy", s_none["agents"])
        self.assertEqual(0, s_none["activation"].count(NODE_FIREWALL))

    def test_8905_passed_only_on_second_brains_service_network(self):
        rules = {name: studio("{ }", f"builtins.readFile {expr}") for name, expr in EVERY_PF_RULES_FILE.items()}
        self.assertEqual(SECOND_BRAIN_SERVICE_PF_RULES, rules["secondBrainService"])
        self.assertIn(
            "pass in quick inet proto tcp from { 192.168.133.0/24 } to 192.168.133.1 port 8905 flags S/SA keep state\n",
            rules["secondBrainService"],
        )
        for name, text in rules.items():
            if name != "secondBrainService":
                with self.subTest(anchor=name):
                    self.assertNotIn("port 8905 ", text)
        # With the pass off (the proxy still running), second-brain's service anchor drops 8905 too.
        off = studio("{ secondBrainServiceNetwork.routinesProxy = lib.mkForce false; }", f"builtins.readFile {SECOND_BRAIN_SERVICE_PF_RULES_FILE}")
        self.assertEqual(SECOND_BRAIN_SERVICE_PF_RULES.replace(
            "pass in quick inet proto tcp from { 192.168.133.0/24 } to 192.168.133.1 port 8905 flags S/SA keep state\n", ""), off)
        # A moved port follows into the pass.
        moved = studio("{ routinesProxy.port = lib.mkForce 9905; }", f"builtins.readFile {SECOND_BRAIN_SERVICE_PF_RULES_FILE}")
        self.assertIn("to 192.168.133.1 port 9905 flags", moved)
        self.assertNotIn("port 8905 ", moved)

    def test_every_other_vm_network_refuses_8905(self):
        # Smuggling 8905 through an unrelated network's pass is refused, with the proxy on or off.
        off = "routinesProxy.enable = lib.mkForce false; secondBrainServiceNetwork.routinesProxy = lib.mkForce false;"
        cases = []
        for extra in ("", off):
            cases += [
                ("services.pi-durable.planning.workspaceRelayPorts must differ",
                 f"{{ {extra} planning.workspaceRelayPorts = lib.mkForce [ 8896 8905 ]; }}"),
                ("services.pi-durable.planningSandbox.sandboxProxy.port must differ",
                 f"{{ {extra} planningSandbox.sandboxProxy.port = lib.mkForce 8905; }}"),
                ("must differ from each other and from modelProxy.port",
                 f"{{ {extra} sggSandboxNetwork.sandboxProxy.port = lib.mkForce 8905; }}"),
                ("must differ from each other and from modelProxy.port",
                 f"{{ {extra} sggSandboxNetwork.replayProxy.port = lib.mkForce 8905; }}"),
                ("services.pi-durable.sggServiceNetwork passes modelProxy.port",
                 f"{{ {extra} sggServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 8905 ]; }}"),
                ("secondBrainSandboxNetwork.sandboxProxy.port and forgeBroker.port must differ",
                 f"{{ {extra} secondBrainSandboxNetwork.sandboxProxy.port = lib.mkForce 8905; }}"),
            ]
        # On second-brain's service network itself, a port forwarder on 8905 is refused whether or not the pass is on.
        cases += [
            ("secondBrainServiceNetwork passes modelProxy.port, forgeBroker.port, portForwarderPorts and enabled capability proxy ports",
             "{ secondBrainServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 8905 ]; }"),
            ("secondBrainServiceNetwork passes modelProxy.port, forgeBroker.port, portForwarderPorts and enabled capability proxy ports",
             "{ secondBrainServiceNetwork.routinesProxy = lib.mkForce false; secondBrainServiceNetwork.portForwarderPorts = lib.mkForce [ 8896 8905 ]; }"),
        ]
        results = failures(*(settings for _, settings in cases))
        for (expected, settings), failed in zip(cases, results):
            with self.subTest(settings=settings):
                self.assertTrue(any(expected in m for m in failed), failed)

    def test_proxy_refuses_bad_paths_collisions_and_missing_dependencies(self):
        cases = [
            ("services.pi-durable.routinesProxy requires services.pi-durable.enable",
             "{ enable = lib.mkForce false; }"),
            ("services.pi-durable.secondBrainServiceNetwork.routinesProxy requires services.pi-durable.routinesProxy.enable and secondBrainServiceNetwork.enable",
             "{ routinesProxy.enable = lib.mkForce false; }"),
            ("services.pi-durable.secondBrainServiceNetwork.routinesProxy requires services.pi-durable.routinesProxy.enable and secondBrainServiceNetwork.enable",
             "{ secondBrainServiceNetwork.enable = lib.mkForce false; secondBrainSandboxNetwork.enable = lib.mkForce false; }"),
            ("services.pi-durable.routinesProxy.configFile must differ",
             '{ routinesProxy.configFile = lib.mkForce "/Users/bryan/.config/pi-durable/search-proxy.json"; }'),
        ] + [
            ("services.pi-durable.routinesProxy.configFile must be a normalized absolute path",
             f"{{ routinesProxy.configFile = lib.mkForce {bad}; }}")
            for bad in BAD_PATHS
        ] + [
            ("services.pi-durable.routinesProxy.port must differ", f"{{ routinesProxy.port = lib.mkForce {p}; }}")
            for p in (8888, 8889, 8892, 8893, 8894, 8899, 8900, 8790, 8791, 8792, 8896, 8897, 8898, 8901, 8903, 8904)
        ] + [
            ("services.pi-durable.calendarProxy.port must differ", "{ calendarProxy.port = lib.mkForce 8905; }"),
        ]
        results = failures(*(settings for _, settings in cases))
        for (expected, settings), failed in zip(cases, results):
            with self.subTest(settings=settings):
                self.assertTrue(any(expected in m for m in failed), failed)

    def test_sync_agent_runs_every_15_minutes_through_its_launcher_and_commits(self):
        agent = studio("{ }", ROUTINES_SYNC)
        self.assertEqual("org.nixos.pi-durable-routines-sync", agent["Label"])
        self.assertEqual([ROUTINES_SYNC_LAUNCHER], agent["ProgramArguments"])
        self.assertIsNone(agent["EnvironmentVariables"])
        self.assertEqual(900, agent["StartInterval"])
        self.assertIs(True, agent["RunAtLoad"])
        self.assertIsNone(agent["KeepAlive"])
        self.assertEqual("Background", agent["ProcessType"])
        self.assertIs(True, agent["LowPriorityIO"])
        self.assertEqual(10, agent["Nice"])
        self.assertEqual(120, agent["ExitTimeOut"])
        self.assertEqual("/tmp/pi-durable-routines-sync.log", agent["StandardOutPath"])
        self.assertEqual("/tmp/pi-durable-routines-sync.error.log", agent["StandardErrorPath"])
        node = studio("{ }", MODEL_PROXY_NODE)
        # git (system profile), gpg (Homebrew), ssh and brctl (/usr/bin); the source path quoted for its spaces.
        self.assertEqual(
            "set -euo pipefail\n"
            "cd /\n"
            f"export HOME={HOME}\n"
            "export PATH=/opt/homebrew/bin:/run/current-system/sw/bin:/usr/bin:/bin\n"
            f"exec {node} {DEPLOYMENT}/dist/workspaces/proxies/src/routines-sync-main.js sync "
            f"--source '{ROUTINES_SOURCE}' --vault {HOME}/second-brain --commit "
            f"--metrics-file {ROUTINES_METRICS}/routines-sync.prom\n",
            studio("{ }", ROUTINES_SYNC_RUN),
        )
        moved = studio("{ routinesSync.intervalSeconds = lib.mkForce 300; }", f"{ROUTINES_SYNC}.StartInterval")
        self.assertEqual(300, moved)

    def test_sync_run_script_parses_and_keeps_the_source_one_argument(self):
        built = nix(
            "build", "--impure", "--no-link", "--print-out-paths", "--expr",
            studio_expr("{ }", 'config.environment.etc."pi-durable-routines-sync/run.sh".source'),
        ).strip().splitlines()[-1]
        subprocess.run(["/bin/bash", "-n", built], check=True)
        exec_line = [l for l in Path(built).read_text().splitlines() if l.startswith("exec ")][0]
        # Replace exec with printf so bash's own word splitting shows the argv node would get.
        argv = subprocess.run(["/bin/bash", "-c", "printf '%s\\n' " + exec_line[len("exec "):]],
                              text=True, capture_output=True, check=True).stdout.splitlines()
        self.assertEqual(["--source", ROUTINES_SOURCE], argv[3:5])

    def test_sync_is_independent_of_the_host_sgg_service_and_off_when_disabled(self):
        self.assertIn("pi-durable-routines-sync", studio("{ enable = lib.mkForce false; routinesProxy.enable = lib.mkForce false; secondBrainServiceNetwork.routinesProxy = lib.mkForce false; }", SUMMARY)["agents"])
        got = studio("{ routinesSync.enable = lib.mkForce false; }", """{
          agent = config.launchd.user.agents ? pi-durable-routines-sync;
          alerts = builtins.filter (r: lib.hasPrefix "RoutinesSync" r.alert) config.services.monitoring.extraAlertRules;
        }""")
        self.assertEqual({"agent": False, "alerts": []}, got)

    def test_sync_metrics_directory_once_and_alerts(self):
        got = studio("{ }", """{
          rules = map (r: { inherit (r) alert expr; for = r."for" or null; })
            (builtins.filter (r: lib.hasPrefix "RoutinesSync" r.alert) config.services.monitoring.extraAlertRules);
          dirs = config.services.monitoring.nodeExporter.textfileDirectories;
        }""")
        self.assertEqual([
            {"alert": "RoutinesSyncFailed", "expr": "routines_sync_success == 0", "for": "30m"},
            {"alert": "RoutinesSyncOverdue", "expr": "time() - routines_sync_last_run_timestamp_seconds > 2700 or absent(routines_sync_last_run_timestamp_seconds)", "for": "15m"},
        ], got["rules"])
        # Shared with the Manta synthesis and agent tabs: passed once.
        self.assertEqual(1, got["dirs"].count(ROUTINES_METRICS))
        moved = studio(f'{{ routinesSync.metricsFile = lib.mkForce "{HOME}/routines-metrics/routines-sync.prom"; }}',
                       "config.services.monitoring.nodeExporter.textfileDirectories")
        self.assertEqual(1, moved.count(f"{HOME}/routines-metrics"))

    def test_sync_refuses_bad_paths_and_intervals(self):
        cases = [
            ("routinesSync.intervalSeconds must be at least 60", "{ routinesSync.intervalSeconds = lib.mkForce 30; }"),
            ("routinesSync.vaultDir and metricsFile must be normalized", '{ routinesSync.vaultDir = lib.mkForce "/Users/bryan/second brain"; }'),
            ("routinesSync.vaultDir and metricsFile must be normalized", '{ routinesSync.vaultDir = lib.mkForce "relative"; }'),
            ("routinesSync.vaultDir and metricsFile must be normalized", '{ routinesSync.metricsFile = lib.mkForce "/Users/bryan/m/../x.prom"; }'),
            ("routinesSync.metricsFile must end in `.prom`", '{ routinesSync.metricsFile = lib.mkForce "/Users/bryan/metrics/routines.txt"; }'),
            ("routinesSync.sourceDir must be a normalized absolute path", '{ routinesSync.sourceDir = lib.mkForce "relative/Documents"; }'),
            ("routinesSync.sourceDir must be a normalized absolute path", '{ routinesSync.sourceDir = lib.mkForce "/Users/bryan/a;rm/Documents"; }'),
            ("routinesSync.sourceDir must be a normalized absolute path", '{ routinesSync.sourceDir = lib.mkForce "/Users/bryan/a\\nb"; }'),
            ("routinesSync.sourceDir must be a normalized absolute path", '{ routinesSync.sourceDir = lib.mkForce "/Users/bryan/ lead"; }'),
            ("routinesSync.sourceDir and vaultDir must not contain each other", '{ routinesSync.sourceDir = lib.mkForce "/Users/bryan/second-brain/routines"; }'),
            ("routinesSync.sourceDir and vaultDir must not contain each other", '{ routinesSync.vaultDir = lib.mkForce "/Users/bryan/Library"; routinesSync.sourceDir = lib.mkForce "/Users/bryan/Library/x"; }'),
        ]
        accepted, *results = failures("{ }", *(settings for _, settings in cases))
        self.assertEqual([], accepted)
        for (expected, settings), failed in zip(cases, results):
            with self.subTest(settings=settings):
                self.assertTrue(any(expected in m for m in failed), failed)


if __name__ == "__main__":
    unittest.main()
