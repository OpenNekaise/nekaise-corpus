"""scripts/jats_text.py: a JATS article as text — nothing readable lost, one formula
representation, table spans kept, and no entity / DTD / network access while parsing."""
import pytest

import jats_text

MML = 'xmlns:mml="http://www.w3.org/1998/Math/MathML"'
XLINK = 'xmlns:xlink="http://www.w3.org/1999/xlink"'


def article(body="", front="", back="", extra="", attrs=""):
    return (f'<?xml version="1.0" encoding="UTF-8"?><article {MML} {XLINK} {attrs}>'
            f"<front><journal-meta><journal-title-group><journal-title>Building Journal"
            f"</journal-title></journal-title-group></journal-meta><article-meta>"
            f'<article-id pub-id-type="doi">10.1234/bj.1</article-id>'
            f"<title-group><article-title>Heat pump control in <italic>office</italic> buildings"
            f"</article-title></title-group>{front}"
            f"<pub-date><year>2024</year></pub-date></article-meta></front>"
            f"<body>{body}</body><back>{back}</back>{extra}</article>").encode()


def text(*args, **kwargs):
    return jats_text.jats_to_text(article(*args, **kwargs))


def test_front_matter_title_authors_journal_abstract_keywords_and_rights():
    out = text(front=(
        "<contrib-group><contrib contrib-type=\"author\"><name><surname>Berg</surname>"
        "<given-names>Anna</given-names></name><email>anna@example.org</email>"
        "<xref ref-type=\"aff\" rid=\"a1\">1</xref></contrib>"
        "<contrib contrib-type=\"author\"><collab>The HVAC Group</collab></contrib>"
        "<aff id=\"a1\">Some University, Street 1</aff></contrib-group>"
        "<author-notes><corresp>Correspondence: anna@example.org</corresp></author-notes>"
        "<permissions><copyright-statement>© 2024 The Authors</copyright-statement>"
        "<license><ali:license_ref xmlns:ali=\"http://www.niso.org/schemas/ali/1.0/\">"
        "https://creativecommons.org/licenses/by/4.0/</ali:license_ref>"
        "<license-p>Open access under the CC BY license "
        "(http://creativecommons.org/licenses/by/4.0/).</license-p></license></permissions>"
        "<abstract><p>We study control.</p></abstract>"
        "<trans-abstract xml:lang=\"de\"><p>Wir untersuchen Regelung.</p></trans-abstract>"
        "<kwd-group><kwd>heat pump</kwd><kwd>MPC</kwd></kwd-group>"))
    lines = out.split("\n\n")
    assert lines[0] == "# Heat pump control in office buildings"
    assert lines[1] == "Anna Berg, The HVAC Group"
    assert lines[2] == "Building Journal. 2024. doi:10.1234/bj.1"
    assert "## Abstract\n\nWe study control." in out
    assert "## Abstract [de]\n\nWir untersuchen Regelung." in out
    assert "Keywords: heat pump; MPC" in out
    # the rights statement stays, the licence URL is stated once, contact details are not text
    assert "© 2024 The Authors. Open access under the CC BY license" in out
    assert out.count("creativecommons.org/licenses/by/4.0") == 1
    assert "example.org" not in out and "Some University" not in out


def test_sections_nest_and_labels_join_titles():
    out = text(body=(
        "<sec><label>1.</label><title>Introduction</title><p>First.</p>"
        "<sec><label>1.1</label><title>Scope</title><p>Second.</p>"
        "<sec><title>Detail</title><p>Third.</p></sec></sec></sec>"
        "<sec><title>Method</title><p>Fourth <xref ref-type=\"bibr\">[3]</xref>.</p></sec>"))
    assert "## 1. Introduction\n\nFirst.\n\n### 1.1 Scope\n\nSecond.\n\n#### Detail\n\nThird." in out
    assert "## Method\n\nFourth [3]." in out


def test_inline_scripts_links_and_whitespace():
    out = text(body=(
        "<sec><title>T</title><p>Area 12 m<sup>2</sup>, CO<sub>2</sub> at 10<sup>−3</sup>\n"
        "   kg, see <ext-link xlink:href=\"https://example.org/x\">the site</ext-link> and "
        "<ext-link xlink:href=\"https://example.org/bare\"/>.</p></sec>"))
    assert "Area 12 m^2, CO_2 at 10^−3 kg, see the site and https://example.org/bare." in out


def test_lists_ordered_bulleted_labelled_and_nested():
    out = text(body=(
        "<sec><title>T</title><list list-type=\"order\"><list-item><p>one</p></list-item>"
        "<list-item><p>two</p><list list-type=\"bullet\"><list-item><p>inner</p></list-item>"
        "</list></list-item></list>"
        "<list list-type=\"simple\"><list-item><label>(a)</label><p>alpha</p></list-item>"
        "</list></sec>"))
    assert "1. one\n2. two\n  - inner" in out
    assert "(a) alpha" in out


