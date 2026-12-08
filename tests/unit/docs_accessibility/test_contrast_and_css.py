"""Contrast ratio, theme token, and CSS accessibility contract tests."""

import json
import re
import shutil
import subprocess

import pytest
from docs.conf import html_theme_options
from tests.unit.docs_accessibility._helpers import (
    REPO_ROOT,
    blend_tint,
    contrast_ratio,
)


@pytest.mark.unit
def test_light_mode_brand_button_contrast() -> None:
    """Active brand buttons in light mode must provide at least 4.5:1 contrast."""
    light_vars = html_theme_options.get("light_css_variables", {})
    btn_text = light_vars.get("color-brand-btn-text") or light_vars.get("color-brand-button-text")
    brand_primary = light_vars.get("color-brand-primary")

    assert btn_text is not None, "Brand button text token missing in light theme"
    assert brand_primary is not None, "Brand primary color missing in light theme"

    ratio = contrast_ratio(btn_text, brand_primary)
    assert ratio >= 4.5, f"Light mode brand button contrast {ratio:.2f}:1 fails WCAG AA (>= 4.5:1)"


@pytest.mark.unit
def test_dark_mode_brand_button_contrast() -> None:
    """Active brand buttons in dark mode must provide at least 4.5:1 contrast."""
    dark_vars = html_theme_options.get("dark_css_variables", {})
    btn_text = dark_vars.get("color-brand-btn-text") or dark_vars.get("color-brand-button-text")
    brand_primary = dark_vars.get("color-brand-primary")

    assert btn_text is not None, "Brand button text token missing in dark theme"
    assert brand_primary is not None, "Brand primary color missing in dark theme"

    ratio = contrast_ratio(btn_text, brand_primary)
    assert ratio >= 4.5, f"Dark mode brand button contrast {ratio:.2f}:1 fails WCAG AA (>= 4.5:1)"


