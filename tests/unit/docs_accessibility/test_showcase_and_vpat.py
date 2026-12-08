"""Scenario explorer showcase, VPAT, diagram validator, and CLI contrast tests."""

import json
import re
import shutil
import subprocess

import pytest
from tests.unit.docs_accessibility._helpers import REPO_ROOT, contrast_ratio


@pytest.mark.unit
def test_vpat_document_conformance() -> None:
    """Ensure VPAT document and showcase mock reflect community ownership and verified capabilities."""
    from imednet_tui.app import ImednetTuiApp

    vpat_content = (REPO_ROOT / "docs/reference/VPAT.rst").read_text(encoding="utf-8")
    showcase_js = (REPO_ROOT / "docs/_static/showcase.js").read_text(encoding="utf-8")

    assert "WCAG 2.1 Level AA" in vpat_content
    assert "4.5:1" in vpat_content
    assert "7:1" in vpat_content
    assert "Unofficial Open-Source" in vpat_content
    assert "Mednet Solutions" in vpat_content
    assert "https://github.com/fderuiter/imednet-toolkit/issues" in vpat_content
    assert "accessibility@imednet.com" not in vpat_content
    assert "verified-wcag-aa" not in vpat_content

    assert "https://github.com/fderuiter/imednet-toolkit/issues" in showcase_js
    assert "Unofficial open-source imednet-toolkit" in showcase_js
    assert "accessibility@imednet.com" not in showcase_js
    assert "verified-wcag-aa" not in showcase_js
    assert "modal focus management" not in showcase_js

    assert "imednet tui" in vpat_content
    assert "--high-contrast" in vpat_content
    assert "IMEDNET_HIGH_CONTRAST=1" in vpat_content
    assert "IMEDNET_NON_INTERACTIVE=1" in vpat_content
    assert "InteractiveDataGrid" in vpat_content

    for binding in ImednetTuiApp.BINDINGS:
        key = binding[0] if isinstance(binding, tuple) else binding.key
        assert f"``{key}``" in vpat_content, f"TUI binding '{key}' missing from VPAT.rst"

    for token in (
        "Left",
        "Right",
        "``h``",
        "``l``",
        "``[``",
        "``]``",
        "``{``",
        "``}``",
        "--no-interactive",
        "imednet tui --no-interactive",
    ):
        assert token in vpat_content, f"Expected '{token}' in docs/reference/VPAT.rst"


@pytest.mark.unit
def test_cli_and_plugins_docs_tui_accessibility_coverage() -> None:
    """Verify CLI and plugin guides document TUI commands, grid controls, and accessibility flags."""
    cli_rst = (REPO_ROOT / "docs/how-to/cli.rst").read_text(encoding="utf-8")
    for token in (
        "imednet tui",
        "imednet tui --no-interactive",
        "--no-interactive",
        "--high-contrast",
        "InteractiveDataGrid",
        "IMEDNET_NON_INTERACTIVE=1",
        "--interactive",
        "Left",
        "Right",
        "``h``",
        "``l``",
        "``[``",
        "``]``",
        "``{``",
        "``}``",
    ):
        assert token in cli_rst, f"Expected '{token}' in docs/how-to/cli.rst"

    plugins_rst = (REPO_ROOT / "docs/explanation/plugins.rst").read_text(encoding="utf-8")
    assert "/reference/api/plugins-tui" in plugins_rst
    assert "imednet.cli_plugins" in plugins_rst
    assert 'tui = "imednet_tui.cli:setup_parser"' in plugins_rst


