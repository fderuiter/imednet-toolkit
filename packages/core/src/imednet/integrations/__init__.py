"""Integration helpers for exporting study data."""

import sys
from typing import TYPE_CHECKING

from .cdisc_export import (
    async_export_to_dataset_json,
    async_export_to_odm,
    export_to_dataset_json,
    export_to_odm,
)
from .dispatcher import async_export, register_async_tabular_target, register_tabular_target
from .export import (
    async_export_to_csv,
    async_export_to_duckdb,
    async_export_to_duckdb_by_form,
    async_export_to_excel,
    async_export_to_json,
    async_export_to_long_sql,
    async_export_to_parquet,
    async_export_to_sql,
    async_export_to_sql_by_form,
    export_to_csv,
    export_to_duckdb,
    export_to_duckdb_by_form,
    export_to_excel,
    export_to_json,
    export_to_long_sql,
    export_to_parquet,
    export_to_sql,
    export_to_sql_by_form,
)
from .parquet import async_export_to_hive_parquet, export_to_hive_parquet, hive_parquet_query
from .parquet_engine import PartitionedStorageEngine, PyArrowDatasetPartitionedStorageEngine
from .sink_base import AsyncExportSink, ExportSink, SinkConfig, async_run_streaming_export

if TYPE_CHECKING:
    from .dispatcher import export as export
else:
    export = sys.modules[f"{__name__}.export"]

# Register standard tabular targets
register_tabular_target("csv", export_to_csv)
register_tabular_target("dataset_json", export_to_dataset_json)
register_tabular_target("duckdb", export_to_duckdb)
register_tabular_target("duckdb_by_form", export_to_duckdb_by_form)
register_tabular_target("excel", export_to_excel)
register_tabular_target("json", export_to_json)
register_tabular_target("long_sql", export_to_long_sql)
register_tabular_target("odm", export_to_odm)
register_tabular_target("parquet", export_to_parquet)
register_tabular_target("sql", export_to_sql)
register_tabular_target("sql_by_form", export_to_sql_by_form)
register_tabular_target("hive_parquet", export_to_hive_parquet)

# Register native async tabular targets
register_async_tabular_target("csv", async_export_to_csv)
register_async_tabular_target("dataset_json", async_export_to_dataset_json)
register_async_tabular_target("duckdb", async_export_to_duckdb)
register_async_tabular_target("duckdb_by_form", async_export_to_duckdb_by_form)
register_async_tabular_target("excel", async_export_to_excel)
register_async_tabular_target("json", async_export_to_json)
register_async_tabular_target("long_sql", async_export_to_long_sql)
register_async_tabular_target("odm", async_export_to_odm)
register_async_tabular_target("parquet", async_export_to_parquet)
register_async_tabular_target("sql", async_export_to_sql)
register_async_tabular_target("sql_by_form", async_export_to_sql_by_form)
register_async_tabular_target("hive_parquet", async_export_to_hive_parquet)

__all__ = [  # noqa: RUF022
    # Unified entry points
    "export",
    "async_export",
    # Tabular path (sync)
    "export_to_csv",
    "export_to_dataset_json",
    "export_to_duckdb",
    "export_to_duckdb_by_form",
    "export_to_excel",
    "export_to_hive_parquet",
    "export_to_json",
    "export_to_long_sql",
    "export_to_odm",
    "export_to_parquet",
    "export_to_sql_by_form",
    "export_to_sql",
    # Tabular path (native async)
    "async_export_to_csv",
    "async_export_to_dataset_json",
    "async_export_to_duckdb",
    "async_export_to_duckdb_by_form",
    "async_export_to_excel",
    "async_export_to_hive_parquet",
    "async_export_to_json",
    "async_export_to_long_sql",
    "async_export_to_odm",
    "async_export_to_parquet",
    "async_export_to_sql_by_form",
    "async_export_to_sql",
    "hive_parquet_query",
    "PartitionedStorageEngine",
    "PyArrowDatasetPartitionedStorageEngine",
    # Shared sink base
    "SinkConfig",
    "ExportSink",
    "AsyncExportSink",
    "async_run_streaming_export",
]
