"""Sphinx AccessibleHTML5Translator ARIA and link-label tests."""

from pathlib import Path

import pytest


@pytest.mark.unit
def test_accessible_html5_translator_toctree_caption_aria_levels(tmp_path: Path) -> None:
    """Verify _AccessibleHTML5Translator emits contextual aria-level on toctree captions (WCAG 4.1.2, 1.3.1, ARIA12, G141)."""
    pytest.importorskip("sphinx")
    from docs import conf as docs_conf
    from docutils import nodes
    from docutils.utils import new_document
    from furo.navigation import get_navigation_tree
    from sphinx import addnodes
    from sphinx.application import Sphinx
    from sphinx.util.docutils import docutils_namespace

    # 1. Verify setup(app) registers _AccessibleHTML5Translator for both html and dirhtml
    class _TranslatorAppStub:
        def __init__(self) -> None:
            self.translators: dict[str, object] = {}
            self.nodes: dict[object, dict[str, object]] = {}

        def set_translator(self, name: str, translator_class: object, **_kwargs: object) -> None:
            self.translators[name] = translator_class

        def add_node(self, node: object, **kwargs: object) -> None:
            self.nodes[node] = kwargs

        def add_autodocumenter(self, *_args: object, **_kwargs: object) -> None:
            pass

        def connect(self, *_args: object, **_kwargs: object) -> None:
            pass

    stub_app = _TranslatorAppStub()
    docs_conf.setup(stub_app)
    assert stub_app.translators["html"] is docs_conf._AccessibleHTML5Translator
    assert stub_app.translators["dirhtml"] is docs_conf._AccessibleHTML5Translator
    assert stub_app.nodes[nodes.rubric]["override"] is True
    assert stub_app.nodes[nodes.rubric]["html"] == (
        docs_conf._AccessibleHTML5Translator.visit_rubric,
        docs_conf._AccessibleHTML5Translator.depart_rubric,
    )

    # 2. Spin up minimal Sphinx html and dirhtml apps wired with docs/conf.py translator
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "conf.py").write_text(
        'project = "test"\nhtml_theme = "furo"\nmaster_doc = "index"\n',
        encoding="utf-8",
    )
    (src_dir / "index.rst").write_text("Root\n====\n", encoding="utf-8")

    def _make_toctree_caption(text: str) -> addnodes.compact_paragraph:
        cp = addnodes.compact_paragraph(toctree=True)
        cp += nodes.title("", text)
        return cp

    with docutils_namespace():
        dirhtml_app = Sphinx(
            srcdir=str(src_dir),
            confdir=str(src_dir),
            outdir=str(tmp_path / "out_dirhtml"),
            doctreedir=str(tmp_path / "doctrees_dirhtml"),
            buildername="dirhtml",
        )
        dirhtml_app.set_translator("dirhtml", docs_conf._AccessibleHTML5Translator)
        assert dirhtml_app.builder.get_translator_class() is docs_conf._AccessibleHTML5Translator
        dirhtml_partial = dirhtml_app.builder.render_partial(_make_toctree_caption("Reference:"))[
            "fragment"
        ]
        assert 'aria-level="2"' in dirhtml_partial

    with docutils_namespace():
        app = Sphinx(
            srcdir=str(src_dir),
            confdir=str(src_dir),
            outdir=str(tmp_path / "out_html"),
            doctreedir=str(tmp_path / "doctrees_html"),
            buildername="html",
        )
        app.set_translator("html", docs_conf._AccessibleHTML5Translator)
        assert app.builder.get_translator_class() is docs_conf._AccessibleHTML5Translator

        # 3. Partial sidebar rendering (section_level == 0 -> aria-level="2") + Furo sidebar tree
        sidebar_partial = app.builder.render_partial(_make_toctree_caption("Tutorials:"))[
            "fragment"
        ]
        assert (
            '<p aria-level="2" class="caption" role="heading"><span class="caption-text">Tutorials:</span></p>'
            in sidebar_partial
        )
        furo_sidebar_html = get_navigation_tree(sidebar_partial)
        assert 'role="heading"' in furo_sidebar_html
        assert 'aria-level="2"' in furo_sidebar_html

        # 4. Full document hierarchy: h1 section -> 2, h2 section -> 3, deep sections -> clamped to 6,
        #    plus topic/admonition and table captions delegated cleanly to super().visit_title
        app.builder.prepare_writing({"index"})
        app.builder.current_docname = "index"
        app.builder.secnumbers = {"#h2-sec": (1, 1)}
        app.builder.fignumbers = {"table": {"tbl-1": (1, 1)}}

        doc = new_document("index", app.builder.docsettings)

        sec_h1 = nodes.section(ids=["h1-sec"])
        sec_h1 += nodes.title("", "Contributing")
        sec_h1 += _make_toctree_caption("Contributor Guides")

        sec_h2 = nodes.section(ids=["h2-sec"])
        sec_h2 += nodes.title("", "Documentation Overview")
        sec_h2 += _make_toctree_caption("How-to Guides:")

        # Nest down to depth 7 (section_level 7 + initial_header_level 1 = 8 -> clamped to 6)
        parent_sec = sec_h2
        for depth in range(3, 8):
            nested = nodes.section(ids=[f"sec-{depth}"])
            nested += nodes.title("", f"Heading {depth}")
            if depth in (5, 6, 7):
                nested += _make_toctree_caption(f"Deep Caption {depth}")
            parent_sec += nested
            parent_sec = nested

        # Non-toctree topic title must not get role="heading" or aria-level
        topic_node = nodes.topic()
        topic_node += nodes.title("", "Topic Summary")
        sec_h1 += topic_node

        # Table with title must preserve caption-text wrapper and fignumber without aria-level
        table = nodes.table(ids=["tbl-1"])
        table += nodes.title("", "API Stability Matrix")
        tgroup = nodes.tgroup(cols=1)
        tgroup += nodes.colspec(colwidth=1)
        tbody = nodes.tbody()
        row = nodes.row()
        entry = nodes.entry()
        entry += nodes.paragraph(text="Stable")
        row += entry
        tbody += row
        tgroup += tbody
        table += tgroup
        sec_h1 += table

        sec_h1 += sec_h2
        doc += sec_h1

        translator = docs_conf._AccessibleHTML5Translator(doc, app.builder)
        doc.walkabout(translator)
        rendered = "".join(translator.body)

    assert (
        '<p aria-level="2" class="caption" role="heading"><span class="caption-text">Contributor Guides</span></p>'
        in rendered
    )
    assert (
        '<p aria-level="3" class="caption" role="heading"><span class="caption-text">How-to Guides:</span></p>'
        in rendered
    )
    for depth in (5, 6, 7):
        assert (
            f'<p aria-level="6" class="caption" role="heading"><span class="caption-text">Deep Caption {depth}</span></p>'
            in rendered
        )

    assert '<p class="topic-title">Topic Summary</p>' in rendered
    # Section numbering and figure numbering stay intact without duplication
    assert rendered.count('<span class="section-number">1.1. </span>') == 1
    assert rendered.count('<span class="caption-number">Table 1.1 </span>') == 1
    assert (
        '<caption><span class="caption-number">Table 1.1 </span><span class="caption-text">API Stability Matrix</span>'
        in rendered
    )
    assert (
        "<caption>" in rendered
        and "aria-level" not in rendered.split("<caption>", 1)[1].split("</caption>", 1)[0]
    )


