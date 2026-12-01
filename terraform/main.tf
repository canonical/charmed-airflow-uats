# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

# Generate a cryptographically secure fernet key (32 random bytes)
resource "random_bytes" "fernet_key" {
  length = 32
}

# Create the Juju secret storing the fernet key
# Fernet requires URL-safe base64 (- and _ instead of + and /, no padding)
resource "juju_secret" "fernet_key" {
  model_uuid = var.airflow_model_uuid
  name       = "fernet-key-secret"
  value = {
    fernet-key = replace(replace(replace(
      random_bytes.fernet_key.base64,
    "+", "-"), "/", "_"), "=", "")
  }
}

# Deploy Charmed Airflow, passing the secret URI into coordinator config
module "charmed_airflow" {
  source = "git::https://github.com/canonical/charmed-airflow-solutions//modules/charmed-airflow?ref=wf-512-add-cos-configuration"

  model_uuid                  = var.airflow_model_uuid
  executor                    = var.executor
  airflow_kubernetes_executor = var.airflow_kubernetes_executor
  cos_configuration           = var.cos_configuration

  postgresql = {
    units   = 1
    profile = "testing"
  }

  airflow_coordinator = {
    config = {
      fernet_key_secret = juju_secret.fernet_key.secret_uri
    }
  }

}

# Grant the secret to the coordinator AFTER it's deployed
resource "juju_access_secret" "fernet_key" {
  model_uuid   = var.airflow_model_uuid
  secret_id    = juju_secret.fernet_key.secret_id
  applications = [module.charmed_airflow.applications.airflow.coordinator.application.name]

  depends_on = [module.charmed_airflow]
}

module "git_integrator" {
  count = var.deploy_git_integrator ? 1 : 0

  source     = "git::https://github.com/canonical/git-integrator//terraform?ref=git-integrator-rev4"
  model_uuid = var.airflow_model_uuid
  app_name   = var.git_integrator.app_name
  channel    = var.git_integrator.channel
  units      = var.git_integrator.units
  config     = var.git_integrator.config
  revision   = var.git_integrator.revision
}

module "cos_lite" {
  count = var.cos_model_uuid != "" ? 1 : 0

  source = "git::https://github.com/canonical/observability-stack//terraform/cos-lite?ref=tf-cos-lite-3.1.3"
  model = {
    uuid = var.cos_model_uuid
  }
  internal_tls = false
}