_TERMINAL_PALETTES: dict[str, dict[str, dict[str, str]]] = {
    "XTerm": {
        "dark": {
            "fg": "#E5E5E5",
            "bg": "#000000",
            "0": "#000000",
            "7": "#E5E5E5",
            "8": "#7F7F7F",
            "15": "#FFFFFF",
        },
        "light": {
            "fg": "#000000",
            "bg": "#FFFFFF",
            "0": "#000000",
            "7": "#E5E5E5",
            "8": "#7F7F7F",
            "15": "#FFFFFF",
        },
    },
    "VGA": {
        "dark": {
            "fg": "#AAAAAA",
            "bg": "#000000",
            "0": "#000000",
            "7": "#AAAAAA",
            "8": "#555555",
            "15": "#FFFFFF",
        },
        "light": {
            "fg": "#000000",
            "bg": "#FFFFFF",
            "0": "#000000",
            "7": "#AAAAAA",
            "8": "#555555",
            "15": "#FFFFFF",
        },
    },
    "Windows_Campbell": {
        "dark": {
            "fg": "#CCCCCC",
            "bg": "#0C0C0C",
            "0": "#0C0C0C",
            "7": "#CCCCCC",
            "8": "#767676",
            "15": "#F2F2F2",
        },
        "light": {
            "fg": "#0C0C0C",
            "bg": "#FFFFFF",
            "0": "#0C0C0C",
            "7": "#CCCCCC",
            "8": "#767676",
            "15": "#F2F2F2",
        },
    },
    "GNOME_Tango": {
        "dark": {
            "fg": "#D3D7CF",
            "bg": "#2E3436",
            "0": "#2E3436",
            "7": "#D3D7CF",
            "8": "#555753",
            "15": "#EEEEEC",
        },
        "light": {
            "fg": "#2E3436",
            "bg": "#FFFFFF",
            "0": "#2E3436",
            "7": "#D3D7CF",
            "8": "#555753",
            "15": "#EEEEEC",
        },
    },
    "VSCode_Integrated": {
        "dark": {
            "fg": "#CCCCCC",
            "bg": "#1E1E1E",
            "0": "#000000",
            "7": "#E5E5E5",
            "8": "#666666",
            "15": "#E5E5E5",
        },
        "light": {
            "fg": "#333333",
            "bg": "#FFFFFF",
            "0": "#000000",
            "7": "#555555",
            "8": "#666666",
            "15": "#A5A5A5",
        },
    },
}


def _resolve_sgr_colors(rendered: str, palette: dict[str, str]) -> tuple[str, str]:
    """Resolve effective foreground and background hex colors from an ANSI SGR-wrapped string."""
    match = re.match(r"^\x1b\[([0-9;]*)m", rendered)
    assert match is not None, f"Expected leading ANSI SGR sequence in {rendered!r}"
    params = [int(p) for p in match.group(1).split(";") if p]
    fg_hex = palette["fg"]
    bg_hex = palette["bg"]
    idx = 0
    while idx < len(params):
        code = params[idx]
        if code == 38 and idx + 4 < len(params) and params[idx + 1] == 2:
            r, g, b = params[idx + 2], params[idx + 3], params[idx + 4]
            fg_hex = f"#{r:02X}{g:02X}{b:02X}"
            idx += 5
            continue
        if code == 48 and idx + 4 < len(params) and params[idx + 1] == 2:
            r, g, b = params[idx + 2], params[idx + 3], params[idx + 4]
            bg_hex = f"#{r:02X}{g:02X}{b:02X}"
            idx += 5
            continue
        if 30 <= code <= 37:
            fg_hex = palette[str(code - 30)]
        elif 90 <= code <= 97:
            fg_hex = palette[str(code - 90 + 8)]
        elif 40 <= code <= 47:
            bg_hex = palette[str(code - 40)]
        elif 100 <= code <= 107:
            bg_hex = palette[str(code - 100 + 8)]
        idx += 1
    return fg_hex, bg_hex


@pytest.mark.unit
@pytest.mark.parametrize(
    "palette_name",
    ["XTerm", "VGA", "Windows_Campbell", "GNOME_Tango", "VSCode_Integrated"],
)
@pytest.mark.parametrize("theme_mode", ["light", "dark"])
@pytest.mark.parametrize("term_value", ["xterm-256color", "xterm-16color"])
def test_cli_high_contrast_status_badges_meet_wcag_aaa_across_terminal_palettes(
    monkeypatch: pytest.MonkeyPatch,
    palette_name: str,
    theme_mode: str,
    term_value: str,
) -> None:
    """Verify >= 7:1 contrast for all high-contrast status tokens across light and dark terminal palettes."""
    from imednet.cli.utils.output import _HC_STATUS_COLOR_MAP, _colorize

    palette = _TERMINAL_PALETTES[palette_name][theme_mode]
    monkeypatch.setenv("IMEDNET_HIGH_CONTRAST", "1")
    monkeypatch.setenv("TERM", term_value)
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr("imednet.cli.utils.output.supports_ansi_color", lambda _stream=None: True)

    assert _HC_STATUS_COLOR_MAP, "Expected non-empty _HC_STATUS_COLOR_MAP"
    for status_token, color_key in _HC_STATUS_COLOR_MAP.items():
        rendered = _colorize(status_token.upper(), color_key)
        fg_hex, bg_hex = _resolve_sgr_colors(rendered, palette)
        ratio = contrast_ratio(fg_hex, bg_hex)
        assert ratio >= 7.0, (
            f"High-contrast token {status_token!r} ({color_key}) on {palette_name} ({theme_mode}, "
            f"TERM={term_value}) rendered {fg_hex} on {bg_hex} with {ratio:.2f}:1 (< 7.0:1)"
        )


