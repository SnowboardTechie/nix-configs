#!/usr/bin/env python3
"""services.monitoring.blackbox.contentProbes: probes that need the right body as well as a 2xx.

Evaluates through a `path:` flake reference so an uncommitted module is
evaluated as it is on disk. The real blackbox_exporter runs on loopback with
Studio's generated config against stand-in endpoints; nothing is activated and
no Studio service is contacted.
"""
import json
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# What each of Studio's content probes must find, and a real healthy body for it
# (as the service answered on 2026-11-10, trimmed).
STUDIO_PROBES = {
    "Jellyfin": ("http://127.0.0.1:8096/health", "Healthy"),
    "Grafana Alloy": ("http://127.0.0.1:12345/-/ready", "Alloy is ready.\n"),
    "Artifact Shelf": ("http://127.0.0.1:8092/",
                       '<!doctype html><html><head><meta name="generator" content="artifact-shelf"></head></html>'),
    "Pi Bots Voice": ("http://127.0.0.1:7860/v1/status",
                      '{"state":"ready","connections":[],"last_turn":null,"time":1794340000.0,"you":"loopback"}'),
    "SGG pre-review": ("http://127.0.0.1:8790/metrics",
                       "# HELP sgg_pr_polling_enabled x\nsgg_pr_polling_enabled 1\n"
                       "# TYPE sgg_pr_polling_cycles_total counter\nsgg_pr_polling_cycles_total 42\n"),
    "Claude usage": ("http://127.0.0.1:8791/metrics",
                     "# HELP pi_durable_claude_window_utilization x\n"
                     "pi_durable_sampler_readings_total{workspace=\"sgg\"} 7\n"),
    # Added for Studio Home's dots (N10.3), with the Hermes watchdog's checks.
    # Through Tailscale Serve and the tunnel, the addresses people open.
    "Hermes traci": ("http://127.0.0.1:9120/api/status",
                     '{"version":"0.23.6","gateway_state":"running","overall":"ok"}'),
    "Open WebUI": ("https://ai.thompson.codes/health", '{"status":true}'),
    "Grafana": ("http://127.0.0.1:33000/api/health",
                '{\n  "database": "ok",\n  "version": "13.3.0"\n}'),
    "Prometheus": ("http://127.0.0.1:9090/-/ready", "Prometheus Server is Ready.\n"),
    "Alertmanager": ("http://127.0.0.1:9093/-/ready", "OK"),
    "Loki": ("http://127.0.0.1:3100/ready", "ready\n"),
    "Ollama": ("http://127.0.0.1:11434/api/tags", '{"models":[{"name":"qwen3.8:27b-mlx"}]}'),
    "Plex": ("http://100.121.238.48:32400/web/index.html", "<!DOCTYPE html><title>Plex</title>"),
    "Planning": ("http://127.0.0.1:8792/metrics",
                 "# HELP pi_planning_up x\n# TYPE pi_planning_up gauge\npi_planning_up 1\n"
                 "pi_planning_streams 0\n"),
    "Manta Bridge": ("http://127.0.0.1:8794/metrics",
                     "# HELP manta_bridge_ready x\n# TYPE manta_bridge_ready gauge\nmanta_bridge_ready 1\n"
                     "manta_bridge_requests_total 3\n"),
    "Supernote Private Cloud": ("http://127.0.0.1:8795/api/health", "Open Private Cloud Server"),
    "Tailscale": ("http://100.100.100.100/api/data",
                  '{"ID":"nEC5iGwqY621CNTRL","Status":"Running","DeviceName":"bryans-mac-studio","KeyExpired":false}'),
}

