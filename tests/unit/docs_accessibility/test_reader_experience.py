"""Search ranking, WCAG 2.2 AA and reading-level checks for the built docs."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from tests.unit.docs_accessibility._chromium_harness import (
    ChromiumA11yHarness,
    resolve_built_html_dir,
)
from tests.unit.docs_accessibility._helpers import REPO_ROOT

# What people type, and the page that must come first.
SEARCHES = {
    "export": "how-to/export_destinations.html",
    "excel": "how-to/export_destinations.html",
    "masked": "how-to/export_destinations.html",
    "install": "how-to/install.html",
    "login": "tutorials/quick_start.html",
    "error": "how-to/troubleshooting.html",
    "403": "how-to/troubleshooting.html",
    "upload": "how-to/workflows/bulk_submission.html",
    "add subjects": "how-to/register_subjects.html",
    "query": "how-to/workflows/query_management.html",
    "audit": "how-to/audit_compliance.html",
    "validation": "how-to/validation.html",
    "veeva": "how-to/veeva_vault.html",
    "airflow": "how-to/airflow.html",
    # Names from code still lead to the Python reference.
    "ImednetSDK": "reference/api/imednet.html",
    "records.list": "reference/api/imednet.endpoints.html",
}

# Task guides stay at or below this Flesch-Kincaid grade.
MAX_GRADE = 9.0
GUIDES = (
    "index",
    "guides/get_data",
    "guides/submit_data",
    "guides/check_data",
    "guides/connect",
    "guides/python",
    "tutorials/quick_start",
    "how-to/install",
    "how-to/cli",
    "how-to/terminal_app",
    "how-to/troubleshooting",
    "how-to/export_destinations",
    "how-to/duckdb_integration",
    "how-to/snowflake_export",
    "how-to/register_subjects",
    "how-to/job_polling",
    "how-to/data_dictionary",
    "how-to/audit_compliance",
    "how-to/validation",
    "how-to/airflow",
    "how-to/veeva_vault",
    "how-to/workflows/bulk_submission",
    "how-to/workflows/record_update",
    "how-to/workflows/query_management",
    "how-to/workflows/triage_store",
    "how-to/workflows/uat_workflow",
    "how-to/workflows/data_extraction",
    "how-to/workflows/subject_data",
    "reference/glossary",
)
_DETAIL_SECTION = re.compile(r"<h2>(?:Use it from Python|Details and Python|Errors in Python)")
_AXE_RUN = """async () => (await window.axe.run(document, {
    runOnly: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'],
    resultTypes: ['violations']
})).violations.map((v) => v.id + ': ' + v.nodes.slice(0, 3).map((n) => n.html.slice(0, 160)))"""


@pytest.fixture(scope="module")
def built_html_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Resolve the pre-built Sphinx HTML."""
    return resolve_built_html_dir(tmp_path_factory)


@pytest.fixture(scope="module")
def chromium(built_html_dir: Path) -> Iterator[ChromiumA11yHarness]:
    """Yield a Chromium harness that serves the built docs."""
    harness = ChromiumA11yHarness(built_html_dir)
    try:
        yield harness
    finally:
        harness.close()


def _syllables(word: str) -> int:
    lowered = word.lower()
    count = len(re.findall(r"[aeiouy]+", lowered))
    silent_e = lowered.endswith("e") and not lowered.endswith("le") and count > 1
    return max(count - silent_e, 1)


def reading_grade(article: str) -> float:
    """Return the Flesch-Kincaid grade of the paragraphs and list items in some HTML."""
    words = sentences = syllables = 0
    for block in re.findall(r"<(?:p|li)[^>]*>(.*?)</(?:p|li)>", article, re.DOTALL):
        text = re.sub(r"<code.*?</code>", "code", block, flags=re.DOTALL)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
        for sentence in re.split(r"(?<=[.!?:])\s+", text):
            tokens = re.findall(r"[A-Za-z']+", sentence)
            if len(tokens) < 3:
                continue
            sentences += 1
            words += len(tokens)
            syllables += sum(map(_syllables, tokens))
    assert sentences, "no sentences found"
    return 0.39 * words / sentences + 11.8 * syllables / words - 15.59


