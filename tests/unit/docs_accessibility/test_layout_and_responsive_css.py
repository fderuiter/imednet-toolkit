"""Layout, target-sizing, scroll-padding, and responsive CSS contract tests."""

import json
import re
import shutil
import subprocess

import pytest
from tests.unit.docs_accessibility._helpers import REPO_ROOT


@pytest.mark.unit
def test_headerlink_and_viewcode_css_contracts() -> None:
    """Verify custom.css overrides Furo headerlink visibility, [source] float collapse, and 4-mode focus rings."""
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