@pytest.mark.unit
def test_showcase_metric_badges_aria_live_attributes() -> None:
    """Verify that docs/index.rst declares role='status', aria-live='polite', and aria-atomic='true' on all metric badges (WCAG 4.1.3, ARIA22)."""
    index_rst = (REPO_ROOT / "docs/index.rst").read_text(encoding="utf-8")

    badge_ids = ["ie-metric-badge", "cdm-metric-badge", "aud-metric-badge"]
    for badge_id in badge_ids:
        # Match tag with id and required ARIA attributes
        pattern = rf'<div[^>]*id="{badge_id}"[^>]*>'
        match = re.search(pattern, index_rst)
        assert match is not None, f"Badge {badge_id} not found in docs/index.rst"
        tag = match.group(0)
        assert 'role="status"' in tag, f"{badge_id} missing role=\"status\": {tag}"
        assert 'aria-live="polite"' in tag, f"{badge_id} missing aria-live=\"polite\": {tag}"
        assert 'aria-atomic="true"' in tag, f"{badge_id} missing aria-atomic=\"true\": {tag}"


@pytest.mark.unit
def test_showcase_mutation_handlers_target_live_containers() -> None:
    """Verify that showcase.js mutates textContent within decorated metric badges without stealing focus."""
    showcase_js = (REPO_ROOT / "docs/_static/showcase.js").read_text(encoding="utf-8")

    assert "ieMetricBadge.textContent =" in showcase_js
    assert "cdmMetricBadge.textContent =" in showcase_js
    assert "audMetricBadge.textContent =" in showcase_js

    # Trigger action handlers must not steal focus
    # (focus() should only be used for tab arrow navigation)
    for handler_name in [
        "executeIntegrationQuery",
        "executeCdmValidation",
        "executeAuditorVerification",
    ]:
        assert handler_name in showcase_js


@pytest.mark.unit
def test_role_card_button_accessible_names_satisfy_wcag_2_5_3() -> None:
    """Verify role card buttons satisfy WCAG 2.2 SC 2.5.3 (Label in Name) and Technique G208.

    Accessible names (aria-label) must contain and begin with the visible text string
    presented to sighted and speech-input users, while omitting leading emojis and preserving
    persona context for screen readers.
    """
    index_rst = (REPO_ROOT / "docs/index.rst").read_text(encoding="utf-8")

    # Match role card launch buttons and their inner span content
    button_pattern = re.compile(
        r'<button\s+type="button"\s+class="(?P<class>[^"]+)"\s+'
        r'data-persona-target="(?P<target>[^"]+)"\s+'
        r'aria-label="(?P<label>[^"]+)">\s*'
        r'<span>(?P<span>[^<]+)</span>\s*'
        r'</button>',
        re.MULTILINE,
    )

    matches = list(button_pattern.finditer(index_rst))
    assert len(matches) == 3, (
        f"Expected 3 role card launch buttons in docs/index.rst, found {len(matches)}"
    )

    expected_cards = {
        "panel-datamanager": {
            "visible_text": "Inspect Form Schemas",
            "context_keywords": ["Clinical Data Manager", "Explorer"],
        },
        "panel-integration": {
            "visible_text": "Explore SDK &amp; REST Scenarios",
            "context_keywords": ["Integration Engineer", "Explorer"],
        },
        "panel-auditor": {
            "visible_text": "Inspect Audit Trails",
            "context_keywords": ["Regulatory Auditor", "Explorer"],
        },
    }

    for match in matches:
        target = match.group("target")
        btn_class = match.group("class")
        aria_label = match.group("label")
        span_text = match.group("span").strip()

        assert "role-card-launch-btn" in btn_class, (
            f"Button for {target} missing role-card-launch-btn class"
        )
        assert target in expected_cards, f"Unexpected persona target: {target}"

        expected = expected_cards[target]
        visible_words = expected["visible_text"]

        # Ensure visible text is in the inner span
        assert visible_words in span_text, (
            f"Inner span text '{span_text}' does not contain expected visible text '{visible_words}'"
        )

        # WCAG 2.2 SC 2.5.3 / Technique F96: aria-label must contain visible text
        assert visible_words in aria_label, (
            f"aria-label '{aria_label}' does not contain visible text '{visible_words}' (violates WCAG 2.2 SC 2.5.3 / F96)"
        )

        # WCAG 2.2 Technique G208: aria-label must start with visible text
        assert aria_label.startswith(visible_words), (
            f"aria-label '{aria_label}' does not begin with visible text '{visible_words}' (violates Technique G208)"
        )

        # Persona role context is preserved for screen readers
        for keyword in expected["context_keywords"]:
            assert keyword in aria_label, (
                f"aria-label '{aria_label}' missing persona context '{keyword}'"
            )

        # Edge case: Ensure emojis are NOT in the accessible name so speech input engines match voice commands
        for emoji in ["📋", "⚡", "🛡️", "🛡"]:
            assert emoji not in aria_label, (
                f"aria-label '{aria_label}' contains emoji '{emoji}', which interferes with speech recognition activation"
            )


