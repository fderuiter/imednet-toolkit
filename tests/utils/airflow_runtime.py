"""Shared Apache Airflow 3.x SQLite runtime helpers for DAG execution tests."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest


def reset_airflow_modules_if_stubbed() -> None:
    """Clear stubbed Airflow modules from ``sys.modules`` before importing real Airflow."""
    if (
        "airflow" not in sys.modules
        or getattr(sys.modules.get("airflow"), "__path__", None) is None
        or not getattr(sys.modules.get("airflow"), "__file__", None)
    ):
        for mod in list(sys.modules):
            if mod == "airflow" or mod.startswith(("airflow.", "apache_airflow_providers_imednet")):
                sys.modules.pop(mod, None)


def load_dag_from_file(dag_file: Path, dag_id: str) -> Any:
    """Load a DAG from a file inside ``AIRFLOW__CORE__DAGS_FOLDER``."""
    spec = importlib.util.spec_from_file_location(dag_file.stem, dag_file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[dag_file.stem] = module
    spec.loader.exec_module(module)
    return getattr(module, dag_id)


@contextmanager
def isolated_airflow_runtime_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Path]:
    """Initialize an isolated Apache Airflow 3 SQLite metadata DB and DAG bundle directory."""
    if (
        "airflow" not in sys.modules
        or getattr(sys.modules.get("airflow"), "__path__", None) is None
        or not getattr(sys.modules.get("airflow"), "__file__", None)
    ):
        for mod in list(sys.modules):
            if mod == "airflow" or mod.startswith(("airflow.", "apache_airflow_providers_imednet")):
                sys.modules.pop(mod, None)
    else:
        for mod in list(sys.modules):
            if mod.startswith(("apache_airflow_providers_imednet", "airflow.providers.imednet")):
                sys.modules.pop(mod, None)

    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level

    dags_dir = tmp_path / "dags"
    dags_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "airflow.db"
    db_uri = f"sqlite:///{db_path}"
    async_db_uri = f"sqlite+aiosqlite:///{db_path}"

    from airflow import settings
    from airflow.configuration import conf
    from airflow.dag_processing import bundles
    from airflow.dag_processing.bundles.manager import DagBundlesManager
    from airflow.utils import db

    bundle_manager_mod = getattr(bundles, "manager", None)
    snapshot_cache = getattr(bundle_manager_mod, "_load_bundle_config_snapshot", None)

    prev_conn = conf.get("database", "sql_alchemy_conn", fallback=None)
    prev_async_conn = conf.get("database", "sql_alchemy_conn_async", fallback=None)
    prev_pool_enabled = conf.get("database", "sql_alchemy_pool_enabled", fallback=None)
    prev_dags = conf.get("core", "dags_folder", fallback=None)
    prev_examples = conf.get("core", "load_examples", fallback=None)
    prev_bundles = conf.get("dag_processor", "dag_bundle_config_list", fallback=None)
    prev_settings_conn = settings.SQL_ALCHEMY_CONN
    has_async_conn_attr = hasattr(settings, "SQL_ALCHEMY_CONN_ASYNC")
    prev_settings_async_conn = getattr(settings, "SQL_ALCHEMY_CONN_ASYNC", None)
    prev_settings_dags = settings.DAGS_FOLDER

    bundle_cfg = json.dumps(
        [
            {
                "name": "dags-folder",
                "classpath": "airflow.dag_processing.bundles.local.LocalDagBundle",
                "kwargs": {"path": str(dags_dir), "refresh_interval": 0},
            }
        ]
    )

    monkeypatch.setenv("AIRFLOW_HOME", str(tmp_path))
    monkeypatch.setenv("AIRFLOW__CORE__DAGS_FOLDER", str(dags_dir))
    monkeypatch.setenv("AIRFLOW__CORE__LOAD_EXAMPLES", "False")
    monkeypatch.setenv("AIRFLOW__CORE__UNIT_TEST_MODE", "True")
    monkeypatch.setenv("AIRFLOW__DATABASE__SQL_ALCHEMY_CONN", db_uri)
    monkeypatch.setenv("AIRFLOW__DATABASE__SQL_ALCHEMY_CONN_ASYNC", async_db_uri)
    monkeypatch.setenv("AIRFLOW__DATABASE__SQL_ALCHEMY_POOL_ENABLED", "False")
    monkeypatch.setenv("AIRFLOW__DAG_PROCESSOR__DAG_BUNDLE_CONFIG_LIST", bundle_cfg)

    conf.set("core", "dags_folder", str(dags_dir))
    conf.set("core", "load_examples", "False")
    conf.set("database", "sql_alchemy_conn", db_uri)
    conf.set("database", "sql_alchemy_conn_async", async_db_uri)
    conf.set("database", "sql_alchemy_pool_enabled", "False")
    conf.set("dag_processor", "dag_bundle_config_list", bundle_cfg)
    if callable(getattr(snapshot_cache, "cache_clear", None)):
        snapshot_cache.cache_clear()

    settings.dispose_orm()
    settings.configure_vars()
    monkeypatch.setattr(settings, "DAGS_FOLDER", str(dags_dir))
    monkeypatch.setattr(settings, "SQL_ALCHEMY_CONN", db_uri)
    if has_async_conn_attr:
        monkeypatch.setattr(settings, "SQL_ALCHEMY_CONN_ASYNC", async_db_uri)
    settings.configure_orm()
    db.initdb()
    DagBundlesManager().sync_bundles_to_db()

    try:
        yield dags_dir
    finally:
        for env_key in list(os.environ):
            if env_key.startswith("AIRFLOW_CTX_"):
                os.environ.pop(env_key, None)

        settings.dispose_orm()
        if prev_conn is not None:
            conf.set("database", "sql_alchemy_conn", prev_conn)
        if prev_async_conn is not None:
            conf.set("database", "sql_alchemy_conn_async", prev_async_conn)
        if prev_pool_enabled is not None:
            conf.set("database", "sql_alchemy_pool_enabled", prev_pool_enabled)
        if prev_dags is not None:
            conf.set("core", "dags_folder", prev_dags)
        if prev_examples is not None:
            conf.set("core", "load_examples", prev_examples)
        if prev_bundles is not None:
            conf.set("dag_processor", "dag_bundle_config_list", prev_bundles)
        if callable(getattr(snapshot_cache, "cache_clear", None)):
            snapshot_cache.cache_clear()
        settings.configure_vars()
        settings.SQL_ALCHEMY_CONN = prev_settings_conn
        if has_async_conn_attr:
            settings.SQL_ALCHEMY_CONN_ASYNC = prev_settings_async_conn
        settings.DAGS_FOLDER = prev_settings_dags
        settings.configure_orm()

        root_logger.handlers = saved_handlers
        root_logger.setLevel(saved_level)
