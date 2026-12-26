"""Contrast ratio and theme token CSS accessibility contract tests."""

import json
import re

import pytest
from tests.unit.docs_accessibility._helpers import (
    REPO_ROOT,
    blend_tint,
    contrast_ratio,
)


def _load_html_theme_options() -> dict[str, dict[str, str]]:
    pytest.importorskip("sphinx")
    from docs.conf import html_theme_options

    return html_theme_options


@pytest.mark.unit
def test_light_mode_brand_button_contrast() -> None:
    """Active brand buttons in light mode must provide at least 4.5:1 contrast."""
    light_vars = _load_html_theme_options().get("light_css_variables", {})
    btn_text = light_vars.get("color-brand-btn-text") or light_vars.get("color-brand-button-text")
    brand_primary = light_vars.get("color-brand-primary")

    assert btn_text is not None, "Brand button text token missing in light theme"
    assert brand_primary is not None, "Brand primary color missing in light theme"

    ratio = contrast_ratio(btn_text, brand_primary)
    assert ratio >= 4.5, f"Light mode brand button contrast {ratio:.2f}:1 fails WCAG AA (>= 4.5:1)"


@pytest.mark.unit
def test_dark_mode_brand_button_contrast() -> None:
    """Active brand buttons in dark mode must provide at least 4.5:1 contrast."""
    dark_vars = _load_html_theme_options().get("dark_css_variables", {})
    btn_text = dark_vars.get("color-brand-btn-text") or dark_vars.get("color-brand-button-text")
    brand_primary = dark_vars.get("color-brand-primary")

    assert btn_text is not None, "Brand button text token missing in dark theme"
    assert brand_primary is not None, "Brand primary color missing in dark theme"

    ratio = contrast_ratio(btn_text, brand_primary)
    assert ratio >= 4.5, f"Dark mode brand button contrast {ratio:.2f}:1 fails WCAG AA (>= 4.5:1)"


@pytest.mark.unit
def test_light_mode_status_badge_contrast() -> None:
    """Status badge colors in light mode must provide at least 4.5:1 contrast on white and card containers."""
    light_vars = _load_html_theme_options().get("light_css_variables", {})
    white_bg = "#ffffff"

    for token_name, tint_hex in [
        ("color-status-success", "#10b981"),
        ("color-status-warning", "#f59e0b"),
        ("color-status-danger", "#ef4444"),
    ]:
        color = light_vars.get(token_name)
        assert color is not None, f"Semantic token {token_name} missing in light theme"

        # On solid white
        ratio_white = contrast_ratio(color, white_bg)
        assert ratio_white >= 4.5, (
            f"Light mode {token_name} ({color}) on white is {ratio_white:.2f}:1, below 4.5:1"
        )

        # On 15% tinted badge background
        tint_bg = blend_tint(tint_hex, 0.15, white_bg)
        ratio_tint = contrast_ratio(color, tint_bg)
        assert ratio_tint >= 4.5, (
            f"Light mode {token_name} ({color}) on tinted bg {tint_bg} is {ratio_tint:.2f}:1, below 4.5:1"
        )


@pytest.mark.unit
def test_dark_mode_status_badge_contrast() -> None:
    """Status badge colors in dark mode must provide at least 4.5:1 contrast on card containers."""
    dark_vars = _load_html_theme_options().get("dark_css_variables", {})
    card_bg = "#1a1c1e"  # Furo dark mode background-secondary

    for token_name, tint_hex in [
        ("color-status-success", "#10b981"),
        ("color-status-warning", "#f59e0b"),
        ("color-status-danger", "#ef4444"),
    ]:
        color = dark_vars.get(token_name)
        assert color is not None, f"Semantic token {token_name} missing in dark theme"

        # On card background
        ratio_card = contrast_ratio(color, card_bg)
        assert ratio_card >= 4.5, (
            f"Dark mode {token_name} ({color}) on card {card_bg} is {ratio_card:.2f}:1, below 4.5:1"
        )

        # On 15% tinted badge background
        tint_bg = blend_tint(tint_hex, 0.15, card_bg)
        ratio_tint = contrast_ratio(color, tint_bg)
        assert ratio_tint >= 4.5, (
            f"Dark mode {token_name} ({color}) on tinted bg {tint_bg} is {ratio_tint:.2f}:1, below 4.5:1"
        )