# A 200 with the wrong content: what the Hermes watchdog's content checks caught.
WRONG_BODIES = {
    "Jellyfin": "Unhealthy",
    # Hermes required the whole body to be "Healthy"; these only the anchors refuse.
    "Jellyfin, prefixed": "Not Healthy",
    "Jellyfin, suffixed": "Healthy\nbut degraded",
    "Grafana Alloy": "Alloy is not ready",
    "Artifact Shelf": "<html><title>Artifact Shelf</title></html>",
    "Pi Bots Voice": '{"detail":"forbidden","reason":"x"}',
    # Only HELP text naming the counter, not the sample itself.
    "SGG pre-review": "# HELP sgg_pr_polling_cycles_total x\nother_metric 1\n",
    # The name before the rename to the glossary's words (2026-11-17) alone.
    "SGG pre-review, old name only": "# TYPE sgg_intake_cycles_total counter\nsgg_intake_cycles_total 42\n",
    "Claude usage": "# HELP pi_durable_sampler_readings_total x\n",
    "Hermes traci": '{"overall":"degraded","gateway_platforms":{"matrix":{"state":"fatal"}}}',
    "Open WebUI": '{"status":false}',
    "Grafana": '{"database": "failing"}',
    "Prometheus": "Service Unavailable",
    "Alertmanager": "not ready",
    "Loki": "Ingester not ready: waiting for 15s after being ready",
    "Ollama": '{"error":"x"}',
    "Plex": "<html><title>502 Bad Gateway</title></html>",
    "Planning": "# HELP pi_planning_up x\npi_planning_up 0\n",
    "Planning, other gauge": "pi_planning_up 10\n",
    # Not ready (config, token or grant missing), or only another gauge's prefix.
    "Manta Bridge": "# HELP manta_bridge_ready x\nmanta_bridge_ready 0\n",
    "Manta Bridge, other gauge": "manta_bridge_ready 10\n",
    "Supernote Private Cloud": "Service Unavailable",
    "Supernote Private Cloud, prefixed": "Not Open Private Cloud Server",
    "Tailscale": '{"ID":"nEC5iGwqY621CNTRL","Status":"Stopped","DeviceName":"bryans-mac-studio"}',
    "Tailscale, needs login": '{"ID":"nEC5iGwqY621CNTRL","Status":"NeedsLogin","DeviceName":"bryans-mac-studio"}',
}


def nix(*args):
    result = subprocess.run(["nix", *args], cwd=REPO, text=True, capture_output=True)
    if result.returncode != 0:
        raise AssertionError(result.stderr[-4000:])
    return result.stdout


def studio_expr(expr, extra="{ }"):
    return f"""
      let
        studio = (builtins.getFlake "path:{REPO}").darwinConfigurations.studio;
        inherit (studio) pkgs;
        inherit (pkgs) lib;
        config = (studio.extendModules {{ modules = [ {extra} ]; }}).config;
        flagValue = flag: args: lib.removePrefix flag (lib.findFirst (lib.hasPrefix flag) null args);
        readJSON = path: builtins.fromJSON (builtins.unsafeDiscardStringContext (builtins.readFile path));
        prometheusConfig = flagValue "--config.file="
          config.launchd.daemons.prometheus.serviceConfig.ProgramArguments;
        blackboxConfig = flagValue "--config.file="
          config.launchd.daemons.blackbox-exporter.serviceConfig.ProgramArguments;
      in {expr}
    """


@cache
def studio(expr, extra="{ }"):
    return json.loads(nix("eval", "--json", "--impure", "--expr", studio_expr(expr, extra)))


def failures(extra):
    return studio("map (a: a.message) (builtins.filter (a: !a.assertion) config.assertions)", extra)


@cache
def realised():
    out = nix("build", "--no-link", "--print-out-paths", "--impure", "--expr", studio_expr("""
      pkgs.writeText "content-probe-paths.json" (builtins.toJSON {
        prometheusConfig = prometheusConfig;
        blackboxConfig = blackboxConfig;
        blackbox = "${pkgs.prometheus-blackbox-exporter}/bin/blackbox_exporter";
        promtool = "${pkgs.prometheus.cli}/bin/promtool";
      })
    """))
    return json.loads(Path(out.strip().splitlines()[-1]).read_text())


def blackbox_job():
    jobs = studio("(readJSON prometheusConfig).scrape_configs")
    [job] = [j for j in jobs if j["job_name"] == "blackbox"]
    return job


