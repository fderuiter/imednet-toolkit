"""Navigation keyboard controller and search live-status accessibility tests."""

import json
import re
import shutil
import subprocess

import pytest
from tests.unit.docs_accessibility._helpers import REPO_ROOT


@pytest.mark.unit
def test_navigation_keyboard_css_and_controller_contracts() -> None:
    """Verify conf.py, custom.css, and navigation.js contracts for switches, drawers, and modindex."""
    pytest.importorskip("sphinx")
    from docs import conf as docs_conf

    assert docs_conf.templates_path == []
    assert "navigation.js" in docs_conf.html_js_files

    css_content = (REPO_ROOT / "docs/_static/custom.css").read_text(encoding="utf-8")
    nav_js = (REPO_ROOT / "docs/_static/navigation.js").read_text(encoding="utf-8")

    # 1. .toctree-checkbox transparent 32px switch override & Enter key handler
    assert "input.toctree-checkbox" in css_content
    assert "appearance: none" in css_content
    assert "32px" in css_content
    assert ".toctree-checkbox:focus-visible" in css_content
    assert "input.toctree-checkbox" in nav_js
    assert '"Enter"' in nav_js
    assert '"switch"' in nav_js

    # 2. Native <button type="button"> drawer triggers, modal dialog ARIA, sibling inert, & close buttons
    assert "@media (max-width: 82em)" in css_content
    assert "#__toc:not(:checked) ~ .page .toc-drawer" in css_content
    assert "@media (max-width: 63em)" in css_content
    assert "#__navigation:not(:checked) ~ .page .sidebar-drawer" in css_content
    assert "visibility: hidden" in css_content
    assert "button.nav-overlay-icon" in css_content
    assert "button.toc-header-icon" in css_content
    assert "button.toc-content-icon" in css_content
    assert "button.drawer-close-btn" in css_content
    assert ".drawer-close-btn:focus-visible" in css_content
    assert "article h2:focus-visible" in css_content
    assert "article dt:focus-visible" in css_content
    assert "(max-width: 63em)" in nav_js
    assert "(max-width: 82em)" in nav_js
    assert ".inert" in nav_js
    assert 'createElement("button")' in nav_js
    assert ".nav-overlay-icon" in nav_js
    assert ".toc-header-icon:not(.no-toc)" in nav_js
    assert ".toc-content-icon:not(.no-toc)" in nav_js
    assert "drawer-close-btn" in nav_js
    assert '"dialog"' in nav_js
    assert '"aria-modal"' in nav_js
    assert "header.mobile-header" in nav_js
    assert "a.skip-to-content" in nav_js
    assert ".announcement" in nav_js
    assert "resolveTocTarget" in nav_js
    assert 'restoreTriggerFocus("toc", true)' not in nav_js
    assert "aria-controls" in nav_js
    assert "aria-expanded" in nav_js
    assert '"Escape"' in nav_js

    # 3. py-modindex img.toggler upgrade, WCAG 2.5.8 C42 target size, & focus-visible / forced-colors rules
    assert "img.toggler" in nav_js
    assert "plus.png" in nav_js
    toggler_css_match = re.search(
        r"(?m)^img\.toggler\s*\{([^}]*)\}",
        css_content,
    )
    assert toggler_css_match is not None, "Missing base img.toggler rule in custom.css"
    toggler_css_body = toggler_css_match.group(1)
    for expected_decl in (
        "display: inline-block;",
        "box-sizing: content-box;",
        "width: 11px;",
        "height: 11px;",
        "min-width: 11px;",
        "min-height: 11px;",
        "max-width: none;",
        "padding: 7px;",
    ):
        assert expected_decl in toggler_css_body
    assert "display: inline-block !important" not in toggler_css_body

    domainindex_col_match = re.search(
        r"table\.domainindex-table\s+td:first-child\s*\{([^}]*)\}",
        css_content,
    )
    assert domainindex_col_match is not None, (
        "Missing table.domainindex-table td:first-child column floor in custom.css"
    )
    domainindex_col_body = domainindex_col_match.group(1)
    for expected_col_decl in (
        "width: 28px;",
        "min-width: 28px;",
        "white-space: nowrap;",
    ):
        assert expected_col_decl in domainindex_col_body

    assert "img.toggler:focus-visible" in css_content
    assert ".nav-overlay-icon:focus-visible" in css_content
    assert ".toc-header-icon:focus-visible" in css_content
    assert ".toc-content-icon:focus-visible" in css_content

    # 4. Global #furo-main-content tabindex='-1', modal drawer focus trap, & globalThis purity
    assert "code_blocks.js" in docs_conf.html_js_files
    assert "furo-main-content" in nav_js
    assert "a.back-to-top" in nav_js
    assert "data-btt-bound" in nav_js
    assert "preventScroll: true" in nav_js
    assert "getOpenModalDrawer" in nav_js
    assert '"Tab"' in nav_js and "shiftKey" in nav_js
    assert "window." not in nav_js

    # 5. Search page (search.html) heading injection & p.search-summary polite status live region
    assert "initSearchPageAccessibility" in nav_js
    assert "search-results" in nav_js
    assert "p.search-summary" in nav_js
    assert 'setAttribute("role", "status")' in nav_js
    assert 'setAttribute("aria-live", "polite")' in nav_js
    assert 'setAttribute("aria-atomic", "true")' in nav_js
    assert "data-search-a11y-upgraded" in nav_js

    # 6. Page utility controls (.content-icon-container) region landmark, 24x24px sizing, & focus rules
    assert "initPageUtilityLandmark" in nav_js
    assert '".content-icon-container"' in nav_js
    assert '"Page utilities"' in nav_js

    utility_size_match = re.search(
        r"\.content-icon-container\s+\.view-this-page\s+a,\s*"
        r"\.content-icon-container\s+\.edit-this-page\s+a,\s*"
        r"\.content-icon-container\s+\.theme-toggle\s*\{([^}]*)\}",
        css_content,
    )
    assert utility_size_match is not None, (
        "Missing 24x24px sizing rule for page utility controls in custom.css"
    )
    utility_size_body = utility_size_match.group(1)
    for expected_util_decl in (
        "display: inline-flex;",
        "align-items: center;",
        "justify-content: center;",
        "min-width: 24px;",
        "min-height: 24px;",
    ):
        assert expected_util_decl in utility_size_body

    assert css_content.count(".content-icon-container .view-this-page a:focus-visible") >= 3, (
        "Expected default, prefers-contrast, and forced-colors focus-visible rules for View link"
    )
    assert css_content.count(".content-icon-container .edit-this-page a:focus-visible") >= 3, (
        "Expected default, prefers-contrast, and forced-colors focus-visible rules for Edit link"
    )
    assert ".content-icon-container .view-this-page a," in css_content
    assert ".content-icon-container .edit-this-page a {" in css_content

    # 7. Theme toggle controls (button.theme-toggle) active mode aria-label & polite live region
    assert "initThemeToggleAccessibility" in nav_js
    assert "button.theme-toggle" in nav_js
    assert "furo-theme-status" in nav_js
    assert "data-theme-a11y-upgraded" in nav_js