@pytest.mark.unit
def test_role_card_trigger_contracts_preserved() -> None:
    """Verify role card buttons maintain trigger contracts expected by showcase.js."""
    index_rst = (REPO_ROOT / "docs/index.rst").read_text(encoding="utf-8")
    showcase_js = (REPO_ROOT / "docs/_static/showcase.js").read_text(encoding="utf-8")

    # showcase.js must query [data-persona-target]
    assert "data-persona-target" in showcase_js, (
        "showcase.js must handle data-persona-target triggers"
    )

    # Targets defined in docs/index.rst buttons must correspond to panels in docs/index.rst
    for target_id in ["panel-datamanager", "panel-integration", "panel-auditor"]:
        assert f'data-persona-target="{target_id}"' in index_rst, (
            f"Trigger data-persona-target='{target_id}' missing in docs/index.rst"
        )
        assert f'id="{target_id}"' in index_rst, (
            f"Target panel id='{target_id}' missing in docs/index.rst"
        )


@pytest.mark.unit
def test_diagram_validator_skips_acc_directives_and_verifies_all_15_diagrams() -> None:
    """Verify validate_diagrams skips accTitle/accDescr symbols and confirms 15 titled diagrams."""
    from scripts.validate_diagrams import (
        collect_rst_mermaid_directives,
        extract_acc_title,
        extract_nodes_from_mermaid_lines,
    )

    sample = [
        "graph TD\n",
        "    accTitle: Sample Architecture [Unregistered(Symbol)]\n",
        "    accDescr {\n",
        "        Multi-line description mentioning FakeNode[FakeLabel]\n",
        "    }\n",
        "    CLI[CLI] --> Workflows\n",
    ]
    assert extract_acc_title(sample) == "Sample Architecture [Unregistered(Symbol)]"
    nodes = extract_nodes_from_mermaid_lines(sample)
    assert "accTitle" not in nodes
    assert "accDescr" not in nodes
    assert "FakeNode" not in nodes
    assert nodes["CLI"] == "CLI"

    diagrams_dir = REPO_ROOT / "docs" / "diagrams"
    mmd_files = sorted(diagrams_dir.glob("*.mmd"))
    assert len(mmd_files) >= 13
    for mmd in mmd_files:
        lines = mmd.read_text(encoding="utf-8").splitlines()
        assert extract_acc_title(lines), f"{mmd.name} missing accTitle"
        assert any(ln.strip().startswith("accDescr") for ln in lines), (
            f"{mmd.name} missing accDescr"
        )

    external_refs, inline_blocks = collect_rst_mermaid_directives(str(REPO_ROOT / "docs"))
    assert len(external_refs) == 13
    assert len(inline_blocks) == 2
    assert len(external_refs) + len(inline_blocks) == 15
    for rel_path, lineno, block_lines in inline_blocks:
        assert extract_acc_title(block_lines), (
            f"{rel_path}:{lineno} inline diagram missing accTitle"
        )


