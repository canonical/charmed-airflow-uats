# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""User acceptance tests for Charmed Airflow COS integration."""

from datetime import datetime, timezone
import json
import logging
import re
import time

import jubilant
import requests
from tenacity import Retrying, stop_after_attempt, wait_fixed

logger = logging.getLogger(__name__)

AIRFLOW_CORE_COMPONENT_CHARMS = {
    "api-server": "airflow-api-server-k8s",
    "scheduler": "airflow-scheduler-k8s",
    "dag-processor": "airflow-dag-processor-k8s",
    "triggerer": "airflow-triggerer-k8s",
}

HEARTBEAT_METRICS = {
    "scheduler": (
        "airflow_scheduler_heartbeat",
        "airflow-scheduler-k8s",
    ),
    "dag-processor": (
        "airflow_dag_processor_heartbeat",
        "airflow-dag-processor-k8s",
    ),
    "triggerer": (
        "airflow_triggerer_heartbeat",
        "airflow-triggerer-k8s",
    ),
}

ALWAYS_EXPECTED_METRICS = (
    "airflow_scheduler_heartbeat",
    "airflow_dag_processor_heartbeat",
    "airflow_triggerer_heartbeat",
    "airflow_executor_open_slots",
    "airflow_executor_queued_tasks",
    "airflow_executor_running_tasks",
    "airflow_pool_open_slots",
    "airflow_pool_queued_slots",
    "airflow_pool_running_slots",
    "airflow_scheduler_tasks_starving",
    "airflow_triggerer_capacity_left",
    "airflow_triggers_running",
)

EXPECTED_PROMETHEUS_ALERTS = {
    "ApacheAirflowStarvingPoolTasks",
    "ApacheAirflowDAGScheduleDelayCritical",
    "ApacheAirflowDAGFailures",
    "AirflowSchedulerUnhealthy",
    "AirflowDAGProcessorUnhealthy",
    "AirflowTriggererUnhealthy",
}

EXPECTED_LOKI_ALERTS = {
    "HighErrorLogRate",
}

ALWAYS_ACTIVE_PANEL_TITLES = {
    "Component heartbeats",
    "Executor tasks",
    "Pool task slots",
    "Airflow component logs",
}

PASSING_DAG_ID = "core_operations_sample_dag"
FAILING_DAG_ID = "cos_failing_sample_dag"


def _resolve_app_name(juju_model: jubilant.Juju, *candidates: str) -> str:
    """Return the first candidate application name that exists in the Juju model."""
    apps = juju_model.status().apps
    for candidate in candidates:
        if candidate in apps:
            return candidate
    raise AssertionError(
        f"None of {candidates} found in model {juju_model.model} (found: {list(apps)})"
    )


def _core_apps_by_component(airflow_model: jubilant.Juju) -> dict[str, tuple[str, str]]:
    """Return mapping of component -> (app_name, charm_name) in the Airflow model."""
    apps = airflow_model.status().apps
    resolved: dict[str, tuple[str, str]] = {}
    for component, charm_name in AIRFLOW_CORE_COMPONENT_CHARMS.items():
        default_app = f"airflow-{component}"
        app_name = default_app if default_app in apps else charm_name
        assert app_name in apps, (
            f"Neither '{default_app}' nor '{charm_name}' found in model {airflow_model.model}"
        )
        resolved[component] = (app_name, charm_name)
    return resolved


def _get_unit_ip(juju_model: jubilant.Juju, app: str, unit_num: int = 0) -> str:
    """Return the unit IP address for a given application unit."""
    unit_name = f"{app}/{unit_num}"
    address = juju_model.status().get_units(app)[unit_name].address
    assert address, f"Empty IP address for unit {unit_name}"
    return address


def _get_model_uuid(juju_model: jubilant.Juju) -> str:
    """Return the UUID of the given Juju model."""
    assert juju_model.model, "Juju model name must be set"
    info = json.loads(
        juju_model.cli("show-model", juju_model.model, "--format=json", include_model=False)
    )
    model_uuid = info[juju_model.model]["model-uuid"]
    assert model_uuid, f"Empty model UUID for {juju_model.model}"
    return model_uuid