@pytest.mark.unit
def test_reading_grade_separates_plain_and_dense_text() -> None:
    """The grade is low for short plain sentences and high for dense ones."""
    plain = "<p>Open the file. It has one row for each Record.</p>"
    dense = (
        "<p>Deterministic serialization guarantees idempotent reconciliation semantics across "
        "heterogeneous transactional persistence implementations and orchestration layers.</p>"
    )
    assert reading_grade(plain) < 4
    assert reading_grade(dense) > 16


@pytest.mark.unit
@pytest.mark.parametrize("page", GUIDES)
def test_guides_are_easy_to_read(built_html_dir: Path, page: str) -> None:
    """The task part of each guide stays readable. Python details are not counted."""
    source = (built_html_dir / f"{page}.html").read_text(encoding="utf-8")
    article = source[source.index("<article") : source.index("</article>")]
    grade = reading_grade(_DETAIL_SECTION.split(article)[0])
    assert grade <= MAX_GRADE, (
        f"{page} reads at grade {grade:.1f}. Use shorter sentences and words."
    )


@pytest.mark.unit
def test_pages_say_which_version_they_describe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Written pages name their version, and mention PyPI only when it has a different one."""
    pytest.importorskip("sphinx")
    from docs import conf as docs_conf

    app = SimpleNamespace(env=SimpleNamespace(found_docs={"how-to/install"}))

    def _note(release: str, page: str = "how-to/cli", doctree: object | None = object()) -> str:
        monkeypatch.setattr(docs_conf, "release", release)
        context = {"body": "", "pathto": lambda target: f"../{target}.html"}
        docs_conf._add_version_note(app, page, "page.html", context, doctree)
        return str(context["body"])

    status = json.loads((REPO_ROOT / "docs/pypi_status.json").read_text(encoding="utf-8"))
    on_pypi = status["imednet"]["version"]

    assert "PyPI" not in _note(on_pypi)
    assert f"imednet {on_pypi}." in _note(on_pypi)
    newer = _note("99.0.0")
    assert "imednet 99.0.0." in newer
    assert f"PyPI has {on_pypi}" in newer
    assert 'href="../how-to/install.html"' in newer
    assert _note("99.0.0", page="404") == ""
    assert _note("99.0.0", doctree=None) == ""


@pytest.mark.unit
def test_search_puts_the_right_page_first(chromium: ChromiumA11yHarness) -> None:
    """Everyday words find a guide first, and code names find the Python reference first."""

    def _search() -> dict[str, str]:
        page = chromium.context.new_page()
        found = {}
        for query in SEARCHES:
            page.goto(f"http://127.0.0.1:{chromium.port}/search.html?q={quote(query)}")
            first = page.locator("#search-results ul.search > li > a").first
            first.wait_for(state="attached")
            found[query] = str(first.get_attribute("href")).split("?")[0].split("#")[0]
        return found

    assert chromium.run_with_browser_recovery(_search) == SEARCHES


@pytest.mark.unit
@pytest.mark.parametrize(("width", "theme"), [(1280, "light"), (375, "dark")])
def test_guides_pass_wcag_22_aa_rules(
    chromium: ChromiumA11yHarness, width: int, theme: str
) -> None:
    """Every guide passes the axe rules for WCAG 2.0, 2.1 and 2.2 at levels A and AA."""

    def _audit() -> dict[str, list[str]]:
        page = chromium.context.new_page()
        page.set_viewport_size({"width": width, "height": 900})
        page.emulate_media(color_scheme=theme, reduced_motion="reduce")
        problems = {}
        for guide in GUIDES:
            page.goto(f"http://127.0.0.1:{chromium.port}/{guide}.html", wait_until="load")
            page.evaluate("(theme) => { document.body.dataset.theme = theme; }", theme)
            page.add_script_tag(content=chromium.axe_js_source)
            if violations := page.evaluate(_AXE_RUN):
                problems[guide] = violations
        return problems

    assert chromium.run_with_browser_recovery(_audit) == {}
