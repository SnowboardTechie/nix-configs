#!/usr/bin/env python3
"""Studio's monitoring, Open WebUI, Ollama, Artifact Shelf and Manta bridge listeners stay off the LAN.

Every listener binds 127.0.0.1 except Alloy's syslog receiver (UDP 1514, for
Unraid). Grafana, Prometheus, the Alloy UI, the Artifact Shelf and the Manta
bridge are published tailnet-only over HTTPS through Tailscale Serve on their
own port numbers; Dashy (:8088/:8089) is retired on Studio in favor of `studio-rex` (#642).
"""
import json
import subprocess
import unittest
from functools import cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
STUDIO = "darwinConfigurations.studio.config"
TAILNET_HOST = "bryans-mac-studio.tail5ba690.ts.net"


def nix_eval_json(option):
    result = subprocess.run(
        ["nix", "eval", "--json", f".#{option}"],
        cwd=REPO,
        check=True,
        text=True,
        capture_output=True,
    )
    return json.loads(result.stdout)


@cache
def build_studio():
    result = subprocess.run(
        [
            "nix",
            "build",
            ".#darwinConfigurations.studio.system",
            "--no-link",
            "--print-out-paths",
        ],
        cwd=REPO,
        check=True,
        text=True,
        capture_output=True,
    )
    return Path(result.stdout.strip().splitlines()[-1])


@cache
def activation():
    return (build_studio() / "activate").read_text()


def program_arguments(kind, name):
    return nix_eval_json(f"{STUDIO}.launchd.{kind}.{name}.serviceConfig.ProgramArguments")


def flag_value(args, flag):
    values = [arg.split("=", 1)[1] for arg in args if arg.startswith(f"{flag}=")]
    if len(values) != 1:
        raise AssertionError(f"expected exactly one {flag} in {args}")
    return values[0]


class MonitoringListenerTests(unittest.TestCase):
    def test_metrics_listeners_bind_loopback(self):
        listeners = {
            ("daemons", "prometheus"): ("--web.listen-address", "127.0.0.1:9090"),
            ("daemons", "blackbox-exporter"): ("--web.listen-address", "127.0.0.1:9115"),
            ("user.agents", "node-exporter"): ("--web.listen-address", "127.0.0.1:9100"),
            ("user.agents", "alloy"): ("--server.http.listen-addr", "127.0.0.1:12345"),
        }
        for (kind, name), (flag, expected) in listeners.items():
            with self.subTest(service=name):
                self.assertEqual(expected, flag_value(program_arguments(kind, name), flag))

    def test_grafana_binds_loopback_with_its_tailnet_root_url(self):
        environment = nix_eval_json(
            f"{STUDIO}.launchd.user.agents.grafana.serviceConfig.EnvironmentVariables"
        )
        self.assertEqual("127.0.0.1", environment["GF_SERVER_HTTP_ADDR"])
        self.assertEqual(f"https://{TAILNET_HOST}:33000/", environment["GF_SERVER_ROOT_URL"])

    def test_prometheus_links_open_over_the_tailnet(self):
        self.assertEqual(
            f"https://{TAILNET_HOST}:9090/",
            flag_value(program_arguments("daemons", "prometheus"), "--web.external-url"),
        )

    def test_loki_http_and_grpc_bind_loopback(self):
        config_file = flag_value(program_arguments("user.agents", "loki"), "-config.file")
        build_studio()
        config = json.loads(Path(config_file).read_text())
        server = config["server"]
        self.assertEqual("127.0.0.1", server["http_listen_address"])
        self.assertEqual("127.0.0.1", server["grpc_listen_address"])
        self.assertEqual("127.0.0.1", config["common"]["instance_addr"])

    def test_only_alloy_syslog_is_registered_with_the_firewall(self):
        script = activation()
        start = script.index("# === monitoring: firewall rules ===")
        end = script.index("# === monitoring: Grafana via Tailscale Serve ===", start)
        firewall = script[start:end]
        self.assertIn("--unblock /opt/homebrew/opt/grafana-alloy/bin/alloy", firewall)
        for binary in ("prometheus", "grafana/bin/grafana", "node_exporter", "loki/bin/loki", "blackbox_exporter"):
            with self.subTest(binary=binary):
                self.assertNotIn(binary, firewall)

    def test_web_uis_are_served_tailnet_only_on_their_own_ports(self):
        script = activation()
        for name, port in (("Grafana", 33000), ("Prometheus", 9090), ("Alloy", 12345)):
            with self.subTest(service=name):
                block = script[script.index(f"# === monitoring: {name} via Tailscale Serve ===") :]
                block = block[: block.index("fi\n")]
                self.assertIn(f"--https={port}", block)
                self.assertIn(f"http://127.0.0.1:{port};", block)
                self.assertNotIn("funnel", block)

    def test_unauthenticated_backends_are_not_served(self):
        script = activation()
        for port in (3100, 9093, 9095, 9100, 9115):
            with self.subTest(port=port):
                self.assertNotIn(f"--https={port}", script)
                self.assertNotIn(f"--tcp={port}", script)

    def test_dashy_links_follow_the_served_ports(self):
        self.assertEqual(
            f"https://{TAILNET_HOST}:9090", nix_eval_json(f"{STUDIO}.services.dashy.prometheusUrl")
        )
        self.assertEqual(
            f"https://{TAILNET_HOST}:12345", nix_eval_json(f"{STUDIO}.services.dashy.alloyUrl")
        )


