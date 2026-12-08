"""Code block overflow regions and shared copy-button accessibility tests."""

import json
import re
import shutil
import subprocess

import pytest
from tests.unit.docs_accessibility._helpers import REPO_ROOT


@pytest.mark.unit
def test_code_block_keyboard_accessibility() -> None:
    """Ensure preformatted code blocks receive keyboard accessibility attributes and focus styles."""
    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")
    js_content = (REPO_ROOT / "docs/_static/showcase.js").read_text(encoding="utf-8")
    code_blocks_js = (REPO_ROOT / "docs/_static/code_blocks.js").read_text(encoding="utf-8")

    # Verify CSS focus-visible rule for preformatted code blocks and scrollable table wrappers
    assert "pre:focus-visible" in css_content
    assert ".table-wrapper:focus-visible" in css_content
    assert ".explorer-table-wrapper:focus-visible" in css_content
    assert "outline: 2px solid var(--color-brand-primary)" in css_content
    assert "window." not in code_blocks_js

    # Verify code_blocks.js owns pre and .table-wrapper overflow detection and showcase.js delegates
    assert "querySelectorAll" in code_blocks_js and "pre" in code_blocks_js
    assert ".table-wrapper" in code_blocks_js
    assert "data-table-region" in code_blocks_js
    assert "Scrollable data table" in code_blocks_js
    assert "scrollWidth >" in code_blocks_js and "clientWidth" in code_blocks_js
    assert "tabindex" in code_blocks_js and '"0"' in code_blocks_js
    assert "role" in code_blocks_js and '"region"' in code_blocks_js
    assert "aria-label" in code_blocks_js and '"Code snippet"' in code_blocks_js
    assert "resize" in code_blocks_js
    assert "removeAttribute" in code_blocks_js and "tabindex" in code_blocks_js
    assert "__imednetScheduleCheckCodeBlocks" in code_blocks_js
    assert "__imednetScheduleCheckCodeBlocks" in js_content
    assert "function checkCodeBlocks()" not in js_content


@pytest.mark.unit
def test_copy_helper_aria_label_and_css_parity() -> None:
    """Verify shared copy helper exports, aria-label syncing, and CSS reduced-motion/high-contrast parity."""
    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")
    code_blocks_js = (REPO_ROOT / "docs/_static/code_blocks.js").read_text(encoding="utf-8")
    showcase_js = (REPO_ROOT / "docs/_static/showcase.js").read_text(encoding="utf-8")

    # 1. Shared copy helper in code_blocks.js (globalThis purity, no window.) and delegation in showcase.js
    assert "window." not in code_blocks_js
    assert "globalThis.__imednetBindCopyButton = bindCopyButton;" in code_blocks_js
    assert 'btn.setAttribute("aria-label", tempLabel + " - " + baselineAriaLabel)' in code_blocks_js
    assert 'btn.setAttribute("aria-label", baselineAriaLabel)' in code_blocks_js
    assert "globalThis.__imednetBindCopyButton" in showcase_js

    # 2. Reduced-motion selector list includes .hero-copy-btn, .diataxis-card, and .diataxis-card:hover
    rm_block = re.search(
        r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{([^}]*transition:\s*none\s*!important;[^}]*)\}",
        css_content,
    )
    assert rm_block is not None
    rm_text = rm_block.group(1)
    assert ".hero-copy-btn" in rm_text
    assert ".diataxis-card," in rm_text
    assert ".diataxis-card:hover" in rm_text

    # 3. prefers-contrast: more override block appears after .hero-copy-btn base rules
    hero_base_pos = css_content.index(".hero-copy-btn {")
    hero_hc_match = re.search(
        r"@media\s*\(prefers-contrast:\s*more\)\s*\{\s*\.hero-copy-btn\s*\{[^}]*border:\s*2px\s+solid\s+currentColor;[^}]*\}\s*\.hero-copy-btn:focus-visible\s*\{[^}]*outline:\s*2px\s+solid\s+var\(--color-brand-primary\);[^}]*\}\s*\}",
        css_content[hero_base_pos:],
    )
    assert hero_hc_match is not None, (
        "Expected @media (prefers-contrast: more) override for .hero-copy-btn after base rules"
    )

    # 4. Existing @media (forced-colors: active) rules for .hero-copy-btn and .diataxis-card remain intact
    assert "border: 1px solid ButtonText !important;" in css_content
    assert "outline: 2px solid Highlight !important;" in css_content


