"""The observability config files under observability/ (FR-10.9, FR-10.10): they parse,
they hold what the SPEC lists, and every SmartHire metric they query exists — a typo in
a dashboard or an alert would otherwise show "No data" (or never fire) in silence.

The file checks need no infrastructure. The alert rules' *behaviour* — expression,
threshold, labels, what fires when — is tested by promtool against
observability/prometheus/alerts_test.yml, run here in the pinned Prometheus image; that
test needs Docker and skips without it (fails under --require-infra).
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from prometheus_client import REGISTRY

import app.core.metrics  # noqa: F401 — registers every SmartHire metric
from tests.infra import infra_unavailable

ROOT = Path(__file__).resolve().parents[2] / "observability"
PROMETHEUS = ROOT / "prometheus"
GRAFANA = ROOT / "grafana"
DASHBOARDS = GRAFANA / "dashboards"


def load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def defined_series() -> set[str]:
    """Every series name the app's SmartHire metrics expose, suffixes included."""
    suffixes = {"counter": ("_total",), "histogram": ("_bucket", "_count", "_sum")}
    names: set[str] = set()
    for family in REGISTRY.collect():
        if family.name.startswith("smarthire_"):
            names.update(family.name + s for s in suffixes.get(family.type, ("",)))
    return names


SMARTHIRE_NAME = re.compile(r"\bsmarthire_[a-z0-9_]+")


def test_prometheus_scrapes_every_process_and_loads_the_rules() -> None:
    config = load_yaml(PROMETHEUS / "prometheus.yml")

    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    expected = {"api", "worker", "worker-temporal", "relay", "consumers", "celery", "prometheus"}
    assert set(jobs) == expected
    assert "rabbitmq" not in jobs  # F3 adds it with its service; a DOWN target until then
    assert config["rule_files"] == ["alerts.yml"]
    assert config["global"]["scrape_interval"] == "15s"
    ports = {
        name: job["dns_sd_configs"][0]["port"]
        for name, job in jobs.items()
        if "dns_sd_configs" in job
    }
    assert ports == {
        "api": 9464,
        "worker": 9464,
        "worker-temporal": 9465,
        "relay": 9464,
        "consumers": 9464,
        "celery": 9464,
    }


def test_the_f1_alert_rules() -> None:
    (group,) = load_yaml(PROMETHEUS / "alerts.yml")["groups"]

    assert group["name"] == "smarthire"
    rules = {rule["alert"]: rule for rule in group["rules"]}
    assert set(rules) == {"ApiHigh5xxRatio", "WorkflowFailures"}
    assert rules["ApiHigh5xxRatio"]["for"] == "5m"
    assert rules["WorkflowFailures"]["for"] == "0m"
    assert "increase(temporal_workflow_failed[15m]) > 0" in rules["WorkflowFailures"]["expr"]
    # The first-failure half only counts while Prometheus was already scraping the worker.
    assert 'up{job="worker-temporal"} offset 15m' in rules["WorkflowFailures"]["expr"]
    for rule in rules.values():
        assert rule["labels"]["severity"]
        assert rule["annotations"]["summary"] and rule["annotations"]["description"]


@pytest.mark.parametrize(
    ("name", "uid"),
    [
        ("api.json", "smarthire-api"),
        ("pipeline.json", "smarthire-pipeline"),
        ("hiring.json", "smarthire-hiring"),
    ],
)
def test_each_dashboard_parses_with_its_uid(name: str, uid: str) -> None:
    dashboard = load_json(DASHBOARDS / name)

    assert dashboard["uid"] == uid
    assert dashboard["refresh"] == "30s"
    assert dashboard["panels"]
    for panel in dashboard["panels"]:
        assert panel.get("description"), f"{name}: panel {panel['title']!r} has no description"
        assert panel["datasource"] == {"type": "prometheus", "uid": "prometheus"}