class DashyListenerTests(unittest.TestCase):
    def test_dashy_is_retired_on_studio(self):
        # Dashy (:8088/:8089) was retired in favor of `studio-rex` (durable-pi-workspace#642).
        self.assertFalse(nix_eval_json(f"{STUDIO}.services.dashy.enable"))
        agents = nix_eval_json(f"{STUDIO}.launchd.user.agents")
        self.assertNotIn("dashy", agents)
        self.assertNotIn("dashy-status", agents)
        script = activation()
        self.assertNotIn("# === dashy: portal via Tailscale Serve ===", script)
        self.assertNotIn("--https=8088", script)
        self.assertNotIn("# === Dashy firewall ===", script)
        probes = nix_eval_json(f"{STUDIO}.services.monitoring.blackbox.contentProbes")
        self.assertNotIn("Dashy", probes)

    def test_pi_durable_links_follow_the_served_pages(self):
        # All Pi Durable web UIs — SGG (#632), Sampler (#642), and Planning (#645) —
        # are retired in favor of `sgg-rex`, `studio-rex`, and `planning-rex`, so
        # Studio's disabled Dashy config holds no Pi Durable web UI tiles.
        links = nix_eval_json(f"{STUDIO}.services.dashy.piDurableLinks")
        self.assertEqual([], links)

    def test_sgg_page_is_served_by_the_vm_supervisor_since_the_cut_over(self):
        # SGG's cut-over (durable-pi-workspace#555) and web UI retirement (#632):
        # no host agent binds 8790; the VM supervisor's port forwarder serves
        # `/api/*` and `/metrics` on loopback 8790, so the Serve route and the
        # `SGG pre-review` Prometheus probe stay while the Studio Home web tile is gone.
        self.assertFalse(nix_eval_json(f"{STUDIO}.services.pi-durable.hostAgent"))
        agents = nix_eval_json(f"{STUDIO}.launchd.user.agents")
        self.assertNotIn("pi-durable-sgg", agents)
        self.assertIn("pi-durable-supervisor", agents)
        self.assertEqual(
            {"url": "http://127.0.0.1:8790/metrics", "bodyMatches": "(?m)^sgg_pr_polling_cycles_total", "timeout": "5s"},
            nix_eval_json(f'{STUDIO}.services.monitoring.blackbox.contentProbes."SGG pre-review"'),
        )
        self.assertIn("8790 http://127.0.0.1:8790", activation())

    def test_sampler_api_remains_served_and_probed_without_web_tile(self):
        # Sampler's HTML UI is retired (durable-pi-workspace#642), while :8791
        # stays served for `/api/usage*` and Prometheus's `Claude usage` `/metrics` probe.
        self.assertEqual(
            {"url": "http://127.0.0.1:8791/metrics", "bodyMatches": "(?m)^pi_durable_sampler_readings_total", "timeout": "5s"},
            nix_eval_json(f'{STUDIO}.services.monitoring.blackbox.contentProbes."Claude usage"'),
        )
        self.assertIn("8791 http://127.0.0.1:8791", activation())

    def test_planning_api_remains_served_and_probed_without_web_tile(self):
        # Planning's web UI is retired (durable-pi-workspace#645) in favor of
        # `planning-rex`, while :8792 stays served for `/api/*`, `/api/features/*`,
        # and Prometheus's `Planning` `/metrics` probe.
        self.assertEqual(
            {"url": "http://127.0.0.1:8792/metrics", "bodyMatches": "(?m)^pi_planning_up 1$", "timeout": "5s"},
            nix_eval_json(f'{STUDIO}.services.monitoring.blackbox.contentProbes."Planning"'),
        )
        self.assertIn("8792 http://127.0.0.1:8792", activation())