def _prometheus_query(prometheus_ip: str, expr: str) -> list[dict]:
    """Execute an instant PromQL query against Prometheus and return result vector."""
    response = requests.get(
        f"http://{prometheus_ip}:9090/api/v1/query",
        params={"query": expr},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    assert payload.get("status") == "success", f"PromQL query failed: {payload}"
    return payload["data"]["result"]


def _airflow_api_base_url(airflow_model: jubilant.Juju) -> str:
    """Return the direct base URL for the Airflow API server unit."""
    api_app = _resolve_app_name(airflow_model, "airflow-api-server", "airflow-api-server-k8s")
    api_ip = _get_unit_ip(airflow_model, api_app)
    return f"http://{api_ip}:8080"


def _fetch_airflow_api_token(airflow_model: jubilant.Juju, api_url: str) -> str:
    """Fetch SimpleAuthManager credentials from the API server unit and return a Bearer token."""
    api_app = _resolve_app_name(airflow_model, "airflow-api-server", "airflow-api-server-k8s")
    raw_creds = airflow_model.ssh(
        f"{api_app}/0",
        "cat /opt/airflow/simple_auth_manager_passwords.json.generated",
        container="airflow-api-server",
    )
    creds = json.loads(raw_creds)
    username, password = next(iter(creds.items()))
    response = requests.post(
        f"{api_url}/auth/token",
        json={"username": username, "password": password},
        timeout=15,
    )
    response.raise_for_status()
    token = response.json().get("access_token")
    assert token, "Empty access_token returned from Airflow API"
    return token


def _unpause_and_trigger_dag_run(
    api_url: str,
    token: str,
    dag_id: str,
    expected_terminal_state: str,
) -> str:
    """Unpause a DAG, trigger a new DAG run, and wait until it reaches expected_terminal_state."""
    headers = {"Authorization": f"Bearer {token}"}
    patch_resp = requests.patch(
        f"{api_url}/api/v2/dags/{dag_id}",
        headers=headers,
        json={"is_paused": False},
        timeout=15,
    )
    patch_resp.raise_for_status()

    run_id = f"uat_cos_{dag_id}_{int(time.time() * 1000)}"
    logical_date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    trigger_resp = requests.post(
        f"{api_url}/api/v2/dags/{dag_id}/dagRuns",
        headers=headers,
        json={"dag_run_id": run_id, "logical_date": logical_date},
        timeout=15,
    )
    trigger_resp.raise_for_status()

    for attempt in Retrying(stop=stop_after_attempt(48), wait=wait_fixed(5), reraise=True):
        with attempt:
            status_resp = requests.get(
                f"{api_url}/api/v2/dags/{dag_id}/dagRuns/{run_id}",
                headers=headers,
                timeout=15,
            )
            status_resp.raise_for_status()
            state = status_resp.json().get("state")
            if state in ("success", "failed") and state != expected_terminal_state:
                raise AssertionError(
                    f"DAG '{dag_id}' run '{run_id}' ended in unexpected state '{state}' "
                    f"(expected '{expected_terminal_state}')"
                )
            assert state == expected_terminal_state, (
                f"Waiting for DAG '{dag_id}' run '{run_id}' to reach "
                f"'{expected_terminal_state}', current state='{state}'"
            )
    return run_id


def _joined_dagrun_failures_count(
    prometheus_ip: str,
    model_name: str,
    model_uuid: str,
) -> float:
    """Return the current joined count_over_time(airflow_dagrun_duration_failed[5m]) value."""
    expr = (
        'count_over_time(airflow_dagrun_duration_failed{juju_model=~".*", juju_model_uuid=~".*", juju_application=~".*"}[5m]) '
        "* on (job, instance) group_left (juju_model, juju_model_uuid, juju_application, juju_unit) "
        f'target_info{{juju_charm="airflow-scheduler-k8s", '
        f'juju_model="{model_name}", juju_model_uuid="{model_uuid}"}}'
    )
    series = _prometheus_query(prometheus_ip, expr)
    if not series:
        return 0.0
    return sum(float(item["value"][1]) for item in series)


def _emit_core_component_logs(airflow_model: jubilant.Juju) -> None:
    """Hit core component health endpoints to ensure recent stdout logs are emitted."""
    core_apps = _core_apps_by_component(airflow_model)
    health_urls = {
        f"{core_apps['api-server'][0]}/0": "http://localhost:8080/api/v2/monitor/health",
        f"{core_apps['scheduler'][0]}/0": "http://localhost:8793/health",
        f"{core_apps['triggerer'][0]}/0": "http://localhost:8794/health",
    }
    for unit_name, url in health_urls.items():
        airflow_model.ssh(unit_name, f"curl -sf --max-time 5 {url} > /dev/null || true")


def _grafana_admin_credentials(cos_model: jubilant.Juju) -> tuple[str, str]:
    """Return (grafana_ip, admin_password) for the Grafana unit in COS."""
    grafana_ip = _get_unit_ip(cos_model, "grafana")
    action = cos_model.run(unit="grafana/0", action="get-admin-password")
    assert action.status == "completed", "Action to get grafana admin password did not complete"
    password = action.results["admin-password"]
    assert password, "Empty grafana admin password"
    return grafana_ip, password


def _substitute_dashboard_vars(
    expr: str,
    model_name: str,
    model_uuid: str,
) -> str:
    """Substitute Grafana template variables in a panel query expression."""
    replacements = {
        "$juju_model_uuid": model_uuid,
        "$juju_model": model_name,
        "$juju_application": ".*",
        "$juju_unit": ".*",
        "$job": ".+",
        "$pool_name": ".+",
    }
    rendered = expr
    for var_name, value in replacements.items():
        rendered = rendered.replace(var_name, value)
    return rendered


def _query_grafana_panel_targets(
    base_url: str,
    targets: list[dict],
    datasources_by_type: dict[str, dict],
    model_name: str,
    model_uuid: str,
) -> dict[str, dict]:
    """Execute a panel's targets via Grafana's /api/ds/query endpoint."""
    now_ms = int(time.time() * 1000)
    one_hour_ago_ms = now_ms - 3600 * 1000
    queries = []
    for target in targets:
        ds_type = target["datasource"]["type"]
        ds_uid = datasources_by_type[ds_type]["uid"]
        expr = _substitute_dashboard_vars(target["expr"], model_name, model_uuid)
        query_entry = {
            "refId": target.get("refId", "A"),
            "datasource": {"type": ds_type, "uid": ds_uid},
            "expr": expr,
            "intervalMs": 15000,
            "maxDataPoints": 100,
        }
        if ds_type == "loki":
            query_entry["queryType"] = target.get("queryType", "range")
        else:
            query_entry["range"] = True
        queries.append(query_entry)

    response = requests.post(
        f"{base_url}/api/ds/query",
        json={
            "queries": queries,
            "from": str(one_hour_ago_ms),
            "to": str(now_ms),
        },
        timeout=30,
    )
    response.raise_for_status()
    results = response.json().get("results", {})
    assert results, f"Empty results from Grafana /api/ds/query for queries: {queries}"
    for ref_id, result in results.items():
        assert "error" not in result, f"Grafana query error on refId {ref_id}: {result}"
        assert result.get("status", 200) == 200, f"Unexpected status on refId {ref_id}: {result}"
    return results


def _frames_have_values(results: dict[str, dict]) -> bool:
    """Return True if at least one returned data frame contains non-empty values."""
    for result in results.values():
        for frame in result.get("frames", []):
            values = frame.get("data", {}).get("values", [])
            if values and any(len(col) > 0 for col in values):
                return True
    return False


def _find_airflow_prometheus_rules(prometheus_ip: str, model_name: str) -> dict[str, dict]:
    """Return a dict mapping Airflow alert name -> rule object from Prometheus."""
    response = requests.get(
        f"http://{prometheus_ip}:9090/api/v1/rules",
        params={"type": "alert"},
        timeout=15,
    )
    response.raise_for_status()
    groups = response.json()["data"]["groups"]
    matched_rules: dict[str, dict] = {}
    for group in groups:
        for rule in group.get("rules", []):
            rule_name = rule.get("name")
            rule_labels = rule.get("labels", {})
            if (
                rule_name in EXPECTED_PROMETHEUS_ALERTS
                and rule_labels.get("juju_model") == model_name
            ):
                matched_rules[rule_name] = rule
    return matched_rules


def _find_airflow_loki_rules(loki_ip: str, model_name: str) -> dict[str, dict]:
    """Return a dict mapping Airflow Loki alert name -> rule object from Loki."""
    response = requests.get(
        f"http://{loki_ip}:3100/prometheus/api/v1/rules",
        params={"type": "alert"},
        timeout=15,
    )
    response.raise_for_status()
    groups = response.json()["data"]["groups"]
    matched_rules: dict[str, dict] = {}
    for group in groups:
        for rule in group.get("rules", []):
            rule_name = rule.get("name")
            rule_labels = rule.get("labels", {})
            if rule_name in EXPECTED_LOKI_ALERTS and rule_labels.get("juju_model") == model_name:
                matched_rules[rule_name] = rule
    return matched_rules


def test_airflow_metrics_exist(airflow_model: jubilant.Juju, cos_model: jubilant.Juju):
    """Verify always-expected Airflow metrics and target_info topology joins in Prometheus."""
    prometheus_ip = _get_unit_ip(cos_model, "prometheus")
    model_name = airflow_model.model
    model_uuid = _get_model_uuid(airflow_model)
    core_apps = _core_apps_by_component(airflow_model)

    for attempt in Retrying(stop=stop_after_attempt(18), wait=wait_fixed(10), reraise=True):
        with attempt:
            _emit_core_component_logs(airflow_model)
            for metric_name in ALWAYS_EXPECTED_METRICS:
                series = _prometheus_query(prometheus_ip, metric_name)
                assert len(series) > 0, f"Expected metric '{metric_name}' to return results"

            for component, (hb_metric, charm_name) in HEARTBEAT_METRICS.items():
                app_name = core_apps[component][0]
                target_series = _prometheus_query(
                    prometheus_ip,
                    f'target_info{{juju_model="{model_name}", juju_application="{app_name}"}}',
                )
                assert len(target_series) > 0, f"Missing target_info series for {app_name}"
                labels = target_series[0]["metric"]
                assert labels.get("juju_model") == model_name
                assert labels.get("juju_model_uuid") == model_uuid
                assert labels.get("juju_application") == app_name
                assert labels.get("juju_charm") == charm_name
                assert labels.get("juju_unit") == f"{app_name}/0"
                assert labels.get("job") == app_name

                join_expr = (
                    f'{hb_metric}{{juju_model=~".*", juju_model_uuid=~".*", juju_application=~".*"}} '
                    f"* on (job, instance) group_left (juju_model, juju_model_uuid, juju_application, juju_unit) "
                    f'target_info{{juju_charm="{charm_name}", juju_model="{model_name}", juju_model_uuid="{model_uuid}"}}'
                )
                joined = _prometheus_query(prometheus_ip, join_expr)
                assert len(joined) > 0, f"Joined heartbeat query returned no data for {app_name}"
                joined_labels = joined[0]["metric"]
                assert joined_labels.get("juju_model") == model_name
                assert joined_labels.get("juju_model_uuid") == model_uuid
                assert joined_labels.get("juju_application") == app_name
                assert joined_labels.get("juju_unit") == f"{app_name}/0"
                assert float(joined[0]["value"][1]) > 0, (
                    f"Expected positive heartbeat value for {app_name}"
                )


def test_airflow_component_logs_exist(airflow_model: jubilant.Juju, cos_model: jubilant.Juju):
    """Verify Loki log streams and recent log lines independently for all four core components."""
    loki_ip = _get_unit_ip(cos_model, "loki")
    model_name = airflow_model.model
    model_uuid = _get_model_uuid(airflow_model)
    core_apps = _core_apps_by_component(airflow_model)

    for attempt in Retrying(stop=stop_after_attempt(18), wait=wait_fixed(10), reraise=True):
        with attempt:
            _emit_core_component_logs(airflow_model)
            for app_name, charm_name in core_apps.values():
                response = requests.get(
                    f"http://{loki_ip}:3100/loki/api/v1/query_range",
                    params={
                        "query": f'{{juju_model="{model_name}", juju_application="{app_name}"}}',
                        "limit": 10,
                    },
                    timeout=15,
                )
                response.raise_for_status()
                streams = response.json()["data"]["result"]
                assert len(streams) > 0, f"No Loki log streams found for {app_name}"

                stream_labels = streams[0]["stream"]
                assert stream_labels.get("juju_model") == model_name
                assert stream_labels.get("juju_model_uuid") == model_uuid
                assert stream_labels.get("juju_application") == app_name
                assert stream_labels.get("juju_charm") == charm_name
                assert stream_labels.get("juju_unit") == f"{app_name}/0"
                assert len(streams[0].get("values", [])) > 0, (
                    f"Expected non-empty log records for {app_name}"
                )


def test_airflow_traces_exist(airflow_model: jubilant.Juju):
    """Verify that Airflow exports OpenTelemetry trace spans to the collector over HTTP OTLP."""
    collector_app = _resolve_app_name(airflow_model, "otel-collector", "otelcol")
    span_re = re.compile(
        r"^otelcol_receiver_accepted_spans(?:\{([^}]*)\})?\s+([0-9.eE+-]+)$",
        re.MULTILINE,
    )
    for attempt in Retrying(stop=stop_after_attempt(18), wait=wait_fixed(10), reraise=True):
        with attempt:
            _emit_core_component_logs(airflow_model)
            metrics_out = airflow_model.ssh(
                f"{collector_app}/0",
                "curl -sf --max-time 5 http://localhost:8888/metrics",
            )
            accepted_spans = sum(
                float(match.group(2))
                for match in span_re.finditer(metrics_out)
                if 'receiver="otlp' in (match.group(1) or "")
                and 'transport="http"' in (match.group(1) or "")
            )
            assert accepted_spans > 0, (
                "Expected otel-collector to have accepted HTTP OTLP trace spans from Airflow"
            )


def test_airflow_dashboard(airflow_model: jubilant.Juju, cos_model: jubilant.Juju):
    """Verify the Airflow Grafana dashboard is provisioned and its panel queries execute cleanly."""
    grafana_ip, admin_password = _grafana_admin_credentials(cos_model)
    base_url = f"http://admin:{admin_password}@{grafana_ip}:3000"
    model_name = airflow_model.model
    model_uuid = _get_model_uuid(airflow_model)

    search_resp = requests.get(
        f"{base_url}/api/search",
        params={"query": "Apache Airflow overview"},
        timeout=15,
    )
    search_resp.raise_for_status()
    matching_dashboards = [
        d for d in search_resp.json() if d.get("title") == "Apache Airflow overview"
    ]
    assert len(matching_dashboards) == 1, "Missing 'Apache Airflow overview' dashboard in Grafana"
    dashboard_uid = matching_dashboards[0]["uid"]

    ds_resp = requests.get(f"{base_url}/api/datasources", timeout=15)
    ds_resp.raise_for_status()
    datasources_by_type = {ds["type"]: ds for ds in ds_resp.json()}
    assert "prometheus" in datasources_by_type, "Missing Prometheus datasource in Grafana"
    assert "loki" in datasources_by_type, "Missing Loki datasource in Grafana"

    dash_resp = requests.get(f"{base_url}/api/dashboards/uid/{dashboard_uid}", timeout=15)
    dash_resp.raise_for_status()
    dashboard_model = dash_resp.json()["dashboard"]
    query_panels = [p for p in dashboard_model.get("panels", []) if p.get("targets")]
    assert len(query_panels) == 8, f"Expected 8 query panels in dashboard, got {len(query_panels)}"

    for attempt in Retrying(stop=stop_after_attempt(12), wait=wait_fixed(10), reraise=True):
        with attempt:
            for panel in query_panels:
                title = panel["title"]
                results = _query_grafana_panel_targets(
                    base_url,
                    panel["targets"],
                    datasources_by_type,
                    model_name,
                    model_uuid,
                )
                if title in ALWAYS_ACTIVE_PANEL_TITLES:
                    assert _frames_have_values(results), (
                        f"Expected panel '{title}' to return non-empty data frames"
                    )


def test_airflow_alert_rules_exist(airflow_model: jubilant.Juju, cos_model: jubilant.Juju):
    """Verify all Prometheus and Loki alert rules are loaded, healthy, and inactive on a healthy deployment."""
    prometheus_ip = _get_unit_ip(cos_model, "prometheus")
    loki_ip = _get_unit_ip(cos_model, "loki")
    model_name = airflow_model.model
    model_uuid = _get_model_uuid(airflow_model)

    for attempt in Retrying(stop=stop_after_attempt(12), wait=wait_fixed(10), reraise=True):
        with attempt:
            prom_rules = _find_airflow_prometheus_rules(prometheus_ip, model_name)
            assert set(prom_rules.keys()) == EXPECTED_PROMETHEUS_ALERTS, (
                f"Missing Prometheus alert rules. Found: {set(prom_rules.keys())}"
            )
            for alert_name, rule in prom_rules.items():
                assert rule.get("health") == "ok", (
                    f"Prometheus alert '{alert_name}' health is not ok: {rule}"
                )
                assert rule.get("state") == "inactive", (
                    f"Expected Prometheus alert '{alert_name}' to be inactive on healthy cluster, "
                    f"got {rule.get('state')}"
                )
                assert model_uuid in rule.get("query", ""), (
                    f"Expected model UUID '{model_uuid}' in '{alert_name}' query: {rule.get('query')}"
                )

            loki_rules = _find_airflow_loki_rules(loki_ip, model_name)
            assert set(loki_rules.keys()) == EXPECTED_LOKI_ALERTS, (
                f"Missing Loki alert rules. Found: {set(loki_rules.keys())}"
            )
            for alert_name, rule in loki_rules.items():
                assert rule.get("health") == "ok", (
                    f"Loki alert '{alert_name}' health is not ok: {rule}"
                )
                assert rule.get("state") == "inactive", (
                    f"Expected Loki alert '{alert_name}' to be inactive on healthy cluster, "
                    f"got {rule.get('state')}"
                )
                assert model_uuid in rule.get("query", ""), (
                    f"Expected model UUID '{model_uuid}' in '{alert_name}' query: {rule.get('query')}"
                )


def _assert_dag_failures_panel_has_data(
    cos_model: jubilant.Juju,
    model_name: str,
    model_uuid: str,
) -> None:
    """Verify the 'DAG failures' panel in Grafana returns non-empty data frames."""
    grafana_ip, admin_password = _grafana_admin_credentials(cos_model)
    base_url = f"http://admin:{admin_password}@{grafana_ip}:3000"

    search_resp = requests.get(
        f"{base_url}/api/search",
        params={"query": "Apache Airflow overview"},
        timeout=15,
    )
    search_resp.raise_for_status()
    dashboard_uid = [
        d["uid"] for d in search_resp.json() if d.get("title") == "Apache Airflow overview"
    ][0]

    ds_resp = requests.get(f"{base_url}/api/datasources", timeout=15)
    ds_resp.raise_for_status()
    datasources_by_type = {ds["type"]: ds for ds in ds_resp.json()}

    dash_resp = requests.get(f"{base_url}/api/dashboards/uid/{dashboard_uid}", timeout=15)
    dash_resp.raise_for_status()
    panels = dash_resp.json()["dashboard"].get("panels", [])
    dag_failures_panel = [p for p in panels if p.get("title") == "DAG failures"][0]

    for attempt in Retrying(stop=stop_after_attempt(12), wait=wait_fixed(10), reraise=True):
        with attempt:
            results = _query_grafana_panel_targets(
                base_url,
                dag_failures_panel["targets"],
                datasources_by_type,
                model_name,
                model_uuid,
            )
            assert _frames_have_values(results), (
                "Expected 'DAG failures' Grafana panel to return non-empty data after failing DAG"
            )


def test_airflow_failing_dag_triggers_alert_and_recovers(
    airflow_model: jubilant.Juju,
    cos_model: jubilant.Juju,
):
    """Verify a failing DAG emits failure metrics, fires ApacheAirflowDAGFailures, and recovers."""
    prometheus_ip = _get_unit_ip(cos_model, "prometheus")
    model_name = airflow_model.model
    model_uuid = _get_model_uuid(airflow_model)
    api_url = _airflow_api_base_url(airflow_model)
    token = _fetch_airflow_api_token(airflow_model, api_url)

    # 1. Record baseline DAG failures and confirm ApacheAirflowDAGFailures is inactive before fault injection.
    baseline_failures = _joined_dagrun_failures_count(prometheus_ip, model_name, model_uuid)
    initial_rules = _find_airflow_prometheus_rules(prometheus_ip, model_name)
    assert initial_rules["ApacheAirflowDAGFailures"].get("state") == "inactive", (
        "Expected ApacheAirflowDAGFailures to be inactive before triggering failing DAG"
    )

    # 2. Trigger the failing DAG and wait for the DAG run to reach 'failed'.
    _unpause_and_trigger_dag_run(api_url, token, FAILING_DAG_ID, expected_terminal_state="failed")

    # 3. Verify count_over_time(airflow_dagrun_duration_failed[5m]) increases above baseline
    # and the Grafana 'DAG failures' panel has data.
    for attempt in Retrying(stop=stop_after_attempt(12), wait=wait_fixed(10), reraise=True):
        with attempt:
            current_failures = _joined_dagrun_failures_count(prometheus_ip, model_name, model_uuid)
            assert current_failures > baseline_failures, (
                f"Expected failed DAG count ({current_failures}) > baseline ({baseline_failures})"
            )

    _assert_dag_failures_panel_has_data(cos_model, model_name, model_uuid)

    # 4. Wait for ApacheAirflowDAGFailures (for: 1m) to reach 'firing' state in Prometheus.
    for attempt in Retrying(stop=stop_after_attempt(24), wait=wait_fixed(10), reraise=True):
        with attempt:
            prom_rules = _find_airflow_prometheus_rules(prometheus_ip, model_name)
            state = prom_rules["ApacheAirflowDAGFailures"].get("state")
            assert state == "firing", (
                f"Expected ApacheAirflowDAGFailures alert to reach 'firing', current state='{state}'"
            )

    # 5. Verify Airflow remains operational by triggering a passing DAG and confirming 'success'.
    token = _fetch_airflow_api_token(airflow_model, api_url)
    _unpause_and_trigger_dag_run(api_url, token, PASSING_DAG_ID, expected_terminal_state="success")

    # 6. Verify alert recovery: ApacheAirflowDAGFailures returns to 'inactive' after the 5m window expires.
    for attempt in Retrying(stop=stop_after_attempt(42), wait=wait_fixed(10), reraise=True):
        with attempt:
            prom_rules = _find_airflow_prometheus_rules(prometheus_ip, model_name)
            state = prom_rules["ApacheAirflowDAGFailures"].get("state")
            assert state == "inactive", (
                f"Expected ApacheAirflowDAGFailures alert to recover to 'inactive', current state='{state}'"
            )