@pytest.mark.unit
def test_custom_css_rules_and_overrides() -> None:
    """Ensure custom.css uses semantic tokens and includes dark mode overrides."""
    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")

    # Inaccessible hardcoded status colors must not appear
    for non_compliant_hex in ["#059669", "#d97706", "#dc2626"]:
        assert non_compliant_hex not in css_content, (
            f"Found deprecated non-compliant color {non_compliant_hex} in docs/_static/custom.css"
        )

    # Brand button text token must be consumed
    assert (
        "var(--color-brand-btn-text" in css_content
        or "var(--color-brand-button-text" in css_content
    )

    # Dark theme overrides for cards and table hover must exist
    assert 'body[data-theme="dark"] .role-card' in css_content
    assert 'body[data-theme="dark"] .explorer-dataframe-table' in css_content

    # Visible focus styles for preformatted code blocks
    assert "pre:focus-visible" in css_content
    assert "outline: 2px solid var(--color-brand-primary)" in css_content


@pytest.mark.unit
def test_interactive_cells_contrast() -> None:
    """Verify interactive code cells meet WCAG AA (>= 4.5:1) in both themes."""
    html_theme_options = _load_html_theme_options()
    light_vars = html_theme_options.get("light_css_variables", {})
    dark_vars = html_theme_options.get("dark_css_variables", {})

    # Run button contrast in light mode
    light_btn_bg = light_vars["color-brand-primary"]
    light_btn_text = light_vars["color-brand-btn-text"]
    light_btn_ratio = contrast_ratio(light_btn_text, light_btn_bg)
    assert light_btn_ratio >= 4.5, f"Light mode run button contrast {light_btn_ratio:.2f}:1 < 4.5:1"

    # Run button contrast in dark mode
    dark_btn_bg = dark_vars["color-brand-primary"]
    dark_btn_text = dark_vars["color-brand-btn-text"]
    dark_btn_ratio = contrast_ratio(dark_btn_text, dark_btn_bg)
    assert dark_btn_ratio >= 4.5, f"Dark mode run button contrast {dark_btn_ratio:.2f}:1 < 4.5:1"

    # Stderr contrast in light mode (8% tint over white page)
    light_stderr_color = light_vars["color-status-danger"]
    light_stderr_bg = blend_tint("#cf222e", 0.08, "#ffffff")
    light_err_ratio = contrast_ratio(light_stderr_color, light_stderr_bg)
    assert light_err_ratio >= 4.5, f"Light mode stderr contrast {light_err_ratio:.2f}:1 < 4.5:1"

    # Stderr contrast in dark mode (8% tint over dark container backgrounds #131416 and #1a1c1e)
    dark_stderr_color = dark_vars["color-status-danger"]
    for container_bg in ["#131416", "#1a1c1e"]:
        dark_stderr_bg = blend_tint("#cf222e", 0.08, container_bg)
        dark_err_ratio = contrast_ratio(dark_stderr_color, dark_stderr_bg)
        assert dark_err_ratio >= 4.5, (
            f"Dark mode stderr contrast {dark_err_ratio:.2f}:1 on {container_bg} < 4.5:1"
        )


@pytest.mark.unit
def test_interactive_cells_token_bindings() -> None:
    """Verify custom.css binds interactive cells to semantic tokens and js has no inline color."""
    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")
    js_content = (REPO_ROOT / "docs/_static/thebe_pyodide.js").read_text(encoding="utf-8")

    # Ensure custom.css binds run button to --color-brand-btn-text
    assert "var(--color-brand-btn-text" in css_content

    # Ensure custom.css binds .thebe-stderr to --color-status-danger
    assert "var(--color-status-danger" in css_content

    # Ensure hardcoded inaccessible #cf222e is removed from both custom.css and thebe_pyodide.js
    assert "#cf222e" not in css_content, "Deprecated hardcoded #cf222e found in custom.css"
    assert "errPre.style.color" not in js_content, "Inline style override found in thebe_pyodide.js"
    assert "#cf222e" not in js_content, "Deprecated hardcoded #cf222e found in thebe_pyodide.js"