@pytest.mark.unit
def test_code_block_unique_region_labels() -> None:
    """Verify code_blocks.js derives unique, idempotent contextual labels for overflowing <pre> regions."""
    code_blocks_js = (REPO_ROOT / "docs/_static/code_blocks.js").read_text(encoding="utf-8")

    assert "window." not in code_blocks_js
    assert "function resolveCodeRegionLabel" in code_blocks_js
    assert 'data-code-region' in code_blocks_js
    assert '"Code snippet"' in code_blocks_js

    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js is required to execute code_blocks.js unit tests"

    js_probe = f"""
    const fs = require("fs");
    const vm = require("vm");
    const source = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/code_blocks.js"))}, "utf8");

    function makeEl(opts) {{
        const attrs = Object.assign({{}}, opts.attrs || {{}});
        const el = {{
            tagName: (opts.tagName || "DIV").toUpperCase(),
            textContent: opts.textContent || "",
            clientWidth: opts.clientWidth !== undefined ? opts.clientWidth : 300,
            scrollWidth: opts.scrollWidth !== undefined ? opts.scrollWidth : 600,
            previousElementSibling: opts.previousElementSibling || null,
            parentElement: opts.parentElement || null,
            _closestMap: opts.closestMap || {{}},
            _queryMap: opts.queryMap || {{}},
            hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
            getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
            setAttribute: (k, v) => {{ attrs[k] = String(v); }},
            removeAttribute: (k) => {{ delete attrs[k]; }},
            closest: (sel) => (Object.prototype.hasOwnProperty.call(el._closestMap, sel) ? el._closestMap[sel] : null),
            querySelector: (sel) => (Object.prototype.hasOwnProperty.call(el._queryMap, sel) ? el._queryMap[sel] : null),
            snapshot: () => Object.assign({{}}, attrs)
        }};
        return el;
    }}

    // 1. Caption inside .literal-block-wrapper with trailing permalink glyph and extra whitespace
    const captionEl = makeEl({{ tagName: "DIV", textContent: "  example.py  \\n  ¶  " }});
    const literalWrapper = makeEl({{
        tagName: "DIV",
        queryMap: {{ ".code-block-caption": captionEl }}
    }});
    const captionedPre = makeEl({{
        tagName: "PRE",
        closestMap: {{ ".literal-block-wrapper": literalWrapper }}
    }});

    // 2. Preceding sibling heading on wrapper parent (Sphinx .highlight-bash > .highlight > pre)
    const siblingHeading = makeEl({{ tagName: "H3", textContent: "Quickstart   CLI  #" }});
    const highlightOuter = makeEl({{
        tagName: "DIV",
        previousElementSibling: siblingHeading
    }});
    const highlightInner = makeEl({{
        tagName: "DIV",
        parentElement: highlightOuter
    }});
    const siblingHeadingPre = makeEl({{
        tagName: "PRE",
        parentElement: highlightInner
    }});

    // 3. Multiple overflowing <pre> blocks in the same <section> (duplicate disambiguation)
    const sectionHeading = makeEl({{ tagName: "H2", textContent: "Data Dictionary Commands¶" }});
    const cliSection = makeEl({{
        tagName: "SECTION",
        queryMap: {{ "h1, h2, h3, h4, h5, h6": sectionHeading }}
    }});
    const sectionPre1 = makeEl({{
        tagName: "PRE",
        closestMap: {{ section: cliSection }}
    }});
    const sectionPre2 = makeEl({{
        tagName: "PRE",
        closestMap: {{ section: cliSection }}
    }});
    const sectionPre3 = makeEl({{
        tagName: "PRE",
        closestMap: {{ section: cliSection }}
    }});

    // 4. Fallback to "Code snippet" when no caption or heading is found (plus duplicate)
    const fallbackPre1 = makeEl({{ tagName: "PRE" }});
    const fallbackPre2 = makeEl({{ tagName: "PRE" }});

    // 5. Author-supplied aria-label preservation and collision avoidance
    const authorPre = makeEl({{
        tagName: "PRE",
        attrs: {{ "aria-label": "Custom author snippet" }}
    }});
    const authorCollisionHeading = makeEl({{ tagName: "DIV", textContent: "Custom author snippet" }});
    const authorCollisionWrapper = makeEl({{
        tagName: "DIV",
        queryMap: {{ ".code-block-caption": authorCollisionHeading }}
    }});
    const authorCollisionPre = makeEl({{
        tagName: "PRE",
        closestMap: {{ ".literal-block-wrapper": authorCollisionWrapper }}
    }});

    // 6. Non-overflowing <pre> remains unmarked
    const nonOverflowPre = makeEl({{
        tagName: "PRE",
        clientWidth: 600,
        scrollWidth: 400
    }});

    const allPres = [
        captionedPre,
        siblingHeadingPre,
        sectionPre1,
        sectionPre2,
        sectionPre3,
        fallbackPre1,
        fallbackPre2,
        authorPre,
        authorCollisionPre,
        nonOverflowPre
    ];

    const doc = {{
        readyState: "complete",
        querySelectorAll: (sel) => (sel === "pre" ? allPres : []),
        addEventListener: () => {{}},
        body: {{}}
    }};

    const sandbox = {{
        document: doc,
        console,
        Set,
        Object
    }};
    sandbox.globalThis = sandbox;
    sandbox.addEventListener = () => {{}};

    vm.runInNewContext(source, sandbox);

    const pass1 = allPres.map((el) => el.snapshot());

    // Repeated call must be idempotent (no stacked suffixes like "(2) (2)")
    sandbox.imednetCheckCodeBlocks();
    const pass2 = allPres.map((el) => el.snapshot());

    // Simulate viewport widening so sectionPre2 and authorPre stop overflowing
    sectionPre2.scrollWidth = 250;
    authorPre.scrollWidth = 250;
    sandbox.imednetCheckCodeBlocks();
    const afterResize = {{
        sectionPre1: sectionPre1.snapshot(),
        sectionPre2: sectionPre2.snapshot(),
        sectionPre3: sectionPre3.snapshot(),
        authorPre: authorPre.snapshot()
    }};

    console.log(JSON.stringify({{ pass1, pass2, afterResize }}));
    """

    proc = subprocess.run([node_bin, "-e", js_probe], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)

    assert payload["pass1"] == payload["pass2"], (
        "Repeated checkCodeBlocks() passes must be idempotent"
    )

    pass1 = payload["pass1"]
    assert pass1[0] == {
        "tabindex": "0",
        "role": "region",
        "aria-label": "example.py",
        "data-code-region": "true",
    }
    assert pass1[1] == {
        "tabindex": "0",
        "role": "region",
        "aria-label": "Quickstart CLI code snippet",
        "data-code-region": "true",
    }
    assert pass1[2]["aria-label"] == "Data Dictionary Commands code snippet"
    assert pass1[3]["aria-label"] == "Data Dictionary Commands code snippet (2)"
    assert pass1[4]["aria-label"] == "Data Dictionary Commands code snippet (3)"
    assert pass1[5]["aria-label"] == "Code snippet"
    assert pass1[6]["aria-label"] == "Code snippet (2)"
    assert pass1[7] == {
        "tabindex": "0",
        "role": "region",
        "aria-label": "Custom author snippet",
    }
    assert "data-code-region" not in pass1[7]
    assert pass1[8]["aria-label"] == "Custom author snippet (2)"
    assert pass1[9] == {}

    # All overflowing <pre> regions have distinct labels
    overflow_labels = [entry["aria-label"] for entry in pass1[:9]]
    assert len(overflow_labels) == len(set(overflow_labels))

    # Resize cleanup removes script-managed attributes but preserves author-supplied aria-label
    after_resize = payload["afterResize"]
    assert after_resize["sectionPre2"] == {}
    assert after_resize["sectionPre1"]["aria-label"] == "Data Dictionary Commands code snippet"
    assert after_resize["sectionPre3"]["aria-label"] == "Data Dictionary Commands code snippet (2)"
    assert after_resize["authorPre"] == {
        "role": "region",
        "aria-label": "Custom author snippet",
    }


