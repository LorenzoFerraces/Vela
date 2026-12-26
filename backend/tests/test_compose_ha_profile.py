from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"
WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"

DB_URL = (
    "postgresql+asyncpg://${POSTGRES_USER:-vela}:${POSTGRES_PASSWORD:-vela}"
    "@postgres:5432/${POSTGRES_DB:-Vela}"
)


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _traefik_service() -> dict:
    return _compose()["services"]["traefik"]


def test_compose_host_ports_default_to_production_and_are_env_overridable() -> None:
    traefik_ports = _traefik_service()["ports"]
    assert traefik_ports == [
        "${VELA_TRAEFIK_HTTP_PORT:-80}:80",
        "${VELA_TRAEFIK_HTTPS_PORT:-443}:443",
        "127.0.0.1:${VELA_TRAEFIK_DASHBOARD_PORT:-8080}:8080",
    ]
    web_ports = _compose()["services"]["web"]["ports"]
    assert web_ports == ["${VELA_WEB_PORT:-8081}:8080"]


def test_ci_workflow_uses_isolated_host_ports() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    infra_env = workflow["jobs"]["infra-smoke"]["env"]
    assert infra_env["COMPOSE_PROJECT_NAME"] == "vela-ci-smoke"
    assert infra_env["VELA_WEB_PORT"] == "18081"
    assert infra_env["VELA_TRAEFIK_HTTP_PORT"] == "18080"
    assert infra_env["VELA_TRAEFIK_HTTPS_PORT"] == "18443"
    assert infra_env["VELA_TRAEFIK_DASHBOARD_PORT"] == "18082"
    readiness = next(
        step for step in workflow["jobs"]["infra-smoke"]["steps"]
        if step.get("name") == "Wait for web readiness"
    )
    assert "http://127.0.0.1:18081/api/health" in readiness["run"]
    assert "http://127.0.0.1:8081" not in readiness["run"]
    infra_runs = [
        step.get("run", "") for step in workflow["jobs"]["infra-smoke"]["steps"]
    ]
    assert any("http://127.0.0.1:18081/webhooks/github" in run for run in infra_runs)
    assert all("http://127.0.0.1:8081" not in run for run in infra_runs)
    playwright = next(
        step for step in workflow["jobs"]["e2e"]["steps"]
        if step.get("name") == "Run Playwright tests"
    )
    assert playwright["env"]["PW_API_PORT"] == "18000"
    assert playwright["env"]["PW_VITE_PORT"] == "15173"


def test_ha_profile_services_exist() -> None:
    config = _compose()
    services = config["services"]
    assert services["api-ha"]["profiles"] == ["ha"]
    assert services["scheduler"]["profiles"] == ["ha"]
    assert services["api-ha"]["environment"]["VELA_BACKGROUND_LOOPS_ENABLED"] == "0"
    assert services["scheduler"]["environment"]["VELA_BACKGROUND_LOOPS_ENABLED"] == "1"
    assert "api" not in config["services"]["api"].get("profiles", [])


def test_ha_profile_only_scheduler_runs_background_loops() -> None:
    config = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    services = config["services"]
    ha_services = [
        name for name, service in services.items() if "ha" in service.get("profiles", [])
    ]
    assert sorted(ha_services) == ["api-ha", "scheduler"]
    for name in ha_services:
        enabled = services[name]["environment"]["VELA_BACKGROUND_LOOPS_ENABLED"]
        assert enabled == ("1" if name == "scheduler" else "0")


def test_ha_services_share_api_runtime_env() -> None:
    config = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    services = config["services"]
    assert services["api-ha"]["deploy"]["replicas"] == "${VELA_API_REPLICAS:-3}"
    for name in ("api-ha", "scheduler"):
        environment = services[name]["environment"]
        assert environment["VELA_DATABASE_URL"] == DB_URL
        assert (
            environment["VELA_TRAEFIK_DYNAMIC_FILE"]
            == "/etc/traefik/dynamic/traefik-http.yml"
        )


def test_ha_services_receive_required_secrets_like_api() -> None:
    services = _compose()["services"]
    api = services["api"]
    for name in ("api-ha", "scheduler"):
        service = services[name]
        environment = service["environment"]
        assert (
            environment["VELA_AUTH_SECRET"]
            == api["environment"]["VELA_AUTH_SECRET"]
            == "${VELA_AUTH_SECRET:-}"
        )
        assert (
            environment["VELA_TOKEN_ENCRYPTION_KEY"]
            == api["environment"]["VELA_TOKEN_ENCRYPTION_KEY"]
            == "${VELA_TOKEN_ENCRYPTION_KEY:-}"
        )
        assert service["env_file"] == api["env_file"] == [
            {"path": ".env", "required": False}
        ]


def test_ha_services_pass_through_traffic_router_with_noop_default() -> None:
    services = _compose()["services"]
    for name in ("api-ha", "scheduler"):
        service = services[name]
        environment = service["environment"]
        assert environment["VELA_TRAFFIC_ROUTER"] == "${VELA_TRAFFIC_ROUTER:-noop}"
        assert (
            environment["VELA_TRAEFIK_DYNAMIC_FILE"]
            == "/etc/traefik/dynamic/traefik-http.yml"
        )
        assert "traefik_dynamic:/etc/traefik/dynamic" in service["volumes"]
