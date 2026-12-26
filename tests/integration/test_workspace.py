"""T03 checks that only read the workspace or use in-process test doubles."""

import json
import re
import runpy
from contextlib import nullcontext
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
OBS = ROOT / "infra/observability"


def yaml_config(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@pytest.mark.req("LLD-8.6")
def test_exporter_discovery(monkeypatch):
    registry = runpy.run_path(str(OBS / "register.py"))
    services = yaml_config(ROOT / "infra/compose/docker-compose.yml")["services"]
    registrations = []

    def accept(request, timeout):
        assert request.full_url == "http://consul:8500/v1/agent/service/register"
        assert request.method == "PUT" and timeout > 0
        registrations.append(json.loads(request.data))
        return nullcontext()

    monkeypatch.setitem(registry["main"].__globals__, "urlopen", accept)
    registry["main"]()
    targets = {item["Name"]: item["Port"] for item in registrations}
    assert len(registrations) == len(targets) == 7
    assert targets == {
        "matching-exporter": 9187,
        "events-exporter": 9187,
        "ledger-exporter": 9187,
        "auth-exporter": 9187,
        "redis-exporter": 9121,
        "rabbitmq": 15692,
        "cadvisor": 8080,
    }
    for item in registrations:
        name = item["Name"]
        assert name in services and item["Address"] == name
        assert item["Check"]["HTTP"] == f"http://{name}:{targets[name]}/metrics"
        assert not item.get("Tags")
    job = yaml_config(OBS / "prometheus.yml")["scrape_configs"][0]
    assert job["consul_sd_configs"][0]["server"] == "consul:8500"
    rules = job["relabel_configs"]
    assert rules[0]["action"] == rules[1]["action"] == "keep"
    assert rules[0]["source_labels"] == ["__meta_consul_service"]
    assert rules[1]["source_labels"] == ["__meta_consul_health"]
    assert rules[1]["regex"] == "passing"
    assert all(re.fullmatch(rules[0]["regex"], name) for name in [*targets, "stub"])
    assert not re.fullmatch(rules[0]["regex"], "stub-internal")
    assert rules[2]["source_labels"] == [
        "__meta_consul_service_address",
        "__meta_consul_service_port",
    ]
    assert rules[2]["target_label"] == "__address__" and rules[2]["separator"] == ":"
    assert rules[4]["source_labels"] == ["__meta_consul_service_id"]
    assert rules[4]["target_label"] == "instance"


@pytest.mark.req("LLD-8.12")
def test_data_sources_and_secrets():
    source = yaml_config(OBS / "datasource.yml")["datasources"][0]
    assert source["uid"] == "freight-prometheus"
    assert source["url"] == "http://prometheus:9090"
    assert source["access"] == "proxy"
    config = yaml_config(ROOT / "infra/compose/docker-compose.yml")
    services = config["services"]
    assert services["grafana"]["environment"]["GF_SECURITY_ADMIN_PASSWORD__FILE"] == (
        "/run/secrets/grafana_password"
    )
    for name in ("matching", "events", "ledger", "auth"):
        exporter = services[name + "-exporter"]
        assert exporter["secrets"] == [name + "_password"]
        assert exporter["environment"]["DATA_SOURCE_PASS_FILE"] == f"/run/secrets/{name}_password"
        assert "command" not in exporter
        assert exporter["environment"]["DATA_SOURCE_URI"].startswith(f"{name}-db:5432/{name}_db?")
    assert "rabbitmq_prometheus" in (ROOT / "infra/compose/enabled_plugins").read_text()
    assert all(item["file"].startswith("../../run/secrets/") for item in config["secrets"].values())


@pytest.mark.req("T03")
def test_gateway_templates_and_ci():
    gateway = ROOT / "infra/gateway"
    for mode in ("default", "loadtest"):
        config = yaml_config(gateway / f"rate-limit-{mode}.yml")
        limiter = config["http"]["middlewares"][f"sensitive-{mode}"]["rateLimit"]
        assert limiter["average"] > 0 and limiter["burst"] > 0
        if mode == "default":
            assert limiter["average"] == 10 and limiter["period"] == "1m"
    workflow = yaml.load(
        (ROOT / ".github/workflows/ci-compose.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert "main" in workflow["on"]["push"]["branches"]
    assert "deploy" in workflow["on"]["pull_request"]["branches"]
    job = workflow["jobs"]["smoke"]
    steps = job["steps"]
    assert any(step.get("run") == "bash scripts/smoke-test.sh" for step in steps)
    assert any(step.get("if") == "always()" and "upload-artifact" in step["uses"] for step in steps)
    assert "docker.sock" not in (gateway / "dynamic.yml").read_text()


@pytest.mark.req("T03")
@pytest.mark.parametrize(
    ("action", "recovery", "limit"), [("pause", "unpause", 5), ("kill", "start", 10)]
)
@pytest.mark.parametrize("failure", [False, True])
def test_fault_cleanup(monkeypatch, action, recovery, limit, failure):
    fault = runpy.run_path(str(ROOT / "tests/integration/test_faults.py"))
    scope = fault["test_failover"].__globals__
    calls = []
    monkeypatch.setitem(scope, "PROJECT", "freight-t03-smoke-fake")
    monkeypatch.setitem(scope, "wait_for_pair", lambda tls: {"victim", "survivor"})
    monkeypatch.setitem(scope, "passing", lambda: {"survivor"})
    monkeypatch.setattr(scope["ssl"], "create_default_context", lambda **kwargs: None)
    monkeypatch.setattr(scope["subprocess"], "check_output", lambda *args, **kwargs: "victim")
    monkeypatch.setattr(scope["subprocess"], "run", lambda cmd, **kwargs: calls.append(cmd[1]))
    monkeypatch.setattr(scope["time"], "sleep", lambda delay: None)

    def route(tls):
        if failure:
            raise ValueError("invalid gateway response")
        return "survivor"

    monkeypatch.setitem(scope, "route", route)
    if failure:
        with pytest.raises(ValueError, match="invalid gateway response"):
            fault["test_failover"](action, recovery, limit)
    else:
        fault["test_failover"](action, recovery, limit)
    assert calls == [action, recovery]


@pytest.mark.req("T03")
@pytest.mark.parametrize(
    ("elapsed", "status", "fails"), [(599, 0, False), (601, 0, True), (30, 1, True)]
)
def test_smoke_deadline_and_cleanup(monkeypatch, tmp_path, elapsed, status, fails):
    import sys
    from subprocess import CompletedProcess

    smoke = runpy.run_path(str(ROOT / "scripts/smoke.py"))
    scope = smoke["main"].__globals__
    monkeypatch.setitem(scope, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["smoke.py", "--cached"])
    for key in (
        "FREIGHT_TEST_PROJECT",
        "FREIGHT_FAULT_TESTS",
        "FREIGHT_MONITORING",
        "FREIGHT_HTTP_PORT",
        "FREIGHT_HTTPS_PORT",
        "FREIGHT_CONSUL_PORT",
        "FREIGHT_PROMETHEUS_PORT",
        "FREIGHT_GRAFANA_PORT",
        "COMPOSE_PARALLEL_LIMIT",
    ):
        monkeypatch.delenv(key, raising=False)
    commands = []
    times = iter([0, 10, 10, elapsed])
    monkeypatch.setattr(scope["time"], "monotonic", lambda: next(times))
    monkeypatch.setattr(scope["subprocess"], "check_output", lambda *a, **kw: "")

    def run(command, **kwargs):
        commands.append(command)
        if "pytest" in command:
            assert kwargs["timeout"] == 590
            return CompletedProcess(command, status)
        return CompletedProcess(command, 0)

    monkeypatch.setattr(scope["subprocess"], "run", run)
    if fails:
        with pytest.raises(SystemExit, match="smoke checks failed"):
            smoke["main"]()
    else:
        smoke["main"]()
    startup = next(cmd for cmd in commands if "up" in cmd)
    assert "--wait" in startup and "full" in startup and "never" in startup
    assert startup[startup.index("-p") + 1].startswith("freight-t03-smoke-")
    assert commands[-1][-1] == "down" and commands[-1][:-1] == startup[: startup.index("up")]
    assert "--volumes" not in commands[-1]