@pytest.mark.unit
def test_copy_button_execcommand_fallback_and_cleanup() -> None:
    """Verify code_blocks.js and standalone showcase.js fall back to document.execCommand('copy') and remove temp textareas in finally."""
    code_blocks_js = (REPO_ROOT / "docs/_static/code_blocks.js").read_text(encoding="utf-8")
    showcase_js = (REPO_ROOT / "docs/_static/showcase.js").read_text(encoding="utf-8")

    assert "window." not in code_blocks_js
    assert 'document.execCommand("copy")' in code_blocks_js
    assert 'document.execCommand("copy")' in showcase_js
    assert "finally {" in code_blocks_js
    assert "finally {" in showcase_js

    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js is required to execute clipboard fallback unit tests"

    js_probe = f"""
    const fs = require("fs");
    const vm = require("vm");
    const codeBlocksSrc = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/code_blocks.js"))}, "utf8");
    const showcaseSrc = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/showcase.js"))}, "utf8");

    function runCodeBlocksCase(execMode) {{
        const bodyChildren = [];
        let selectedText = null;
        let execCalls = 0;
        let lastCreated = null;
        let clickHandler = null;
        let successCalls = 0;
        let failureCalls = 0;

        const btnAttrs = {{ "aria-label": "Copy pip install commands" }};
        const btn = {{
            textContent: "Copy",
            hasAttribute: (k) => Object.prototype.hasOwnProperty.call(btnAttrs, k),
            getAttribute: (k) => (Object.prototype.hasOwnProperty.call(btnAttrs, k) ? btnAttrs[k] : null),
            setAttribute: (k, v) => {{ btnAttrs[k] = String(v); }},
            addEventListener: (ev, cb) => {{ if (ev === "click") clickHandler = cb; }}
        }};

        const doc = {{
            readyState: "complete",
            querySelectorAll: () => [],
            addEventListener: () => {{}},
            createElement: (tag) => {{
                const elAttrs = {{}};
                const el = {{
                    tagName: tag.toUpperCase(),
                    value: "",
                    style: {{}},
                    parentNode: null,
                    setAttribute: (k, v) => {{ elAttrs[k] = String(v); }},
                    getAttribute: (k) => (Object.prototype.hasOwnProperty.call(elAttrs, k) ? elAttrs[k] : null),
                    select: () => {{ selectedText = el.value; }},
                    remove: () => {{
                        const idx = bodyChildren.indexOf(el);
                        if (idx !== -1) bodyChildren.splice(idx, 1);
                        el.parentNode = null;
                    }}
                }};
                lastCreated = el;
                return el;
            }},
            execCommand: (cmd) => {{
                execCalls += 1;
                if (execMode === "throw") throw new Error("execCommand blocked");
                return execMode === "ok" && cmd === "copy";
            }},
            body: {{
                appendChild: (el) => {{
                    bodyChildren.push(el);
                    el.parentNode = doc.body;
                }},
                removeChild: (el) => {{
                    const idx = bodyChildren.indexOf(el);
                    if (idx !== -1) bodyChildren.splice(idx, 1);
                    el.parentNode = null;
                }}
            }}
        }};

        const sandbox = {{
            document: doc,
            navigator: {{}},
            console,
            Set,
            Object,
            Promise,
            setTimeout: () => 1,
            clearTimeout: () => {{}}
        }};
        sandbox.globalThis = sandbox;
        sandbox.addEventListener = () => {{}};

        vm.runInNewContext(codeBlocksSrc, sandbox);
        sandbox.__imednetBindCopyButton(btn, {{
            getText: () => "pip install imednet",
            defaultLabel: "Copy",
            onSuccess: () => {{ successCalls += 1; }},
            onFailure: () => {{ failureCalls += 1; }}
        }});
        clickHandler();

        return {{
            text: btn.textContent,
            ariaLabel: btn.getAttribute("aria-label"),
            selectedText,
            execCalls,
            remainingNodes: bodyChildren.length,
            readonlyAttr: lastCreated ? lastCreated.getAttribute("readonly") : null,
            successCalls,
            failureCalls
        }};
    }}

    function runStandaloneShowcaseCase(execMode) {{
        const bodyChildren = [];
        let selectedText = null;
        let execCalls = 0;

        function makeEl(id, initialText) {{
            const handlers = {{}};
            const attrs = {{ "aria-label": "Copy Code — Copy compliance audit scenario snippet" }};
            return {{
                id,
                textContent: initialText || "",
                value: id === "aud-scenario-select" ? "vpat" : "",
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
            "#aud-scenario-select": makeEl("aud-scenario-select"),
            "#aud-mode-sdk": makeEl("aud-mode-sdk", "Python SDK"),
            "#aud-mode-cli": makeEl("aud-mode-cli", "CLI Command"),
            "#aud-snippet-title": makeEl("aud-snippet-title"),
            "#aud-code-display": makeEl("aud-code-display"),
            "#aud-snippet-copy-btn": makeEl("aud-snippet-copy-btn", "Copy Code"),
            "#aud-metric-badge": makeEl("aud-metric-badge"),
            "#aud-tab-table": makeEl("aud-tab-table"),
            "#aud-tab-json": makeEl("aud-tab-json"),
            "#aud-view-table": makeEl("aud-view-table"),
            "#aud-view-json": makeEl("aud-view-json"),
            "#aud-json-pre code": makeEl("aud-json-pre-code"),
            "#aud-copy-btn": makeEl("aud-copy-btn", "Copy JSON")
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
            createElement: (tag) => {{
                const elAttrs = {{}};
                const el = {{
                    tagName: tag.toUpperCase(),
                    value: "",
                    style: {{}},
                    parentNode: null,
                    setAttribute: (k, v) => {{ elAttrs[k] = String(v); }},
                    select: () => {{ selectedText = el.value; }},
                    remove: () => {{
                        const idx = bodyChildren.indexOf(el);
                        if (idx !== -1) bodyChildren.splice(idx, 1);
                        el.parentNode = null;
                    }}
                }};
                return el;
            }},
            execCommand: (cmd) => {{
                execCalls += 1;
                if (execMode === "throw") throw new Error("execCommand blocked");
                return execMode === "ok" && cmd === "copy";
            }},
            body: {{
                appendChild: (el) => {{
                    bodyChildren.push(el);
                    el.parentNode = doc.body;
                }},
                removeChild: (el) => {{
                    const idx = bodyChildren.indexOf(el);
                    if (idx !== -1) bodyChildren.splice(idx, 1);
                    el.parentNode = null;
                }}
            }}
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

        vm.runInNewContext(showcaseSrc, sandbox);
        els["#aud-snippet-copy-btn"].trigger("click");

        return {{
            text: els["#aud-snippet-copy-btn"].textContent,
            ariaLabel: els["#aud-snippet-copy-btn"].getAttribute("aria-label"),
            selectedText,
            execCalls,
            remainingNodes: bodyChildren.length
        }};
    }}

    console.log(JSON.stringify({{
        cbOk: runCodeBlocksCase("ok"),
        cbFalse: runCodeBlocksCase("false"),
        cbThrow: runCodeBlocksCase("throw"),
        scOk: runStandaloneShowcaseCase("ok"),
        scFalse: runStandaloneShowcaseCase("false"),
        scThrow: runStandaloneShowcaseCase("throw")
    }}));
    """

    proc = subprocess.run([node_bin, "-e", js_probe], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)

    assert payload["cbOk"] == {
        "text": "Copied!",
        "ariaLabel": "Copied! - Copy pip install commands",
        "selectedText": "pip install imednet",
        "execCalls": 1,
        "remainingNodes": 0,
        "readonlyAttr": "",
        "successCalls": 1,
        "failureCalls": 0,
    }
    for key in ("cbFalse", "cbThrow"):
        assert payload[key]["text"] == "Copy failed"
        assert payload[key]["ariaLabel"] == "Copy failed - Copy pip install commands"
        assert payload[key]["remainingNodes"] == 0
        assert payload[key]["successCalls"] == 0
        assert payload[key]["failureCalls"] == 1

    assert payload["scOk"]["text"] == "Copied!"
    assert "VPAT.rst" in payload["scOk"]["selectedText"]
    assert payload["scOk"]["execCalls"] == 1
    assert payload["scOk"]["remainingNodes"] == 0

    for key in ("scFalse", "scThrow"):
        assert payload[key]["text"] == "Copy failed"
        assert payload[key]["remainingNodes"] == 0