@pytest.mark.unit
def test_high_contrast_and_mermaid_conf_tokens() -> None:
    """Verify prefers-contrast: more tokens reach >= 7:1 and Mermaid themeVariables avoid var()."""
    pytest.importorskip("sphinx")
    from docs import conf as docs_conf

    hc = docs_conf.high_contrast_css_variables
    for mode in ("light", "dark"):
        tokens = hc[mode]
        bg_primary = tokens["color-background-primary"]
        bg_secondary = tokens["color-background-secondary"]

        for fg_key in (
            "color-foreground-primary",
            "color-foreground-secondary",
            "color-foreground-muted",
            "color-control-border",
            "color-brand-primary",
            "color-brand-content",
            "color-status-success",
            "color-status-warning",
            "color-status-danger",
            "color-diagram-line",
            "color-diagram-node-border",
        ):
            for bg in (bg_primary, bg_secondary):
                ratio = contrast_ratio(tokens[fg_key], bg)
                assert ratio >= 7.0, (
                    f"{mode} high-contrast {fg_key} ({tokens[fg_key]}) vs {bg} is {ratio:.2f}:1 < 7:1"
                )

        btn_text = tokens["color-brand-btn-text"]
        for btn_bg_key in (
            "color-brand-primary",
            "color-brand-primary-hover",
            "color-status-success",
            "color-status-danger",
        ):
            btn_ratio = contrast_ratio(btn_text, tokens[btn_bg_key])
            assert btn_ratio >= 7.0, (
                f"{mode} high-contrast button text ({btn_text}) vs {btn_bg_key} "
                f"({tokens[btn_bg_key]}) is {btn_ratio:.2f}:1 < 7:1"
            )

        note_ratio = contrast_ratio(
            tokens["color-diagram-note-text"], tokens["color-diagram-note-bg"]
        )
        assert note_ratio >= 7.0, (
            f"{mode} high-contrast diagram note contrast {note_ratio:.2f}:1 < 7:1"
        )
        code_ratio = contrast_ratio(
            tokens["color-code-foreground"], tokens["color-code-background"]
        )
        assert code_ratio >= 7.0, f"{mode} high-contrast code contrast {code_ratio:.2f}:1 < 7:1"
        for synced_key in (
            "color-background-border",
            "color-control-border",
            "color-brand-visited",
            "color-brand-button-text",
            "color-badge-success",
            "color-badge-warning",
            "color-badge-danger",
            "color-badge-required",
            "color-badge-optional",
        ):
            assert synced_key in tokens, f"{mode} high-contrast conf missing {synced_key}"

    init_js = docs_conf.mermaid_init_js
    assert init_js.startswith("mermaid.initialize(") and init_js.endswith(");")
    payload = json.loads(init_js[len("mermaid.initialize(") : -2])
    assert payload["theme"] == "base"
    assert payload["useMaxWidth"] is False
    assert payload["flowchart"]["useMaxWidth"] is False
    assert payload["sequence"]["useMaxWidth"] is False

    assert docs_conf.mermaid_init_config["startOnLoad"] is False
    assert docs_conf.mermaid_init_config["theme"] == "base"
    assert docs_conf.mermaid_light_theme == "base"
    assert docs_conf.mermaid_dark_theme == "base"

    from tests.unit.docs_accessibility._chromium_harness import load_offline_mermaid_esm_js

    esm_bytes = load_offline_mermaid_esm_js(b"globalThis.mermaid = {};")
    assert esm_bytes.endswith(b"\nexport default globalThis.mermaid;\n")

    for key, val in payload["themeVariables"].items():
        assert isinstance(val, str) and val.startswith("#"), (
            f"Mermaid themeVariables[{key!r}] must be a hex color for khroma compatibility, got {val!r}"
        )
        assert "var(" not in val
    assert "var(--color-" in payload["themeCSS"]


