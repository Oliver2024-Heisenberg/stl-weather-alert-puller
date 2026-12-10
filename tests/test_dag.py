"""Tests for dags/nws_tornado_hold_go_hourly.py (Stage 3: Airflow schedule).

Needs Airflow and the docker provider, so it is skipped in the plain .venv.
Run it inside the local Airflow container:
    docker compose -f docker-compose.airflow.yml exec airflow \
        python -m unittest discover -s /opt/airflow/tests -p test_dag.py -v
"""

import importlib.util
import inspect
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HAS_AIRFLOW = all(importlib.util.find_spec(m) for m in ("airflow", "airflow.providers.docker"))

DAGS_DIR = Path(__file__).resolve().parents[1] / "dags"
if not DAGS_DIR.is_dir():  # inside the Airflow container tests/ and dags/ are siblings under /opt/airflow
    DAGS_DIR = Path("/opt/airflow/dags")
DAG_FILE = DAGS_DIR / "nws_tornado_hold_go_hourly.py"
DAG_ID = "nws_tornado_hold_go_hourly"

TEST_ENV = {
    "NWS_USER_AGENT": "(last-mile-data-eng, dag-test@example.invalid)",
    "NWS_ROSTER_HOST_PATH": "/host/data/amazon_stl_delivery_zones.csv",
    "NWS_DUCKDB_HOST_PATH": "/host/data/zone_decisions.duckdb",
    "NWS_BOARD_HOST_DIR": "/host/board",
}


def load_dagbag(env):
    try:
        from airflow.dag_processing.dagbag import DagBag  # Airflow >= 3.1
    except ImportError:
        from airflow.models.dagbag import DagBag
    with mock.patch.dict(os.environ, env, clear=False):
        for key in set(TEST_ENV) - set(env):
            os.environ.pop(key, None)
        kwargs = {"dag_folder": str(DAG_FILE)}
        if "include_examples" in inspect.signature(DagBag.__init__).parameters:  # removed in Airflow 3.x
            kwargs["include_examples"] = False
        return DagBag(**kwargs)


@unittest.skipUnless(HAS_AIRFLOW, "Airflow and apache-airflow-providers-docker are not installed")
class DagTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dagbag = load_dagbag(TEST_ENV)
        cls.dag = cls.dagbag.dags.get(DAG_ID)
        cls.task = cls.dag.tasks[0] if cls.dag else None

    def test_no_import_errors(self):
        self.assertEqual(dict(self.dagbag.import_errors), {})
        self.assertIsNotNone(self.dag)
        self.assertEqual(len(self.dag.tasks), 1)

    def test_schedule_hourly_utc(self):
        self.assertEqual(self.dag.schedule, "0 * * * *")
        tt = self.dag.timetable
        self.assertEqual(type(tt).__name__, "CronTriggerTimetable")
        self.assertEqual(str(getattr(tt, "timezone", None) or getattr(tt, "_timezone", None)), "UTC")

    def test_start_date_fixed_utc(self):
        self.assertEqual(self.dag.start_date, datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.assertEqual(self.dag.start_date.utcoffset(), timedelta(0))

    def test_dag_settings(self):
        self.assertFalse(self.dag.catchup)
        self.assertEqual(self.dag.max_active_runs, 1)
        self.assertEqual(set(self.dag.tags), {"last_mile", "severe_weather"})

    def test_task_settings(self):
        t = self.task
        self.assertEqual(t.owner, "last-mile-data-eng")
        self.assertEqual(t.retries, 2)
        self.assertEqual(t.retry_delay, timedelta(minutes=5))
        self.assertEqual(t.execution_timeout, timedelta(minutes=20))

    def test_docker_operator(self):
        from airflow.providers.docker.operators.docker import DockerOperator
        t = self.task
        self.assertIsInstance(t, DockerOperator)
        self.assertEqual(t.image, "last-mile/nws-tornado-hold-go")
        self.assertIn("unix://var/run/docker.sock", str(t.docker_url))

    def test_mounts_from_env(self):
        mounts = {m["Target"]: m for m in self.task.mounts}
        self.assertEqual(set(mounts), {"/data/amazon_stl_delivery_zones.csv", "/data/zone_decisions.duckdb", "/data/board"})
        roster, db = mounts["/data/amazon_stl_delivery_zones.csv"], mounts["/data/zone_decisions.duckdb"]
        self.assertEqual(roster["Source"], TEST_ENV["NWS_ROSTER_HOST_PATH"])
        self.assertTrue(roster["ReadOnly"])
        self.assertEqual(db["Source"], TEST_ENV["NWS_DUCKDB_HOST_PATH"])
        self.assertFalse(db["ReadOnly"])
        self.assertEqual(mounts["/data/board"]["Source"], TEST_ENV["NWS_BOARD_HOST_DIR"])
        self.assertFalse(mounts["/data/board"]["ReadOnly"])
        self.assertTrue(all(m["Type"] == "bind" for m in mounts.values()))

    def test_user_agent_from_env_and_private(self):
        t = self.task
        private = getattr(t, "private_environment", None) or getattr(t, "_private_environment", {})
        self.assertEqual(private.get("NWS_USER_AGENT"), TEST_ENV["NWS_USER_AGENT"])
        self.assertNotIn("private_environment", t.template_fields)
        self.assertNotIn("NWS_USER_AGENT", t.environment or {}, "environment is rendered in the UI")

    def test_nothing_written_in_dag_file(self):
        source = DAG_FILE.read_text(encoding="utf-8")
        self.assertNotIn("@", source, "no contact address in the DAG")
        self.assertNotIn("/workspaces/", source, "host paths come from env vars")

    def test_logs_to_stdout(self):
        # DockerOperator streams the container's stdout/stderr into the task log.
        self.assertFalse(self.task.tty)
        self.assertTrue(self.task.retrieve_output is False)

    def test_missing_host_path_is_an_import_error(self):
        env = {k: v for k, v in TEST_ENV.items() if k != "NWS_DUCKDB_HOST_PATH"}
        bag = load_dagbag(env)
        self.assertTrue(bag.import_errors)
        self.assertIn("NWS_DUCKDB_HOST_PATH", "".join(bag.import_errors.values()))


if __name__ == "__main__":
    unittest.main()