@pytest.mark.unit
def test_accessible_translator_link_labels_and_viewcode_backlinks(tmp_path: Path) -> None:
    """Verify target-specific aria-labels on a.headerlink, [source], and [docs] links."""
    pytest.importorskip("sphinx")
    from docs import conf as docs_conf
    from docutils import nodes
    from docutils.utils import new_document
    from sphinx import addnodes
    from sphinx.application import Sphinx
    from sphinx.util.docutils import docutils_namespace

    srcdir = tmp_path / "src_links"
    srcdir.mkdir()
    (srcdir / "conf.py").write_text(
        'project = "test"\nextensions = []\nhtml_theme = "furo"\nmaster_doc = "index"\nhtml_permalinks = True\n',
        encoding="utf-8",
    )
    (srcdir / "index.rst").write_text("Title\n=====\n", encoding="utf-8")

    with docutils_namespace():
        app = Sphinx(
            srcdir=str(srcdir),
            confdir=str(srcdir),
            outdir=str(tmp_path / "out_links"),
            doctreedir=str(tmp_path / "doctrees_links"),
            buildername="html",
        )
        app.set_translator("html", docs_conf._AccessibleHTML5Translator)
        app.builder.prepare_writing({"index"})
        app.builder.current_docname = "index"
        app.builder.secnumbers = {}
        app.builder.fignumbers = {}
        app.builder.add_permalinks = True
        doc = new_document("index", app.builder.docsettings)

        # 1. Top-level section + TOC-backlinked section + duplicate child sections
        sec_root = nodes.section(ids=["cli-reference"])
        sec_root += nodes.title("", "CLI Reference")

        sec_toc = nodes.section(ids=["overview-sec"])
        toc_title = nodes.title("", "Overview", refid="toc-entry-1")
        sec_toc += toc_title
        sec_root += sec_toc

        for sub_slug, sub_name in (("extract", "extract-records"), ("validate", "validate-study")):
            cmd_sec = nodes.section(ids=[f"cmd-{sub_slug}"])
            cmd_sec += nodes.title("", sub_name)
            dup_sec = nodes.section(ids=[f"pos-args-{sub_slug}"])
            dup_sec += nodes.title("", "Positional Arguments")
            cmd_sec += dup_sec
            sec_root += cmd_sec

        # 2. API desc_signature with dt[id] + viewcode [source] link, and :noindex: desc_signature
        desc = addnodes.desc(domain="py", objtype="class")
        sig = addnodes.desc_signature(
            module="imednet.auth.api_key",
            fullname="ApiKeyAuth",
            ids=["imednet.auth.api_key.ApiKeyAuth"],
        )
        sig += addnodes.desc_name("ApiKeyAuth", "ApiKeyAuth")
        src_ref = nodes.reference(
            "", "", internal=True, refuri="../../_modules/imednet/auth/api_key.html#ApiKeyAuth"
        )
        src_span = nodes.inline("", "[source]", classes=["viewcode-link"])
        src_ref += src_span
        sig += src_ref
        desc += sig
        desc += addnodes.desc_content()
        sec_root += desc

        noindex_desc = addnodes.desc(domain="py", objtype="function")
        noindex_sig = addnodes.desc_signature(
            module="imednet.validation.cache",
            fullname="validate_record_data",
        )
        noindex_sig += addnodes.desc_name("validate_record_data", "validate_record_data")
        noindex_ref = nodes.reference(
            "",
            "",
            internal=True,
            refuri="../_modules/imednet/validation/cache.html#validate_record_data",
        )
        noindex_ref += nodes.inline("", "[source]", classes=["viewcode-link"])
        noindex_sig += noindex_ref
        noindex_desc += noindex_sig
        noindex_desc += addnodes.desc_content()
        sec_root += noindex_desc

        # Standalone fallback viewcode link outside desc_signature + regular text link
        standalone_p = nodes.paragraph()
        standalone_src = nodes.reference(
            "",
            "",
            internal=True,
            refuri="_modules/imednet/sdk.html#ImednetSDK",
        )
        standalone_src += nodes.inline("", "[source]", classes=["viewcode-link"])
        normal_link = nodes.reference("", "Standard Guide Link", internal=True, refuri="guide.html")
        standalone_p += standalone_src
        standalone_p += normal_link
        sec_root += standalone_p

        # 3. Captioned table, figure, and code-block container with ids
        table = nodes.table(ids=["stability-table"])
        table += nodes.title("", "Stability Matrix")
        tgroup = nodes.tgroup(cols=1)
        tgroup += nodes.colspec(colwidth=1)
        tbody = nodes.tbody()
        row = nodes.row()
        entry = nodes.entry()
        entry += nodes.paragraph(text="Cell")
        row += entry
        tbody += row
        tgroup += tbody
        table += tgroup
        sec_root += table

        fig = nodes.figure(ids=["arch-fig"])
        fig += nodes.caption("", "Architecture Diagram")
        sec_root += fig

        code_wrap = nodes.container(ids=["sample-code"], classes=["literal-block-wrapper"])
        code_wrap += nodes.caption("", "example.py")
        sec_root += code_wrap

        doc += sec_root

        translator = docs_conf._AccessibleHTML5Translator(doc, app.builder)
        doc.walkabout(translator)
        # Exercise explicit caption permalink helper calls for figure & code-block wrappers
        translator.add_permalink_ref(fig, "Permalink to this image")
        translator.add_permalink_ref(code_wrap, "Permalink to this code")
        rendered = "".join(translator.body)

    # Heading, TOC-backlinked heading, and disambiguated duplicate headings
    assert (
        'href="#cli-reference" title="Link to this heading" aria-label="Permalink to CLI Reference"'
        in rendered
    )
    assert (
        'href="#overview-sec" title="Permalink to this heading" aria-label="Permalink to Overview"'
        in rendered
    )
    assert (
        'href="#pos-args-extract" title="Link to this heading" '
        'aria-label="Permalink to extract-records — Positional Arguments"'
    ) in rendered
    assert (
        'href="#pos-args-validate" title="Link to this heading" '
        'aria-label="Permalink to validate-study — Positional Arguments"'
    ) in rendered

    # API definition permalink + [source] links (both indexed and :noindex: + standalone fallback)
    assert (
        'href="#imednet.auth.api_key.ApiKeyAuth" title="Link to this definition" '
        'aria-label="Permalink to imednet.auth.api_key.ApiKeyAuth"'
    ) in rendered
    assert 'aria-label="[source] for imednet.auth.api_key.ApiKeyAuth"' in rendered
    assert 'aria-label="[source] for imednet.validation.cache.validate_record_data"' in rendered
    assert 'aria-label="[source] for imednet.sdk.ImednetSDK"' in rendered
    assert rendered.count("viewcode-source-link") == 3
    assert (
        'aria-label="[source]' not in rendered.split("Standard Guide Link")[0].rsplit("<a ", 1)[-1]
    )

    # Captions (table, figure, code-block)
    assert (
        'href="#stability-table" title="Link to this table" aria-label="Permalink to Stability Matrix"'
        in rendered
    )
    assert (
        'href="#arch-fig" title="Permalink to this image" aria-label="Permalink to Architecture Diagram"'
        in rendered
    )
    assert (
        'href="#sample-code" title="Permalink to this code" aria-label="Permalink to example.py"'
        in rendered
    )

    # 4. _label_viewcode_backlinks hook on _modules/ pages vs non-module pages
    mod_ctx = {
        "body": (
            '<div class="viewcode-block" id="ApiKeyAuth">\n'
            '<a class="viewcode-back" href="../../../../reference/api/imednet.auth.html#imednet.auth.api_key.ApiKeyAuth">[docs]</a>'
            "</div>\n"
            '<div class="viewcode-block" id="ApiKeyAuth.apply">'
            '<a class="viewcode-back" href="../../../../reference/api/imednet.auth.html">[docs]</a>'
            "</div>\n"
            '<a class="viewcode-back" href="#existing" aria-label="[docs] for custom.Symbol">[docs]</a>'
        )
    }
    docs_conf._label_viewcode_backlinks(
        None, "_modules/imednet/auth/api_key", "page.html", mod_ctx, None
    )
    assert 'aria-label="[docs] for imednet.auth.api_key.ApiKeyAuth"' in mod_ctx["body"]
    assert 'aria-label="[docs] for imednet.auth.api_key.ApiKeyAuth.apply"' in mod_ctx["body"]
    assert mod_ctx["body"].count('aria-label="[docs] for custom.Symbol"') == 1

    untouched_ctx = {"body": '<a class="viewcode-back" href="foo.html">[docs]</a>'}
    docs_conf._label_viewcode_backlinks(None, "index", "page.html", untouched_ctx, None)
    docs_conf._label_viewcode_backlinks(None, "_modules/index", "page.html", untouched_ctx, None)
    assert "aria-label=" not in untouched_ctx["body"]