def test_table_header_rule_spans_caption_and_footnotes():
    out = text(body=(
        "<sec><title>T</title><table-wrap><label>Table 1</label><caption><p>U-values of walls."
        "</p></caption><table><thead><tr><th rowspan=\"2\">Wall</th><th colspan=\"2\">U "
        "(W/m<sup>2</sup>K)</th></tr><tr><th>before</th><th>after</th></tr></thead><tbody>"
        "<tr><td rowspan=\"2\">Brick</td><td>1.8</td><td>0.3</td></tr>"
        "<tr><td>1.6 | est.</td><td>0.2</td></tr></tbody></table>"
        "<table-wrap-foot><fn><label>a</label><p>Measured in situ.</p></fn></table-wrap-foot>"
        "</table-wrap></sec>"))
    assert "Table 1. U-values of walls." in out
    assert ("Wall | U (W/m^2K) | U (W/m^2K)\n"
            "Wall | before | after\n"
            "--- | --- | ---\n"
            "Brick | 1.8 | 0.3\n"
            "Brick | 1.6 \\| est. | 0.2") in out
    assert "a Measured in situ." in out


def test_table_without_thead_rules_after_a_th_row_only():
    with_th = text(body="<sec><title>T</title><table-wrap><table><tbody><tr><th>a</th>"
                        "<th>b</th></tr><tr><td>1</td><td>2</td></tr></tbody></table>"
                        "</table-wrap></sec>")
    assert "a | b\n--- | ---\n1 | 2" in with_th
    plain = text(body="<sec><title>T</title><table-wrap><table><tbody><tr><td>a</td>"
                      "<td>b</td></tr><tr><td>1</td><td>2</td></tr></tbody></table>"
                      "</table-wrap></sec>")
    assert "a | b\n1 | 2" in plain and "---" not in plain


def test_formula_prefers_tex_and_never_repeats_alternatives():
    out = text(body=(
        "<sec><title>T</title><p>Inline <inline-formula><alternatives>"
        "<tex-math>\\documentclass{article}\\begin{document}$$Q = m c_p \\Delta T$$"
        "\\end{document}</tex-math><mml:math><mml:mi>Q</mml:mi><mml:mo>=</mml:mo>"
        "<mml:mi>WRONG</mml:mi></mml:math></alternatives></inline-formula> here.</p>"
        "<disp-formula><label>(2)</label><mml:math><mml:mrow><mml:mi>q</mml:mi><mml:mo>=</mml:mo>"
        "<mml:mfrac><mml:mrow><mml:msub><mml:mi>T</mml:mi><mml:mi>i</mml:mi></mml:msub>"
        "<mml:mo>−</mml:mo><mml:msub><mml:mi>T</mml:mi><mml:mi>o</mml:mi></mml:msub></mml:mrow>"
        "<mml:mi>R</mml:mi></mml:mfrac></mml:mrow></mml:math></disp-formula></sec>"))
    assert "Inline $Q = m c_p \\Delta T$ here." in out
    assert "WRONG" not in out
    assert "q = (T_i − T_o)/R (2)" in out


def test_mathml_scripts_roots_sums_fences_and_matrices():
    def math(inner):
        return text(body=f"<sec><title>T</title><disp-formula><mml:math>{inner}</mml:math>"
                         "</disp-formula></sec>").split("\n\n")[-1]

    assert math("<mml:msup><mml:mi>x</mml:mi><mml:mn>2</mml:mn></mml:msup>") == "x^2"
    assert math("<mml:msup><mml:mi>x</mml:mi><mml:mrow><mml:mi>n</mml:mi><mml:mo>+</mml:mo>"
                "<mml:mn>1</mml:mn></mml:mrow></mml:msup>") == "x^{n + 1}"
    assert math("<mml:msqrt><mml:mi>a</mml:mi><mml:mo>+</mml:mo><mml:mi>b</mml:mi></mml:msqrt>"
                ) == "sqrt(a + b)"
    assert math("<mml:munderover><mml:mo>∑</mml:mo><mml:mrow><mml:mi>i</mml:mi><mml:mo>=</mml:mo>"
                "<mml:mn>1</mml:mn></mml:mrow><mml:mi>N</mml:mi></mml:munderover><mml:msub>"
                "<mml:mi>E</mml:mi><mml:mi>i</mml:mi></mml:msub>") == "∑_{i = 1}^N E_i"
    assert math('<mml:mfenced separators="" open="[" close="]"><mml:mi>a</mml:mi><mml:mo>+'
                "</mml:mo><mml:mi>b</mml:mi></mml:mfenced>") == "[a + b]"
    assert math("<mml:mfenced><mml:mi>a</mml:mi><mml:mi>b</mml:mi></mml:mfenced>") == "(a, b)"
    assert math("<mml:mover><mml:mi>x</mml:mi><mml:mo>¯</mml:mo></mml:mover>") == "bar(x)"
    assert math("<mml:mtable><mml:mtr><mml:mtd><mml:mn>1</mml:mn></mml:mtd><mml:mtd><mml:mn>2"
                "</mml:mn></mml:mtd></mml:mtr><mml:mtr><mml:mtd><mml:mn>3</mml:mn></mml:mtd>"
                "<mml:mtd><mml:mn>4</mml:mn></mml:mtd></mml:mtr></mml:mtable>") == "[1 2; 3 4]"
    assert math("<mml:semantics><mml:mi>y</mml:mi><mml:annotation encoding=\"TeX\">IGNORED"
                "</mml:annotation></mml:semantics>") == "y"


