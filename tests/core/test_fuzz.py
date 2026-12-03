import contextlib
import ctypes
import json
import logging
import os
import signal
import sys
import time
from collections.abc import Callable
from io import BytesIO
from multiprocessing import Process
from pathlib import Path
from typing import Any

import pytest

from tests.utils.verification_reporter import VerificationReporter

pytestmark = pytest.mark.fuzzing

ROOT_DIR = Path(__file__).resolve().parents[2]
SEED_CORPUS_DIR = Path(__file__).resolve().parent / "corpora" / "fuzz_seeds"
DEFAULT_CACHE_ROOT = ROOT_DIR / ".cache" / "verification"
DEFAULT_FUZZ_RUNS = 25000
DEFAULT_FUZZ_MAX_TOTAL_TIME = 0
DEFAULT_FUZZ_UNIT_TIMEOUT = 10
DEFAULT_FUZZ_RSS_LIMIT_MB = 2048


def _resolve_fuzz_runs() -> int:
    raw = os.environ.get("IMEDNET_FUZZ_RUNS", str(DEFAULT_FUZZ_RUNS)).strip()
    runs = int(raw)
    if runs < 1:
        raise ValueError(f"IMEDNET_FUZZ_RUNS must be >= 1, got {runs}")
    return runs


def _resolve_fuzz_max_total_time() -> int:
    raw = os.environ.get("IMEDNET_FUZZ_MAX_TOTAL_TIME", str(DEFAULT_FUZZ_MAX_TOTAL_TIME)).strip()
    max_total_time = int(raw)
    if max_total_time < 0:
        raise ValueError(f"IMEDNET_FUZZ_MAX_TOTAL_TIME must be >= 0, got {max_total_time}")
    return max_total_time


def _resolve_fuzz_unit_timeout() -> int:
    raw = os.environ.get("IMEDNET_FUZZ_UNIT_TIMEOUT", str(DEFAULT_FUZZ_UNIT_TIMEOUT)).strip()
    unit_timeout = int(raw)
    if unit_timeout < 1:
        raise ValueError(f"IMEDNET_FUZZ_UNIT_TIMEOUT must be >= 1, got {unit_timeout}")
    return unit_timeout