@pytest.mark.unit
def test_thebe_cascade_focus_and_forced_colors_css() -> None:
    """Verify CSS cascade ordering, hover overrides, focus-visible outline, and forced-colors rules."""
    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")
    thebe_js = (REPO_ROOT / "docs/_static/thebe_pyodide.js").read_text(encoding="utf-8")

    pos_thebelab = css_content.index(".thebelab-button {")
    pos_launch = css_content.index(".thebelab-button.thebe-launch-button")
    assert pos_thebelab < pos_launch, (
        ".thebelab-button must precede .thebe-launch-button in custom.css"
    )

    assert ".thebelab-button.thebelab-run-button:hover:not(:disabled)" in css_content
    assert ".thebe-launch-button.thebe-status-ready" in css_content
    assert 'statusSpan.style.color = "inherit"' in thebe_js

    editor_block = re.search(r"\.thebe-editor\s*\{([^}]*)\}", css_content)
    assert editor_block is not None
    assert "outline: none" not in editor_block.group(1)
    assert ".thebe-editor:focus-visible" in css_content

    assert "@media (prefers-contrast: more)" in css_content
    assert "@media (forced-colors: active)" in css_content
    for sys_token in (
        "ButtonFace",
        "ButtonText",
        "Highlight",
        "HighlightText",
        "Canvas",
        "CanvasText",
    ):
        assert sys_token in css_content

    # Dead showcase selectors must not regress in custom.css
    for dead_selector in (
        ".persona-tab-btn",
        ".output-subtab-btn",
        ".explorer-secondary-btn",
        ".status-pill-",
    ):
        assert dead_selector not in css_content, (
            f"Dead selector {dead_selector!r} found in docs/_static/custom.css"
        )

    # Scoped flex layout and focus-visible rules for showcase controls
    assert ".explorer-json-wrapper:not([hidden])" in css_content
    assert ".explorer-copy-btn:focus-visible" in css_content
    assert ".quick-start-callout a:focus-visible" in css_content


@pytest.mark.unit
def test_sidebar_search_placeholder_contrast_and_css_contracts() -> None:
    """Verify sidebar search placeholder tokens meet WCAG AA/AAA contrast and custom.css contracts."""
    pytest.importorskip("sphinx")
    from docs import conf as docs_conf

    light_vars = docs_conf.html_theme_options.get("light_css_variables", {})
    dark_vars = docs_conf.html_theme_options.get("dark_css_variables", {})
    hc_vars = docs_conf.high_contrast_css_variables

    light_placeholder = light_vars.get("color-sidebar-search-placeholder")
    assert light_placeholder is not None, (
        "color-sidebar-search-placeholder missing in light_css_variables"
    )
    for bg in ("#f8f9fb", "#ffffff"):
        ratio = contrast_ratio(light_placeholder, bg)
        assert ratio >= 4.5, (
            f"Light sidebar search placeholder ({light_placeholder}) on {bg} is {ratio:.2f}:1 < 4.5:1"
        )

    dark_placeholder = dark_vars.get("color-sidebar-search-placeholder")
    assert dark_placeholder is not None, (
        "color-sidebar-search-placeholder missing in dark_css_variables"
    )
    for bg in ("#1a1c1e", "#131416"):
        ratio = contrast_ratio(dark_placeholder, bg)
        assert ratio >= 4.5, (
            f"Dark sidebar search placeholder ({dark_placeholder}) on {bg} is {ratio:.2f}:1 < 4.5:1"
        )

    hc_light_placeholder = hc_vars["light"].get("color-sidebar-search-placeholder")
    assert hc_light_placeholder is not None, (
        "color-sidebar-search-placeholder missing in high_contrast_css_variables['light']"
    )
    for bg in ("#f4f6f8", "#ffffff"):
        ratio = contrast_ratio(hc_light_placeholder, bg)
        assert ratio >= 7.0, (
            f"High-contrast light sidebar search placeholder ({hc_light_placeholder}) on {bg} "
            f"is {ratio:.2f}:1 < 7.0:1"
        )

    hc_dark_placeholder = hc_vars["dark"].get("color-sidebar-search-placeholder")
    assert hc_dark_placeholder is not None, (
        "color-sidebar-search-placeholder missing in high_contrast_css_variables['dark']"
    )
    for bg in ("#11141a", "#0a0c10"):
        ratio = contrast_ratio(hc_dark_placeholder, bg)
        assert ratio >= 7.0, (
            f"High-contrast dark sidebar search placeholder ({hc_dark_placeholder}) on {bg} "
            f"is {ratio:.2f}:1 < 7.0:1"
        )

    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")

    # Base .sidebar-search::placeholder rule with semantic token fallback and opacity: 1
    base_match = re.search(
        r"\.sidebar-search::placeholder\s*\{([^}]*)\}",
        css_content,
        re.DOTALL,
    )
    assert base_match is not None, "Missing base .sidebar-search::placeholder rule in custom.css"
    base_body = base_match.group(1)
    assert "var(--color-sidebar-search-placeholder, var(--color-foreground-secondary))" in base_body
    assert "opacity: 1;" in base_body

    # High-contrast token overrides in prefers-contrast: more blocks
    hc_pos = css_content.index("@media (prefers-contrast: more)")
    fc_pos = css_content.index("@media (forced-colors: active)")
    hc_section = css_content[hc_pos:fc_pos]
    assert f"--color-sidebar-search-placeholder: {hc_light_placeholder};" in hc_section
    assert hc_section.count(f"--color-sidebar-search-placeholder: {hc_dark_placeholder};") >= 2, (
        "Expected dark high-contrast --color-sidebar-search-placeholder override in both dark blocks"
    )

    # Forced-colors .sidebar-search::placeholder rule using CanvasText (not GrayText)
    fc_section = css_content[fc_pos:]
    fc_match = re.search(
        r"\.sidebar-search::placeholder\s*\{([^}]*)\}",
        fc_section,
        re.DOTALL,
    )
    assert fc_match is not None, (
        "Missing .sidebar-search::placeholder rule inside @media (forced-colors: active)"
    )
    fc_body = fc_match.group(1)
    assert "color: CanvasText;" in fc_body
    assert "opacity: 1;" in fc_body
    assert "GrayText" not in fc_body