def test_figures_boxed_text_quotes_and_floats_group():
    out = text(body=(
        "<sec><title>T</title><fig><label>Fig. 1</label><caption><title>Plant layout</title>"
        "<p>Two chillers.</p></caption><alt-text>Fig. 1</alt-text>"
        "<graphic xlink:href=\"g1.jpg\"/></fig><disp-quote><p>Quoted.</p></disp-quote>"
        "<boxed-text><title>Box</title><p>Inside.</p></boxed-text></sec>"),
        extra="<floats-group><fig><label>Figure 9.</label><caption><p>Late float.</p>"
              "</caption></fig></floats-group>")
    assert "Fig. 1. Plant layout. Two chillers." in out
    assert "> Quoted." in out
    assert "### Box\n\nInside." in out
    assert "Figure 9. Late float." in out
    assert "g1.jpg" not in out


def test_back_matter_references_acknowledgments_appendix_and_notes_are_kept():
    out = text(back=(
        "<ack><p>We thank the caretaker.</p></ack>"
        "<app-group><app><title>Appendix A</title><p>Extra data.</p></app></app-group>"
        "<fn-group><fn><p>Author contributions: all.</p></fn></fn-group>"
        "<ref-list><title>References</title>"
        "<ref><label>1.</label><element-citation><person-group><name><surname>Berg</surname>"
        "<given-names>A.</given-names></name><name><surname>Ek</surname><given-names>B."
        "</given-names></name><etal/></person-group><article-title>Chiller staging"
        "</article-title><source>Energy Build.</source><year>2020</year><volume>210</volume>"
        "<issue>3</issue><fpage>10</fpage><lpage>19</lpage>"
        "<pub-id pub-id-type=\"doi\">10.1/x</pub-id></element-citation></ref>"
        "<ref><label>2.</label><mixed-citation>ASHRAE. <italic>Handbook</italic>, 2021."
        "</mixed-citation></ref></ref-list>"))
    assert "## Acknowledgments\n\nWe thank the caretaker." in out
    assert "## Appendix A\n\nExtra data." in out
    assert "Author contributions: all." in out
    assert ("## References\n\n1. Berg A., Ek B., et al. Chiller staging. Energy Build. "
            "2020;210(3):10-19. doi:10.1/x.") in out
    assert "2. ASHRAE. Handbook, 2021." in out


def test_sub_articles_and_wrapped_articles_are_read():
    out = text(extra=("<sub-article><front-stub><title-group><article-title>Reviewer report"
                      "</article-title></title-group></front-stub><body><p>Sound work.</p>"
                      "</body></sub-article>"))
    assert "## Reviewer report" in out and "Sound work." in out
    wrapped = (b"<pmc-articleset>" + article(body="<p>Wrapped body.</p>").split(b"?>", 1)[1]
               + b"</pmc-articleset>")
    assert "Wrapped body." in jats_text.jats_to_text(wrapped)


@pytest.mark.parametrize("payload", [
    b"<html><head><title>Just a moment...</title></head><body>challenge</body></html>",
    b"<!DOCTYPE html><html><body><p>Access denied</p></body></html>",
    b"<?xml version='1.0'?><error>no full text</error>",
    b"<article><front>",          # truncated
    b"", b"%PDF-1.7 not xml",
])
def test_anything_but_a_parseable_article_is_refused(payload):
    with pytest.raises(jats_text.NotJats):
        jats_text.jats_to_text(payload)