@pytest.mark.parametrize("path", ["dashboards/api.json", "dashboards/hiring.json"])
def test_every_smarthire_metric_a_dashboard_queries_exists(path: str) -> None:
    """pipeline.json is exempt: its panels are wired now for metrics F2-F4 create."""
    queried = set(SMARTHIRE_NAME.findall((GRAFANA / path).read_text(encoding="utf-8")))

    assert queried, "the dashboard queries SmartHire metrics"
    assert queried <= defined_series(), sorted(queried - defined_series())


def test_every_smarthire_metric_an_alert_queries_exists() -> None:
    queried = set(SMARTHIRE_NAME.findall((PROMETHEUS / "alerts.yml").read_text(encoding="utf-8")))

    assert queried <= defined_series(), sorted(queried - defined_series())


def test_grafana_provisions_both_data_sources_and_the_dashboard_folder() -> None:
    datasources = {
        ds["uid"]: ds
        for ds in load_yaml(GRAFANA / "provisioning/datasources/datasources.yml")["datasources"]
    }
    assert set(datasources) == {"prometheus", "jaeger"}
    assert datasources["prometheus"]["isDefault"] is True
    assert datasources["prometheus"]["url"] == "http://prometheus:9090"
    assert datasources["jaeger"]["url"] == "http://jaeger:16686"

    (provider,) = load_yaml(GRAFANA / "provisioning/dashboards/dashboards.yml")["providers"]
    assert provider["folder"] == "SmartHire"
    assert provider["options"]["path"] == "/var/lib/grafana/dashboards"


def test_jaeger_keeps_at_most_50000_traces_in_memory() -> None:
    config = load_yaml(ROOT / "jaeger/config.yaml")

    backends = config["extensions"]["jaeger_storage"]["backends"]
    (backend,) = backends.values()
    assert backend["memory"]["max_traces"] == 50000
    assert config["receivers"]["otlp"]["protocols"]["http"]["endpoint"] == "0.0.0.0:4318"


# --- promtool: the rules' behaviour, in the image Compose runs ----------------------------------

COMPOSE_FILE = ROOT.parent / "docker-compose.yml"


def _prometheus_image() -> str:
    """The tag Compose pins, so promtool here is the Prometheus that evaluates the rules."""
    match = re.search(r"image:\s*(prom/prometheus:\S+)", COMPOSE_FILE.read_text(encoding="utf-8"))
    assert match, "docker-compose.yml pins a prom/prometheus image"
    return match.group(1)


def _promtool(request: pytest.FixtureRequest, *args: str) -> subprocess.CompletedProcess:
    hint = "promtool runs in Docker. Start Docker Desktop (the image is pulled on first use)"
    if shutil.which("docker") is None:
        infra_unavailable(request.config, "prometheus", f"docker not found. {hint}")
    command = [
        "docker", "run", "--rm",
        "-v", f"{PROMETHEUS}:/etc/prometheus:ro",
        "--entrypoint", "promtool",
        _prometheus_image(),
        *args,
    ]  # fmt: skip
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", timeout=300
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        infra_unavailable(request.config, "prometheus", f"{type(exc).__name__}. {hint}")
    daemon_down = ("Cannot connect to the Docker daemon", "error during connect")
    if completed.returncode != 0 and any(text in completed.stderr for text in daemon_down):
        infra_unavailable(request.config, "prometheus", f"Docker is not running. {hint}")
    return completed


def test_the_alert_rules_pass_their_promtool_unit_tests(request: pytest.FixtureRequest) -> None:
    """alerts_test.yml: the 5xx ratio fires above 2 % after five minutes and not at 1 %;
    a workflow failure fires at once, a first failure too, an old one seen by a freshly
    started Prometheus does not. Catches a changed label matcher or threshold, which the
    name-level checks above cannot."""
    completed = _promtool(request, "test", "rules", "/etc/prometheus/alerts_test.yml")

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "SUCCESS" in completed.stdout


def test_prometheus_accepts_its_config_and_rules(request: pytest.FixtureRequest) -> None:
    completed = _promtool(request, "check", "config", "/etc/prometheus/prometheus.yml")

    assert completed.returncode == 0, completed.stdout + completed.stderr