class ArtifactShelfListenerTests(unittest.TestCase):
    def caddy_config(self):
        args = program_arguments("user.agents", "artifact-shelf")
        self.assertEqual("run", args[1])
        config_file = Path(args[args.index("--config") + 1])
        build_studio()
        return json.loads(config_file.read_text())

    def test_shelf_binds_loopback(self):
        server = self.caddy_config()["apps"]["http"]["servers"]["artifact-shelf"]
        self.assertEqual(["127.0.0.1:8092"], server["listen"])

    def test_shelf_is_served_tailnet_only_on_its_own_port(self):
        script = activation()
        block = script[script.index("# === artifact-shelf: shelf via Tailscale Serve ===") :]
        block = block[: block.index("fi\n")]
        self.assertIn("--https=8092", block)
        self.assertIn("http://127.0.0.1:8092;", block)
        self.assertNotIn("funnel", block)

    def test_shelf_gets_no_firewall_rule(self):
        script = activation()
        caddy = program_arguments("user.agents", "artifact-shelf")[0]
        firewall_lines = [line for line in script.splitlines() if "socketfilterfw" in line]
        self.assertFalse([line for line in firewall_lines if caddy in line or "artifact-shelf" in line])

    def test_cli_links_follow_the_served_port(self):
        self.assertEqual(
            f"https://{TAILNET_HOST}:8092", nix_eval_json(f"{STUDIO}.services.artifact-shelf.baseUrl")
        )

    def test_shelf_keeps_its_content_probe_and_rollback_link(self):
        probe = nix_eval_json(f'{STUDIO}.services.monitoring.blackbox.contentProbes."Artifact Shelf"')
        self.assertEqual("http://127.0.0.1:8092/", probe["url"])
        links = nix_eval_json(f"{STUDIO}.services.dashy.dailyLinks")
        self.assertIn(
            ("Artifact Shelf", f"https://{TAILNET_HOST}:8092/", "Artifact Shelf"),
            [(link["title"], link["url"], link["statusName"]) for link in links],
        )


class MantaBridgeListenerTests(unittest.TestCase):
    def test_bridge_is_served_tailnet_only_on_its_own_port(self):
        script = activation()
        block = script[script.index("# === manta-bridge: bridge via Tailscale Serve ===") :]
        block = block[: block.index("fi\n")]
        self.assertIn("--https=8794", block)
        self.assertIn("http://127.0.0.1:8794;", block)
        self.assertNotIn("funnel", block)

    def test_bridge_gets_no_firewall_rule(self):
        script = activation()
        node = program_arguments("user.agents", "manta-bridge")[0]
        firewall_lines = [line for line in script.splitlines() if "socketfilterfw" in line]
        self.assertFalse([line for line in firewall_lines if "manta" in line])
        # Nix's slim Node gets an exception only for the pi-durable gateway
        # proxies; the bridge adds none of its own.
        self.assertLessEqual(sum(1 for line in firewall_lines if node in line and "--add" in line), 1)


class SupernotePrivateCloudListenerTests(unittest.TestCase):
    def test_private_cloud_config_binds_loopback(self):
        runner = Path(program_arguments("user.agents", "supernote-private-cloud")[0])
        build_studio()
        runner_text = runner.read_text()
        marker = "serve --config-dir "
        self.assertIn(marker, runner_text)
        cfg_dir = Path(runner_text.split(marker, 1)[1].splitlines()[0].strip().strip('"'))
        cfg = json.loads((cfg_dir / "config.yaml").read_text())
        self.assertEqual("127.0.0.1", cfg["host"])
        self.assertEqual(8795, cfg["port"])
        self.assertFalse(cfg["mcp_enabled"])
        self.assertIn("export SUPERNOTE_HOST=127.0.0.1", runner_text)

    def test_private_cloud_is_served_tailnet_only_on_its_own_port(self):
        script = activation()
        block = script[script.index("# === supernote-private-cloud: server via Tailscale Serve ===") :]
        block = block[: block.index("fi\n")]
        self.assertIn("--https=8795", block)
        self.assertIn("http://127.0.0.1:8795;", block)
        self.assertNotIn("funnel", block)

    def test_private_cloud_gets_no_firewall_rule(self):
        script = activation()
        firewall_lines = [line for line in script.splitlines() if "socketfilterfw" in line]
        self.assertFalse([line for line in firewall_lines if "supernote" in line])


class LocalModelListenerTests(unittest.TestCase):
    def test_open_webui_serves_on_loopback_only(self):
        runner = Path(program_arguments("user.agents", "open-webui")[0])
        build_studio()
        self.assertIn('serve --host 127.0.0.1 --port 8080', runner.read_text())
        self.assertNotIn("# === open-webui firewall ===", activation())

    def test_ollama_keeps_its_default_cors_origins(self):
        environment = nix_eval_json(
            f"{STUDIO}.launchd.user.agents.ollama.serviceConfig.EnvironmentVariables"
        )
        self.assertEqual("127.0.0.1:11434", environment["OLLAMA_HOST"])
        self.assertNotIn("OLLAMA_ORIGINS", environment)


if __name__ == "__main__":
    unittest.main()
