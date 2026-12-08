/**
 * WCAG 2.1 Level AA keyboard focus management for overflowing <pre> code blocks,
 * Mermaid diagram regions, and wide .table-wrapper containers across documentation pages.
 */
(function () {
    "use strict";

    let codeBlocksRaf = null;

    function resolveTableRegionLabel(wrapper) {
        if (!wrapper) return "Scrollable data table";
        if (typeof wrapper.querySelector === "function") {
            const captionEl = wrapper.querySelector("caption");
            if (captionEl && captionEl.textContent && captionEl.textContent.trim()) {
                return captionEl.textContent.trim();
            }
        }
        let cur = wrapper.previousElementSibling;
        while (cur) {
            if (/^H[1-6]$/i.test(cur.tagName || "") && cur.textContent && cur.textContent.trim()) {
                return cur.textContent.trim() + " table";
            }
            cur = cur.previousElementSibling;
        }
        const section =
            typeof wrapper.closest === "function" ? wrapper.closest("section") : null;
        if (section && typeof section.querySelector === "function") {
            const heading = section.querySelector("h1, h2, h3, h4, h5, h6");
            if (heading && heading.textContent) {
                const cleaned = heading.textContent.replace(/¶|#$/g, "").trim();
                if (cleaned) {
                    return cleaned + " table";
                }
            }
        }
        return "Scrollable data table";
    }

    function cleanLabelText(text) {
        if (!text) return "";
        return text
            .replace(/\s+/g, " ")
            .trim()
            .replace(/\s*[¶#]+$/g, "")
            .trim();
    }

    function resolveCodeRegionLabel(block) {
        if (!block) return "Code snippet";
        if (typeof block.closest === "function") {
            const wrapper = block.closest(".literal-block-wrapper");
            if (wrapper && typeof wrapper.querySelector === "function") {
                const captionEl = wrapper.querySelector(".code-block-caption");
                const cleanedCaption = cleanLabelText(captionEl && captionEl.textContent);
                if (cleanedCaption) {
                    return cleanedCaption;
                }
            }
        }
        const section =
            typeof block.closest === "function" ? block.closest("section") : null;
        let currentEl = block;
        while (
            currentEl &&
            currentEl !== section &&
            !/^(SECTION|BODY|HTML)$/i.test(currentEl.tagName || "")
        ) {
            let cur = currentEl.previousElementSibling;
            while (cur) {
                if (/^H[1-6]$/i.test(cur.tagName || "")) {
                    const cleanedHeading = cleanLabelText(cur.textContent);
                    if (cleanedHeading) {
                        return cleanedHeading + " code snippet";
                    }
                }
                cur = cur.previousElementSibling;
            }
            currentEl = currentEl.parentElement;
        }
        if (section && typeof section.querySelector === "function") {
            const heading = section.querySelector("h1, h2, h3, h4, h5, h6");
            const cleanedSectionHeading = cleanLabelText(heading && heading.textContent);
            if (cleanedSectionHeading) {
                return cleanedSectionHeading + " code snippet";
            }
        }
        return "Code snippet";
    }

    function checkCodeBlocks() {
        const blocks = document.querySelectorAll("pre");
        const usedCodeLabels = new Set();
        const codeLabelCounts = Object.create(null);

        blocks.forEach(function (block) {
            const isOverflowing = block.clientWidth > 0 && block.scrollWidth > block.clientWidth;
            if (isOverflowing && !block.hasAttribute("data-code-region")) {
                const authorLabel = (block.getAttribute("aria-label") || "").trim();
                if (authorLabel) {
                    const authorKey = authorLabel.toLowerCase();
                    usedCodeLabels.add(authorKey);
                    codeLabelCounts[authorKey] = (codeLabelCounts[authorKey] || 0) + 1;
                }
            }
        });

        blocks.forEach(function (block) {
            const isOverflowing = block.clientWidth > 0 && block.scrollWidth > block.clientWidth;
            if (isOverflowing) {
                block.setAttribute("tabindex", "0");
                block.setAttribute("role", "region");
                const existingLabel = (block.getAttribute("aria-label") || "").trim();
                if (!existingLabel || block.hasAttribute("data-code-region")) {
                    const baseLabel = resolveCodeRegionLabel(block);
                    const baseKey = baseLabel.toLowerCase();
                    let nextCount = (codeLabelCounts[baseKey] || 0) + 1;
                    let uniqueLabel =
                        nextCount === 1 ? baseLabel : baseLabel + " (" + nextCount + ")";
                    while (usedCodeLabels.has(uniqueLabel.toLowerCase())) {
                        nextCount += 1;
                        uniqueLabel = baseLabel + " (" + nextCount + ")";
                    }
                    codeLabelCounts[baseKey] = nextCount;
                    usedCodeLabels.add(uniqueLabel.toLowerCase());
                    block.setAttribute("aria-label", uniqueLabel);
                    block.setAttribute("data-code-region", "true");
                }
            } else {
                if (block.hasAttribute("tabindex")) {
                    block.removeAttribute("tabindex");
                }
                if (block.hasAttribute("data-code-region")) {
                    block.removeAttribute("role");
                    block.removeAttribute("aria-label");
                    block.removeAttribute("data-code-region");
                }
            }
        });

        const mermaidBlocks = document.querySelectorAll(".mermaid");
        mermaidBlocks.forEach(function (diagram) {
            const svg = typeof diagram.querySelector === "function" ? diagram.querySelector("svg") : null;
            let titleText = "";
            if (svg && typeof svg.querySelector === "function") {
                const titleEl = svg.querySelector("title");
                if (titleEl && titleEl.textContent) {
                    titleText = titleEl.textContent.trim();
                }
                if (titleText && !svg.getAttribute("aria-label")) {
                    svg.setAttribute("aria-label", titleText);
                }
            }
            if (titleText) {
                diagram.setAttribute("data-mermaid-label", titleText);
            }
            const regionLabel = titleText || diagram.getAttribute("data-mermaid-label") || "Mermaid diagram";
            const isOverflowing = diagram.clientWidth > 0 && diagram.scrollWidth > diagram.clientWidth;
            if (isOverflowing) {
                diagram.setAttribute("tabindex", "0");
                diagram.setAttribute("role", "region");
                if (!diagram.getAttribute("aria-label") || diagram.hasAttribute("data-mermaid-region")) {
                    diagram.setAttribute("aria-label", regionLabel);
                    diagram.setAttribute("data-mermaid-region", "true");
                }
            } else {
                if (diagram.hasAttribute("tabindex")) {
                    diagram.removeAttribute("tabindex");
                }
                if (diagram.hasAttribute("data-mermaid-region")) {
                    diagram.removeAttribute("role");
                    diagram.removeAttribute("aria-label");
                    diagram.removeAttribute("data-mermaid-region");
                }
            }
        });

        const tableWrappers = document.querySelectorAll(".table-wrapper");
        tableWrappers.forEach(function (wrapper) {
            const isOverflowing =
                wrapper.clientWidth > 0 && wrapper.scrollWidth > wrapper.clientWidth;
            if (isOverflowing) {
                const tableLabel = resolveTableRegionLabel(wrapper);
                wrapper.setAttribute("tabindex", "0");
                wrapper.setAttribute("role", "region");
                if (!wrapper.getAttribute("aria-label") || wrapper.hasAttribute("data-table-region")) {
                    wrapper.setAttribute("aria-label", tableLabel);
                    wrapper.setAttribute("data-table-region", "true");
                }
            } else {
                if (wrapper.hasAttribute("tabindex")) {
                    wrapper.removeAttribute("tabindex");
                }
                if (wrapper.hasAttribute("data-table-region")) {
                    wrapper.removeAttribute("role");
                    wrapper.removeAttribute("aria-label");
                    wrapper.removeAttribute("data-table-region");
                }
            }
        });
    }

    function scheduleCheckCodeBlocks() {
        if (typeof cancelAnimationFrame === "function" && codeBlocksRaf) {
            cancelAnimationFrame(codeBlocksRaf);
            codeBlocksRaf = null;
        }
        if (typeof requestAnimationFrame === "function") {
            codeBlocksRaf = requestAnimationFrame(function () {
                codeBlocksRaf = null;
                checkCodeBlocks();
            });
        } else {
            checkCodeBlocks();
        }
    }

    function initHeroCopyButtons() {
        const buttons = document.querySelectorAll(".hero-copy-btn[data-copy-target]");
        buttons.forEach(function (btn) {
            if (btn.dataset.copyWired === "true") {
                return;
            }
            btn.dataset.copyWired = "true";
            btn.addEventListener("click", function () {
                const targetId = btn.getAttribute("data-copy-target");
                const targetEl = targetId ? document.getElementById(targetId) : null;
                const text = targetEl ? (targetEl.textContent || "").trim() : "";
                if (!text) {
                    return;
                }
                const container = btn.closest(".landing-hero-install");
                const statusEl = container ? container.querySelector(".hero-copy-status") : null;
                const announce = function (btnLabel, statusMsg) {
                    btn.textContent = btnLabel;
                    if (statusEl) {
                        statusEl.textContent = statusMsg;
                    }
                    if (btn._copyResetTimer) {
                        globalThis.clearTimeout(btn._copyResetTimer);
                    }
                    btn._copyResetTimer = globalThis.setTimeout(function () {
                        btn.textContent = "Copy";
                        if (statusEl) {
                            statusEl.textContent = "";
                        }
                        btn._copyResetTimer = null;
                    }, 2000);
                };
                if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
                    navigator.clipboard.writeText(text).then(
                        function () {
                            announce("Copied!", "Install commands copied to clipboard.");
                        },
                        function () {
                            announce("Copy failed", "Clipboard unavailable; select and copy manually.");
                        }
                    );
                } else {
                    announce("Copy failed", "Clipboard unavailable; select and copy manually.");
                }
            });
        });
    }

    function initAccessibleCodeBlocks() {
        initHeroCopyButtons();
        if (globalThis.__imednetCodeBlocksInitialized) {
            checkCodeBlocks();
            return;
        }
        globalThis.__imednetCodeBlocksInitialized = true;
        globalThis.imednetCheckCodeBlocks = checkCodeBlocks;
        globalThis.imednetScheduleCheckCodeBlocks = scheduleCheckCodeBlocks;
        globalThis.__imednetScheduleCheckCodeBlocks = scheduleCheckCodeBlocks;

        checkCodeBlocks();
        if (typeof globalThis.addEventListener === "function") {
            globalThis.addEventListener("resize", scheduleCheckCodeBlocks);
            globalThis.addEventListener("load", scheduleCheckCodeBlocks);
        }

        if (typeof MutationObserver !== "undefined") {
            const observer = new MutationObserver(function () {
                scheduleCheckCodeBlocks();
            });
            const target = document.body || document.documentElement;
            if (target) {
                observer.observe(target, {
                    attributes: true,
                    attributeFilter: ["hidden", "class"],
                    subtree: true
                });
            }

            const mermaidObserver = new MutationObserver(function () {
                scheduleCheckCodeBlocks();
            });
            document.querySelectorAll(".mermaid").forEach(function (diagram) {
                mermaidObserver.observe(diagram, {
                    childList: true,
                    subtree: true
                });
            });
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initAccessibleCodeBlocks);
    } else {
        initAccessibleCodeBlocks();
    }
})();