@pytest.mark.unit
def test_search_page_heading_and_live_status_navigation_js() -> None:
    """Verify navigation.js injects <h1>Search</h1> and upgrades p.search-summary on search.html."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available for navigation.js vm verification")

    js_probe = f"""
    const fs = require("fs");
    const vm = require("vm");
    const source = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/navigation.js"))}, "utf8");

    function createNode(tagName, classes = []) {{
        const attrs = {{}};
        const children = [];
        const node = {{
            tagName: tagName.toUpperCase(),
            classList: new Set(classes),
            attrs,
            children,
            parentNode: null,
            textContent: "",
            hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
            getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
            setAttribute: (k, v) => {{ attrs[k] = String(v); }},
            appendChild: (child) => {{
                child.parentNode = node;
                children.push(child);
                return child;
            }},
            insertBefore: (newNode, refNode) => {{
                newNode.parentNode = node;
                const idx = children.indexOf(refNode);
                if (idx >= 0) {{
                    children.splice(idx, 0, newNode);
                }} else {{
                    children.push(newNode);
                }}
                return newNode;
            }},
            querySelector: (sel) => {{
                if (sel === "h1") {{
                    return children.find((c) => c.tagName === "H1") || null;
                }}
                return null;
            }},
            querySelectorAll: (sel) => {{
                if (sel === "p.search-summary") {{
                    const out = [];
                    const walk = (n) => {{
                        for (const c of n.children) {{
                            if (c.tagName === "P" && c.classList.has("search-summary")) {{
                                out.push(c);
                            }}
                            walk(c);
                        }}
                    }};
                    walk(node);
                    return out;
                }}
                return [];
            }}
        }};
        return node;
    }}

    function runSearchScenario({{
        isSearchPage = true,
        presetH1Text = null,
        preExistingSummaryText = null,
        runTwice = false
    }}) {{
        const mainEl = createNode("article");
        mainEl.id = "furo-main-content";

        if (presetH1Text !== null) {{
            const existingH1 = createNode("h1");
            existingH1.textContent = presetH1Text;
            mainEl.appendChild(existingH1);
        }}

        let searchResults = null;
        let preSummary = null;
        if (isSearchPage) {{
            searchResults = createNode("div");
            searchResults.id = "search-results";
            mainEl.appendChild(searchResults);
            if (preExistingSummaryText !== null) {{
                preSummary = createNode("p", ["search-summary"]);
                preSummary.textContent = preExistingSummaryText;
                searchResults.appendChild(preSummary);
            }}
        }}

        const observers = [];
        const scheduledTimers = [];

        class FakeMutationObserver {{
            constructor(cb) {{
                this.cb = cb;
                this.observed = [];
                observers.push(this);
            }}
            observe(target, opts) {{
                this.observed.push({{ targetId: target.id, opts }});
            }}
            trigger() {{
                this.cb([]);
            }}
        }}

        const doc = {{
            readyState: "complete",
            getElementById: (id) => {{
                if (id === "furo-main-content") return mainEl;
                if (id === "search-results") return searchResults;
                return null;
            }},
            querySelector: (sel) => {{
                if (sel === "#furo-main-content h1") return mainEl.querySelector("h1");
                if (sel === "#search-results") return searchResults;
                if (sel === "#furo-main-content") return mainEl;
                return null;
            }},
            querySelectorAll: () => [],
            createElement: (tag) => createNode(tag),
            addEventListener: () => {{}},
            body: createNode("body")
        }};

        const sandbox = {{
            document: doc,
            MutationObserver: FakeMutationObserver,
            setTimeout: (fn, delay) => {{
                scheduledTimers.push({{ fn, delay }});
                return scheduledTimers.length;
            }},
            console
        }};
        sandbox.globalThis = sandbox;

        vm.runInNewContext(source, sandbox);
        if (runTwice) {{
            vm.runInNewContext(source, sandbox);
        }}

        const immediatePreSummaryText = preSummary ? preSummary.textContent : null;
        const timerCountAfterInit = scheduledTimers.length;
        while (scheduledTimers.length > 0) {{
            const next = scheduledTimers.shift();
            next.fn();
        }}
        const restoredPreSummaryText = preSummary ? preSummary.textContent : null;

        // Simulate Sphinx searchtools.js dynamically inserting h2, p.search-summary, and ul.search
        let dynamicH2Attrs = null;
        let dynamicSummaryAttrs = null;
        let dynamicListAttrs = null;
        let timerCountAfterMutation = 0;
        if (searchResults && preExistingSummaryText === null) {{
            const h2 = createNode("h2");
            h2.textContent = "Searching";
            const summary = createNode("p", ["search-summary"]);
            summary.textContent = "";
            const list = createNode("ul", ["search"]);
            searchResults.appendChild(h2);
            searchResults.appendChild(summary);
            searchResults.appendChild(list);

            observers.forEach((obs) => obs.trigger());
            // Trigger a second mutation after text is populated to confirm idempotency
            summary.textContent = "Search finished, found 4 page(s) matching the search query.";
            observers.forEach((obs) => obs.trigger());
            timerCountAfterMutation = scheduledTimers.length;

            dynamicH2Attrs = h2.attrs;
            dynamicSummaryAttrs = summary.attrs;
            dynamicListAttrs = list.attrs;
        }}

        return {{
            childTags: mainEl.children.map((c) => c.tagName),
            h1Texts: mainEl.children.filter((c) => c.tagName === "H1").map((c) => c.textContent),
            searchResultsAttrs: searchResults ? searchResults.attrs : null,
            observerCount: observers.length,
            observedConfigs: observers.map((o) => o.observed),
            preSummaryAttrs: preSummary ? preSummary.attrs : null,
            immediatePreSummaryText,
            restoredPreSummaryText,
            timerCountAfterInit,
            timerCountAfterMutation,
            dynamicH2Attrs,
            dynamicSummaryAttrs,
            dynamicListAttrs
        }};
    }}

    const standardSearch = runSearchScenario({{ isSearchPage: true }});
    const cachedSearch = runSearchScenario({{
        isSearchPage: true,
        preExistingSummaryText: "Search finished, found 2 page(s) matching the search query."
    }});
    const idempotentSearch = runSearchScenario({{ isSearchPage: true, runTwice: true }});
    const presetH1Search = runSearchScenario({{ isSearchPage: true, presetH1Text: "Custom Search" }});
    const nonSearchPage = runSearchScenario({{ isSearchPage: false }});

    console.log(JSON.stringify({{
        standardSearch,
        cachedSearch,
        idempotentSearch,
        presetH1Search,
        nonSearchPage
    }}));
    """

    proc = subprocess.run([node_bin, "-e", js_probe], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)

    # 1. Standard search page: injects <h1>Search</h1> before #search-results and upgrades p.search-summary
    std = payload["standardSearch"]
    assert std["childTags"] == ["H1", "DIV"]
    assert std["h1Texts"] == ["Search"]
    assert std["searchResultsAttrs"] == {"data-search-a11y-upgraded": "true"}
    assert std["observerCount"] == 1
    assert std["observedConfigs"] == [
        [{"targetId": "search-results", "opts": {"childList": True, "subtree": True}}]
    ]
    assert std["dynamicSummaryAttrs"] == {
        "role": "status",
        "aria-live": "polite",
        "aria-atomic": "true",
    }
    assert std["dynamicH2Attrs"] == {}
    assert std["dynamicListAttrs"] == {}
    assert std["timerCountAfterMutation"] == 0

    # 2. Pre-existing / cached search completion: clears & restores text on next tick
    cached = payload["cachedSearch"]
    assert cached["h1Texts"] == ["Search"]
    assert cached["preSummaryAttrs"] == {
        "role": "status",
        "aria-live": "polite",
        "aria-atomic": "true",
    }
    assert cached["immediatePreSummaryText"] == ""
    assert cached["timerCountAfterInit"] == 1
    assert (
        cached["restoredPreSummaryText"]
        == "Search finished, found 2 page(s) matching the search query."
    )

    # 3. Repeated initialization: idempotent heading and single MutationObserver
    idem = payload["idempotentSearch"]
    assert idem["childTags"] == ["H1", "DIV"]
    assert idem["h1Texts"] == ["Search"]
    assert idem["observerCount"] == 1

    # 4. Existing <h1> in #furo-main-content is preserved without duplication
    preset = payload["presetH1Search"]
    assert preset["childTags"] == ["H1", "DIV"]
    assert preset["h1Texts"] == ["Custom Search"]
    assert preset["observerCount"] == 1

    # 5. Non-search pages return early without injecting heading or observers
    non_search = payload["nonSearchPage"]
    assert non_search["childTags"] == []
    assert non_search["h1Texts"] == []
    assert non_search["observerCount"] == 0


@pytest.mark.unit
def test_page_utility_landmark_navigation_js() -> None:
    """Verify navigation.js assigns role='region' and aria-label='Page utilities' idempotently."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available for navigation.js vm verification")

    js_probe = f"""
    const fs = require("fs");
    const vm = require("vm");
    const source = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/navigation.js"))}, "utf8");

    function createContainer(initialAttrs = {{}}) {{
        const attrs = {{ ...initialAttrs }};
        let setCount = 0;
        return {{
            tagName: "DIV",
            attrs,
            get setCount() {{ return setCount; }},
            hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
            getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
            setAttribute: (k, v) => {{
                setCount += 1;
                attrs[k] = String(v);
            }}
        }};
    }}

    function runLandmarkScenario({{ containers = [], runTwice = false }}) {{
        const doc = {{
            readyState: "complete",
            getElementById: () => null,
            querySelector: () => null,
            querySelectorAll: (sel) => (sel === ".content-icon-container" ? containers : []),
            addEventListener: () => {{}},
            body: createContainer()
        }};

        const sandbox = {{
            document: doc,
            console
        }};
        sandbox.globalThis = sandbox;

        vm.runInNewContext(source, sandbox);
        if (runTwice) {{
            vm.runInNewContext(source, sandbox);
        }}

        return containers.map((c) => ({{ attrs: c.attrs, setCount: c.setCount }}));
    }}

    const standard = runLandmarkScenario({{ containers: [createContainer()] }});
    const idempotent = runLandmarkScenario({{ containers: [createContainer()], runTwice: true }});
    const presetRole = runLandmarkScenario({{
        containers: [createContainer({{ role: "navigation", "aria-label": "Custom nav" }})]
    }});
    const presetLabelOnly = runLandmarkScenario({{
        containers: [createContainer({{ "aria-label": "Custom utilities" }})]
    }});
    const presetLabelledBy = runLandmarkScenario({{
        containers: [createContainer({{ "aria-labelledby": "util-heading" }})]
    }});
    const multiple = runLandmarkScenario({{
        containers: [createContainer(), createContainer({{ role: "complementary" }})]
    }});
    const empty = runLandmarkScenario({{ containers: [] }});

    console.log(JSON.stringify({{
        standard,
        idempotent,
        presetRole,
        presetLabelOnly,
        presetLabelledBy,
        multiple,
        empty
    }}));
    """

    proc = subprocess.run([node_bin, "-e", js_probe], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)

    assert payload["standard"] == [
        {"attrs": {"role": "region", "aria-label": "Page utilities"}, "setCount": 2}
    ]
    assert payload["idempotent"] == [
        {"attrs": {"role": "region", "aria-label": "Page utilities"}, "setCount": 2}
    ]
    assert payload["presetRole"] == [
        {"attrs": {"role": "navigation", "aria-label": "Custom nav"}, "setCount": 0}
    ]
    assert payload["presetLabelOnly"] == [
        {"attrs": {"aria-label": "Custom utilities", "role": "region"}, "setCount": 1}
    ]
    assert payload["presetLabelledBy"] == [
        {"attrs": {"aria-labelledby": "util-heading", "role": "region"}, "setCount": 1}
    ]
    assert payload["multiple"] == [
        {"attrs": {"role": "region", "aria-label": "Page utilities"}, "setCount": 2},
        {"attrs": {"role": "complementary"}, "setCount": 0},
    ]
    assert payload["empty"] == []