class Wiring(unittest.TestCase):
    def test_studio_probes_each_service_with_its_content(self):
        probes = studio("config.services.monitoring.blackbox.contentProbes")
        self.assertEqual({name: url for name, (url, _) in STUDIO_PROBES.items()},
                         {name: p["url"] for name, p in probes.items()})

    def test_each_probe_is_a_blackbox_target_with_its_own_module(self):
        job = blackbox_job()
        self.assertEqual("14s", job["scrape_timeout"])
        modules = studio("(readJSON blackboxConfig).modules")
        groups = [g for g in job["static_configs"] if "probe" in g.get("labels", {})]
        self.assertEqual(set(STUDIO_PROBES), {g["labels"]["probe"] for g in groups})
        expected_timeouts = {"Hermes traci": "10s", "Open WebUI": "8s"}
        for group in groups:
            name = group["labels"]["probe"]
            with self.subTest(probe=name):
                self.assertEqual([STUDIO_PROBES[name][0]], group["targets"])
                module = modules[group["labels"]["__param_module"]]
                self.assertEqual(expected_timeouts.get(name, "5s"), module["timeout"])
                self.assertEqual(1, len(module["http"]["fail_if_body_not_matches_regexp"]))

    def test_plain_targets_keep_the_status_only_module(self):
        job = blackbox_job()
        self.assertEqual({"module": ["http_2xx"]}, job["params"])
        [plain] = [g for g in job["static_configs"] if "labels" not in g]
        self.assertEqual(["http://192.168.1.3/login"], plain["targets"])
        self.assertNotIn("__param_module", json.dumps(plain))

    def test_each_probe_follows_its_service(self):
        names = "builtins.attrNames config.services.monitoring.blackbox.contentProbes"
        for extra, gone in (
            ("{ services.pi-durable.sampler.enable = lib.mkForce false; }", "Claude usage"),
            ("{ services.pi-durable.enable = lib.mkForce false; }", "SGG pre-review"),
            ("{ services.artifact-shelf.enable = lib.mkForce false; }", "Artifact Shelf"),
            ("{ services.manta-bridge.enable = lib.mkForce false; }", "Manta Bridge"),
            ("{ services.supernote-private-cloud.enable = lib.mkForce false; }", "Supernote Private Cloud"),
            ("{ services.pi-bots-voice.enable = lib.mkForce false; }", "Pi Bots Voice"),
            ("{ services.ollama.enable = lib.mkForce false; }", "Ollama"),
            ("{ services.open-webui.enable = lib.mkForce false; }", "Open WebUI"),
            ("{ services.hermes.headlessInstances.traci.gateway.enable = lib.mkForce false; }", "Hermes traci"),
            ("{ services.monitoring.alertEmail = lib.mkForce null; services.monitoring.alertWebhook = lib.mkForce null; }",
             "Alertmanager"),
        ):
            with self.subTest(disabled=gone):
                self.assertEqual(sorted(set(STUDIO_PROBES) - {gone}), studio(names, extra))
        # Dashy (#642) and Bryan's Hermes Dashboard (#421) are retired on Studio, but re-enabling adds their probes back.
        self.assertEqual(sorted(set(STUDIO_PROBES) | {"Dashy"}), studio(names, "{ services.dashy.enable = lib.mkForce true; }"))
        self.assertEqual(sorted(set(STUDIO_PROBES) | {"Hermes Dashboard"}), studio(names, "{ services.hermes.dashboard.enable = lib.mkForce true; }"))

    def test_published_services_fall_back_to_their_listeners(self):
        urls = "builtins.mapAttrs (_: p: p.url) config.services.monitoring.blackbox.contentProbes"
        cases = (
            ("{ services.hermes.dashboard.enable = lib.mkForce true; services.hermes.dashboard.tailscale.enable = lib.mkForce false; }",
             "Hermes Dashboard", "http://100.121.238.48:9119/api/status"),
            ("{ services.hermes.dashboard.enable = lib.mkForce true; services.hermes.dashboard.tailscale.enable = lib.mkForce true; services.hermes.dashboard.tailscale.httpsPort = lib.mkForce 8443; }",
             "Hermes Dashboard", "https://bryans-mac-studio.tail5ba690.ts.net:8443/api/status"),
            ("{ services.open-webui.publicUrl = lib.mkForce null; }",
             "Open WebUI", "http://127.0.0.1:8080/health"),
        )
        for extra, name, url in cases:
            with self.subTest(extra=extra):
                self.assertEqual(url, studio(urls, extra)[name])

    def test_modules_evaluate_on_a_host_without_monitoring(self):
        """Modules that add probes do so only where the monitoring module is imported."""
        expr = f"""
          let
            flake = builtins.getFlake "path:{REPO}";
            mbp = flake.darwinConfigurations.mbp.extendModules {{ modules = with flake.modules.darwin; [
              # mbp already imports hermes.
              dashy artifact-shelf pi-durable ollama open-webui supernote-private-cloud
              ({{ lib, ... }}: {{
                services.dashy.enable = true;
                services.artifact-shelf.enable = true;
                services.pi-durable.sampler.enable = true;
                services.ollama.enable = true;
                services.open-webui.enable = true;
                services.supernote-private-cloud.enable = true;
                services.hermes.enable = true;
                services.hermes.clientOnly = lib.mkForce false;
                services.hermes.dashboard.enable = true;
              }})
            ]; }};
            agents = mbp.config.launchd.user.agents;
          in {{
            hasMonitoring = mbp.options.services ? monitoring;
            failed = map (a: a.message) (builtins.filter (a: !a.assertion) mbp.config.assertions);
            agents = builtins.filter (n: builtins.elem n [ "dashy" "dashy-status" "artifact-shelf" "pi-durable-sampler"
                                                           "ollama" "open-webui" "hermes-dashboard"
                                                           "supernote-private-cloud" ])
              (builtins.attrNames agents);
          }}
        """
        result = json.loads(nix("eval", "--json", "--impure", "--expr", expr))
        # No monitoring, so no probes and no status adapter.
        self.assertEqual({"hasMonitoring": False, "failed": [],
                          "agents": ["artifact-shelf", "dashy", "hermes-dashboard", "ollama", "open-webui",
                                     "pi-durable-sampler", "supernote-private-cloud"]}, result)

    def test_service_down_covers_content_probes(self):
        rules = json.loads(Path(json.loads(Path(realised()["prometheusConfig"]).read_text())["rule_files"][0])
                           .read_text())
        [down] = [r for g in rules["groups"] for r in g["rules"] if r["alert"] == "ServiceDown"]
        self.assertEqual("probe_success == 0", down["expr"])
        self.assertIn("$labels.probe", down["annotations"]["summary"])


