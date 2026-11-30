# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""A minimal failing DAG used by the COS UAT to validate task failure metrics and alerts."""

from __future__ import annotations

from datetime import timedelta

import pendulum
from airflow.sdk import dag, task


@dag(
    dag_id="cos_failing_sample_dag",
    schedule=None,
    start_date=pendulum.datetime(2024, 1, 1, tz="UTC"),
    catchup=False,
    default_args={
        "retries": 1,
        "retry_delay": timedelta(seconds=35),
    },
    tags=["uat", "cos"],
)
def uat_failing_dag():
    @task
    def fail_task():
        raise RuntimeError("Intentional task failure for Charmed Airflow COS UAT")

    fail_task()


uat_failing_dag()
