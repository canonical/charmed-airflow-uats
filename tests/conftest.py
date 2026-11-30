# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Fixtures for Airflow UATs."""

import jubilant
import pytest


def pytest_addoption(parser):
    """Add command-line options for Airflow UATs."""
    parser.addoption(
        "--airflow-model",
        action="store",
        help="Model for Charmed Airflow",
    )
    parser.addoption(
        "--identity-model",
        action="store",
        help="Model for Canonical Identity Platform",
    )
    parser.addoption(
        "--cos-model",
        action="store",
        help="Model for COS Lite",
    )


@pytest.fixture(scope="module")
def airflow_model(request: pytest.FixtureRequest):
    """Return a Jubilant Juju client for the Charmed Airflow model."""
    airflow_model_name = request.config.getoption("--airflow-model")
    juju_model = jubilant.Juju(model=airflow_model_name)
    juju_model.wait_timeout = 10 * 60

    yield juju_model

    if request.session.testsfailed:
        log = juju_model.debug_log(limit=100)
        print(log, end="--- END OF AIRFLOW MODEL LOGS ---")


@pytest.fixture(scope="module")
def cos_model(request: pytest.FixtureRequest):
    """Return a Jubilant Juju client for the COS Lite model."""
    cos_model_name = request.config.getoption("--cos-model")
    juju_model = jubilant.Juju(model=cos_model_name)
    juju_model.wait_timeout = 10 * 60

    yield juju_model

    if request.session.testsfailed:
        log = juju_model.debug_log(limit=100)
        print(log, end="--- END OF COS MODEL LOGS ---")