@pytest.mark.unit
def test_light_mode_status_badge_contrast() -> None:
    """Status badge colors in light mode must provide at least 4.5:1 contrast on white and card containers."""
    light_vars = html_theme_options.get("light_css_variables", {})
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
    dark_vars = html_theme_options.get("dark_css_variables", {})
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
def test_headerlink_and_viewcode_css_contracts() -> None:
    """Verify custom.css overrides Furo headerlink visibility, [source] float collapse, and 4-mode focus rings."""
    import re

    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")

    # 1. Override Furo's visibility: hidden across headings, definitions, and captions with opacity: 0 -> 1
    for selector in (
        "a.headerlink",
        ".code-block-caption > .headerlink",
        "dl dt > .headerlink",
        "figcaption p > .headerlink",
        "h1 > .headerlink",
        "h6 > .headerlink",
        "p.caption > .headerlink",
        "table > caption > .headerlink",
    ):
        assert selector in css_content

    for reveal_selector in (
        "a.headerlink:hover",
        "a.headerlink:focus",
        "a.headerlink:focus-visible",
        "dl dt:focus-within > .headerlink",
        "h1:focus-within > .headerlink",
        "p.caption:focus-within > .headerlink",
        "table > caption:focus-within > .headerlink",
    ):
        assert reveal_selector in css_content

    headerlink_base_match = re.search(
        r"a\.headerlink,\s*\.code-block-caption\s*>\s*\.headerlink.*?table\s*>\s*caption\s*>\s*\.headerlink\s*\{([^}]*)\}",
        css_content,
        re.DOTALL,
    )
    assert headerlink_base_match is not None
    headerlink_base_body = headerlink_base_match.group(1)
    for expected_hl_decl in (
        "display: inline-flex;",
        "align-items: center;",
        "justify-content: center;",
        "min-width: 24px;",
        "min-height: 24px;",
        "text-indent: 0;",
        "visibility: visible;",
        "opacity: 0;",
    ):
        assert expected_hl_decl in headerlink_base_body

    math_hl_match = re.search(
        r"div\.math\s+\.headerlink,\s*div\.math:focus\s+\.headerlink\s*\{([^}]*)\}",
        css_content,
        re.DOTALL,
    )
    assert math_hl_match is not None
    math_hl_body = math_hl_match.group(1)
    for expected_math_decl in (
        "display: inline-flex;",
        "align-items: center;",
        "justify-content: center;",
        "min-width: 24px;",
        "min-height: 24px;",
        "text-indent: 0;",
    ):
        assert expected_math_decl in math_hl_body

    # 2. Separate .viewcode-source-link and a.reference:has(> .viewcode-link) rule blocks
    #    so engines without :has() never drop the .viewcode-source-link rule
    rule_headers = [
        block.rsplit("{", 1)[-1] if "{" in block else block for block in css_content.split("}")
    ]
    for header in rule_headers:
        if ".viewcode-source-link" in header:
            assert ":has(" not in header, (
                f".viewcode-source-link must not share a selector list with :has(): {header!r}"
            )

    for src_pattern in (
        r"\.viewcode-source-link\s*\{([^}]*)\}",
        r"a\.reference:has\(>\s*\.viewcode-link\)\s*\{([^}]*)\}",
    ):
        src_match = re.search(src_pattern, css_content, re.DOTALL)
        assert src_match is not None, f"Missing rule matching {src_pattern}"
        src_body = src_match.group(1)
        for expected_src_decl in (
            "display: inline-flex;",
            "align-items: center;",
            "justify-content: center;",
            "min-width: 24px;",
            "min-height: 24px;",
            "float: right;",
            "text-indent: 0;",
        ):
            assert expected_src_decl in src_body

    assert re.search(
        r"\.viewcode-source-link\s*>\s*\.viewcode-link[^{]*\{[^}]*float:\s*none;[^}]*width:\s*auto;",
        css_content,
        re.DOTALL,
    )
    assert re.search(
        r"a\.reference:has\(>\s*\.viewcode-link\)\s*>\s*\.viewcode-link[^{]*\{[^}]*float:\s*none;[^}]*width:\s*auto;",
        css_content,
        re.DOTALL,
    )

    viewcode_back_match = re.search(
        r"a\.viewcode-back\s*\{([^}]*)\}",
        css_content,
        re.DOTALL,
    )
    assert viewcode_back_match is not None
    viewcode_back_body = viewcode_back_match.group(1)
    for expected_back_decl in (
        "display: inline-flex;",
        "align-items: center;",
        "justify-content: center;",
        "min-width: 24px;",
        "min-height: 24px;",
        "text-indent: 0;",
    ):
        assert expected_back_decl in viewcode_back_body

    # 3. 2px :focus-visible outlines across default, prefers-contrast: more, and forced-colors: active
    for focus_sel in (
        "a.headerlink:focus-visible",
        ".viewcode-source-link:focus-visible",
        "a.reference:has(> .viewcode-link):focus-visible",
        "a.viewcode-back:focus-visible",
    ):
        assert css_content.count(focus_sel) >= 3, (
            f"Expected {focus_sel} in base, prefers-contrast: more, and forced-colors: active blocks"
        )