@pytest.mark.unit
def test_control_border_token_contrast_and_css_bindings() -> None:
    """Verify --color-control-border meets WCAG 2.2 SC 1.4.11 (>= 3:1 default, >= 7:1 HC) and CSS bindings."""
    pytest.importorskip("sphinx")
    from docs import conf as docs_conf

    light_vars = docs_conf.html_theme_options.get("light_css_variables", {})
    dark_vars = docs_conf.html_theme_options.get("dark_css_variables", {})

    light_border = light_vars.get("color-control-border")
    dark_border = dark_vars.get("color-control-border")
    assert light_border is not None, "color-control-border missing in light_css_variables"
    assert dark_border is not None, "color-control-border missing in dark_css_variables"

    assert light_vars.get("color-sidebar-search-border") == "var(--color-control-border)"
    assert dark_vars.get("color-sidebar-search-border") == "var(--color-control-border)"

    for bg in ("#ffffff", "#f8f9fb", "#f2f2f2"):
        ratio = contrast_ratio(light_border, bg)
        assert ratio >= 3.0, (
            f"Light color-control-border ({light_border}) vs {bg} is {ratio:.2f}:1 < 3.0:1"
        )

    for bg in ("#131416", "#1a1c1e", "#202020"):
        ratio = contrast_ratio(dark_border, bg)
        assert ratio >= 3.0, (
            f"Dark color-control-border ({dark_border}) vs {bg} is {ratio:.2f}:1 < 3.0:1"
        )

    hc = docs_conf.high_contrast_css_variables
    for mode in ("light", "dark"):
        tokens = hc[mode]
        hc_border = tokens.get("color-control-border")
        assert hc_border is not None, (
            f"color-control-border missing in high_contrast_css_variables[{mode!r}]"
        )
        for bg_key in ("color-background-primary", "color-background-secondary"):
            ratio = contrast_ratio(hc_border, tokens[bg_key])
            assert ratio >= 7.0, (
                f"High-contrast {mode} color-control-border ({hc_border}) vs {bg_key} "
                f"({tokens[bg_key]}) is {ratio:.2f}:1 < 7.0:1"
            )

    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")

    for selector in (
        r"\.thebelab-button",
        r"\.thebe-editor",
        r"\.explorer-select",
        r"\.mode-segmented-toggle",
        r"\.explorer-snippet-copy-btn",
        r"\.explorer-textarea",
        r"\.explorer-output-tabs",
        r"\.explorer-copy-btn",
    ):
        match = re.search(rf"{selector}\s*\{{([^}}]*)\}}", css_content, re.DOTALL)
        assert match is not None, f"Missing CSS rule block for {selector}"
        assert "border: 1px solid var(--color-control-border, #6e7781);" in match.group(1), (
            f"{selector} must bind border to var(--color-control-border, #6e7781)"
        )

    assert css_content.count("--color-control-border: #1f2328;") >= 1, (
        "Light @media (prefers-contrast: more) block must override --color-control-border: #1f2328"
    )
    assert css_content.count("--color-control-border: #c9d1d9;") >= 2, (
        "Dark and auto-dark @media (prefers-contrast: more) blocks must override --color-control-border: #c9d1d9"
    )