@pytest.mark.unit
def test_accessible_html5_translator_card_rubric_aria_levels(tmp_path: Path) -> None:
    """Verify _AccessibleHTML5Translator emits contextual aria-level only on card-title rubrics."""
    pytest.importorskip("sphinx")
    from docs import conf as docs_conf
    from docutils import nodes
    from docutils.utils import new_document
    from sphinx.application import Sphinx
    from sphinx.util.docutils import docutils_namespace

    src_dir = tmp_path / "src_rubric"
    src_dir.mkdir()
    (src_dir / "conf.py").write_text(
        'project = "test"\nextensions = ["myst_parser"]\nhtml_theme = "furo"\nmaster_doc = "index"\n',
        encoding="utf-8",
    )
    (src_dir / "index.rst").write_text("Root\n====\n", encoding="utf-8")

    with docutils_namespace():
        app = Sphinx(
            srcdir=str(src_dir),
            confdir=str(src_dir),
            outdir=str(tmp_path / "out_rubric"),
            doctreedir=str(tmp_path / "doctrees_rubric"),
            buildername="html",
        )
        app.set_translator("html", docs_conf._AccessibleHTML5Translator)
        app.add_node(
            nodes.rubric,
            override=True,
            html=(
                docs_conf._AccessibleHTML5Translator.visit_rubric,
                docs_conf._AccessibleHTML5Translator.depart_rubric,
            ),
        )

        # Standalone fragment (section_level == 0) clamps to aria-level="2"
        standalone_partial = app.builder.render_partial(
            nodes.rubric("", "Standalone Card", classes=["role-card-title"])
        )["fragment"]
        assert (
            '<p aria-level="2" class="role-card-title rubric" role="heading">Standalone Card</p>'
            in standalone_partial
        )

        app.builder.prepare_writing({"index"})
        app.builder.current_docname = "index"
        app.builder.secnumbers = {}
        app.builder.fignumbers = {}
        doc = new_document("index", app.builder.docsettings)

        sec_h1 = nodes.section(ids=["h1-sec"])
        sec_h1 += nodes.title("", "Welcome")

        sec_h2 = nodes.section(ids=["h2-sec"])
        sec_h2 += nodes.title("", "Role-Based Pathways")
        sec_h2 += nodes.rubric("", "Integration Engineers", classes=["role-card-title"])
        sec_h2 += nodes.rubric("", "Tutorials", classes=["diataxis-card-title"])
        sec_h2 += nodes.rubric("", "Plain Rubric Note")
        sec_h2 += nodes.rubric("", "MyST Leveled Rubric", level=4)

        # Nest down to depth 7 (section_level 7 + initial_header_level 1 = 8 -> clamped to 6)
        parent_sec = sec_h2
        for depth in range(3, 8):
            nested = nodes.section(ids=[f"sec-{depth}"])
            nested += nodes.title("", f"Heading {depth}")
            if depth in (5, 6, 7):
                nested += nodes.rubric("", f"Deep Card {depth}", classes=["role-card-title"])
            parent_sec += nested
            parent_sec = nested

        sec_h1 += sec_h2
        doc += sec_h1

        translator = docs_conf._AccessibleHTML5Translator(doc, app.builder)
        doc.walkabout(translator)
        rendered = "".join(translator.body)

    assert (
        '<p aria-level="3" class="role-card-title rubric" role="heading">Integration Engineers</p>'
        in rendered
    )
    assert (
        '<p aria-level="3" class="diataxis-card-title rubric" role="heading">Tutorials</p>'
        in rendered
    )
    assert '<p class="rubric">Plain Rubric Note</p>' in rendered
    assert '<h4 class="rubric">MyST Leveled Rubric</h4>' in rendered
    for depth in (5, 6, 7):
        assert (
            f'<p aria-level="6" class="role-card-title rubric" role="heading">Deep Card {depth}</p>'
            in rendered
        )