class Refusals(unittest.TestCase):
    def test_names_must_be_plain_and_distinct(self):
        for extra in (
            '{ services.monitoring.blackbox.contentProbes."bad/name" = { url = "http://127.0.0.1:1/"; bodyMatches = "x"; }; }',
            # Becomes the same module name as "Grafana Alloy".
            '{ services.monitoring.blackbox.contentProbes."grafana-alloy" = { url = "http://127.0.0.1:1/"; bodyMatches = "x"; }; }',
        ):
            with self.subTest(extra=extra):
                self.assertTrue(any("contentProbes names" in m for m in failures(extra)), failures(extra))
        self.assertEqual([], failures("{ }"))

    def test_a_url_is_probed_once(self):
        extra = '{ services.monitoring.blackbox.targets = lib.mkAfter [ "http://127.0.0.1:8096/health" ]; }'
        self.assertTrue(any("each URL is probed once" in m for m in failures(extra)), failures(extra))

    def test_url_must_be_one_http_token(self):
        result = subprocess.run(
            ["nix", "eval", "--json", "--impure", "--expr", studio_expr(
                "config.services.monitoring.blackbox.contentProbes",
                '{ services.monitoring.blackbox.contentProbes.X = { url = "http://a b"; bodyMatches = "x"; }; }')],
            cwd=REPO, text=True, capture_output=True)
        self.assertNotEqual(0, result.returncode, result.stdout)
        self.assertIn("url", result.stderr)

    def test_timeout_must_fit_within_scrape_timeout(self):
        ok_12s = '{ services.monitoring.blackbox.contentProbes.Slow = { url = "http://127.0.0.1:1/"; bodyMatches = "x"; timeout = "12s"; }; }'
        self.assertEqual([], failures(ok_12s))
        for bad in ("13s", "15s"):
            with self.subTest(timeout=bad):
                extra = f'{{ services.monitoring.blackbox.contentProbes.Slow = {{ url = "http://127.0.0.1:1/"; bodyMatches = "x"; timeout = "{bad}"; }}; }}'
                self.assertTrue(any("timeout must be 12s or less" in m for m in failures(extra)), failures(extra))
        for invalid in ("0s", "500ms"):
            with self.subTest(invalid=invalid):
                result = subprocess.run(
                    ["nix", "eval", "--json", "--impure", "--expr", studio_expr(
                        "config.services.monitoring.blackbox.contentProbes",
                        f'{{ services.monitoring.blackbox.contentProbes.Slow = {{ url = "http://127.0.0.1:1/"; bodyMatches = "x"; timeout = "{invalid}"; }}; }}')],
                    cwd=REPO, text=True, capture_output=True)
                self.assertNotEqual(0, result.returncode, result.stdout)
                self.assertIn("timeout", result.stderr)