@pytest.mark.unit
def test_interactive_cells_contrast() -> None:
    """Verify interactive code cells meet WCAG AA (>= 4.5:1) in both themes."""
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
def test_scroll_padding_reduced_motion_and_back_to_top_focus_transfer() -> None:
    """Verify CSS C43 scroll-padding-top, reduced-motion rules, C45 focus ring, and JS focus transfer."""
    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")
    showcase_js = (REPO_ROOT / "docs/_static/showcase.js").read_text(encoding="utf-8")

    # Requirement 1: Root scroll-padding-top (3.5rem default, 6rem at <= 63em)
    assert re.search(r"html\s*\{\s*scroll-padding-top:\s*3\.5rem;", css_content) is not None
    assert (
        re.search(
            r"@media\s*\(\s*max-width:\s*63em\s*\)\s*\{\s*html\s*\{\s*scroll-padding-top:\s*6rem;",
            css_content,
        )
        is not None
    )

    # Requirement 2: #furo-main-content:focus-visible 2px solid outline in default and forced-colors
    main_focus_block = re.search(
        r"#furo-main-content:focus-visible\s*\{([^}]*)\}",
        css_content,
    )
    assert main_focus_block is not None
    assert "outline: 2px solid var(--color-brand-primary)" in main_focus_block.group(1)
    assert "outline-offset: 2px" in main_focus_block.group(1)

    fc_pos = css_content.index("@media (forced-colors: active)")
    fc_section = css_content[fc_pos:]
    assert "#furo-main-content:focus-visible" in fc_section
    assert "outline: 2px solid Highlight !important" in fc_section

    # Requirement 3: @media (prefers-reduced-motion: reduce) sets scroll-behavior: auto
    rm_match = re.search(
        r"@media\s*\(\s*prefers-reduced-motion:\s*reduce\s*\)\s*\{([^}]*\{[^}]*\})\s*\}",
        css_content,
    )
    assert rm_match is not None
    rm_body = rm_match.group(1)
    for required_sel in ("html", ".sidebar-scroll", ".toc-scroll"):
        assert required_sel in rm_body
    assert "scroll-behavior: auto" in rm_body

    # Requirements 4 & 5: navigation.js owns #furo-main-content & a.back-to-top focus transfer
    nav_js = (REPO_ROOT / "docs/_static/navigation.js").read_text(encoding="utf-8")
    assert "furo-main-content" in nav_js
    assert "a.back-to-top" in nav_js
    assert "globalThis.scrollTo" in nav_js
    assert "globalThis.matchMedia" in nav_js
    assert "preventScroll: true" in nav_js
    assert "function initMainContentFocus()" not in showcase_js

    node_bin = shutil.which("node")
    if node_bin:
        js_probe = f"""
        const fs = require("fs");
        const vm = require("vm");
        const source = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/navigation.js"))}, "utf8");

        function runCase(reducedMotion, presetTabindex) {{
            const attrs = presetTabindex !== null ? {{ tabindex: presetTabindex }} : {{}};
            const focusCalls = [];
            const scrollCalls = [];
            const linkAttrs = {{}};
            const clickHandlers = [];
            let prevented = false;

            const mainEl = {{
                id: "furo-main-content",
                hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
                getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
                setAttribute: (k, v) => {{ attrs[k] = String(v); }},
                focus: (opts) => {{ focusCalls.push(opts || {{}}); }}
            }};

            const bttLink = {{
                hasAttribute: (k) => Object.prototype.hasOwnProperty.call(linkAttrs, k),
                setAttribute: (k, v) => {{ linkAttrs[k] = String(v); }},
                addEventListener: (ev, cb) => {{
                    if (ev === "click") clickHandlers.push(cb);
                }}
            }};

            const win = {{
                location: {{ hash: "#panel-auditor" }},
                history: {{ replaceState: () => {{}} }},
                addEventListener: () => {{}},
                scrollTo: (opts) => {{ scrollCalls.push(opts); }},
                matchMedia: (q) => ({{
                    matches: q === "(prefers-reduced-motion: reduce)" ? reducedMotion : false
                }})
            }};

            const doc = {{
                readyState: "complete",
                getElementById: (id) => (id === "furo-main-content" ? mainEl : null),
                querySelector: () => null,
                querySelectorAll: (sel) => (sel === "a.back-to-top" ? [bttLink] : []),
                addEventListener: () => {{}},
                body: {{}}
            }};

            const sandbox = {{
                window: win,
                document: doc,
                console
            }};
            sandbox.globalThis = sandbox;
            sandbox.scrollTo = win.scrollTo;
            sandbox.matchMedia = win.matchMedia;

            vm.runInNewContext(source, sandbox);

            const startupTabindex = mainEl.getAttribute("tabindex");
            clickHandlers.forEach((cb) => cb({{ preventDefault: () => {{ prevented = true; }} }}));

            return {{
                startupTabindex,
                prevented,
                hashAfter: win.location.hash,
                scrollCalls,
                focusCalls
            }};
        }}

        const smoothRes = runCase(false, null);
        const reducedRes = runCase(true, null);
        const presetRes = runCase(false, "0");
        console.log(JSON.stringify({{ smoothRes, reducedRes, presetRes }}));
        """
        proc = subprocess.run(
            [node_bin, "-e", js_probe], capture_output=True, text=True, check=True
        )
        payload = json.loads(proc.stdout)

        assert payload["smoothRes"] == {
            "startupTabindex": "-1",
            "prevented": True,
            "hashAfter": "#panel-auditor",
            "scrollCalls": [{"top": 0, "behavior": "smooth"}],
            "focusCalls": [{"preventScroll": True}],
        }
        assert payload["reducedRes"] == {
            "startupTabindex": "-1",
            "prevented": True,
            "hashAfter": "#panel-auditor",
            "scrollCalls": [{"top": 0, "behavior": "auto"}],
            "focusCalls": [{"preventScroll": True}],
        }
        assert payload["presetRes"]["startupTabindex"] == "0"


