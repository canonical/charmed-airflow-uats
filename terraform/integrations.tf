# Expose Identity OAuth as a cross-model offer so the Airflow module can consume it
resource "juju_offer" "identity_oauth" {
  count = var.identity_model_uuid != "" ? 1 : 0

  model_uuid = var.identity_model_uuid

  name             = "hydra-oauth"
  application_name = "hydra"

  endpoints = ["oauth"]
}

# Cross-model integration: connect Hydra OAuth offer to the airflow coordinator
resource "juju_integration" "coordinator_oauth" {
  count      = var.identity_model_uuid != "" ? 1 : 0
  model_uuid = var.airflow_model_uuid

  application {
    offer_url = one(juju_offer.identity_oauth[*]).url
  }

  application {
    name     = module.charmed_airflow.applications.airflow.coordinator.application.name
    endpoint = "oauth"
  }
}

resource "juju_integration" "git_integrator_to_coordinator" {
  count      = var.deploy_git_integrator ? 1 : 0
  model_uuid = var.airflow_model_uuid

  application {
    name     = one(module.git_integrator[*].application.name)
    endpoint = one(module.git_integrator[*].provides.git)
  }
  application {
    name     = module.charmed_airflow.applications.airflow.coordinator.application.name
    endpoint = "git"
  }
}

resource "juju_integration" "otel_collector_to_prometheus" {
  count      = var.cos_model_uuid != "" && var.cos_configuration ? 1 : 0
  model_uuid = var.airflow_model_uuid

  application {
    offer_url = one(module.cos_lite[*].offers.prometheus_receive_remote_write.url)
  }
  application {
    name     = module.charmed_airflow.otel_collector_k8s.app_name
    endpoint = "send-remote-write"
  }
}

resource "juju_integration" "otel_collector_to_loki" {
  count      = var.cos_model_uuid != "" && var.cos_configuration ? 1 : 0
  model_uuid = var.airflow_model_uuid

  application {
    offer_url = one(module.cos_lite[*].offers.loki_logging.url)
  }
  application {
    name     = module.charmed_airflow.otel_collector_k8s.app_name
    endpoint = "send-loki-logs"
  }
}

resource "juju_integration" "otel_collector_to_grafana" {
  count      = var.cos_model_uuid != "" && var.cos_configuration ? 1 : 0
  model_uuid = var.airflow_model_uuid

  application {
    offer_url = one(module.cos_lite[*].offers.grafana_dashboards.url)
  }
  application {
    name     = module.charmed_airflow.otel_collector_k8s.app_name
    endpoint = "grafana-dashboards-provider"
  }
}