class GeneratedConfigs(unittest.TestCase):
    def test_prometheus_accepts_its_config(self):
        paths = realised()
        result = subprocess.run([paths["promtool"], "check", "config", "--syntax-only", paths["prometheusConfig"]],
                                text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class StandIn(ThreadingHTTPServer):
    """Answers every GET with `status` and `body`."""

    def __init__(self):
        self.status, self.body = 200, ""
        super().__init__(("127.0.0.1", 0), StandInHandler)


class StandInHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        server = self.server
        assert isinstance(server, StandIn)
        data = server.body.encode()
        self.send_response(server.status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Blackbox(unittest.TestCase):
    """Studio's generated modules, run by the real blackbox_exporter against a stand-in endpoint."""

    @classmethod
    def setUpClass(cls):
        paths = realised()
        cls.port = free_port()
        cls.process = subprocess.Popen(
            [paths["blackbox"], f"--config.file={paths['blackboxConfig']}",
             f"--web.listen-address=127.0.0.1:{cls.port}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{cls.port}/-/healthy", timeout=1).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.2)
        cls.stand_in = StandIn()
        threading.Thread(target=cls.stand_in.serve_forever, daemon=True).start()
        cls.modules = {g["labels"]["probe"]: g["labels"]["__param_module"]
                       for g in blackbox_job()["static_configs"] if "probe" in g.get("labels", {})}

    @classmethod
    def tearDownClass(cls):
        cls.stand_in.shutdown()
        cls.stand_in.server_close()
        cls.process.terminate()
        cls.process.communicate(timeout=10)

    def probe(self, name, status, body):
        self.stand_in.status, self.stand_in.body = status, body
        query = urllib.parse.urlencode({"module": self.modules[name],
                                        "target": f"http://127.0.0.1:{self.stand_in.server_port}/"})
        metrics = urllib.request.urlopen(f"http://127.0.0.1:{self.port}/probe?{query}", timeout=10).read().decode()
        [line] = [l for l in metrics.splitlines() if l.startswith("probe_success ")]
        return line.split()[1] == "1"

    def test_healthy_bodies_pass(self):
        for name, (_, body) in STUDIO_PROBES.items():
            with self.subTest(probe=name):
                self.assertTrue(self.probe(name, 200, body))

    def test_wrong_content_fails_despite_200(self):
        for case, body in WRONG_BODIES.items():
            with self.subTest(probe=case):
                self.assertFalse(self.probe(case.split(",")[0], 200, body))

    def test_server_error_fails_despite_right_content(self):
        for name, (_, body) in STUDIO_PROBES.items():
            with self.subTest(probe=name):
                self.assertFalse(self.probe(name, 500, body))


if __name__ == "__main__":
    unittest.main()