def _current_peak_rss_mb() -> int:
    """Return the current process peak RSS (``ru_maxrss``) in MiB, or ``0`` if unavailable."""
    try:
        import resource
    except ImportError:
        return 0
    raw_maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if raw_maxrss <= 0:
        return 0
    if sys.platform == "darwin":
        return int((raw_maxrss + (1024 * 1024 - 1)) // (1024 * 1024))
    return int((raw_maxrss + 1023) // 1024)


def _resolve_fuzz_rss_limit_mb(
    default_headroom_mb: int = DEFAULT_FUZZ_RSS_LIMIT_MB,
) -> int:
    """Resolve libFuzzer ``-rss_limit_mb`` accounting for ``ru_maxrss`` inherited across ``fork()``."""
    raw = os.environ.get("IMEDNET_FUZZ_RSS_LIMIT_MB", "").strip()
    if raw:
        rss_limit_mb = int(raw)
        if rss_limit_mb < 0:
            raise ValueError(f"IMEDNET_FUZZ_RSS_LIMIT_MB must be >= 0, got {rss_limit_mb}")
        return rss_limit_mb
    inherited_mb = _current_peak_rss_mb()
    if inherited_mb <= 0:
        return default_headroom_mb
    return max(default_headroom_mb, inherited_mb + default_headroom_mb)


def _resolve_fuzz_reproducer() -> Path | None:
    raw = os.environ.get("IMEDNET_FUZZ_REPRODUCER", "").strip()
    if not raw:
        return None
    reproducer_path = Path(raw)
    if not reproducer_path.is_file():
        raise FileNotFoundError(f"IMEDNET_FUZZ_REPRODUCER file not found: {reproducer_path}")
    return reproducer_path


def _ingest_dynamic_model_bytes(
    data: bytes,
    contract_builder_cls: type[Any],
    engine_module: Any,
) -> None:
    engine_module._CONTRACT_CACHE = None

    with contextlib.suppress(Exception):
        parsed = json.loads(data)
        builder = contract_builder_cls()
        builder.ingest_postman_data(parsed)
        if not builder.contract.models:
            raise RuntimeError("No valid models could be loaded from contract specification.")
        engine_module._CONTRACT_CACHE = builder.contract


def _disable_inherited_coverage_in_worker() -> None:
    """Stop inherited pytest-cov/coverage tracing in forked Atheris workers."""
    for key in list(os.environ):
        if key.upper().startswith(("COV_", "COVERAGE_")) or key == "PYTEST_ADDOPTS":
            os.environ.pop(key, None)
    cov_embed = sys.modules.get("pytest_cov.embed")
    if cov_embed is not None:
        active_cov = getattr(cov_embed, "_active_cov", None)
        if active_cov is not None:
            with contextlib.suppress(Exception):
                active_cov.stop()
            setattr(cov_embed, "_active_cov", None)
    coverage_mod = sys.modules.get("coverage")
    coverage_cls = getattr(coverage_mod, "Coverage", None) if coverage_mod is not None else None
    current_fn = getattr(coverage_cls, "current", None) if coverage_cls is not None else None
    if callable(current_fn):
        for _ in range(8):
            current_cov = current_fn()
            if current_cov is None:
                break
            with contextlib.suppress(Exception):
                current_cov.stop()
            if current_fn() is current_cov:
                break
    trace_fn = sys.gettrace()
    if trace_fn is not None and "coverage" in type(trace_fn).__module__.lower():
        sys.settrace(None)


def run_fuzzer(
    runs: int,
    corpus_dir: str,
    seed_dir: str,
    artifact_dir: str,
    max_total_time: int = DEFAULT_FUZZ_MAX_TOTAL_TIME,
    unit_timeout: int = DEFAULT_FUZZ_UNIT_TIMEOUT,
    reproducer_path: str | None = None,
    *,
    custom_target: Callable[[bytes], None] | None = None,
    instrument: bool | None = None,
    rss_limit_mb: int | None = None,
) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    _disable_inherited_coverage_in_worker()
    effective_rss_limit_mb = _resolve_fuzz_rss_limit_mb() if rss_limit_mb is None else rss_limit_mb

    import atheris

    # Suppress logging inside the fuzzer child process without mutating pytest collection state
    logging.disable(logging.CRITICAL)

    should_instrument = (
        (reproducer_path is None and custom_target is None) if instrument is None else instrument
    )

    if custom_target is not None:
        target_fn = custom_target
    else:
        import_ctx = (
            atheris.instrument_imports(include=["imednet", "imednet_sinks"])
            if should_instrument
            else contextlib.nullcontext()
        )
        with import_ctx:
            import imednet.models.engine
            from imednet.datadict import load_from_csv
            from imednet.models.contract import ContractBuilder
            from imednet_sinks.warehouse import _records_to_arrow_table

        def fuzz_dynamic_model(data: bytes) -> None:
            _ingest_dynamic_model_bytes(data, ContractBuilder, imednet.models.engine)

        def fuzz_data_dictionary(data: bytes) -> None:
            with contextlib.suppress(Exception):
                load_from_csv(BytesIO(data))

        def fuzz_warehouse_transformation(data: bytes) -> None:
            try:
                text = data.decode("utf-8", errors="ignore")
                if not text:
                    return

                try:
                    records_data = json.loads(text)
                except json.JSONDecodeError:
                    records_data = [{"record_data": {"field": text[:50]}}]

                if not isinstance(records_data, list):
                    records_data = [records_data]

                class DummyRecord:
                    def __init__(self, d):
                        self.record_id = str(d.get("id", "1"))
                        self.form_id = str(d.get("form_id", "1"))
                        self.visit_id = str(d.get("visit_id", "1"))
                        self.subject_key = str(d.get("subject_key", "1"))
                        self.record_data = d.get("data", {})

                records = []
                for rd in records_data:
                    if isinstance(rd, dict):
                        records.append(DummyRecord(rd))

                _records_to_arrow_table(records)

            except Exception:
                pass

        def TestOneInput(data: bytes) -> None:
            if len(data) < 1:
                return

            mode = data[0] % 3
            if mode == 0:
                fuzz_dynamic_model(data)
            elif mode == 1:
                fuzz_data_dictionary(data)
            elif mode == 2:
                fuzz_warehouse_transformation(data)

        target_fn = TestOneInput

    Path(artifact_dir).mkdir(parents=True, exist_ok=True)
    artifact_prefix = f"-artifact_prefix={artifact_dir.rstrip('/')}/"
    rss_limit_arg = f"-rss_limit_mb={effective_rss_limit_mb}"
    if reproducer_path is not None:
        fuzzer_args = [
            sys.argv[0],
            f"-max_total_time={max_total_time}",
            f"-timeout={unit_timeout}",
            rss_limit_arg,
            artifact_prefix,
            reproducer_path,
        ]
    else:
        fuzzer_args = [
            sys.argv[0],
            f"-runs={runs}",
            f"-max_total_time={max_total_time}",
            f"-timeout={unit_timeout}",
            rss_limit_arg,
            artifact_prefix,
            corpus_dir,
            seed_dir,
        ]
    atheris.Setup(fuzzer_args, target_fn)
    try:
        atheris.Fuzz()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        if code != 0:
            sys.stdout.flush()
            sys.stderr.flush()
            ctypes.CDLL(None).exit(code)
        raise


def test_fuzzing() -> None:
    """Fuzz the core models and data pipelines using Atheris."""
    pytest.importorskip("atheris")
    runs = _resolve_fuzz_runs()
    max_total_time = _resolve_fuzz_max_total_time()
    unit_timeout = _resolve_fuzz_unit_timeout()
    reproducer = _resolve_fuzz_reproducer()

    cache_root = Path(os.environ.get("IMEDNET_VERIFICATION_CACHE_DIR", DEFAULT_CACHE_ROOT))
    corpus_dir = cache_root / "fuzz_corpus"
    artifact_dir = cache_root / "fuzz_artifacts"

    assert SEED_CORPUS_DIR.is_dir(), f"Missing committed fuzz seed directory: {SEED_CORPUS_DIR}"
    seed_files = [p for p in SEED_CORPUS_DIR.iterdir() if p.is_file()]
    assert seed_files, f"No committed fuzz seed files found in {SEED_CORPUS_DIR}"

    if reproducer is not None:
        passed_summary = f"Replayed fuzzing reproducer {reproducer.name} without crashes."
        failed_summary = f"Fuzzing reproducer {reproducer.name} triggered a failure."
    else:
        passed_summary = (
            f"Completed up to {runs:,} coverage-guided fuzzing iterations "
            f"across {len(seed_files)} committed seeds."
        )
        failed_summary = f"Coverage-guided fuzzing failed during {runs:,}-iteration run."

    with VerificationReporter(
        "fuzzing",
        passed_summary=passed_summary,
        failed_summary=failed_summary,
    ) as reporter:
        corpus_dir.mkdir(parents=True, exist_ok=True)
        start = time.perf_counter()
        p: Process | None = None
        try:
            p = Process(
                target=run_fuzzer,
                args=(
                    runs,
                    str(corpus_dir),
                    str(SEED_CORPUS_DIR),
                    str(artifact_dir),
                    max_total_time,
                    unit_timeout,
                    str(reproducer) if reproducer is not None else None,
                ),
            )
            p.start()
            artifact_dir.mkdir(parents=True, exist_ok=True)
            p.join()
        except BaseException as exc:
            if p is not None and p.pid is not None and p.is_alive():
                p.terminate()
                p.join(timeout=1.0)
                if p.is_alive():
                    p.kill()
                    p.join(timeout=5.0)
            elapsed = time.perf_counter() - start
            reporter.add_metric(
                "fuzz_iterations",
                1.0 if reproducer is not None else float(runs),
                unit="runs",
            )
            reporter.add_metric("fuzz_duration", elapsed, unit="seconds")
            reporter.add_metric("seed_corpus_files", float(len(seed_files)), unit="count")
            sig_label = "SIGINT" if isinstance(exc, KeyboardInterrupt) else "SIGTERM"
            reporter.add_violation(
                "fuzzer_interrupted",
                f"Fuzzer process terminated on {sig_label} after {elapsed:.2f}s.",
            )
            raise
        elapsed = time.perf_counter() - start

        reporter.add_metric(
            "fuzz_iterations",
            1.0 if reproducer is not None else float(runs),
            unit="runs",
        )
        reporter.add_metric("fuzz_duration", elapsed, unit="seconds")
        reporter.add_metric("seed_corpus_files", float(len(seed_files)), unit="count")

        if p.exitcode != 0:
            artifacts = [
                f"{x.name} ({x.stat().st_size} bytes)"
                for x in sorted(artifact_dir.iterdir(), key=lambda item: item.name)
                if x.is_file()
            ]
            detail = f" (artifacts: {', '.join(artifacts)})" if artifacts else ""
            msg = f"Fuzzer process exited with code {p.exitcode} after {elapsed:.2f}s{detail}"
            reporter.add_violation("fuzzer_crash", msg)
            assert p.exitcode == 0, msg