@pytest.mark.unit
def test_genindex_jumpbox_css_contracts() -> None:
    """Verify custom.css enforces 24x24px target floors, flex wrapping, and 3-mode focus rings on .genindex-jumpbox."""
    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")

    jumpbox_container_match = re.search(
        r"\.genindex-jumpbox\s*\{([^}]*)\}",
        css_content,
        re.DOTALL,
    )
    assert jumpbox_container_match is not None
    jumpbox_container_body = jumpbox_container_match.group(1)
    for expected_container_decl in (
        "display: flex;",
        "flex-wrap: wrap;",
        "align-items: center;",
        "gap: 0.25rem;",
    ):
        assert expected_container_decl in jumpbox_container_body

    jumpbox_link_match = re.search(
        r"\.genindex-jumpbox\s+a\s*\{([^}]*)\}",
        css_content,
        re.DOTALL,
    )
    assert jumpbox_link_match is not None
    jumpbox_link_body = jumpbox_link_match.group(1)
    for expected_link_decl in (
        "display: inline-flex;",
        "align-items: center;",
        "justify-content: center;",
        "min-width: 24px;",
        "min-height: 24px;",
        "border-radius: 2px;",
    ):
        assert expected_link_decl in jumpbox_link_body

    # 2px :focus-visible outlines across default, prefers-contrast: more, and forced-colors: active
    assert css_content.count(".genindex-jumpbox a:focus-visible") >= 3, (
        "Expected .genindex-jumpbox a:focus-visible in base, prefers-contrast: more, and forced-colors: active blocks"
    )

    genindex_table_match = re.search(
        r"table\.genindextable\s*\{([^}]*)\}",
        css_content,
        re.DOTALL,
    )
    assert genindex_table_match is not None
    genindex_table_body = genindex_table_match.group(1)
    for expected_table_decl in (
        "table-layout: fixed;",
        "width: 100%;",
        "overflow-wrap: anywhere;",
    ):
        assert expected_table_decl in genindex_table_body


@pytest.mark.unit
def test_sidebar_search_placeholder_contrast_and_css_contracts() -> None:
    """Verify sidebar search placeholder tokens meet WCAG AA/AAA contrast and custom.css contracts."""
    from docs import conf as docs_conf

    light_vars = html_theme_options.get("light_css_variables", {})
    dark_vars = html_theme_options.get("dark_css_variables", {})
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
    from docs import conf as docs_conf

    light_vars = html_theme_options.get("light_css_variables", {})
    dark_vars = html_theme_options.get("dark_css_variables", {})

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


@pytest.mark.unit
def test_explorer_responsive_bounds_and_mobile_hero_copy_target() -> None:
    """Verify explorer select width bounds, editor header flex-wrap, and 44px mobile hero copy target."""
    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")

    # 1. .explorer-control-group and .explorer-select enforce min-width: 0 and max-width: 100%
    control_group_match = re.search(r"\.explorer-control-group\s*\{([^}]*)\}", css_content)
    assert control_group_match is not None
    assert "min-width: 0;" in control_group_match.group(1)
    assert "max-width: 100%;" in control_group_match.group(1)

    select_match = re.search(r"\.explorer-select\s*\{([^}]*)\}", css_content)
    assert select_match is not None
    assert "min-width: 0;" in select_match.group(1)
    assert "max-width: 100%;" in select_match.group(1)

    # 2. .explorer-editor-header allows wrapping next to .explorer-snippet-copy-btn
    editor_header_match = re.search(r"\.explorer-editor-header\s*\{([^}]*)\}", css_content)
    assert editor_header_match is not None
    assert "flex-wrap: wrap;" in editor_header_match.group(1)

    # 3. Desktop .hero-copy-btn keeps 28px min-height while mobile (<= 768px) raises it to 44px
    hero_base_match = re.search(r"^\.hero-copy-btn\s*\{([^}]*)\}", css_content, re.MULTILINE)
    assert hero_base_match is not None
    assert "min-height: 28px;" in hero_base_match.group(1)

    hero_mobile_blocks = re.findall(
        r"@media\s*\(max-width:\s*768px\)\s*\{((?:[^{}]*\{[^{}]*\})*[^{}]*)\}",
        css_content,
        re.DOTALL,
    )
    assert hero_mobile_blocks, "Expected @media (max-width: 768px) blocks in custom.css"
    hero_mobile_match = any(
        re.search(r"\.hero-copy-btn\s*\{[^}]*min-height:\s*44px;", block, re.DOTALL) is not None
        for block in hero_mobile_blocks
    )
    assert hero_mobile_match, (
        "Expected .hero-copy-btn { min-height: 44px; } inside @media (max-width: 768px)"
    )
