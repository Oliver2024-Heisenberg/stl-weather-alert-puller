"""Hourly HOLD / GO refresh: runs the last-mile/nws-tornado-hold-go image (job.py).

Each run: live NWS pull -> HOLD / GO decisions -> table zone_decisions in the
mounted DuckDB file -> the dispatch board page (index.html) in the mounted board
folder. The container logs to stdout, so its log is the task log.

Environment of the Airflow workers (nothing below is written in this file):
    NWS_USER_AGENT         passed to the container as a private environment
                           variable (never rendered in the UI or task log)
    NWS_ROSTER_HOST_PATH   host path of amazon_stl_delivery_zones.csv (mounted read-only)
    NWS_DUCKDB_HOST_PATH   host path of zone_decisions.duckdb (must already exist)
    NWS_BOARD_HOST_DIR     host folder for the dispatch board (index.html); must already
                           exist and be writable by the container user (uid 10001)
Host paths are paths on the Docker host, because the Docker daemon resolves them.
"""

from __future__ import annotations

import os
from datetime import timedelta

import pendulum
from docker.types import Mount

from airflow.providers.docker.operators.docker import DockerOperator

try:  # Airflow 3
    from airflow.sdk import DAG
except ImportError:  # Airflow 2
    from airflow import DAG

DAG_ID = "nws_tornado_hold_go_hourly"
IMAGE = "last-mile/nws-tornado-hold-go"
ROSTER_IN_CONTAINER = "/data/amazon_stl_delivery_zones.csv"
DUCKDB_IN_CONTAINER = "/data/zone_decisions.duckdb"
BOARD_DIR_IN_CONTAINER = "/data/board"  # job.py's default BOARD_PATH is /data/board/index.html


def host_path(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        # Fails the DAG import, so the problem shows up in the UI instead of at 2 a.m.
        raise RuntimeError(f"{name} is not set in the Airflow environment")
    return value


default_args = {
    "owner": "last-mile-data-eng",
    "retries": 2,
    "retry_delay": timedelta(minutes=5),
    "execution_timeout": timedelta(minutes=20),
}

with DAG(
    dag_id=DAG_ID,
    description="Hourly NWS pull -> HOLD/GO per delivery zone -> zone_decisions (DuckDB)",
    schedule="0 * * * *",  # every hour on the hour, UTC (start_date is UTC)
    start_date=pendulum.datetime(2026, 12, 1, tz="UTC"),
    catchup=False,
    max_active_runs=1,
    default_args=default_args,
    tags=["last_mile", "severe_weather"],
    doc_md=__doc__,
) as dag:
    DockerOperator(
        task_id="pull_decide_write",
        image=IMAGE,
        # Read when the DAG is parsed and handed to the container; never in `environment`,
        # which Airflow renders in the UI.
        private_environment={"NWS_USER_AGENT": os.environ.get("NWS_USER_AGENT", "")},
        mounts=[
            Mount(target=ROSTER_IN_CONTAINER, source=host_path("NWS_ROSTER_HOST_PATH"), type="bind", read_only=True),
            Mount(target=DUCKDB_IN_CONTAINER, source=host_path("NWS_DUCKDB_HOST_PATH"), type="bind", read_only=False),
            Mount(target=BOARD_DIR_IN_CONTAINER, source=host_path("NWS_BOARD_HOST_DIR"), type="bind", read_only=False),
        ],
        docker_url="unix://var/run/docker.sock",
        mount_tmp_dir=False,      # the job needs no scratch folder from the Airflow host
        auto_remove="force",      # output is already in the task log; don't leave containers behind
        force_pull=False,         # the image is built locally, not pulled from a registry
        tty=False,
    )