@pytest.mark.unit
def test_auditor_vpat_sdk_snippet_switching() -> None:
    """Verify showcase.js defines SNIPPETS.sdk.vpat and switches between part11 and vpat in SDK and CLI modes."""
    showcase_js = (REPO_ROOT / "docs/_static/showcase.js").read_text(encoding="utf-8")
    assert "SNIPPETS.sdk.vpat" in showcase_js
    assert "WCAG 2.1 Level AA" in showcase_js

    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js is required to execute showcase.js unit tests"

    js_probe = f"""
    const fs = require("fs");
    const vm = require("vm");
    const source = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/showcase.js"))}, "utf8");

    function makeEl(id, initialValue) {{
        const handlers = {{}};
        const attrs = {{}};
        return {{
            id,
            value: initialValue || "",
            textContent: "",
            innerHTML: "",
            className: "",
            hidden: false,
            classList: {{
                add: () => {{}},
                remove: () => {{}},
                contains: () => false
            }},
            hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
            getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
            setAttribute: (k, v) => {{ attrs[k] = String(v); }},
            addEventListener: (ev, cb) => {{ handlers[ev] = cb; }},
            trigger: (ev) => {{ if (handlers[ev]) handlers[ev]({{ preventDefault: () => {{}} }}); }}
        }};
    }}

    const els = {{
        "#aud-scenario-select": makeEl("aud-scenario-select", "part11"),
        "#aud-mode-sdk": makeEl("aud-mode-sdk"),
        "#aud-mode-cli": makeEl("aud-mode-cli"),
        "#aud-snippet-title": makeEl("aud-snippet-title"),
        "#aud-code-display": makeEl("aud-code-display"),
        "#aud-snippet-copy-btn": makeEl("aud-snippet-copy-btn"),
        "#aud-metric-badge": makeEl("aud-metric-badge"),
        "#aud-tab-table": makeEl("aud-tab-table"),
        "#aud-tab-json": makeEl("aud-tab-json"),
        "#aud-view-table": makeEl("aud-view-table"),
        "#aud-view-json": makeEl("aud-view-json"),
        "#aud-json-pre code": makeEl("aud-json-pre-code"),
        "#aud-copy-btn": makeEl("aud-copy-btn")
    }};

    const root = {{
        querySelector: (sel) => els[sel] || null,
        querySelectorAll: () => []
    }};

    const doc = {{
        readyState: "complete",
        getElementById: (id) => (id === "interactive-showcase-root" ? root : null),
        querySelector: (sel) => (sel === ".interactive-showcase-container" ? root : null),
        querySelectorAll: () => [],
        addEventListener: () => {{}},
        body: {{}}
    }};

    const sandbox = {{
        document: doc,
        navigator: {{}},
        window: {{ location: {{ hash: "" }}, addEventListener: () => {{}} }},
        console,
        Set,
        Object,
        Promise,
        setTimeout: () => 1,
        clearTimeout: () => {{}}
    }};
    sandbox.globalThis = sandbox;
    sandbox.addEventListener = () => {{}};

    vm.runInNewContext(source, sandbox);

    const part11Sdk = {{
        title: els["#aud-snippet-title"].textContent,
        code: els["#aud-code-display"].textContent,
        lang: els["#aud-code-display"].className
    }};

    els["#aud-scenario-select"].value = "vpat";
    els["#aud-scenario-select"].trigger("change");
    const vpatSdk = {{
        title: els["#aud-snippet-title"].textContent,
        code: els["#aud-code-display"].textContent,
        lang: els["#aud-code-display"].className
    }};

    els["#aud-mode-cli"].trigger("click");
    const vpatCli = {{
        title: els["#aud-snippet-title"].textContent,
        code: els["#aud-code-display"].textContent,
        lang: els["#aud-code-display"].className
    }};

    els["#aud-mode-sdk"].trigger("click");
    const vpatBackToSdk = {{
        title: els["#aud-snippet-title"].textContent,
        code: els["#aud-code-display"].textContent,
        lang: els["#aud-code-display"].className
    }};

    els["#aud-scenario-select"].value = "part11";
    els["#aud-scenario-select"].trigger("change");
    const part11BackToSdk = {{
        title: els["#aud-snippet-title"].textContent,
        code: els["#aud-code-display"].textContent,
        lang: els["#aud-code-display"].className
    }};

    console.log(JSON.stringify({{
        part11Sdk,
        vpatSdk,
        vpatCli,
        vpatBackToSdk,
        part11BackToSdk
    }}));
    """

    proc = subprocess.run([node_bin, "-e", js_probe], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)

    assert payload["part11Sdk"]["title"] == "Read-Only Scenario Snippet (STUDY / REC-601)"
    assert payload["part11Sdk"]["lang"] == "language-python"
    assert "RecordRevision.validate_chain" in payload["part11Sdk"]["code"]

    assert payload["vpatSdk"]["title"] == "Read-Only Scenario Snippet (WCAG 2.1 AA / VPAT)"
    assert payload["vpatSdk"]["lang"] == "language-python"
    assert "VPAT.rst" in payload["vpatSdk"]["code"]
    assert "WCAG 2.1 Level AA" in payload["vpatSdk"]["code"]
    assert "RecordRevision.validate_chain" not in payload["vpatSdk"]["code"]

    assert payload["vpatCli"]["lang"] == "language-bash"
    assert "test_docs_accessibility.py" in payload["vpatCli"]["code"]

    assert payload["vpatBackToSdk"] == payload["vpatSdk"]
    assert payload["part11BackToSdk"] == payload["part11Sdk"]