@pytest.mark.unit
def test_theme_toggle_accessibility_navigation_js() -> None:
    """Verify navigation.js syncs button.theme-toggle aria-label and announces data-theme changes."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available for navigation.js vm verification")

    js_probe = f"""
    const fs = require("fs");
    const vm = require("vm");
    const source = fs.readFileSync({json.dumps(str(REPO_ROOT / "docs/_static/navigation.js"))}, "utf8");

    function createNode(tagName, initialAttrs = {{}}) {{
        const attrs = {{ ...initialAttrs }};
        const children = [];
        const node = {{
            tagName: tagName.toUpperCase(),
            id: attrs.id || "",
            attrs,
            children,
            parentNode: null,
            textContent: "",
            hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
            getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
            setAttribute: (k, v) => {{
                attrs[k] = String(v);
                if (k === "id") {{
                    node.id = String(v);
                }}
            }},
            appendChild: (child) => {{
                child.parentNode = node;
                children.push(child);
                return child;
            }}
        }};
        return node;
    }}

    function runThemeScenario({{
        buttonCount = 2,
        initialTheme = null,
        runTwice = false,
        mutations = []
    }}) {{
        const bodyAttrs = initialTheme !== null ? {{ "data-theme": initialTheme }} : {{}};
        const body = createNode("body", bodyAttrs);
        const buttons = Array.from({{ length: buttonCount }}, () =>
            createNode("button", {{ "aria-label": "Toggle Light / Dark / Auto color theme" }})
        );

        const observers = [];
        class FakeMutationObserver {{
            constructor(cb) {{
                this.cb = cb;
                this.observed = [];
                observers.push(this);
            }}
            observe(target, opts) {{
                this.observed.push({{ targetTag: target.tagName, opts }});
            }}
            trigger() {{
                this.cb([]);
            }}
        }}

        const doc = {{
            readyState: "complete",
            body,
            getElementById: (id) => body.children.find((c) => c.id === id) || null,
            querySelector: (sel) => {{
                if (sel === "#furo-theme-status") {{
                    return body.children.find((c) => c.id === "furo-theme-status") || null;
                }}
                return null;
            }},
            querySelectorAll: (sel) => (sel === "button.theme-toggle" ? buttons : []),
            createElement: (tag) => createNode(tag),
            addEventListener: () => {{}}
        }};

        const sandbox = {{
            document: doc,
            MutationObserver: FakeMutationObserver,
            console
        }};
        sandbox.globalThis = sandbox;

        vm.runInNewContext(source, sandbox);
        if (runTwice) {{
            vm.runInNewContext(source, sandbox);
        }}

        const initialLabels = buttons.map((b) => b.getAttribute("aria-label"));
        const statusRegions = body.children.filter((c) => c.id === "furo-theme-status");
        const statusRegion = statusRegions[0] || null;
        const initialStatusText = statusRegion ? statusRegion.textContent : null;
        const statusAttrs = statusRegion ? statusRegion.attrs : null;

        const announcements = [];
        for (const nextTheme of mutations) {{
            if (nextTheme === null) {{
                delete body.attrs["data-theme"];
            }} else {{
                body.setAttribute("data-theme", nextTheme);
            }}
            const beforeText = statusRegion ? statusRegion.textContent : null;
            observers.forEach((obs) => obs.trigger());
            const afterText = statusRegion ? statusRegion.textContent : null;
            announcements.push({{
                nextTheme,
                labels: buttons.map((b) => b.getAttribute("aria-label")),
                statusText: afterText,
                changed: afterText !== beforeText
            }});
        }}

        return {{
            initialLabels,
            initialStatusText,
            statusRegionCount: statusRegions.length,
            statusAttrs,
            bodyAttrs: body.attrs,
            observerCount: observers.length,
            observedConfigs: observers.map((o) => o.observed),
            announcements
        }};
    }}

    const defaultCycle = runThemeScenario({{
        buttonCount: 2,
        initialTheme: null,
        mutations: ["dark", "dark", "light", "auto", "invalid-mode"]
    }});
    const presetDark = runThemeScenario({{
        buttonCount: 2,
        initialTheme: "dark",
        mutations: ["light"]
    }});
    const invalidInitial = runThemeScenario({{
        buttonCount: 2,
        initialTheme: "sepia"
    }});
    const idempotent = runThemeScenario({{
        buttonCount: 2,
        initialTheme: "auto",
        runTwice: true,
        mutations: ["dark"]
    }});
    const noToggle = runThemeScenario({{
        buttonCount: 0,
        initialTheme: "auto"
    }});

    console.log(JSON.stringify({{
        defaultCycle,
        presetDark,
        invalidInitial,
        idempotent,
        noToggle
    }}));
    """

    proc = subprocess.run([node_bin, "-e", js_probe], capture_output=True, text=True, check=True)
    payload = json.loads(proc.stdout)

    # 1. Default load syncs both buttons to Auto, leaves live region silent, and announces distinct mutations
    cycle = payload["defaultCycle"]
    assert cycle["initialLabels"] == [
        "Toggle color theme (current: Auto)",
        "Toggle color theme (current: Auto)",
    ]
    assert cycle["initialStatusText"] == ""
    assert cycle["statusRegionCount"] == 1
    assert cycle["statusAttrs"] == {
        "id": "furo-theme-status",
        "class": "visually-hidden",
        "role": "status",
        "aria-live": "polite",
        "aria-atomic": "true",
    }
    assert cycle["bodyAttrs"]["data-theme-a11y-upgraded"] == "true"
    assert cycle["observerCount"] == 1
    assert cycle["observedConfigs"] == [
        [{"targetTag": "BODY", "opts": {"attributes": True, "attributeFilter": ["data-theme"]}}]
    ]
    assert cycle["announcements"] == [
        {
            "nextTheme": "dark",
            "labels": [
                "Toggle color theme (current: Dark)",
                "Toggle color theme (current: Dark)",
            ],
            "statusText": "Color theme set to Dark",
            "changed": True,
        },
        {
            "nextTheme": "dark",
            "labels": [
                "Toggle color theme (current: Dark)",
                "Toggle color theme (current: Dark)",
            ],
            "statusText": "Color theme set to Dark",
            "changed": False,
        },
        {
            "nextTheme": "light",
            "labels": [
                "Toggle color theme (current: Light)",
                "Toggle color theme (current: Light)",
            ],
            "statusText": "Color theme set to Light",
            "changed": True,
        },
        {
            "nextTheme": "auto",
            "labels": [
                "Toggle color theme (current: Auto)",
                "Toggle color theme (current: Auto)",
            ],
            "statusText": "Color theme set to Auto",
            "changed": True,
        },
        {
            "nextTheme": "invalid-mode",
            "labels": [
                "Toggle color theme (current: Auto)",
                "Toggle color theme (current: Auto)",
            ],
            "statusText": "Color theme set to Auto",
            "changed": False,
        },
    ]

    # 2. Pre-set data-theme="dark" reflects Dark on initial load without announcing
    dark = payload["presetDark"]
    assert dark["initialLabels"] == [
        "Toggle color theme (current: Dark)",
        "Toggle color theme (current: Dark)",
    ]
    assert dark["initialStatusText"] == ""
    assert dark["announcements"] == [
        {
            "nextTheme": "light",
            "labels": [
                "Toggle color theme (current: Light)",
                "Toggle color theme (current: Light)",
            ],
            "statusText": "Color theme set to Light",
            "changed": True,
        }
    ]

    # 3. Invalid initial data-theme normalizes to Auto
    invalid = payload["invalidInitial"]
    assert invalid["initialLabels"] == [
        "Toggle color theme (current: Auto)",
        "Toggle color theme (current: Auto)",
    ]
    assert invalid["initialStatusText"] == ""

    # 4. Re-initialization is idempotent (single live region, single observer)
    idem = payload["idempotent"]
    assert idem["statusRegionCount"] == 1
    assert idem["observerCount"] == 1
    assert idem["announcements"][0]["statusText"] == "Color theme set to Dark"

    # 5. Graceful no-op when no button.theme-toggle exists
    none = payload["noToggle"]
    assert none["initialLabels"] == []
    assert none["statusRegionCount"] == 0
    assert none["observerCount"] == 0
    assert "data-theme-a11y-upgraded" not in none["bodyAttrs"]
