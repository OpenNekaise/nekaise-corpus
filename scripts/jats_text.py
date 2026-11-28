#!/usr/bin/env python3
"""jats_text.py — a JATS / NLM journal article (XML) as plain text: the loader's `jats` format.

Open-access full texts from Europe PMC (scripts/find_europepmc.py) arrive as JATS XML, the
publisher's own structured source: no PDF layout to undo, so no broken words, page furniture
or control characters. `jats_to_text(data)` renders one article the way the PDF would read:

    # title, authors, journal line, abstract(s), keywords, rights statement
    ## sections (label + title; nested sections one level deeper), paragraphs, lists,
       display formulas, figure and table captions, tables
    back matter in document order: acknowledgments, appendices, notes / footnotes, the
       reference list, then floats and sub-articles

Nothing readable is dropped (Codex decision 2026-11-28: references, acknowledgments, rights
statements, appendices and tables stay in text/; cleaning is a separate, measured step):
  * a table is one line per row, cells between ` | `, a `| --- |` rule under the header rows;
    a cell that spans rows or columns is repeated in every position it covers, so each data
    row still reads against its header; caption above, footnotes below;
  * a formula is ONE representation, never the alternatives side by side: TeX when the source
    carries it (`tex-math`, as `$...$`), else the MathML linearized (a_t, x^2, (a)/(b),
    sqrt(x), sum_{i=1}^{N});
  * a reference is its label and the citation text (structured citations are joined in reading
    order);
  * contact details (author e-mail, correspondence notes, affiliations) are not rendered.

Safety (standard library only, so the loader gains no dependency): the document is read by
expat directly. A DTD is never loaded and the network is never touched (no external-entity
handler, parameter entities off); a document that DECLARES an entity is refused outright, so
there is nothing to expand (no entity bomb, no file or URL inclusion); a reference to an
undeclared entity (`&nbsp;` in a file whose DTD is not read) becomes the HTML character of that
name or nothing. A payload above MAX_BYTES is refused. Anything that is not an `<article>` (an
HTML error page, a challenge, an OAI error) raises NotJats — the caller records a failed
extraction, never an empty document.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from html.entities import name2codepoint
from xml.parsers import expat

MAX_BYTES = 64 * 1024 * 1024
XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
MAX_HEADING = 6


class NotJats(ValueError):
    """The payload is not a parseable JATS article."""


def _parse(data: bytes) -> ET.Element:
    """The document tree, built by expat under the rules of the module docstring. Namespaced
    names arrive as `{uri}local`, like ElementTree's own parser; comments and processing
    instructions are dropped and the text around them joins."""
    builder = ET.TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    parser.buffer_text = True
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def qualified(name: str) -> str:
        return "{" + name if "}" in name else name

    def refuse_entity(*_args) -> None:
        raise NotJats("the document declares an entity (refused: nothing is ever expanded)")

    parser.StartElementHandler = lambda name, attrs: builder.start(
        qualified(name), {qualified(key): value for key, value in attrs.items()})
    parser.EndElementHandler = lambda name: builder.end(qualified(name))
    parser.CharacterDataHandler = builder.data
    parser.EntityDeclHandler = refuse_entity
    parser.UnparsedEntityDeclHandler = refuse_entity
    parser.SkippedEntityHandler = lambda name, _is_parameter: builder.data(
        chr(name2codepoint[name]) if name in name2codepoint else "")
    try:
        parser.Parse(data, True)
        return builder.close()
    except expat.ExpatError as exc:
        raise NotJats(f"not well-formed XML: {str(exc)[:120]}") from exc
    except (AssertionError, ValueError, LookupError) as exc:   # an unbalanced or empty tree
        raise NotJats(f"not a complete XML document: {str(exc)[:120]}") from exc


def _name(el) -> str:
    """Local tag name of an element (namespace dropped)."""
    tag = el.tag
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _kids(el, *names: str) -> list:
    return [c for c in el if _name(c) and (not names or _name(c) in names)]


def _first(el, *names: str):
    for c in el:
        if _name(c) in names:
            return c
    return None


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


# ------------------------------------------------------------------------------------ formulas
_BINARY = frozenset("=+−-×·<>≤≥≈≠∈∉→←↔±∓∝≡≅∼⊂⊆∪∩∧∨⇒⇔≪≫:")
_ACCENTS = {"¯": "bar", "‾": "bar", "ˉ": "bar", "^": "hat", "ˆ": "hat", "~": "tilde",
            "˜": "tilde", "→": "vec", "⃗": "vec", "˙": "dot", "¨": "ddot", "ˇ": "check"}
_ATOM = re.compile(r"[+\-−]?(?:[^\W_]|[.′'])+\Z")
_BIG = frozenset("∑∏∫∬∭∮⋃⋂⨁⨂") | {"max", "min", "lim", "sup", "inf", "argmax", "argmin"}


def _group(text: str, opener: str = "{", closer: str = "}") -> str:
    return text if len(text) <= 1 or _ATOM.match(text) else f"{opener}{text}{closer}"


_FENCES = {"(": ")", "[": "]", "{": "}", "|": "|", "∥": "∥", "⟨": "⟩", "⌊": "⌋", "⌈": "⌉"}


def _fenced_whole(text: str) -> bool:
    """Whether text is ONE bracketed group: its first bracket closes at its last character."""
    closer = _FENCES.get(text[:1])
    if closer is None or len(text) < 2 or text[-1] != closer:
        return False
    if closer == text[0]:                      # |x|, ∥x∥: no nesting to follow
        return text.count(closer) == 2
    depth = 0
    for index, ch in enumerate(text):
        depth += (ch == text[0]) - (ch == closer)
        if depth == 0:
            return index == len(text) - 1
    return False


_TOKENS = frozenset({"mi", "mn", "mo", "mtext", "ms"})
_WRAPPERS = frozenset({"mrow", "mstyle", "mpadded", "semantics", "maction"})
_SCRIPTED = frozenset({"msub", "msup", "msubsup", "munder", "mover", "munderover",
                       "mmultiscripts"})


def _core(el):
    """el without the wrappers that only carry one child (mrow, mstyle ...)."""
    while _name(el) in _WRAPPERS and len(_kids(el)) == 1:
        el = _kids(el)[0]
    return el


def _unit(el, text: str) -> str:
    """How the STRUCTURE of el reads as one piece of text: "token" (one mi / mn / mo / mtext),
    "signed" (a number that carries its sign), "fence" (mfenced, or an mrow that opens and
    closes with matching bracket operators around everything else), "root", "accent" (bar(x)),
    "scripted" (x_i, x^2, ...) or "compound" (a sum, a product ab, a fraction, f(x))."""
    core = _core(el)
    name = _name(core)
    if name == "mn":
        return "signed" if text[:1] in "+-−±" else "token"
    if name in _TOKENS:
        return "token"
    if name == "mfenced":
        return "fence"
    if name in ("msqrt", "mroot"):
        return "root"
    if name in _SCRIPTED:
        kids = _kids(core)
        if name == "mover" and len(kids) == 2 and _squash(_mathml(kids[1])) in _ACCENTS:
            return "accent"
        return "scripted"
    if name == "mrow":
        kids = _kids(core)
        if len(kids) >= 2 and _name(kids[0]) == "mo" and _name(kids[-1]) == "mo" \
                and _FENCES.get(_squash("".join(kids[0].itertext()))) \
                == _squash("".join(kids[-1].itertext())) and _fenced_whole(text):
            return "fence"
    return "compound"


def _base(el, text: str) -> str:
    """The base of a script as ONE unit, so a script cannot bind to less than its base: a token,
    a fence, a root and an accented symbol stay; a signed number and any compound expression
    take parentheses ((-2)^2, (a + b)^2, (ab)^2); an already scripted base takes braces
    ({x_i}^2)."""
    if not text:
        return text
    unit = _unit(el, text)
    if unit in ("token", "fence", "root", "accent"):
        return text
    return "{" + text + "}" if unit == "scripted" else f"({text})"


def _argument(el, text: str) -> str:
    """A subscript, superscript, limit or root index as ONE unit: a token, a signed number and
    a fence stay (x^2, 10^−3, x^(a + b)); everything else takes braces, so x^{ab} is not x^a
    followed by b and x^{y^2} is not (x^y)^2."""
    if not text:
        return text
    return text if _unit(el, text) in ("token", "signed", "fence") else "{" + text + "}"


def _operand(el, text: str) -> str:
    """A numerator or denominator as ONE unit: a/(bc) is not (a/b)c. A token, a fence, a root,
    an accented or scripted symbol stay; a signed number and any compound take parentheses."""
    if not text:
        return text
    return text if _unit(el, text) in ("token", "fence", "root", "accent", "scripted") \
        else f"({text})"


def _multiscripts(kids: list) -> str:
    """mmultiscripts: base, then (subscript, superscript) pairs after it, and after an
    <mprescripts/> the pairs that stand BEFORE it. An empty slot is <none/>. Every pair keeps
    its place: T_i^j, T_i^j{}_k^l for two pairs after the base, {}_a^b T for a pair before."""
    def pairs(items: list) -> str:
        out = []
        for index in range(0, len(items), 2):
            piece = ""
            for marker, slot in zip("_^", items[index:index + 2]):
                if _name(slot) != "none" and (text := _squash(_mathml(slot))):
                    piece += marker + _argument(slot, text)
            out.append(piece)
        return "{}".join(out) if any(out) else ""

    after, before = [], []
    target = after
    for kid in kids[1:]:
        if _name(kid) == "mprescripts":
            target = before
        else:
            target.append(kid)
    base = _squash(_mathml(kids[0]))
    text = _base(kids[0], base) + pairs(after)
    return f"{{}}{pairs(before)} {text}" if pairs(before) else text


def _mathml(el, fenced: bool = False) -> str:
    """MathML presentation markup as a line of text. `fenced`: el is the content of an mfenced
    element, which supplies the brackets of a matrix."""
    name = _name(el)
    if not name:
        return ""
    if name in ("mi", "mn", "mtext", "ms"):
        return _squash("".join(el.itertext()))
    if name == "mo":
        text = _squash("".join(el.itertext()))
        if text in _BINARY:
            return f" {text} "
        return ", " if text == "," else text
    if name == "mspace":
        return " "
    if name in ("annotation", "annotation-xml", "mphantom", "none", "mprescripts"):
        return ""
    kids = _kids(el)
    if name == "mmultiscripts":
        return _multiscripts(kids) if kids else ""
    if name in ("semantics", "maction"):
        return _mathml(kids[0], fenced) if kids else ""
    if name == "mtable":
        rows = [_squash(_mathml(k)) for k in kids]
        text = "; ".join(rows)
        return text if fenced or len(rows) == 1 else f"[{text}]"
    if name == "mfenced":
        opener, closer = el.get("open", "("), el.get("close", ")")
        separators = el.get("separators")
        separator = "," if separators is None else separators.strip()[:1]
        inner = [_squash(_mathml(k, fenced=len(kids) == 1)) for k in kids]
        return opener + (f"{separator} " if separator else " ").join(
            p for p in inner if p) + closer
    if name in ("mrow", "mstyle", "mpadded") and len(kids) == 1:
        return _mathml(kids[0], fenced)
    parts = [_squash(_mathml(k)) for k in kids]
    if name == "mfrac" and len(parts) == 2:
        return f"{_operand(kids[0], parts[0])}/{_operand(kids[1], parts[1])}"
    if name == "msup" and len(parts) == 2:
        return f"{_base(kids[0], parts[0])}^{_argument(kids[1], parts[1])}"
    if name == "msub" and len(parts) == 2:
        return f"{_base(kids[0], parts[0])}_{_argument(kids[1], parts[1])}"
    if name in ("msubsup", "munderover") and len(parts) == 3:
        return (f"{_base(kids[0], parts[0])}_{_argument(kids[1], parts[1])}"
                f"^{_argument(kids[2], parts[2])}" + (" " if parts[0] in _BIG else ""))
    if name == "munder" and len(parts) == 2:
        return (f"{_base(kids[0], parts[0])}_{_argument(kids[1], parts[1])}"
                + (" " if parts[0] in _BIG else ""))
    if name == "mover" and len(parts) == 2:
        accent = _ACCENTS.get(parts[1])
        return (f"{accent}({parts[0]})" if accent
                else f"{_base(kids[0], parts[0])}^{_argument(kids[1], parts[1])}")
    if name == "msqrt":
        return f"sqrt({' '.join(p for p in parts if p)})"
    if name == "mroot" and len(parts) == 2:
        return f"root_{_argument(kids[1], parts[1])}({parts[0]})"
    if name in ("mtr", "mlabeledtr"):
        return " ".join(p for p in parts if p)
    return "".join(_mathml(k) for k in kids) if kids else _squash("".join(el.itertext()))


_TEX_DOCUMENT = re.compile(r"\\begin\{document\}(.*?)\\end\{document\}", re.S)


def _tex(el) -> str:
    text = "".join(el.itertext())
    if match := _TEX_DOCUMENT.search(text):
        text = match.group(1)
    text = _squash(text)
    while len(text) >= 2 and text[0] == "$" and text[-1] == "$":
        text = text[1:-1].strip()
    for opener, closer in ((r"\[", r"\]"), (r"\(", r"\)")):
        if text.startswith(opener) and text.endswith(closer):
            text = text[2:-2].strip()
    return f"${text}$" if text else ""


def _formula(el) -> str:
    """One representation of a formula element (inline-formula, disp-formula, alternatives or a
    bare math / tex-math): TeX first, then MathML, then whatever text there is."""
    name = _name(el)
    if name == "tex-math":
        return _tex(el)
    if name == "math":
        return _squash(_mathml(el))
    tex = next((c for c in el.iter() if _name(c) == "tex-math"), None)
    if tex is not None and (text := _tex(tex)):
        return text
    math = next((c for c in el.iter() if _name(c) == "math"), None)
    if math is not None and (text := _squash(_mathml(math))):
        return text
    return _squash("".join(
        t for c in el.iter() if _name(c) not in ("label", "graphic", "inline-graphic")
        for t in ([c.text or ""] if c is not el else [el.text or ""])))


# -------------------------------------------------------------------------------------- inline
_SKIP = frozenset({"graphic", "inline-graphic", "media", "object-id", "alt-text", "long-desc",
                   "email", "contrib-id", "institution-id", "permissions", "attrib-id",
                   "related-article", "related-object", "inline-supplementary-material",
                   "sig-block", "target", "hr", "milestone-start", "milestone-end",
                   "index-term", "index-term-range-end", "private-char"})
_BLOCKS = frozenset({"list", "def-list", "table-wrap", "table-wrap-group", "fig", "fig-group",
                     "boxed-text", "disp-quote", "preformat", "code", "supplementary-material",
                     "statement", "verse-group", "speech", "array", "disp-formula",
                     "disp-formula-group", "chem-struct-wrap", "table"})
_BREAK = "\x00"  # block boundary inside inline text; never survives rendering


def _script(marker: str, text: str) -> str:
    text = text.strip()
    return f"{marker}{_group(text, '(', ')')}" if text else ""


def _inline(el, *, skip: tuple[str, ...] = ()) -> str:
    """The mixed content of el as one string; nested block elements are set off by _BREAK."""
    out = [el.text or ""]
    for child in el:
        name = _name(child)
        if name and name not in _SKIP and name not in skip:
            if name == "sup":
                out.append(_script("^", _inline(child)))
            elif name == "sub":
                out.append(_script("_", _inline(child)))
            elif name in ("inline-formula", "alternatives", "math", "tex-math"):
                out.append(_formula(child) if name != "alternatives" or child.find(
                    ".//{*}math") is not None or child.find(".//{*}tex-math") is not None
                    else _inline(child))
            elif name in _BLOCKS:
                out.append(_BREAK + _BREAK.join(_block(child, 3)) + _BREAK)
            elif name == "break":
                out.append(" ")
            elif name in ("ext-link", "uri", "self-uri"):
                out.append(_inline(child) or child.get(XLINK_HREF, ""))
            elif name == "fn":
                note = _squash(_inline(child).replace(_BREAK, " "))
                out.append(f" ({note})" if note else "")
            elif name == "label":
                out.append(_inline(child) + " ")
            elif name == "p":
                out.append(_inline(child) + " ")
            else:
                out.append(_inline(child))
        out.append(child.tail or "")
    return "".join(out)


def _paragraphs(text: str) -> list[str]:
    return [piece for piece in (_squash(p) if "\n" not in p.strip() or "|" not in p
                                else p.strip() for p in text.split(_BREAK)) if piece]


def _plain(el, *, skip: tuple[str, ...] = ()) -> str:
    return _squash(_inline(el, skip=skip).replace(_BREAK, " "))


# -------------------------------------------------------------------------------------- tables
def _cell(el) -> str:
    return _plain(el).replace("|", "\\|")


def _table(el) -> list[str]:
    """A table as lines: `a | b | c`, a `--- | ---` rule after the header rows. A spanning cell
    is repeated in every grid position it covers."""
    grid: list[list[str]] = []
    header_rows = 0
    pending: dict[int, tuple[int, str]] = {}  # column -> (rows still covered, text)
    sections = [c for c in el if _name(c) in ("thead", "tbody", "tfoot")] or [el]
    for section in sections:
        for tr in (c for c in section if _name(c) == "tr"):
            row: list[str] = []
            cells = [c for c in tr if _name(c) in ("td", "th")]
            column = 0

            def carry() -> None:
                nonlocal column
                while column in pending:
                    left, text = pending[column]
                    row.append(text)
                    if left <= 1:
                        del pending[column]
                    else:
                        pending[column] = (left - 1, text)
                    column += 1

            for cell in cells:
                carry()
                text = _cell(cell)
                try:
                    colspan = max(1, min(int(cell.get("colspan", "1") or 1), 200))
                    rowspan = max(1, min(int(cell.get("rowspan", "1") or 1), 2000))
                except ValueError:
                    colspan = rowspan = 1
                for _ in range(colspan):
                    row.append(text)
                    if rowspan > 1:
                        pending[column] = (rowspan - 1, text)
                    column += 1
            carry()
            if any(row):
                grid.append(row)
                if _name(section) == "thead" or (
                        not header_rows and section is sections[0] and len(grid) == 1
                        and cells and all(_name(c) == "th" for c in cells)
                        and _name(section) != "thead"):
                    header_rows = len(grid)
    if not grid:
        return []
    width = max(len(r) for r in grid)
    lines = []
    for index, row in enumerate(grid):
        lines.append(" | ".join(row + [""] * (width - len(row))).rstrip())
        if header_rows and index == header_rows - 1 and len(grid) > header_rows:
            lines.append(" | ".join(["---"] * width))
    return ["\n".join(lines)]


def _outer_tables(el):
    """The table elements under el that are not inside another table or the table foot."""
    for child in el:
        if _name(child) == "table":
            yield child
        elif _name(child) not in ("table-wrap-foot", "caption", "label"):
            yield from _outer_tables(child)


def _captioned(el, *, body: list[str] | None = None, foot: list[str] | None = None) -> list[str]:
    """label + caption title + caption paragraphs, then the body, then the foot."""
    label = _first(el, "label")
    caption = _first(el, "caption")
    head = _plain(label) if label is not None else ""
    out: list[str] = []
    if caption is not None:
        title = _first(caption, "title")
        if title is not None:
            head = f"{head}{'' if not head or head[-1:] in '.:' else '.'} {_plain(title)}".strip()
        paragraphs = [text for p in _kids(caption, "p") for text in _paragraphs(_inline(p))]
        if paragraphs:
            head = f"{head}{'' if not head or head[-1:] in '.:' else '.'} {paragraphs[0]}".strip()
            out.extend(paragraphs[1:])
    return ([head] if head else []) + out + (body or []) + (foot or [])


# ---------------------------------------------------------------------------------- references
_CITATION_ORDER = ("article-title", "chapter-title", "trans-title", "source", "trans-source",
                   "edition", "conf-name", "conf-loc", "conf-date", "publisher-name",
                   "publisher-loc", "institution", "series", "patent", "std", "version",
                   "data-title", "gov")


def _person(el) -> str:
    if _name(el) in ("collab", "string-name", "anonymous", "on-behalf-of"):
        return _plain(el) or ("Anonymous" if _name(el) == "anonymous" else "")
    surname, given = _first(el, "surname"), _first(el, "given-names")
    prefix, suffix = _first(el, "prefix"), _first(el, "suffix")
    parts = [_plain(x) for x in (prefix, surname, given, suffix) if x is not None]
    return " ".join(p for p in parts if p)


def _people(el) -> str:
    names = [_person(c) for c in _kids(el, "name", "collab", "string-name", "anonymous")]
    names = [n for n in names if n]
    if _first(el, "etal") is not None:
        names.append("et al.")
    return ", ".join(names)


def _structured_citation(el) -> str:
    groups = _kids(el, "person-group")
    people = [_people(g) for g in groups] or [_people(el)]
    parts = [p for p in people if p]
    for tag in _CITATION_ORDER:
        parts.extend(_plain(c) for c in _kids(el, tag))
    year = "; ".join(_plain(c) for c in _kids(el, "year", "date", "date-in-citation", "season")
                     if _plain(c))
    volume = " ".join(_plain(c) for c in _kids(el, "volume"))
    issue = " ".join(_plain(c) for c in _kids(el, "issue"))
    first, last = _first(el, "fpage"), _first(el, "lpage")
    pages = _plain(first) if first is not None else ""
    if pages and last is not None and _plain(last) and _plain(last) != pages:
        pages += f"-{_plain(last)}"
    if not pages:
        pages = " ".join(_plain(c) for c in _kids(el, "elocation-id", "page-range", "size"))
    locator = year
    if volume or issue or pages:
        locator += f"{';' if year else ''}{volume}{f'({issue})' if issue else ''}"
        locator += f"{':' if pages and (volume or issue) else ''}{pages}"
    parts.append(locator)
    parts.extend(_plain(c) for c in _kids(el, "comment", "annotation", "note"))
    for pub in _kids(el, "pub-id"):
        value = _plain(pub)
        if value:
            kind = pub.get("pub-id-type", "")
            parts.append(f"{kind}:{value}" if kind and kind != "other" else value)
    for link in _kids(el, "ext-link", "uri"):
        value = link.get(XLINK_HREF) or _plain(link)
        if value and not any(value in p for p in parts):
            parts.append(value)
    text = ". ".join(p.rstrip(". ") for p in parts if p.rstrip(". "))
    return f"{text}." if text else ""


def _reference(el) -> str:
    label = _first(el, "label")
    head = _plain(label) if label is not None else ""
    bodies = []
    for citation in _kids(el, "mixed-citation", "element-citation", "citation", "nlm-citation",
                          "citation-alternatives", "note"):
        if _name(citation) == "citation-alternatives":
            inner = _kids(citation)
            citation = next((c for c in inner if _name(c) == "mixed-citation"),
                            inner[0] if inner else None)
            if citation is None:
                continue
        if _name(citation) in ("mixed-citation", "note") or (citation.text or "").strip():
            text = _plain(citation)
        else:
            text = _structured_citation(citation) or _plain(citation)
        if text:
            bodies.append(text)
    return _squash(f"{head} {' '.join(bodies)}")


# -------------------------------------------------------------------------------------- blocks
_DEFAULT_TITLES = {"ack": "Acknowledgments", "ref-list": "References", "glossary": "Glossary",
                   "app": "Appendix", "bio": "", "fn-group": "", "notes": ""}
_CONTAINERS = frozenset({"sec", "ack", "app", "app-group", "notes", "glossary", "boxed-text",
                         "body", "back", "floats-group", "abstract", "trans-abstract",
                         "fn-group", "ref-list", "bio", "answer", "question", "explanation",
                         "question-wrap", "question-wrap-group", "option"})


def _heading(level: int, text: str) -> str:
    return f"{'#' * max(1, min(level, MAX_HEADING))} {text}"


def _list(el, depth: int) -> list[str]:
    ordered = el.get("list-type", "") in ("order", "ordered", "alpha-lower", "alpha-upper",
                                          "roman-lower", "roman-upper")
    lines, counter = [], 0
    title = _first(el, "title")
    if title is not None and _plain(title):
        lines.append(_plain(title))
    for item in _kids(el, "list-item"):
        counter += 1
        label = _first(item, "label")
        marker = _plain(label) if label is not None and _plain(label) else (
            f"{counter}." if ordered else "-")
        pieces: list[str] = []
        for child in _kids(item):
            if _name(child) == "label":
                continue
            if _name(child) == "list":
                pieces.extend(_list(child, depth + 1))
            else:
                pieces.extend(_block(child, 3))
        if not pieces:
            continue
        indent = "  " * depth
        first, *rest = pieces
        if first.startswith(("  ", "-")) and _first(item, "list") is _kids(item)[0]:
            lines.append(f"{indent}{marker}")
            rest = pieces
        else:
            lines.append(f"{indent}{marker} {first}")
        for piece in rest:
            lines.append(piece if piece.lstrip() != piece else f"{indent}  {piece}")
    return ["\n".join(lines)] if depth == 0 and lines else lines


def _definitions(el) -> list[str]:
    lines = []
    title = _first(el, "title")
    if title is not None and _plain(title):
        lines.append(_plain(title))
    for item in _kids(el, "def-item"):
        term = _first(item, "term")
        definition = " ".join(_plain(d) for d in _kids(item, "def"))
        name = _plain(term) if term is not None else ""
        if name or definition:
            lines.append(f"{name}: {definition}".strip(": ") if name and definition
                         else (name or definition))
    for nested in _kids(el, "def-list"):
        lines.extend(_definitions(nested))
    return ["\n".join(lines)] if lines else []


def _block(el, level: int) -> list[str]:
    """el as a list of text blocks (paragraphs, headings, tables, list bodies)."""
    name = _name(el)
    if not name or name in _SKIP:
        return []
    if name == "p":
        return _paragraphs(_inline(el))
    if name in ("title", "label", "subtitle"):
        text = _plain(el)
        return [text] if text else []
    if name == "list":
        return _list(el, 0)
    if name == "def-list":
        return _definitions(el)
    if name in ("disp-formula", "disp-formula-group"):
        if name == "disp-formula-group":
            return [b for c in _kids(el) for b in _block(c, level)]
        label = _first(el, "label")
        formula = _formula(el)
        tag = _plain(label) if label is not None else ""
        return [f"{formula} {tag}".strip()] if formula or tag else []
    if name in ("fig", "supplementary-material", "chem-struct-wrap"):
        return _captioned(el)
    if name in ("fig-group", "table-wrap-group"):
        return _captioned(el, body=[b for c in _kids(el, "fig", "table-wrap")
                                    for b in _block(c, level)])
    if name == "table-wrap":
        body = [line for t in _outer_tables(el) for line in _table(t)]
        foot = [b for f in _kids(el, "table-wrap-foot") for c in _kids(f)
                for b in (_footnotes(c) if _name(c) in ("fn", "fn-group") else _block(c, level))]
        return _captioned(el, body=body, foot=foot)
    if name == "table":
        return _table(el)
    if name == "array":
        return [line for t in el.iter() if _name(t) == "tbody" for line in _table(t)]
    if name == "disp-quote":
        return [f"> {b}" for c in _kids(el) for b in _block(c, level)]
    if name in ("preformat", "code"):
        text = "".join(el.itertext()).strip("\n")
        return [text] if text.strip() else []
    if name == "statement":
        head = " ".join(_plain(c) for c in _kids(el, "label", "title") if _plain(c))
        rest = [b for c in _kids(el) if _name(c) not in ("label", "title")
                for b in _block(c, level)]
        return ([head] if head else []) + rest
    if name in ("fn", "fn-group") :
        return _footnotes(el) if name == "fn" else _container(el, level)
    if name == "ref":
        text = _reference(el)
        return [text] if text else []
    if name in ("verse-group", "speech"):
        return [_plain(el)] if _plain(el) else []
    if name == "alternatives":
        return [_formula(el)] if _formula(el) else []
    if name in _CONTAINERS:
        return _container(el, level)
    if any(_name(c) in ("p", "sec", "list", "table-wrap", "fig") for c in el):
        return _container(el, level)
    return _paragraphs(_inline(el))


def _footnotes(el) -> list[str]:
    label = _first(el, "label")
    head = _plain(label) if label is not None else ""
    blocks = [b for c in _kids(el) if _name(c) != "label" for b in _block(c, 3)]
    if head and blocks:
        blocks[0] = f"{head} {blocks[0]}"
    return blocks or ([head] if head else [])


def _container(el, level: int) -> list[str]:
    name = _name(el)
    out: list[str] = []
    label, title = _first(el, "label"), _first(el, "title")
    heading = " ".join(_plain(x) for x in (label, title) if x is not None and _plain(x))
    if not heading and (title is None) and _DEFAULT_TITLES.get(name):
        heading = _DEFAULT_TITLES[name]
    structural = name in ("sec", "ack", "app", "ref-list", "glossary", "notes", "abstract",
                          "trans-abstract", "bio", "boxed-text", "fn-group")
    if heading:
        out.append(_heading(level, heading) if structural else heading)
    inner = level + 1 if structural and heading else level
    for child in _kids(el):
        child_name = _name(child)
        if child_name in ("label", "title") and (child is label or child is title):
            continue
        if child_name == "fn":
            out.extend(_footnotes(child))
        else:
            out.extend(_block(child, inner))
    return out


# --------------------------------------------------------------------------------------- front
def _contributors(meta) -> str:
    names = []
    for group in _kids(meta, "contrib-group"):
        for contrib in _kids(group, "contrib"):
            if contrib.get("contrib-type", "author") not in ("author", "editor", ""):
                continue
            person = next((_person(c) for c in _kids(contrib, "name", "collab", "string-name",
                                                     "anonymous")), "")
            if not person:
                alternatives = _first(contrib, "name-alternatives")
                if alternatives is not None:
                    person = next((_person(c) for c in _kids(alternatives, "name",
                                                             "string-name")), "")
            if person:
                given_first = _first(contrib, "name")
                if given_first is not None:
                    surname, given = _first(given_first, "surname"), _first(given_first,
                                                                            "given-names")
                    if surname is not None and given is not None:
                        person = f"{_plain(given)} {_plain(surname)}".strip()
                names.append(person)
    return ", ".join(names)


def _journal_line(front, meta) -> str:
    journal = front.find("{*}journal-meta//{*}journal-title") if front is not None else None
    parts = [_plain(journal)] if journal is not None and _plain(journal) else []
    years = sorted({_plain(y) for y in meta.findall("{*}pub-date/{*}year") if _plain(y)})
    if years:
        parts.append(years[0])
    doi = next((_plain(i) for i in _kids(meta, "article-id")
                if i.get("pub-id-type") == "doi" and _plain(i)), "")
    if doi:
        parts.append(f"doi:{doi}")
    return ". ".join(parts)


_URL = re.compile(r"https?://[^\s<>\"']+")


def _licence_urls(licence) -> tuple[list[str], list[str]]:
    """(structured, linked) licence URLs of one <license> element, each in document order
    without repeats. Structured: its own xlink:href and every <license_ref> below it — the
    machine-readable statement of the licence. Linked: the link targets and the plain URLs of
    its prose (license-p), which can also name a second licence for other material."""
    structured = [licence.get(XLINK_HREF, "").strip()]
    linked: list[str] = []
    for el in licence.iter():
        if el is licence:
            continue
        if _name(el) == "license_ref":
            structured.append(_squash("".join(el.itertext())))
        elif _name(el) in ("ext-link", "uri") and el.get(XLINK_HREF):
            linked.append(el.get(XLINK_HREF).strip())
    for paragraph in licence.iter():
        if _name(paragraph) == "license-p":
            linked.extend(m.group(0).rstrip(").,;:]") for m in _URL.finditer(_plain(paragraph)))
    return (list(dict.fromkeys(u for u in structured if u)),
            list(dict.fromkeys(u for u in linked if u)))


def _same_url(url: str, text: str) -> bool:
    return re.sub(r"https?://", "", url).rstrip("/").lower() in re.sub(
        r"https?://", "", text).lower()


def _rights(meta) -> list[str]:
    """The article's copyright and licence statement as one paragraph. Every licence URL the
    <license> element carries stays readable: a URL that exists only as an attribute or a link
    target (not in the prose) is appended after the prose."""
    permissions = _first(meta, "permissions")
    if permissions is None:
        return []
    parts = [_plain(c) for c in _kids(permissions, "copyright-statement") if _plain(c)]
    for licence in _kids(permissions, "license"):
        text = " ".join(_plain(p) for p in _kids(licence, "license-p") if _plain(p))
        if text:
            parts.append(text)
        structured, linked = _licence_urls(licence)
        for url in dict.fromkeys([*structured, *linked]):
            if not _same_url(url, " ".join(parts)):
                parts.append(url)
    text = ""
    for part in parts:
        text += ("" if not text else " " if text[-1:] in ".!?:;)" else ". ") + part
    return [text] if text else []


# The licence a JATS article states, for the loader's payload-bound classification (Codex
# decision 2026-11-28, final form after five review rounds):
#   * ONLY the machine-readable statement can establish a licence: the <license> element's own
#     xlink:href and its <license_ref> values;
#   * the licence paragraphs (<license-p>) can only take it away. Free prose cannot be read
#     safely by patterns (a condition, a denial, a second licence, "upon payment of a fee" ...),
#     so every sentence must be one of a CLOSED set of reviewed, COMPLETE publisher sentences
#     for exactly that licence (LICENCE_SENTENCES, matched in full, never as a substring). Any
#     other sentence — whatever it says — leaves the statement unverified.
# Collection never depends on this; an unusual wording only costs the default view.
_CC_ANY = re.compile(r"https?://(?:www\.)?creativecommons\.org/[^\s<>\"']+", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z©(\[])")
_URL_PARTS = re.compile(r"creativecommons\.org/(?:licenses/(by(?:-[a-z]{2})*)/(\d\.\d)|"
                        r"publicdomain/(zero|mark)/(1\.0))", re.I)
_SHORT = {"by": "CC[ -]BY", "by-sa": "CC[ -]BY-SA", "by-nc": "CC[ -]BY-NC", "by-nd": "CC[ -]BY-ND",
          "by-nc-sa": "CC[ -]BY-NC-SA", "by-nc-nd": "CC[ -]BY-NC-ND"}
_LONG = {"by": "Attribution", "by-sa": "Attribution[- ]ShareAlike",
         "by-nc": "Attribution[- ]Non[- ]?Commercial", "by-nd": "Attribution[- ]NoDeriv(?:ative)?s",
         "by-nc-sa": "Attribution[- ]Non[- ]?Commercial[- ]ShareAlike",
         "by-nc-nd": "Attribution[- ]Non[- ]?Commercial[- ]NoDeriv(?:ative)?s"}
# Reviewed complete sentences, each a full-match pattern over ONE sentence of a licence
# paragraph in which every URL of the article's own licence reads <URL>. Slots: {SHORT} the
# licence's short name ("CC BY-NC-ND"), {LONG} its long name ("Attribution-NonCommercial"),
# {VER} its version. The first field limits a sentence to the licences it is true for (None:
# any Creative Commons licence, the slots carry the difference). Source: the <license-p> texts
# of 53 fetched Europe PMC articles of twelve journals (2010-2026), reviewed 2026-11-28; only
# sentences seen beside a machine-readable licence are listed. Extend ONLY with a complete
# sentence that was read and whose every word is compatible with the licences listed.
LICENCE_SENTENCES: tuple[tuple[frozenset[str] | None, str], ...] = (
    # Elsevier (Heliyon, Data in Brief, ...)
    (None, r"This is an open access article under the {SHORT} license \(<URL>\)\."),
    # MDPI (Sensors, Materials, IJERPH, ...): 2010-2015 wordings and the current one
    (frozenset({"by"}), r"Licensee MDPI, Basel, Switzerland\."),
    (frozenset({"by"}), r"This article is an open[- ]access article distributed under the terms "
                        r"and conditions of the Creative Commons (?:by )?Attribution"
                        r"(?: \(CC[ -]BY\))? license \(<URL>\)\."),
    # Hindawi
    (frozenset({"by"}), r"This is an open access article distributed under the Creative "
                        r"Commons Attribution License, which permits unrestricted use, "
                        r"distribution, and reproduction in any medium, provided the original "
                        r"work is properly cited\."),
    # Wiley (Indoor Air, journals moved from Hindawi)
    (frozenset({"by"}), r"This is an open access article under the terms of the "
                        r"(?:<URL>|Creative Commons Attribution(?: \(<URL>\))?) License, which "
                        r"permits use, distribution and reproduction in any medium, provided "
                        r"the original work is properly cited\."),
    # PLOS
    (frozenset({"by"}), r"This is an open[- ]access article distributed under the terms of the "
                        r"Creative Commons Attribution License(?: \(<URL>\))?, which permits "
                        r"unrestricted use, distribution, and reproduction in any medium, "
                        r"provided the original author and source are (?:properly )?credited\."),
    # Frontiers
    (frozenset({"by"}), r"This is an open-access article distributed under the terms of the "
                        r"Creative Commons Attribution License \(CC BY\)(?: \(<URL>\))?\."),
    (frozenset({"by"}), r"The use, distribution or reproduction in other forums is permitted, "
                        r"provided the original author\(s\) (?:and the copyright owner\(s\)|or "
                        r"licensor) are credited and that the original publication in this "
                        r"journal is cited, in accordance with accepted academic practice\."),
    (frozenset({"by"}), r"No use, distribution or reproduction is permitted which does not "
                        r"comply with these terms\."),
    # Nature Research (Scientific Reports, 2015-2016 wording). The second sentence is the
    # publisher's exception for third-party material that carries its own credit line.
    (None, r"This work is licensed under a Creative Commons {LONG} {VER} International "
           r"License\."),
    (None, r"The images or other third party material in this article are included in the "
           r"article[’']s Creative Commons license, unless indicated otherwise in the credit "
           r"line; if the material is not included under the Creative Commons license, users "
           r"will need to obtain permission from the license holder to reproduce the "
           r"material\."),
    (None, r"To view a copy of this licen[cs]e, visit <URL>\.?"),
)


def _licence_of(url: str) -> tuple[str, str] | None:
    """(kind, version) of a Creative Commons URL: ("by-nc", "4.0"), ("zero", "1.0")."""
    match = _URL_PARTS.search(url)
    if not match:
        return None
    return (match.group(1) or match.group(3)).lower(), match.group(2) or match.group(4)


def _prose(paragraph) -> str:
    """A licence paragraph as one line in which every link shows its target: `text (URL)`."""
    out = [paragraph.text or ""]
    for child in paragraph:
        name = _name(child)
        if name in ("ext-link", "uri") and child.get(XLINK_HREF):
            shown, target = _prose(child), child.get(XLINK_HREF).strip()
            out.append(shown if _same_url(target, shown) else f"{shown} ({target})")
        elif name and name not in _SKIP:
            out.append(_prose(child))
        out.append(child.tail or "")
    return _squash("".join(out))


def unreviewed_sentence(sentences: list[str], url: str) -> str | None:
    """None when EVERY sentence is a reviewed publisher sentence for the licence of `url`
    (LICENCE_SENTENCES, full match); otherwise the first sentence that is not. A URL of the
    same licence and version reads <URL> in the match; any other URL stays as written and so
    matches no reviewed sentence."""
    licence = _licence_of(url)
    if licence is None:
        return sentences[0] if sentences else "(the licence URL is not a Creative Commons URL)"
    kind, version = licence
    slots = {"{SHORT}": _SHORT.get(kind, "(?!)"), "{LONG}": _LONG.get(kind, "(?!)"),
             "{VER}": re.escape(version)}
    patterns = []
    for kinds, template in LICENCE_SENTENCES:
        if kinds is None or kind in kinds:
            for slot, value in slots.items():
                template = template.replace(slot, value)
            patterns.append(re.compile(template))
    for sentence in sentences:
        shown = _CC_ANY.sub(
            lambda m: ("<URL>" if _licence_of(m.group(0)) == licence else m.group(0).rstrip(").,;:]"))
            + m.group(0)[len(m.group(0).rstrip(").,;:]")):], sentence)
        if not any(pattern.fullmatch(_squash(shown)) for pattern in patterns):
            return sentence
    return None


def _statements(permissions) -> list[dict]:
    """One {"structured", "sentences"} dict per <license> element of a <permissions> element."""
    found = []
    for licence in _kids(permissions, "license"):
        structured, _linked = _licence_urls(licence)
        sentences = [sentence.strip() for paragraph in licence.iter()
                     if _name(paragraph) == "license-p"
                     for sentence in _SENTENCE.split(_prose(paragraph)) if sentence.strip()]
        found.append({"structured": structured, "sentences": sentences})
    return found


def rights_statements(data: bytes) -> dict:
    """What the payload states about rights, for the loader's classification:
      "article":    the statements of the top-level article's own <permissions>
                    (front/article-meta), one {"structured": [...], "sentences": [...]} per
                    <license> element — `structured` its xlink:href and <license_ref> values,
                    `sentences` the sentences of its paragraphs with every link target shown.
                    ONLY these can establish the article's licence.
      "components": every OTHER <permissions> element of the document whose content is rendered
                    into the text — a sub-article, a response, a figure, a table, a boxed text
                    — as {"where": tag of the component, "statements": [...], "copyright":
                    its copyright statements}. They never establish a licence; the loader
                    lets them veto one (a sub-article under another licence, a reproduced
                    table with its own copyright line).
    Journal-level permissions (journal-meta) are not part of the article and are not read.
    Raises NotJats."""
    if len(data) > MAX_BYTES:
        raise NotJats(f"payload of {len(data)} bytes exceeds {MAX_BYTES}")
    root = _parse(data)
    article = root if _name(root) == "article" else next(
        (el for el in root.iter() if _name(el) == "article"), None)
    if article is None:
        raise NotJats(f"root element is <{_name(root) or '?'}>, no <article> inside")
    front = _first(article, "front")
    meta = _first(front, "article-meta") if front is not None else None
    own = _first(meta, "permissions") if meta is not None else None
    components = []

    def walk(el, where: str) -> None:
        for child in el:
            name = _name(child)
            if name == "journal-meta":
                continue
            if name == "permissions":
                if child is not own:
                    components.append({
                        "where": where, "statements": _statements(child),
                        "copyright": [_plain(c) for c in _kids(
                            child, "copyright-statement", "copyright-holder") if _plain(c)]})
                continue
            walk(child, name if name in ("sub-article", "response", "fig", "fig-group",
                                         "table-wrap", "table-wrap-group", "boxed-text",
                                         "supplementary-material", "media", "graphic",
                                         "disp-quote", "app", "sec", "statement",
                                         "chem-struct-wrap", "array", "preformat") else where)

    walk(article, "article")
    return {"article": _statements(own) if own is not None else [], "components": components}


def _front(front, level: int) -> list[str]:
    meta = front.find("{*}article-meta") if front is not None else None
    if meta is None:
        meta = front
    if meta is None:
        return []
    out: list[str] = []
    group = _first(meta, "title-group")
    if group is not None:
        title = _first(group, "article-title")
        heading = _plain(title) if title is not None else ""
        subtitle = _first(group, "subtitle")
        if subtitle is not None and _plain(subtitle):
            heading = f"{heading}: {_plain(subtitle)}" if heading else _plain(subtitle)
        if heading:
            out.append(_heading(level, heading))
        for translated in _kids(group, "trans-title-group"):
            text = " ".join(_plain(t) for t in _kids(translated, "trans-title", "trans-subtitle"))
            if text:
                out.append(text)
    if people := _contributors(meta):
        out.append(people)
    if line := _journal_line(front, meta):
        out.append(line)
    for abstract in _kids(meta, "abstract", "trans-abstract"):
        blocks = _container(abstract, level + 1)
        if not blocks:
            continue
        if _first(abstract, "title") is None:
            language = abstract.get(XML_LANG, "")
            kind = abstract.get("abstract-type", "")
            name = "Abstract" + (f" ({kind})" if kind else "") + (
                f" [{language}]" if language and _name(abstract) == "trans-abstract" else "")
            out.append(_heading(level + 1, name))
        out.extend(blocks)
    for keywords in _kids(meta, "kwd-group"):
        title = _first(keywords, "title")
        words = [_plain(k) for k in _kids(keywords, "kwd", "compound-kwd", "nested-kwd")
                 if _plain(k)]
        if words:
            name = (_plain(title).rstrip(":") if title is not None and _plain(title)
                    else "Keywords")
            out.append(f"{name}: {'; '.join(words)}")
    for funding in meta.findall(".//{*}funding-statement"):
        if _plain(funding):
            out.append(_plain(funding))
    out.extend(_rights(meta))
    return out


def _article(article, level: int) -> list[str]:
    out: list[str] = []
    front = _first(article, "front", "front-stub")
    out.extend(_front(front, level))
    for part in _kids(article, "body", "back", "floats-group"):
        out.extend(_container(part, level + 1))
    for sub in _kids(article, "sub-article", "response"):
        out.extend(_article(sub, level + 1))
    return out


_HEAD = re.compile(
    rb"\A(?:\xef\xbb\xbf)?\s*(?:<\?xml[^>]{0,200}\?>\s*)?(?:<!--.{0,2000}?-->\s*)*"
    rb"(?:<!DOCTYPE\s+(?:article|pmc-articleset)\b[^\[>]{0,600}>\s*)?(?:<!--.{0,2000}?-->\s*)*"
    rb"<(?:article|pmc-articleset)[\s>]", re.S)


def looks_like_jats(data: bytes) -> bool:
    """Cheap check of the payload head, for the loader's download step: an XML document whose
    root is <article> (or PMC's <pmc-articleset> wrapper). An HTML challenge or error page, a
    PDF or an OAI error is not."""
    return bool(_HEAD.match(data[:8192]))


def jats_to_text(data: bytes) -> str:
    """The article in `data` (JATS XML bytes) as plain text; raises NotJats when the payload is
    not a parseable JATS article."""
    if len(data) > MAX_BYTES:
        raise NotJats(f"payload of {len(data)} bytes exceeds {MAX_BYTES}")
    root = _parse(data)
    article = root if _name(root) == "article" else next(
        (el for el in root.iter() if _name(el) == "article"), None)
    if article is None:
        raise NotJats(f"root element is <{_name(root) or '?'}>, no <article> inside")
    blocks = [b for b in (block.strip("\n") for block in _article(article, 1)) if b.strip()]
    text = "\n\n".join(blocks).replace(_BREAK, " ")
    return re.sub(r"\n{3,}", "\n\n", text).strip()