def test_a_document_that_declares_an_entity_is_refused(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET")
    xxe = (f'<?xml version="1.0"?><!DOCTYPE article [<!ENTITY x SYSTEM "file://{secret}">]>'
           "<article><front><article-meta><title-group><article-title>T &x; end"
           "</article-title></title-group></article-meta></front><body><p>Body &x; text.</p>"
           "</body></article>").encode()
    with pytest.raises(jats_text.NotJats, match="declares an entity"):
        jats_text.jats_to_text(xxe)
    bomb = ('<?xml version="1.0"?><!DOCTYPE article [<!ENTITY a "aaaaaaaaaa">'
            '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;">'
            ']><article><body><p>x &c; y</p></body></article>').encode()
    with pytest.raises(jats_text.NotJats, match="declares an entity"):
        jats_text.jats_to_text(bomb)
    parameter = (b'<?xml version="1.0"?><!DOCTYPE article [<!ENTITY % p SYSTEM '
                 b'"http://127.0.0.1:9/x.dtd"> %p;]><article><body><p>x</p></body></article>')
    with pytest.raises(jats_text.NotJats):
        jats_text.jats_to_text(parameter)


def test_an_external_dtd_is_never_loaded_and_its_entities_read_as_characters():
    remote = ('<?xml version="1.0"?><!DOCTYPE article PUBLIC "-//NLM//DTD JATS v1.2//EN" '
              '"http://127.0.0.1:9/jats.dtd"><article><body><p>No&nbsp;network, 20&deg;C '
              "&ndash; fine &nosuchname;here.</p></body></article>").encode()
    assert "No network, 20°C – fine here." in jats_text.jats_to_text(remote)


def test_an_undeclared_entity_without_a_doctype_is_not_well_formed():
    with pytest.raises(jats_text.NotJats, match="not well-formed"):
        jats_text.jats_to_text(b"<article><body><p>a &nbsp; b</p></body></article>")


def test_namespaced_and_default_namespace_articles_read_the_same():
    plain = text(body="<sec><title>T</title><p>Same body.</p></sec>")
    spaced = jats_text.jats_to_text(
        article(body="<sec><title>T</title><p>Same body.</p></sec>").replace(
            b"<article ", b'<article xmlns="https://jats.nlm.nih.gov/ns/archiving/1.3/" '))
    assert spaced == plain


def test_payload_size_is_bounded(monkeypatch):
    monkeypatch.setattr(jats_text, "MAX_BYTES", 64)
    with pytest.raises(jats_text.NotJats, match="exceeds"):
        jats_text.jats_to_text(article(body="<p>" + "x" * 200 + "</p>"))


def test_looks_like_jats_reads_only_the_head():
    assert jats_text.looks_like_jats(article())
    assert jats_text.looks_like_jats(b'\xef\xbb\xbf  <!DOCTYPE article PUBLIC "-//NLM//DTD JATS '
                                     b'v1.2//EN" "JATS.dtd">\n<article article-type="x">')
    assert jats_text.looks_like_jats(b"<pmc-articleset><article>")
    assert not jats_text.looks_like_jats(b"<html><body>Just a moment...</body></html>")
    assert not jats_text.looks_like_jats(b"<?xml version='1.0'?><error/>")
    assert not jats_text.looks_like_jats(b"%PDF-1.4")


def test_output_has_no_markup_or_control_characters():
    out = text(body="<sec><title>T</title><p>a<break/>b &amp; c &lt;d&gt;</p>"
                    "<preformat>x = 1\n  y = 2</preformat></sec>")
    assert "a b & c <d>" in out
    assert "x = 1\n  y = 2" in out
    assert not any(ord(ch) < 32 and ch not in "\n" for ch in out)


# ------------------------------------------------------------------ review round 1 (Codex)
def _math(inner):
    return text(body=f"<sec><title>T</title><disp-formula><mml:math>{inner}</mml:math>"
                     "</disp-formula></sec>").split("\n\n")[-1]


SUM = ("<mml:mrow><mml:mi>a</mml:mi><mml:mo>+</mml:mo><mml:mi>b</mml:mi></mml:mrow>")
X_I = "<mml:msub><mml:mi>x</mml:mi><mml:mi>i</mml:mi></mml:msub>"


def test_a_script_binds_to_its_whole_base():
    """Review regression: (a + b)^2 must not read as a + b^2."""
    assert _math(f"<mml:msup>{SUM}<mml:mn>2</mml:mn></mml:msup>") == "(a + b)^2"
    assert _math(f"<mml:msub>{SUM}<mml:mi>k</mml:mi></mml:msub>") == "(a + b)_k"
    assert _math(f"<mml:msubsup>{SUM}<mml:mi>k</mml:mi><mml:mn>2</mml:mn></mml:msubsup>"
                 ) == "(a + b)_k^2"
    # an already scripted base is one unit too
    assert _math(f"<mml:msup>{X_I}<mml:mn>2</mml:mn></mml:msup>") == "{x_i}^2"
    assert _math(f"<mml:msub><mml:msup><mml:mi>x</mml:mi><mml:mn>2</mml:mn></mml:msup>"
                 "<mml:mi>i</mml:mi></mml:msub>") == "{x^2}_i"
    # a bracketed group and a plain symbol need nothing more
    assert _math('<mml:msup><mml:mfenced open="[" close="]" separators="">' + SUM
                 + "</mml:mfenced><mml:mo>⊤</mml:mo></mml:msup>") == "[a + b]^⊤"
    assert _math("<mml:msup><mml:mi>x</mml:mi><mml:mn>2</mml:mn></mml:msup>") == "x^2"
    # (a)(b) is two groups, not one: the script must not look as if it applied to (b) only
    assert _math("<mml:msup><mml:mrow><mml:mfenced><mml:mi>a</mml:mi></mml:mfenced>"
                 "<mml:mfenced><mml:mi>b</mml:mi></mml:mfenced></mml:mrow><mml:mn>2</mml:mn>"
                 "</mml:msup>") == "((a)(b))^2"
    assert _math("<mml:mover>" + SUM + "<mml:mo>*</mml:mo></mml:mover>") == "(a + b)^*"
    assert _math("<mml:munderover><mml:mo>∑</mml:mo><mml:mi>i</mml:mi><mml:mi>N</mml:mi>"
                 "</mml:munderover>" + X_I) == "∑_i^N x_i"


ALI = 'xmlns:ali="http://www.niso.org/schemas/ali/1.0/"'


def _permissions(inner):
    return f"<permissions><copyright-statement>© 2024 A</copyright-statement>{inner}</permissions>"


def test_a_licence_url_that_exists_only_as_a_link_target_stays_in_the_text():
    """Review regression: with raw originals deleted, text/ is the only copy of the evidence."""
    out = text(front=_permissions(
        '<license><license-p>Distributed under a <ext-link ext-link-type="uri" '
        'xlink:href="https://creativecommons.org/licenses/by-nc/4.0/">Creative Commons'
        "</ext-link> licence.</license-p></license>"))
    assert "Creative Commons licence. https://creativecommons.org/licenses/by-nc/4.0/" in out
    nested = text(front=_permissions(
        f"<license><license-p>Open access.<ali:license_ref {ALI}>"
        "https://creativecommons.org/licenses/by/4.0/</ali:license_ref></license-p></license>"))
    assert "https://creativecommons.org/licenses/by/4.0/" in nested
    attribute = text(front=_permissions(
        '<license xlink:href="http://creativecommons.org/licenses/by/3.0/"><license-p>'
        "This is an open access article.</license-p></license>"))
    assert "This is an open access article. http://creativecommons.org/licenses/by/3.0/" in attribute
    # a URL the prose already prints is not repeated (any scheme, with or without the slash)
    printed = text(front=_permissions(
        '<license xlink:href="https://creativecommons.org/licenses/by/4.0/"><license-p>CC BY '
        "(http://creativecommons.org/licenses/by/4.0).</license-p></license>"))
    assert printed.count("creativecommons.org/licenses/by/4.0") == 1


BY4 = "https://creativecommons.org/licenses/by/4.0/"
NCND4 = "https://creativecommons.org/licenses/by-nc-nd/4.0/"
ELSEVIER = "This is an open access article under the CC BY license ({url})."
MDPI = ("Licensee MDPI, Basel, Switzerland. This article is an open access article distributed "
        "under the terms and conditions of the Creative Commons Attribution (CC BY) license "
        "({url}).")
HINDAWI = ("This is an open access article distributed under the Creative Commons Attribution "
           "License, which permits unrestricted use, distribution, and reproduction in any "
           "medium, provided the original work is properly cited.")


def test_rights_statements_read_the_articles_own_permissions_only():
    data = article(
        front=_permissions(
            f'<license xlink:href="{BY4}"><ali:license_ref {ALI}>{BY4}</ali:license_ref>'
            f'<license-p>Licensee MDPI, Basel, Switzerland. This article is distributed under '
            f'<ext-link xlink:href="{BY4}">CC BY</ext-link>.</license-p></license>'
            "<license><license-p>Second element.</license-p></license>"),
        body=('<fig><label>Fig. 1</label><permissions><license xlink:href="https://'
              'creativecommons.org/licenses/by-nc-nd/4.0/"><license-p>Reproduced from X.'
              "</license-p></license></permissions></fig>"),
        extra=('<sub-article><front-stub><permissions><license xlink:href="https://'
               'creativecommons.org/licenses/by-sa/4.0/"/></permissions></front-stub>'
               "</sub-article>"))
    rights = jats_text.rights_statements(data)
    # only the article's own permissions can establish its licence ...
    assert rights["article"] == [
        {"structured": [BY4],
         "sentences": ["Licensee MDPI, Basel, Switzerland.",
                       f"This article is distributed under CC BY ({BY4})."]},
        {"structured": [], "sentences": ["Second element."]}]
    # ... and every other permissions element of rendered content is reported as a component
    assert rights["components"] == [
        {"where": "fig", "copyright": [],
         "statements": [{"structured": ["https://creativecommons.org/licenses/by-nc-nd/4.0/"],
                         "sentences": ["Reproduced from X."]}]},
        {"where": "sub-article", "copyright": [],
         "statements": [{"structured": ["https://creativecommons.org/licenses/by-sa/4.0/"],
                         "sentences": []}]}]
    assert jats_text.rights_statements(article()) == {"article": [], "components": []}
    with pytest.raises(jats_text.NotJats):
        jats_text.rights_statements(b"<html><body>x</body></html>")


def test_component_copyright_lines_are_reported_and_journal_permissions_are_not():
    data = article(
        front=_permissions(f'<license xlink:href="{BY4}"/>'),
        body=("<table-wrap><label>Table 1</label><permissions><copyright-statement>© 2010 "
              "Elsevier. Reproduced with permission.</copyright-statement></permissions>"
              "<table><tbody><tr><td>1</td></tr></tbody></table></table-wrap>"))
    data = data.replace(b"<journal-meta>", b"<journal-meta><permissions><copyright-statement>"
                        b"Journal</copyright-statement></permissions>")
    assert jats_text.rights_statements(data)["components"] == [
        {"where": "table-wrap", "statements": [],
         "copyright": ["© 2010 Elsevier. Reproduced with permission."]}]


def _sentences(prose):
    return jats_text.rights_statements(article(front=_permissions(
        f"<license><license-p>{prose}</license-p></license>")))["article"][0]["sentences"]


@pytest.mark.parametrize("prose, url", [
    (ELSEVIER.format(url=BY4), BY4),
    (ELSEVIER.format(url="http://creativecommons.org/licenses/by/4.0/"), BY4),   # http, same licence
    ("This is an open access article under the CC BY-NC-ND license "
     "(http://creativecommons.org/licenses/by-nc-nd/4.0/).", NCND4),
    (MDPI.format(url=BY4), BY4),
    (HINDAWI, "https://creativecommons.org/licenses/by/3.0/"),
    ("", BY4),                                                    # no paragraph at all
])
def test_reviewed_publisher_sentences_fit_their_licence(prose, url):
    assert jats_text.unreviewed_sentence(_sentences(prose) if prose else [], url) is None


@pytest.mark.parametrize("prose, url", [
    # a reviewed sentence about ANOTHER licence than the machine-readable one
    (ELSEVIER.format(url=BY4), NCND4),
    ("This is an open access article under the CC BY-NC-ND license (" + BY4 + ").", BY4),
    ("This is an open access article under the CC BY license (" + NCND4 + ").", BY4),
    (ELSEVIER.format(url="https://creativecommons.org/licenses/by/3.0/"), BY4),   # other version
    (MDPI.format(url=NCND4), NCND4),              # the MDPI sentence is true for CC BY only
    (HINDAWI, NCND4),
    # review rounds 2-5: every one of these once slipped past a pattern
    (f"This article is not licensed under {BY4}.", BY4),
    ("This article is not licensed under a Creative Commons license. All rights reserved.", BY4),
    (ELSEVIER.format(url=BY4) + " Commercial use is not allowed.", BY4),
    (ELSEVIER.format(url=BY4) + " Derivative works are prohibited.", BY4),
    (ELSEVIER.format(url=BY4) + " The article cannot be reused.", BY4),
    (ELSEVIER.format(url=BY4) + " Permission from the publisher is required for reuse.", BY4),
    ("The CC0 waiver applies to the data, but this article cannot be reused.", BY4),
    (f"This article may be licensed under CC BY ({BY4}) upon payment of a fee.", BY4),
    ("This article is licensed CC BY-NC-ND.", BY4),
    # a reviewed sentence must match in FULL: nothing may ride along inside it
    (ELSEVIER.format(url=BY4)[:-1] + ", for non-commercial use only.", BY4),
    ("Note: " + ELSEVIER.format(url=BY4), BY4),
    (HINDAWI[:-1] + " and is not used commercially.", "https://creativecommons.org/licenses/by/3.0/"),
    # harmless but never reviewed: still not accepted
    ("Open access.", BY4),
    ("This article is published open access.", BY4),
])
def test_any_other_sentence_is_unreviewed_whatever_it_says(prose, url):
    assert jats_text.unreviewed_sentence(_sentences(prose), url) is not None


def test_unreviewed_sentence_names_the_first_one_and_needs_a_cc_url():
    sentences = _sentences(ELSEVIER.format(url=BY4) + " The article cannot be reused.")
    assert jats_text.unreviewed_sentence(sentences, BY4) == "The article cannot be reused."
    assert jats_text.unreviewed_sentence([], "https://example.org/licence") is not None


def test_every_reviewed_sentence_is_a_complete_sentence_pattern():
    """The table is the review record: a pattern that could match a fragment would let unseen
    words ride along. Each one must start with a capital letter and end with a full stop."""
    for kinds, template in jats_text.LICENCE_SENTENCES:
        assert kinds is None or kinds <= set(jats_text._SHORT)
        assert template[0].isupper() and template.endswith((r"\.", r"\.?")), template
        assert ".*" not in template and ".+" not in template, template


# ------------------------------------------------------------------ review round 2 (Codex)
def test_script_base_is_grouped_from_the_structure_not_from_its_spelling():
    """Review regressions: (ab)^2 is not ab^2 and (-2)^2 is not -2^2."""
    product = "<mml:mrow><mml:mi>a</mml:mi><mml:mi>b</mml:mi></mml:mrow>"
    assert _math(f"<mml:msup>{product}<mml:mn>2</mml:mn></mml:msup>") == "(ab)^2"
    assert _math(f"<mml:msub>{product}<mml:mi>k</mml:mi></mml:msub>") == "(ab)_k"
    assert _math("<mml:msup><mml:mn>-2</mml:mn><mml:mn>2</mml:mn></mml:msup>") == "(-2)^2"
    assert _math("<mml:msup><mml:mn>−2</mml:mn><mml:mn>2</mml:mn></mml:msup>") == "(−2)^2"
    assert _math("<mml:msup><mml:mrow><mml:mo>−</mml:mo><mml:mi>x</mml:mi></mml:mrow>"
                 "<mml:mn>2</mml:mn></mml:msup>") == "(− x)^2"
    # one identifier of several letters is one token; a number is itself
    assert _math("<mml:msub><mml:mi>max</mml:mi><mml:mi>i</mml:mi></mml:msub>") == "max_i"
    assert _math("<mml:msup><mml:mn>10</mml:mn><mml:mrow><mml:mo>−</mml:mo><mml:mn>3</mml:mn>"
                 "</mml:mrow></mml:msup>") == "10^{− 3}"
    # a fraction, a function application and a single-child wrapper around a product
    assert _math("<mml:msup><mml:mfrac><mml:mi>a</mml:mi><mml:mi>b</mml:mi></mml:mfrac>"
                 "<mml:mn>2</mml:mn></mml:msup>") == "(a/b)^2"
    assert _math("<mml:msup><mml:mrow><mml:mi>f</mml:mi><mml:mfenced><mml:mi>x</mml:mi>"
                 "</mml:mfenced></mml:mrow><mml:mn>2</mml:mn></mml:msup>") == "(f(x))^2"
    assert _math(f"<mml:msup><mml:mstyle>{product}</mml:mstyle><mml:mn>2</mml:mn></mml:msup>"
                 ) == "(ab)^2"
    # an mrow fenced by bracket operators, a root and an accented symbol are one unit already
    assert _math("<mml:msup><mml:mrow><mml:mo>(</mml:mo><mml:mi>a</mml:mi><mml:mo>+</mml:mo>"
                 "<mml:mi>b</mml:mi><mml:mo>)</mml:mo></mml:mrow><mml:mn>2</mml:mn></mml:msup>"
                 ) == "(a + b)^2"
    assert _math("<mml:msup><mml:msqrt><mml:mi>x</mml:mi></mml:msqrt><mml:mn>3</mml:mn>"
                 "</mml:msup>") == "sqrt(x)^3"
    assert _math("<mml:msub><mml:mover><mml:mi>x</mml:mi><mml:mo>¯</mml:mo></mml:mover>"
                 "<mml:mi>i</mml:mi></mml:msub>") == "bar(x)_i"


# ------------------------------------------------------------------ review round 3 (Codex)
def _mi(*names):
    return "".join(f"<mml:mi>{n}</mml:mi>" for n in names)


def _row(inner):
    return f"<mml:mrow>{inner}</mml:mrow>"


def test_fraction_operands_and_script_arguments_keep_distinct_formulas_distinct():
    """Review regressions: a/(bc) is not (a/b)c and x^{ab} is not x^a b."""
    over_product = _math(f"<mml:mfrac>{_mi('a')}{_row(_mi('b', 'c'))}</mml:mfrac>")
    then_product = _math(f"<mml:mfrac>{_mi('a', 'b')}</mml:mfrac>{_mi('c')}")
    assert over_product == "a/(bc)" and then_product == "a/bc"
    assert over_product != then_product
    power_product = _math(f"<mml:msup>{_mi('x')}{_row(_mi('a', 'b'))}</mml:msup>")
    power_then = _math(f"<mml:msup>{_mi('x', 'a')}</mml:msup>{_mi('b')}")
    assert power_product == "x^{ab}" and power_then == "x^ab"
    assert power_product != power_then
    assert _math(f"<mml:msub>{_mi('x')}{_row(_mi('i', 'j'))}</mml:msub>") == "x_{ij}"
    assert _math(f"<mml:mfrac>{_row(_mi('a', 'b'))}{_mi('c')}</mml:mfrac>") == "(ab)/c"
    assert _math("<mml:mfrac><mml:mn>-1</mml:mn><mml:mn>2</mml:mn></mml:mfrac>") == "(-1)/2"
    # a tower: the inner power is one argument of the outer one
    assert _math(f"<mml:msup>{_mi('x')}<mml:msup>{_mi('y')}<mml:mn>2</mml:mn></mml:msup>"
                 "</mml:msup>") == "x^{y^2}"
    # scripted operands, a root and a fence are single units already
    assert _math(f"<mml:mfrac><mml:msub>{_mi('x', 'i')}</mml:msub><mml:msub>{_mi('y', 'j')}"
                 "</mml:msub></mml:mfrac>") == "x_i/y_j"
    assert _math(f"<mml:msup>{_mi('x')}<mml:mfenced>{_mi('a')}<mml:mo>+</mml:mo>{_mi('b')}"
                 "</mml:mfenced></mml:msup>".replace("<mml:mfenced>",
                                                     '<mml:mfenced separators="">')
                 ) == "x^(a + b)"
    assert _math("<mml:munderover><mml:mo>∑</mml:mo>" + _row(_mi("i", "j")) + _mi("N")
                 + "</mml:munderover>" + _mi("E")) == "∑_{ij}^N E"


def test_multiscripts_keep_every_script_in_its_place():
    """Review regression: T with a subscript i and a superscript j is not 'Tij'."""
    none = "<mml:none/>"
    pre = "<mml:mprescripts/>"

    def multi(inner):
        return _math(f"<mml:mmultiscripts>{inner}</mml:mmultiscripts>")

    assert multi(_mi("T", "i", "j")) == "T_i^j"
    assert multi(_mi("T", "i", "j", "k", "l")) == "T_i^j{}_k^l"
    assert multi(_mi("T") + none + _mi("j")) == "T^j"                       # empty subscript
    assert multi(_mi("T", "i") + none) == "T_i"                             # empty superscript
    assert multi(_mi("T", "i") + none + none + _mi("l")) == "T_i{}^l"       # staggered indices
    assert multi(_mi("C") + pre + "<mml:mn>6</mml:mn><mml:mn>14</mml:mn>") == "{}_6^14 C"
    assert multi(_mi("X", "a", "b") + pre + _mi("c", "d")) == "{}_c^d X_a^b"
    assert multi(_mi("T") + _row(_mi("i", "j")) + _mi("k")) == "T_{ij}^k"
    assert multi(_row(_mi("a", "b")) + _mi("i", "j")) == "(ab)_i^j"
    assert multi(_mi("T")) == "T"


# ---------------------------------------------- reviewed publisher sentences (real paragraphs)
BY3 = "https://creativecommons.org/licenses/by/3.0/"


@pytest.mark.parametrize("prose, url", [
    # MDPI, 2010-2015 wordings
    ("This article is an open-access article distributed under the terms and conditions of the "
     "Creative Commons Attribution license (http://creativecommons.org/licenses/by/3.0/).", BY3),
    ("This article is an open access article distributed under the terms and conditions of the "
     f"Creative Commons by Attribution (CC-BY) license ({BY4}).", BY4),
    # Wiley
    (f"This is an open access article under the terms of the {BY4} License, which permits use, "
     "distribution and reproduction in any medium, provided the original work is properly "
     "cited.", BY4),
    ("This is an open access article under the terms of the Creative Commons Attribution "
     "License, which permits use, distribution and reproduction in any medium, provided the "
     "original work is properly cited.", BY4),
    (f"This is an open access article under the terms of the Creative Commons Attribution "
     f"({BY4}) License, which permits use, distribution and reproduction in any medium, "
     "provided the original work is properly cited.", BY4),
    # PLOS
    (f"This is an open access article distributed under the terms of the Creative Commons "
     f"Attribution License ({BY4}), which permits unrestricted use, distribution, and "
     "reproduction in any medium, provided the original author and source are credited.", BY4),
    ("This is an open-access article distributed under the terms of the Creative Commons "
     "Attribution License, which permits unrestricted use, distribution, and reproduction in "
     "any medium, provided the original author and source are properly credited.", BY4),
    # Frontiers (the URL exists only as the link target of the licence name)
    (f'This is an open-access article distributed under the terms of the <ext-link '
     f'xlink:href="{BY4}">Creative Commons Attribution License (CC BY)</ext-link>. The use, '
     "distribution or reproduction in other forums is permitted, provided the original "
     "author(s) and the copyright owner(s) are credited and that the original publication in "
     "this journal is cited, in accordance with accepted academic practice. No use, "
     "distribution or reproduction is permitted which does not comply with these terms.", BY4),
    # Scientific Reports 2015-2016, with the publisher's third-party sentence
    ("This work is licensed under a Creative Commons Attribution 4.0 International License. The "
     "images or other third party material in this article are included in the article’s "
     "Creative Commons license, unless indicated otherwise in the credit line; if the material "
     "is not included under the Creative Commons license, users will need to obtain permission "
     f"from the license holder to reproduce the material. To view a copy of this license, visit "
     f"{BY4}", BY4),
])
def test_real_publisher_paragraphs_are_reviewed(prose, url):
    assert jats_text.unreviewed_sentence(_sentences(prose), url) is None


@pytest.mark.parametrize("prose, url", [
    # the same sentences beside a machine-readable licence they are not true for
    ("This work is licensed under a Creative Commons Attribution 4.0 International License.",
     NCND4),
    ("This work is licensed under a Creative Commons Attribution 3.0 International License.",
     BY4),
    (f"To view a copy of this license, visit {BY3}", BY4),
    ("No use, distribution or reproduction is permitted which does not comply with these "
     "terms.", NCND4),
    (f"This is an open access article under the terms of the {BY4} License, which permits use, "
     "distribution and reproduction in any medium, provided the original work is properly cited "
     "and is not used for commercial purposes.", BY4),
])
def test_real_sentences_do_not_fit_another_licence_or_an_added_condition(prose, url):
    assert jats_text.unreviewed_sentence(_sentences(prose), url) is not None
