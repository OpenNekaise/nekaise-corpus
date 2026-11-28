import copy
import itertools
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl
from xml.sax.saxutils import escape

import pytest
import requests

import build_corpus
import check_contracts
import find_repo
import lint_registry
import registry
import store

REPO = Path(__file__).resolve().parents[1]
TODAY = "2026-10-12"
CFG = {
    "name": "Example Tech Repository", "country": "SE", "languages": ["en", "sv", "de"],
    "source": "repo_example", "platform": "dspace-xoai",
    "oai": "https://repo.example.edu/oai/request", "hosts": ["repo.example.edu"],
    "fulltext_pattern": r"^https://repo\.example\.edu/bitstreams/[0-9a-f-]{36}/download$",
    "sets": ["com_civil", "col_all"], "all_sets": ["com_civil"],
    "relevant_fields": {"dc.contributor.department": "Architecture and Civil Engineering"},
    "open_access": {"field": "dc.rights.access", "pattern": "^openAccess$"},
    "crawl_delay": 4, "topic": "structures_civil", "enabled": True,
    "rights": {"robots": "User-agent: * no Disallow for /oai or /bitstreams",
               "terms_url": "https://repo.example.edu/terms",
               "terms_excerpt": "Metadata and full texts may be harvested.",
               "reviewed_at": "2026-10-12", "decision": "go"},
}
UUID = "0a1b2c3d-0000-4000-8000-{:012d}"


def _fields(path_values):
    """{"dc.title": ["x"], "dc.rights.uri": [...]} -> nested xoai <element> XML."""
    tree: dict = {}
    for path, values in path_values.items():
        node = tree
        for part in path.split("."):
            node = node.setdefault(part, {})
        node.setdefault("none", {}).setdefault("__values__", []).extend(values)

    def render(name, node):
        inner = "".join(f'<field name="value">{escape(v)}</field>'
                        for v in node.get("__values__", []))
        inner += "".join(render(k, v) for k, v in node.items() if k != "__values__")
        return f'<element name="{name}">{inner}</element>'

    return "".join(render(k, v) for k, v in tree.items())


def record(n, title, *, kind="Master Thesis", pdf=True, deleted=False, bundle="ORIGINAL",
           fmt="application/pdf", access="openAccess", host="repo.example.edu", lang="eng",
           **extra):
    if deleted:
        return (f'<record><header status="deleted"><identifier>oai:x:{n}</identifier>'
                "<datestamp>2026-01-01</datestamp></header></record>")
    fields = {"dc.title": [title], "dc.type": [kind], **({"dc.language.iso": [lang]} if lang else {}),
              "dc.date.issued": ["2024-05-02"],
              "dc.identifier.uri": [f"http://hdl.handle.net/20.500.1/{n}"]}
    if access:
        fields["dc.rights.access"] = [access]
    for key, value in extra.items():
        fields[key.replace("__", ".")] = value if isinstance(value, list) else [value]
    bundles = ""
    if pdf:
        url = f"https://{host}/bitstreams/{UUID.format(n)}/download"
        bundles = ('<element name="bundles"><element name="bundle">'
                   f'<field name="name">{bundle}</field><element name="bitstreams">'
                   '<element name="bitstream"><field name="name">thesis.pdf</field>'
                   f'<field name="format">{fmt}</field><field name="url">{url}</field>'
                   "</element></element></element>"
                   '<element name="bundle"><field name="name">LICENSE</field>'
                   '<element name="bitstreams"><element name="bitstream">'
                   '<field name="format">text/plain</field>'
                   f'<field name="url">https://{host}/bitstreams/{UUID.format(n + 500)}/download'
                   "</field></element></element></element></element>")
    return (f"<record><header><identifier>oai:x:{n}</identifier>"
            "<datestamp>2026-01-01</datestamp></header><metadata>"
            f'<metadata xmlns="http://www.lyncode.com/xoai">{_fields(fields)}{bundles}'
            "</metadata></metadata></record>")


def page(records, token=""):
    resumption = f"<resumptionToken>{token}</resumptionToken>" if token is not None else ""
    return ('<?xml version="1.0"?><OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
            f"<ListRecords>{''.join(records)}{resumption}</ListRecords></OAI-PMH>").encode()


def error(code):
    return ('<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
            f'<error code="{code}">x</error></OAI-PMH>').encode()


def one(xml_record, cfg=CFG, setspec="col_all"):
    records, _ = find_repo.parse_page(page([xml_record]), has_token=False)
    return find_repo.candidate(records[0], "example", cfg, TODAY, setspec) if records else None


# --------------------------------------------------------------------------------------------
# configuration
def test_live_config_is_valid_and_every_enabled_repository_is_vetted():
    data = json.loads((REPO / "registry" / "repositories.json").read_text())
    assert find_repo.validate(data) == []
    repos = data["repositories"]
    enabled = {k: c for k, c in repos.items() if c["enabled"]}
    assert len(enabled) >= 3
    for key, cfg in enabled.items():
        assert cfg["rights"]["decision"] == "go" and cfg["crawl_delay"] >= find_repo.MIN_DELAY
        assert "robots.txt" in cfg["rights"]["robots"]
        assert __import__("coverage").genre_of(cfg["source"]) == "research_papers", key
    assert all(row["status"] in ("later", "rejected") and row["reason"]
               for row in data["backlog"])


@pytest.mark.parametrize("mutate,needle", [
    (lambda c: c.update(platform="eprints"), "platform"),
    (lambda c: c.update(oai="http://repo.example.edu/oai"), "https"),
    (lambda c: c.update(fulltext_pattern=r"^https://evil\.example/.*$"), "fulltext_pattern"),
    (lambda c: c.update(fulltext_pattern="("), "fulltext_pattern"),
    (lambda c: c.update(crawl_delay=0.5), "crawl_delay"),
    (lambda c: c.update(sets=[]), "sets"),
    (lambda c: c.update(all_sets=["nope"]), "all_sets"),
    (lambda c: c.update(languages=["xx"]), "languages"),
    (lambda c: c.update(source="example"), "source"),
    (lambda c: c.update(relevant_fields={"dc.x": "("}), "relevant_fields"),
    (lambda c: c.update(open_access={"field": "dc.rights"}), "open_access"),
    (lambda c: c.update(ignore_values=["dspace.accessStatus"]), "ignore_values"),
    (lambda c: c.update(ignore_values={"dspace.accessStatus": "("}), "ignore_values"),
    # an exemption may never swallow a blank statement or a restriction
    (lambda c: c.update(ignore_values={"dspace.accessStatus": ".*"}), "would ignore"),
    (lambda c: c.update(ignore_values={"dspace.accessStatus": "unknown|embargo"}),
     "would ignore"),
    (lambda c: c.update(ignore_values={"dcterms.accessRights": r"\w+Access"}), "would ignore"),
    (lambda c: c.update(ignore_values={"dspace.accessStatus": r"\?"}), "would ignore"),
    (lambda c: c["rights"].update(decision="later"), "decision 'go'"),
    (lambda c: c["rights"].pop("terms_excerpt"), "terms_excerpt"),
    (lambda c: c["rights"].update(reviewed_at="yesterday"), "reviewed_at"),
    (lambda c: c.pop("enabled"), "enabled"),
])
def test_validate_rejects_bad_repository_configs(mutate, needle):
    cfg = copy.deepcopy(CFG)
    mutate(cfg)
    errors = find_repo.validate({"repositories": {"example": cfg}})
    assert errors and any(needle in e for e in errors), errors


def test_validate_top_level_keys_sources_and_backlog():
    assert find_repo.validate([]) and find_repo.validate({"repositories": []})
    assert find_repo.validate({"repositories": {"Bad Key": copy.deepcopy(CFG)}})
    twice = {"repositories": {"a": copy.deepcopy(CFG), "b": copy.deepcopy(CFG)}}
    assert any("also used" in e for e in find_repo.validate(twice))
    assert find_repo.validate({"repositories": {}, "backlog": [{"name": "x", "status": "maybe",
                                                                 "reason": "y"}]})
    assert find_repo.validate({"repositories": {"example": copy.deepcopy(CFG)},
                               "backlog": [{"name": "x", "status": "rejected",
                                            "reason": "robots"}]}) == []


def test_contracts_validate_the_pinned_config_and_the_store_pins_it():
    assert "repositories.json" in store.CONFIG_FILES
    good = SimpleNamespace(documents={"repositories.json": {"repositories": {"example": CFG}}})
    backends = {"_readme": "x", "find_repo": {"script": "find_repo.py", "args": []}}
    assert check_contracts.repository_contract_errors(good, backends) == []
    bad = copy.deepcopy(CFG)
    bad["crawl_delay"] = 0
    broken = SimpleNamespace(documents={"repositories.json": {"repositories": {"example": bad}}})
    assert check_contracts.repository_contract_errors(broken, backends)
    missing = SimpleNamespace(documents={})
    assert check_contracts.repository_contract_errors(missing, backends)
    # a checkout that does not configure the vein needs no repository config
    assert check_contracts.repository_contract_errors(missing, {"_readme": "x"}) == []
    assert check_contracts.repository_contract_errors(broken, {"_readme": "x"})


def test_loader_hosts_are_polite_serial_paced_and_capped(monkeypatch):
    disabled = dict(copy.deepcopy(CFG), enabled=False, hosts=["off.example.edu"], crawl_delay=9)
    hosts = find_repo.loader_hosts({"example": CFG, "off": disabled})
    # a disabled repository keeps its protections: its registered rows are still fetched
    assert hosts == {"repo.example.edu": {"delay": 4.0, "cap": 67},
                     "off.example.edu": {"delay": 9.0, "cap": 30}}
    monkeypatch.setattr(build_corpus, "REPOSITORY_HOSTS", set())
    for table in ("HOST_CONCURRENCY", "HOST_DELAY", "HOST_UA", "HOST_RUN_CAP"):
        monkeypatch.setattr(build_corpus, table, dict(getattr(build_corpus, table)))
    monkeypatch.setattr(build_corpus, "POLITE_HOSTS", build_corpus.POLITE_HOSTS)
    build_corpus.HOST_DELAY["repo.example.edu"] = 9.0     # a stricter existing value wins
    build_corpus.apply_repository_hosts(hosts)
    assert build_corpus.HOST_CONCURRENCY["repo.example.edu"] == 1
    assert build_corpus.HOST_DELAY["repo.example.edu"] == 9.0
    assert build_corpus.HOST_UA["repo.example.edu"] == build_corpus.HONEST_UA
    assert build_corpus.HOST_RUN_CAP["repo.example.edu"] == 67
    assert "repo.example.edu" in build_corpus.POLITE_HOSTS
    assert build_corpus.REPOSITORY_HOSTS == {"repo.example.edu", "off.example.edu"}
    assert build_corpus.HOST_CONCURRENCY["off.example.edu"] == 1
    assert "off.example.edu" in build_corpus.POLITE_HOSTS


def test_rep_rows_are_deferred_without_a_usable_policy_configuration(monkeypatch):
    url = "https://repo.example.edu/bitstreams/x/download"
    monkeypatch.setattr(build_corpus, "REPOSITORY_HOSTS", {"repo.example.edu"})
    monkeypatch.setattr(build_corpus, "REPOSITORY_CONFIG_ERROR", "")
    assert build_corpus.repository_deferral("rep-example-x", url) is None
    assert build_corpus.repository_deferral("ost-x", "https://elsewhere.example/x.pdf") is None
    assert "not a host" in build_corpus.repository_deferral(
        "rep-example-x", "https://elsewhere.example/x.pdf")
    monkeypatch.setattr(build_corpus, "REPOSITORY_CONFIG_ERROR", "ValueError: invalid")
    assert "unavailable" in build_corpus.repository_deferral("rep-example-x", url)

    requested = []
    monkeypatch.setattr(build_corpus, "_get_hops", lambda *a, **k: requested.append(a))
    rec = build_corpus.download_one({"id": "rep-example-x", "url": url, "source": "repo_example",
                                     "license": "unverified", "topic": "materials",
                                     "format": "pdf", "title": "x"})
    assert "unavailable" in rec["_deferred"] and requested == [] and not rec.get("error")


def test_every_configured_live_host_incl_disabled_is_protected():
    repos = find_repo.load_config()
    assert any(not cfg["enabled"] for cfg in repos.values())
    assert not build_corpus.REPOSITORY_CONFIG_ERROR
    for cfg in repos.values():
        for host in cfg["hosts"]:
            assert host in build_corpus.REPOSITORY_HOSTS and host in build_corpus.POLITE_HOSTS
            assert build_corpus.HOST_UA[host] == build_corpus.HONEST_UA


def test_every_enabled_live_host_is_a_polite_loader_host():
    for host, limits in find_repo.loader_hosts(find_repo.load_config()).items():
        assert host in build_corpus.POLITE_HOSTS
        assert build_corpus.HOST_CONCURRENCY[host] == 1
        assert build_corpus.HOST_DELAY[host] >= limits["delay"] >= find_repo.MIN_DELAY
        assert not build_corpus.HOST_UA[host].startswith("Mozilla")
        assert build_corpus.HOST_RUN_CAP[host] * limits["delay"] <= find_repo.RUN_SECONDS


# --------------------------------------------------------------------------------------------
# xoai records
def test_candidate_fields_shard_and_lint():
    entry = one(record(1, "Seismic design of reinforced concrete frames &apos;revisited&apos;",
                       dc__rights__uri="https://creativecommons.org/licenses/by/4.0/",
                       dc__subject=["earthquake engineering", "RC frames"]))
    assert entry["url"] == f"https://repo.example.edu/bitstreams/{UUID.format(1)}/download"
    assert entry["title"] == "Seismic design of reinforced concrete frames 'revisited'"
    assert entry["license"] == "cc-by"
    assert entry["license_url"] == "https://creativecommons.org/licenses/by/4.0/"
    assert entry["source"] == "repo_example" and entry["language"] == "en"
    assert entry["document_type"] == "thesis" and entry["published_at"] == "2024-05-02"
    assert entry["persistent_id"] == "hdl:20.500.1/1" and entry["topic"] == "materials"
    assert entry["topic"] in lint_registry.TOPICS and entry["license"] in lint_registry.LICENSES
    assert registry.shard_filename(entry["id"]) == "repositories.yaml"
    assert not lint_registry.entry_errors(entry, "repositories.yaml")


def test_records_without_an_open_original_pdf_are_dropped():
    title = "Timber structures for multi-storey buildings"
    assert one(record(1, title))
    assert one(record(2, title, pdf=False)) is None
    assert one(record(3, title, bundle="TEXT")) is None
    assert one(record(4, title, fmt="application/zip")) is None
    assert one(record(5, title, host="cdn.elsewhere.org")) is None       # foreign host
    assert one(record(6, title, deleted=True)) is None
    assert one(record(7, title, access="restrictedAccess")) is None
    assert one(record(8, title, access="embargoedAccess (2 Years)")) is None
    assert one(record(9, title, access=None)) is None                     # open value required
    assert one(record(10, title, dc__date__embargo="2031-01-01")) is None
    assert one(record(11, title, dc__date__embargo="2020-01-01"))
    assert one(record(12, title, dc__date__embargo="until further notice")) is None
    assert one(record(13, title, dc__rights="info:eu-repo/semantics/closedAccess")) is None
    assert one(record(15, title, dc__rights="http://purl.org/coar/access_right/c_16ec")) is None
    opened = one(record(16, title, dc__rights="http://purl.org/coar/access_right/c_abf2"))
    assert opened and "coar" not in opened["license_evidence"]
    auburn = dict(CFG, open_access={"field": "dc.embargo.status", "pattern": "^NOT_EMBARGOED$"},
                  ignore_fields=["dc.embargo.length"])
    assert one(record(17, title, access=None, dc__embargo__status="NOT_EMBARGOED",
                      dc__embargo__length="MONTHS_WITHHELD:12",
                      dc__embargo__enddate="2026-08-06"), auburn)
    assert one(record(18, title, access=None, dc__embargo__status="EMBARGOED",
                      dc__embargo__enddate="2031-08-05"), auburn) is None
    assert one(record(19, title, access=None, dc__embargo__status="NOT_EMBARGOED",
                      dc__embargo__length="MONTHS_WITHHELD:12")) is None   # field not reviewed
    # an abstract that talks about restricted access is not an access statement
    assert one(record(14, title, dc__description__abstract="We study restricted access roads."))


def test_document_types():
    title = "Timber structures for multi-storey buildings"
    for kind in ("Doctoral Thesis", "Examensarbete för masterexamen", "Report", "masterThesis",
                 "Dissertação (Mestrado)", "info:eu-repo/semantics/doctoralThesis", "Bericht"):
        assert one(record(1, title, kind=kind)), kind
    for kind in ("Dataset", "Image", "Journal Article", "Presentation", "Article", "Other"):
        assert one(record(1, title, kind=kind)) is None, kind
    wide = dict(CFG, types="thesis|article", skip_types="dataset")
    assert one(record(1, title, kind="Article"), wide)["document_type"] == "journal-article"
    dedicated = dict(CFG, types="*")
    assert one(record(1, title, kind="Ph.D."), dedicated)["document_type"] == "thesis"
    assert one(record(1, title, kind="Dataset"), dedicated) is None


@pytest.mark.parametrize("title,lang_ok", [
    ("Geotechnical analysis of embankments", True),
    ("Reinforced concrete bridge decks under fatigue loading", True),
    ("Ground source heat pumps for residential buildings", True),
    ("Geotechnical analysis of slope stability in soft clay", True),
    ("Urban planning and housing policy in Gothenburg", True),
    ("A deep learning approach to protein folding", False),
    ("Quantum error correction on superconducting circuits", False),
    ("Supply chain centralisation in healthcare", False),
    ("Building a compiler for a functional language", False),
    ("Building trust in open source communities", False),
    ("Building energy simulation of a school", True),
    ("Building envelope retrofit strategies", True),
    ("Structural batteries for electric vehicles", False),
    ("Concrete examples of bridge financing in venture capital", False),
])
def test_relevance_gate_in_several_languages(title, lang_ok):
    assert bool(one(record(1, title))) is lang_ok, title


def test_gate_languages_come_from_the_repository_config():
    finnish = "Betonirakenteiden korjausrakentaminen"
    portuguese = "Reabilitação de edifícios de alvenaria"
    english = dict(CFG, languages=["en"])
    assert one(record(1, finnish), english) is None
    assert one(record(1, portuguese), english) is None
    assert one(record(1, finnish, lang="fin"), dict(CFG, languages=["fi"]))
    assert one(record(1, portuguese, lang="por"), dict(CFG, languages=["pt"]))
    assert one(record(1, portuguese, lang=None), dict(CFG, languages=["pt"]))   # unknown: all
    for title, lang in (("Bemessung von Stahlbetonbauteilen unter Brandbeanspruchung", "ger"),
                        ("Tragwerksplanung im Holzbau", "de"),
                        ("Energieffektivisering av flerbostadshus med värmepump", "swe")):
        assert one(record(1, title, lang=lang))["language"] in ("de", "sv")
    # a stated language selects that language's terms only
    assert one(record(1, "Parallel algorithms on multi-core architecture", lang="eng"),
               dict(CFG, languages=["en", "fr"])) is None
    assert one(record(1, "Architecture et urbanisme à Lyon", lang="fra"),
               dict(CFG, languages=["en", "fr"]))


def test_dedicated_sets_departments_and_dewey_classes_pass_without_a_term():
    plain = "Majnabbe"
    assert one(record(1, plain)) is None
    assert one(record(1, plain), setspec="com_civil")
    assert one(record(1, plain, dc__contributor__department=(
        "Chalmers / Department of Architecture and Civil Engineering (ACE)")))
    assert one(record(1, plain, dc__subject__ddc="600 | Technik::624 | Ingenieurbau"))
    assert one(record(1, plain, dc__subject__ddc="ddc:720"))
    assert one(record(1, plain, dc__subject__ddc="620 | Ingenieurwissenschaften")) is None
    assert one(record(1, plain, dc__subject__ddc="004 | Informatik; 1624 items")) is None
    # soils and microbes are civil engineering in a dedicated set, not elsewhere
    soil = "Soil rock interfaces: sealing strategies"
    assert one(record(1, soil), setspec="com_civil") and one(record(1, soil)) is None
    # a subject with no building reading never passes, even in a dedicated set
    assert one(record(1, "Protein crystal structure of a concrete enzyme"),
               setspec="com_civil") is None


@pytest.mark.parametrize("rights,tag", [
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by/4.0/"}, "cc-by"),
    ({"dc__rights__uri": "http://creativecommons.org/licenses/by-sa/4.0/"}, "cc-by-sa"),
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by/4.0/",
      "dc__rights__license": "CC BY 4.0 International"}, "cc-by"),
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by/4.0/",
      "dc__rights__license": "CC BY-NC 4.0 International"}, "unverified"),   # conflict
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by/4.0/",
      "dc__rights": "No reuse without permission"}, "unverified"),
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by-nc-nd/4.0/"}, "cc-by-nc-nd"),
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by-nc/4.0/",
      "dc__rights__license": "CC BY-NC 4.0 International"}, "cc-by-nc"),
    ({"dc__rights__uri": ["https://creativecommons.org/licenses/by-nc/4.0/",
                          "https://creativecommons.org/licenses/by/4.0/"]}, "unverified"),
    ({"dc__rights__uri": "http://rightsstatements.org/page/InC-NC/1.0/",
      "dc__rights__license": "In Copyright - Non-Commercial Use Permitted"}, "unverified"),
    ({"dc__rights": "All rights reserved"}, "unverified"),
    ({"dc__rights": "Creative Commons Attribution 4.0"}, "unverified"),      # prose only
    # Codex round 1: negated, contradictory or unrecognised prose beside a canonical URL
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by/4.0/",
      "dc__rights": "This work is not licensed under Creative Commons"}, "unverified"),
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by/4.0/",
      "dc__rights": "Creative Commons Attribution. All rights reserved."}, "unverified"),
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by/4.0/",
      "dc__rights": "CC BY applies to the text only; figures are excluded"}, "unverified"),
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by/4.0/",
      "dc__rights": "Attribution-ShareAlike 4.0 International"}, "unverified"),  # other licence
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by-nc-nd/4.0/",
      "dc__rights": "Creative Commons, but all rights reserved"}, "unverified"),
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by-nc-nd/4.0/",
      "dc__rights": "Attribution 4.0 International"}, "unverified"),
    ({"dc__rights__uri": "http://creativecommons.org/licenses/by/3.0/de/",
      "dc__rights__license": ["Attribution 3.0 Germany", "CC BY 3.0 DE"]}, "cc-by"),
    ({"dc__rights__uri": ["https://creativecommons.org/licenses/by/4.0/",
                          "https://creativecommons.org/licenses/by/4.0"]}, "cc-by"),
    ({"dc__rights__uri": "https://creativecommons.org/licenses/by-nc-nd/4.0",
      "dc__rights": "Attribution-NonCommercial-NoDerivatives 4.0 International"},
     "cc-by-nc-nd"),
    ({"dc__rights__uri": "http://creativecommons.org/licenses/by-nc-nd/3.0/us/",
      "dc__rights": "Attribution-NonCommercial-NoDerivs 3.0 United States"}, "cc-by-nc-nd"),
    ({}, "unverified"),
])
def test_licence_classes_fail_closed(rights, tag):
    entry = one(record(1, "Timber structures for multi-storey buildings", **rights))
    assert entry["license"] == tag and entry["license"] in lint_registry.LICENSES
    assert ("license_url" in entry) == (tag != "unverified")
    if rights:
        first = next(iter(rights.values()))
        first = first[0] if isinstance(first, list) else first
        assert first[:12] in entry["license_evidence"]
    else:
        assert "states no rights" in entry["license_evidence"]
    assert "openAccess" not in entry["license_evidence"]


def test_parse_page_outcomes():
    recs, token = find_repo.parse_page(page([record(1, "a"), record(2, "b", deleted=True)],
                                            "xoai///set/100"), has_token=False)
    assert len(recs) == 1 and token == "xoai///set/100"
    assert find_repo.parse_page(error("noRecordsMatch"), has_token=False) == ([], "")
    with pytest.raises(find_repo.Unexpected):
        find_repo.parse_page(error("noRecordsMatch"), has_token=True)
    with pytest.raises(LookupError):
        find_repo.parse_page(error("badResumptionToken"), has_token=True)
    for body in (b"<html>Just a moment...</html>", b"not xml", page([]),
                 b'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"></OAI-PMH>',
                 error("badArgument")):
        with pytest.raises(find_repo.Unexpected):
            find_repo.parse_page(body, has_token=False)


def test_licence_names_are_recognised_only_as_whole_statements():
    kind = find_repo.licence_name_kind
    assert kind("CC BY 4.0 International") == "by" and kind("cc-by") == "by"
    assert kind("Creative Commons Attribution 4.0 International License") == "by"
    assert kind("Attribution-NonCommercial-ShareAlike 4.0 International") == "by-nc-sa"
    assert kind("CC BY-NC-ND 4.0 International") == "by-nc-nd"
    assert kind("CC0 1.0 Universal") == "zero"
    for text in ("This work is not licensed under Creative Commons", "All rights reserved",
                 "Creative Commons Attribution. All rights reserved.", "Creative Commons",
                 "CC BY except where noted", "Attribution required", "CC BY 4.0 Mars",
                 "In Copyright - Non-Commercial Use Permitted"):
        assert kind(text) is None, text


def test_another_metadata_format_is_unexpected_not_an_empty_page():
    dc = ('<record><header><identifier>oai:x:1</identifier></header><metadata>'
          '<oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/" '
          'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Concrete bridges</dc:title>'
          "</oai_dc:dc></metadata></record>")
    with pytest.raises(find_repo.Unexpected, match="not xoai"):
        find_repo.parse_page(page([dc]), has_token=False)


# --------------------------------------------------------------------------------------------
# rotation
class Calls(list):
    robots: list


def _setup(monkeypatch, tmp_path, answers, repos=None, known=None, robots=None, policy=None,
           ai_opt_out=None):
    known = known or (set(), set(), set())
    calls, queue = Calls(), iter(answers)

    def get(url, **kwargs):
        base, _, query = url.partition("?")
        calls.append((base, dict(parse_qsl(query))))
        assert "nekaise-corpus" in kwargs["headers"]["User-Agent"]
        assert kwargs["allow_redirects"] is False
        item = next(queue)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, SimpleNamespace):
            return item
        return SimpleNamespace(status_code=200, content=item, headers={})

    monkeypatch.setattr(find_repo.requests, "get", get)
    sleeps = []
    monkeypatch.setattr(find_repo.time, "sleep", sleeps.append)
    find_repo._last.clear()
    monkeypatch.setattr(find_repo, "load_policy", lambda: policy or {})
    robots_calls = []

    def decision(url):
        robots_calls.append(url)
        answer = robots(url) if robots else (True, None)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(find_repo.robots_policy, "decision", decision)
    monkeypatch.setattr(find_repo.robots_policy, "ai_training_refused",
                        lambda url: ai_opt_out(url) if ai_opt_out else None)
    calls.robots = robots_calls
    monkeypatch.setattr(find_repo, "load_config", lambda: repos or {"example": CFG})
    monkeypatch.setattr(find_repo.dedup, "open_keys",
                        lambda: find_repo.dedup.from_sets(*known))
    appended = []
    monkeypatch.setattr(find_repo.registry, "append_entries", appended.extend)
    files = {name: tmp_path / name for name in ("next", "exhausted", "hold")}
    monkeypatch.setenv("NEKAISE_ROTATION_NEXT_FILE", str(files["next"]))
    monkeypatch.setenv("NEKAISE_BACKEND_EXHAUSTED_FILE", str(files["exhausted"]))
    monkeypatch.setenv("NEKAISE_ROTATION_HOLD_FILE", str(files["hold"]))
    return calls, sleeps, appended, files


def _run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["find_repo.py", *argv])
    find_repo.main()


def _next(files):
    return json.loads(files["next"].read_text())


def test_walk_pages_sets_then_a_watch_state(monkeypatch, tmp_path):
    today = datetime.now(timezone.utc).date()
    pages = [page([record(1, "Majnabbe"), record(2, "Concrete slab bridges")], "tok1"),
             page([record(3, "Timber frames")], ""),
             page([record(4, "Quantum circuits"), record(5, "Steel bridges in fatigue")], "")]
    known = ({f"https://repo.example.edu/bitstreams/{UUID.format(3)}/download"}, set(), set())
    calls, sleeps, appended, files = _setup(monkeypatch, tmp_path, pages, known=known)
    _run(monkeypatch, "--cursor", "START", "--pages", "2", "--append")
    assert [c[1] for c in calls] == [
        {"verb": "ListRecords", "metadataPrefix": "xoai", "set": "com_civil"},
        {"verb": "ListRecords", "resumptionToken": "tok1"}]
    assert len(sleeps) == 1 and 3.9 < sleeps[0] <= 4.0       # the repository's crawl delay
    assert len(calls.robots) == 2 and "resumptionToken=tok1" in calls.robots[1]
    assert [e["title"] for e in appended] == ["Majnabbe", "Concrete slab bridges"]  # 3 is known
    state = _next(files)["s"]["example"]
    assert state == {"i": 1, "d": today.isoformat()}

    calls, _, appended, files = _setup(monkeypatch, tmp_path, pages[2:])
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"example": state}}), "--append")
    assert calls[0][1] == {"verb": "ListRecords", "metadataPrefix": "xoai", "set": "col_all"}
    assert [e["title"] for e in appended] == ["Steel bridges in fatigue"]    # gate in col_all
    done = _next(files)["s"]["example"]
    assert done == {"i": 0, "w": today.isoformat(),
                    "p": (today - timedelta(days=1)).isoformat()}
    assert not files["exhausted"].exists() and not files["hold"].exists()


def test_watch_waits_then_harvests_from_the_previous_pass_date(monkeypatch, tmp_path):
    today = datetime.now(timezone.utc).date()
    recent = {"i": 0, "w": (today - timedelta(days=find_repo.WATCH_DAYS - 1)).isoformat(),
              "p": "2026-09-30"}
    calls, _, _, files = _setup(monkeypatch, tmp_path, [])
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"example": recent}}))
    assert calls == [] and _next(files)["s"]["example"] == recent

    due = dict(recent, w=(today - timedelta(days=find_repo.WATCH_DAYS)).isoformat())
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [error("noRecordsMatch"), page([record(9, "Masonry arches")])])
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"example": due}}), "--append")
    assert [c[1] for c in calls] == [
        {"verb": "ListRecords", "metadataPrefix": "xoai", "set": "com_civil",
         "from": "2026-09-30"},
        {"verb": "ListRecords", "metadataPrefix": "xoai", "set": "col_all",
         "from": "2026-09-30"}]
    assert [e["title"] for e in appended] == ["Masonry arches"]
    assert _next(files)["s"]["example"]["w"] == today.isoformat()


def test_round_robin_reads_other_repositories_next(monkeypatch, tmp_path):
    repos = _two(("aaa", "bbb", "ccc"))
    answers = [page([record(1, "Report A", host="ccc.example.edu")], "t"),
               page([record(2, "Report B", host="aaa.example.edu")], "t")]
    calls, _, appended, files = _setup(monkeypatch, tmp_path, answers, repos=repos)
    _run(monkeypatch, "--cursor", json.dumps({"r": 2, "s": {}}), "--repos", "2", "--pages", "1",
         "--append")
    assert [c[0] for c in calls] == ["https://ccc.example.edu/oai/request",
                                     "https://aaa.example.edu/oai/request"]
    cursor = _next(files)
    assert cursor["r"] == 1 and set(cursor["s"]) == {"aaa", "ccc"}
    assert {e["source"] for e in appended} == {"repo_ccc", "repo_aaa"}


@pytest.mark.parametrize("answer", [
    SimpleNamespace(status_code=503, content=b"", headers={}),
    b"<html><title>Just a moment...</title></html>",
    page([]),
    requests.ConnectionError("down"),
])
def test_an_unexpected_answer_keeps_that_repositorys_state(monkeypatch, tmp_path, answer):
    state = {"i": 1, "t": "tok9", "d": "2026-10-01"}
    cursor = json.dumps({"r": 0, "s": {"example": state}})
    _, _, appended, files = _setup(monkeypatch, tmp_path, [answer])
    _run(monkeypatch, "--cursor", cursor, "--append")
    assert appended == [] and not files["hold"].exists()
    assert _next(files) == {"r": 0, "s": {"example": state}}   # state kept, retried next turn


def test_one_failing_repository_does_not_block_the_other(monkeypatch, tmp_path):
    repos = _two()
    answers = [SimpleNamespace(status_code=500, content=b"", headers={}),
               page([record(2, "Report B", host="bbb.example.edu")], "t")]
    _, _, appended, files = _setup(monkeypatch, tmp_path, answers, repos=repos)
    _run(monkeypatch, "--cursor", "START", "--repos", "2", "--pages", "1", "--append")
    assert [e["title"] for e in appended] == ["Report B"]
    cursor = _next(files)
    assert set(cursor["s"]) == {"bbb"} and not files["hold"].exists()


def test_a_rejected_token_restarts_the_set_once(monkeypatch, tmp_path):
    state = {"i": 0, "t": "stale", "d": "2026-10-01"}
    answers = [error("badResumptionToken"), page([record(1, "Bridge report")], "fresh")]
    calls, _, appended, files = _setup(monkeypatch, tmp_path, answers)
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"example": state}}), "--pages", "2",
         "--append")
    assert calls[1][1] == {"verb": "ListRecords", "metadataPrefix": "xoai", "set": "com_civil"}
    assert len(appended) == 1 and _next(files)["s"]["example"]["t"] == "fresh"

    _, _, appended, files = _setup(monkeypatch, tmp_path, [error("badResumptionToken")] * 2)
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"example": state}}), "--pages", "3",
         "--append")
    assert appended == [] and _next(files)["s"]["example"] == state


def _two(keys=("aaa", "bbb")):
    return {key: dict(copy.deepcopy(CFG), source=f"repo_{key}", sets=["s"], all_sets=["s"],
                      hosts=[f"{key}.example.edu"],
                      fulltext_pattern=rf"^https://{key}\.example\.edu/bitstreams/"
                                       r"[0-9a-f-]{36}/download$",
                      oai=f"https://{key}.example.edu/oai/request") for key in keys}


def test_a_failed_repository_reserves_nothing_for_the_next_one(monkeypatch, tmp_path):
    # aaa lists "Shared thesis" and then fails on its second page; bbb holds the same work
    # (same title) and is complete after one page: bbb must propose it (Codex round 1)
    answers = [page([record(1, "Shared thesis", host="aaa.example.edu")], "t2"),
               SimpleNamespace(status_code=500, content=b"", headers={}),
               page([record(2, "Shared thesis", host="bbb.example.edu")], "")]
    _, _, appended, files = _setup(monkeypatch, tmp_path, answers, repos=_two())
    _run(monkeypatch, "--cursor", "START", "--repos", "2", "--pages", "2", "--append")
    assert [(e["source"], e["title"]) for e in appended] == [("repo_bbb", "Shared thesis")]
    cursor = _next(files)["s"]
    assert "aaa" not in cursor and cursor["bbb"]["w"]

    # an ACCEPTED repository's entries do count for the next one
    answers = [page([record(1, "Shared thesis", host="aaa.example.edu")], ""),
               page([record(2, "Shared thesis", host="bbb.example.edu")], "")]
    _, _, appended, _ = _setup(monkeypatch, tmp_path, answers, repos=_two())
    _run(monkeypatch, "--cursor", "START", "--repos", "2", "--append")
    assert [e["source"] for e in appended] == ["repo_aaa"]


def test_an_oai_dc_answer_keeps_the_state_and_never_completes_history(monkeypatch, tmp_path):
    dc = ('<record><header><identifier>oai:x:1</identifier></header><metadata>'
          '<oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"/>'
          "</metadata></record>")
    state = {"i": 1, "d": "2026-10-01"}
    _, _, appended, files = _setup(monkeypatch, tmp_path, [page([dc], "")])
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"example": state}}), "--append")
    assert appended == [] and _next(files)["s"]["example"] == state


@pytest.mark.parametrize("robots,needle", [
    (lambda url: (False, None), "robots.txt disallows"),
    (lambda url: find_repo.robots_policy.RobotsUnavailable("HTTP 503"), "unavailable"),
    (lambda url: (True, 120.0), "Crawl-delay"),
])
def test_robots_is_checked_before_the_request(monkeypatch, tmp_path, capsys, robots, needle):
    state = {"i": 0, "t": "tok", "d": "2026-10-01"}
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [], robots=robots)
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"example": state}}), "--append")
    assert calls == [] and appended == []                       # nothing was requested
    assert calls.robots[0].startswith("https://repo.example.edu/oai/request?verb=ListRecords")
    assert _next(files)["s"]["example"] == state and needle in capsys.readouterr().err


def test_an_ai_training_opt_out_added_later_skips_the_repository(monkeypatch, tmp_path,
                                                                 capsys):
    state = {"i": 0, "t": "tok", "d": "2026-10-01"}
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [], ai_opt_out=lambda url: "Disallow for AI crawler claudebot")
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"example": state}}), "--append")
    assert calls == [] and appended == [] and _next(files)["s"]["example"] == state
    assert "opts out of AI training" in capsys.readouterr().err


def test_rep_rows_take_the_loaders_robots_checked_path():
    assert build_corpus.is_robots_checked_row("rep-chalmers-odr-x")
    assert not build_corpus.is_programme_row("rep-chalmers-odr-x")


def test_a_robots_crawl_delay_above_the_configured_one_paces_the_requests(monkeypatch,
                                                                          tmp_path):
    answers = [page([record(1, "Timber frames")], "t"), page([record(2, "Steel frames")], "t")]
    _, sleeps, _, _ = _setup(monkeypatch, tmp_path, answers, robots=lambda url: (True, 11))
    _run(monkeypatch, "--cursor", "START", "--pages", "2")
    assert len(sleeps) == 1 and 10.9 < sleeps[0] <= 11.0


def test_redirects_are_followed_by_hand_and_checked_per_hop(monkeypatch, tmp_path, capsys):
    def redirect(to):
        return SimpleNamespace(status_code=302, content=b"", headers={"location": to})

    # a same-host redirect is followed after its own robots check and pacing
    answers = [redirect("/server/oai/request?verb=ListRecords&metadataPrefix=xoai&set=com_civil"),
               page([record(1, "Timber frames")], "t")]
    calls, sleeps, appended, _ = _setup(monkeypatch, tmp_path, answers)
    _run(monkeypatch, "--cursor", "START", "--pages", "1", "--append")
    assert [c[0] for c in calls] == ["https://repo.example.edu/oai/request",
                                     "https://repo.example.edu/server/oai/request"]
    assert len(calls.robots) == 2 and "/server/oai/request" in calls.robots[1]
    assert len(sleeps) == 1 and len(appended) == 1

    # a redirect the robots file disallows, to another host, or to http is never requested
    for target, robots in (
            ("/login?next=oai", lambda url: ("/login" not in url, None)),
            ("https://sso.elsewhere.org/oai", None),
            ("http://repo.example.edu/oai/request", None)):
        calls, _, appended, files = _setup(monkeypatch, tmp_path, [redirect(target)],
                                           robots=robots)
        _run(monkeypatch, "--cursor", "START", "--append")
        assert len(calls) == 1 and appended == [] and _next(files)["s"] == {}, target
    assert "unreviewed destination" in capsys.readouterr().err


def test_a_suspended_host_or_an_unavailable_policy_makes_no_request(monkeypatch, tmp_path):
    rule = {"repo.example.edu": {"status": "suspended", "reason": "x",
                                 "decided_at": "2026-10-12"}}
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [], policy=rule)
    _run(monkeypatch, "--cursor", "START", "--append")
    assert calls == [] and calls.robots == [] and appended == [] and _next(files)["s"] == {}

    files["next"].unlink()
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [])
    monkeypatch.setattr(find_repo, "load_policy",
                        lambda: (_ for _ in ()).throw(RuntimeError("no pinned policy")))
    _run(monkeypatch, "--cursor", "START", "--append")
    assert calls == [] and appended == []
    assert files["hold"].exists() and not files["next"].exists()


def test_cursor_forms_and_removed_repositories(monkeypatch, tmp_path):
    assert find_repo.parse_cursor("START") == (0, {})
    for bad in ("END", "{}", '{"r": -1, "s": {}}', '{"r": 0, "s": {"x": {"i": "0"}}}',
                '{"r": 0, "s": {"x": {"i": 0, "w": "soon"}}}', '{"r": true, "s": {}}'):
        with pytest.raises(ValueError):
            find_repo.parse_cursor(bad)
    state = {"i": 0, "w": date.today().isoformat(), "p": "2026-10-01"}
    _, _, _, files = _setup(monkeypatch, tmp_path, [])
    _run(monkeypatch, "--cursor", json.dumps({"r": 5, "s": {"example": state, "gone": state}}))
    assert set(_next(files)["s"]) == {"example"}     # a removed repository's state is dropped


# --------------------------------------------------------------------------------------------
# other platforms: recorded OAI pages (tests/fixtures/find_repo, personal names and abstracts
# removed) read with isolated configs; one test reads them with the reviewed live configs
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "find_repo"
OPEN = "info:eu-repo/semantics/openAccess"
PURE = dict(copy.deepcopy(CFG), platform="pure-mods", languages=["en", "da"],
            source="repo_pure_x", oai="https://vbn.aau.dk/ws/oai", hosts=["vbn.aau.dk"],
            fulltext_pattern=r"^https://vbn\.aau\.dk/ws/files/[0-9]+/[^/?#]+$",
            skip_files="supplement|appendi", sets=["publications:withFiles"], all_sets=[],
            relevant_fields={"pure.organisation": "Built Environment|Structural Mechanics"},
            types="article|report|thesis", skip_types="review|editorial",
            open_access={"field": "mods.accessCondition", "pattern": f"^{OPEN}$"})
OAI_DC = dict(copy.deepcopy(CFG), platform="oai-dc", languages=["de", "en"],
              source="repo_dc_x", oai="https://kluedo.ub.rptu.de/oai",
              hosts=["kluedo.ub.rptu.de"],
              fulltext_pattern=r"^https://kluedo\.ub\.rptu\.de/files/[0-9]+/[^/?#]+\.pdf$",
              sets=["ddc:624"], all_sets=["ddc:624"], types="thesis|article")
OAI_DC.pop("open_access")
OAI_DC.pop("relevant_fields")
PROJECTS = dict(copy.deepcopy(OAI_DC), source="repo_dc_y", languages=["en", "da"],
                oai="https://vbn.aau.dk/ws/oai", hosts=["vbn.aau.dk"],
                fulltext_pattern=r"^https://vbn\.aau\.dk/ws/files/[0-9]+/[^/?#]+\.pdf$",
                skip_files="bedoemmelse|forside|tegninger", sets=["s"], all_sets=[],
                types="*", relevant_fields={"dc.relation.education": "Civil Engineering|"
                                                                      "Building Industry"})
XMD = dict(copy.deepcopy(CFG), platform="xmetadissplus", languages=["de", "en"],
           source="repo_xmd_x", oai="https://publications.rwth-aachen.de/oai2d",
           hosts=["publications.rwth-aachen.de"],
           fulltext_pattern=r"^https://publications\.rwth-aachen\.de/record/[0-9]+/files/"
                            r"[^/?#]+\.pdf$",
           sets=["dnbdelivery"], all_sets=[], types="thesis|report|conferenceobject",
           relevant_fields={"thesis.degree.grantor.department": "^Fak0[23]$"},
           open_access={"field": "ddb.access", "pattern": "^free$"})
NOTT = "repository.nottingham.ac.uk"
METS = dict(copy.deepcopy(CFG), platform="dspace-mets", languages=["en"],
            source="repo_mets_x", oai=f"https://{NOTT}/server/oai/request", hosts=[NOTT],
            fulltext_pattern=r"^https://repository\.nottingham\.ac\.uk/bitstreams/"
                             r"[0-9a-f-]{36}/download$",
            sets=["col_theses"], all_sets=[], types="thesis",
            relevant_fields={"dc.relation.orgunit": "Architecture and Built Environment"},
            ignore_values={"dspace.accessStatus": "unknown"})
METS.pop("open_access")
LUND = dict(copy.deepcopy(CFG), platform="lund-mods", languages=["sv", "en"],
            source="repo_lund_x", oai="https://lup.lub.lu.se/student-papers/oai",
            hosts=["lup.lub.lu.se"],
            fulltext_pattern=r"^https://lup\.lub\.lu\.se/student-papers/record/[0-9]+/file/"
                             r"[0-9]+\.pdf$",
            sets=["Technology"], all_sets=[], types="*",
            relevant_fields={"lup.department": "Civil Engineering|Architecture and Built"})
LUND.pop("open_access")


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class Titles(dict):
    """{record title: entry or None}, looked up by an unambiguous title prefix."""

    def __getitem__(self, prefix):
        keys = [k for k in self if k.startswith(prefix)]
        assert len(keys) == 1, (prefix, list(self))
        return dict.__getitem__(self, keys[0])

    def none(self) -> bool:
        return all(v is None for v in self.values())


def read_all(text: str, cfg: dict, setspec: str = "x") -> Titles:
    records, token = find_repo.parse_page(text.encode(), has_token=False,
                                          platform=cfg["platform"])
    assert token == "tok/2"
    out = Titles()
    for element in records:
        fields, _ = find_repo.adapter_of(cfg).read(element, TODAY)
        out[fields["dc.title"][0]] = find_repo.candidate(element, "x", cfg, TODAY, setspec)
    return out


def test_new_platforms_validate_and_each_names_its_metadata_format():
    assert set(find_repo.PLATFORMS) == set(find_repo.ADAPTERS)
    assert {p: a.prefix for p, a in find_repo.ADAPTERS.items()} == {
        "dspace-xoai": "xoai", "oai-dc": "oai_dc", "pure-mods": "mods",
        "xmetadissplus": "xMetaDissPlus", "dspace-mets": "mets", "lund-mods": "mods"}
    # one platform reads a second format in step with the first
    assert {p: a.supplement[0] for p, a in find_repo.ADAPTERS.items() if a.supplement} == {
        "dspace-mets": "dim"}
    for cfg in (PURE, OAI_DC, PROJECTS, XMD, METS, LUND):
        assert find_repo.validate({"repositories": {"x": cfg}}) == [], cfg["platform"]
    for bad, needle in (("(", "skip_files"), ("*", "skip_files cannot")):
        errors = find_repo.validate({"repositories": {"x": dict(PURE, skip_files=bad)}})
        assert any(needle in e for e in errors), errors
    # a page in another format than the repository's platform is never an empty page
    with pytest.raises(find_repo.Unexpected, match="not mods"):
        find_repo.parse_page(fixture("oai_dc_kluedo_page.xml").encode(), has_token=False,
                             platform="pure-mods")
    with pytest.raises(find_repo.Unexpected, match="not oai_dc"):
        find_repo.parse_page(page([record(1, "Concrete bridges")]), has_token=False,
                             platform="oai-dc")


def test_pure_mods_takes_open_free_pdfs_and_the_files_own_licence():
    got = read_all(fixture("pure_mods_page.xml"), PURE)
    stress = got["The impact of stress and life style facto"]
    # the first PDF is supplemental material: skip_files takes the article itself
    assert stress["url"].endswith("_Green_Open_Access.pdf")
    assert stress["license"] == "cc-by-nc-nd" and "license_url" not in stress
    assert "Pure file licence key cc_by_nc_nd" in stress["license_evidence"]
    assert stress["persistent_id"] == "doi:10.1177/14034948211060815"
    assert stress["document_type"] == "journal-article" and stress["language"] == "en"
    heat = got["A methodology to estimate space heating a"]
    assert heat["license"] == "cc-by" and heat["topic"] == "building_energy"
    damage = got["Damage Localization and Quantification of"]
    assert damage["license"] == "unverified" and "states no rights" in damage[
        "license_evidence"]
    # restrictedAccess on the record (its file says FREE / open): fail closed
    assert got["Computational Fluid Dynamics and Room Air"] is None
    assert got["Koblingspunkter"] is None             # another faculty, no AEC title term
    for entry in filter(None, got.values()):
        assert not lint_registry.entry_errors(entry, "repositories.yaml")
        assert registry.shard_filename(entry["id"]) == "repositories.yaml"


def _heat_record(old: str, new: str) -> dict | None:
    """The 'methodology' record of the recorded MODS page with one edit."""
    text = fixture("pure_mods_page.xml")
    start = text.index("A methodology to estimate space heating")
    head, record_, tail = text[:start], text[start:], ""
    end = record_.index("</record>")
    record_, tail = record_[:end], record_[end:]
    assert old in record_, old
    return read_all(head + record_.replace(old, new) + tail, PURE)[
        "A methodology to estimate space heating a"]


LICENCE = ('<mods:note type="license" typeURI="/dk/atira/pure/core/document/licenses" '
           'xlink:type="simple">cc_by</mods:note>')
ACCESS = ('<mods:note type="access" typeURI="/dk/atira/pure/core/openaccesspermission" '
          'xlink:type="simple">open</mods:note>')


@pytest.mark.parametrize("old,new,expect", [
    ('<mods:note type="visibility" xlink:type="simple">FREE</mods:note>',
     '<mods:note type="visibility" xlink:type="simple">CAMPUS</mods:note>', None),
    ('<mods:note type="visibility" xlink:type="simple">FREE</mods:note>', "", None),
    (ACCESS, ACCESS.replace(">open<", ">embargoed<")
     + '<mods:note type="embargo end" xlink:type="simple">2999-01-01</mods:note>', None),
    (ACCESS, ACCESS.replace(">open<", ">embargoed<")
     + '<mods:note type="embargo end" xlink:type="simple">2020-01-01</mods:note>', "cc-by"),
    (ACCESS, ACCESS.replace(">open<", ">embargoed<"), None),          # no end date
    (ACCESS, ACCESS.replace(">open<", ">embargoed<")
     + '<mods:note type="embargo end" xlink:type="simple">soon</mods:note>', None),
    # impossible dates are no end date (Codex r1)
    (ACCESS, ACCESS.replace(">open<", ">embargoed<")
     + '<mods:note type="embargo end" xlink:type="simple">2020-99-99</mods:note>', None),
    (ACCESS, ACCESS.replace(">open<", ">embargoed<")
     + '<mods:note type="embargo end" xlink:type="simple">2020-02-30</mods:note>', None),
    (ACCESS, ACCESS.replace(">open<", ">embargoed<")
     + '<mods:note type="embargo end" xlink:type="simple">2020-01-01</mods:note>'
     + '<mods:note type="embargo end" xlink:type="simple">2020-02-01</mods:note>', None),
    (ACCESS, ACCESS.replace(">open<", ">closed<"), None),
    (ACCESS, "", None),
    ("<mods:internetMediaType>application/pdf</mods:internetMediaType>",
     "<mods:internetMediaType>application/zip</mods:internetMediaType>", None),
    (f'type="{OPEN}"', 'type="info:eu-repo/semantics/embargoedAccess"', None),
    (f'<mods:accessCondition xlink:type="simple" type="{OPEN}"></mods:accessCondition>', "",
     None),                                                   # no access condition: closed
    (LICENCE, LICENCE.replace(">cc_by<", ">cc_by_4_0<"), "cc-by 4.0"),
    (LICENCE, LICENCE.replace(">cc_by<", ">cc_by_nc_sa<"), "cc-by-nc-sa"),
    (LICENCE, LICENCE.replace(">cc_by<", ">cc0<"), "cc0"),
    (LICENCE, LICENCE.replace(">cc_by<", ">unspecified<"), "unverified"),
    (LICENCE, LICENCE.replace(">cc_by<", ">cc_by_nd_sa<"), "unverified"),
    (LICENCE, LICENCE.replace("/licenses", "/otherlicences"), "unverified"),
    (LICENCE, LICENCE + LICENCE.replace(">cc_by<", ">cc_by_nc<"), "unverified"),
    (LICENCE, "", "unverified"),
    # Codex round 2: access `open` with an embargo end must still respect the date
    (ACCESS, ACCESS + '<mods:note type="embargo end" xlink:type="simple">2999-01-01'
     '</mods:note>', None),
    (ACCESS, ACCESS + '<mods:note type="embargo end" xlink:type="simple">2020-02-30'
     '</mods:note>', None),
    (ACCESS, ACCESS + '<mods:note type="embargo end" xlink:type="simple">2020-01-01'
     '</mods:note>', "cc-by"),
    # ... text inside the access term, or another access condition, closes the record
    (f'type="{OPEN}"></mods:accessCondition>',
     f'type="{OPEN}">Restricted to campus users</mods:accessCondition>', None),
    (f'type="{OPEN}"></mods:accessCondition>',
     f'type="{OPEN}"></mods:accessCondition><mods:accessCondition '
     'type="use and reproduction">Only for registered users</mods:accessCondition>', None),
    # ... and a licence key is classified only from the enumerated vocabulary
    (LICENCE, LICENCE.replace(">cc_by<", ">cc_by_9_9<"), "unverified"),
    (LICENCE, LICENCE.replace(">cc_by<", ">cc_by_nc_nd_4_0<"), "cc-by-nc-nd"),
    (LICENCE, LICENCE.replace(">cc_by<", ">cc_by_2_5<"), "cc-by 2.5"),
    (LICENCE, LICENCE.replace(">cc_by<", ">cc_by_sa_nc<"), "unverified"),
])
def test_pure_files_and_licences_fail_closed(old, new, expect):
    entry = _heat_record(old, new)
    if expect is None:
        assert entry is None
        return
    tag, _, version = expect.partition(" ")
    assert entry["license"] == tag and tag in lint_registry.LICENSES
    if version:
        assert entry["license_url"] == f"https://creativecommons.org/licenses/by/{version}/"
    if tag == "unverified":
        assert "license_url" not in entry


def test_oai_dc_reads_identifiers_rights_and_dois():
    got = read_all(fixture("oai_dc_kluedo_page.xml"), OAI_DC, "ddc:624")
    old = got["Einsatz der dynamischen Simulation als Be"]
    assert old["url"] == "https://kluedo.ub.rptu.de/files/1218/dissertation_9.pdf"
    assert old["license"] == "unverified" and "KLUEDO-Leitlinien" in old["license_evidence"]
    assert old["document_type"] == "thesis" and old["language"] == "de"
    by = got["Ein methodischer Ansatz zur Bereitstellun"]
    assert by["license"] == "cc-by"            # 'Creative Commons 4.0 - Namensnennung (CC BY 4.0)'
    assert by["license_url"] == "https://creativecommons.org/licenses/by/4.0/deed.de"
    nc = got["Modellierung der Verteilung ungenutzter i"]
    assert nc["license"] == "cc-by-nc" and nc["persistent_id"] == "doi:10.26204/kluedo/6525"
    assert "openAccess" not in nc["license_evidence"]
    # a closed record is dropped; a URL on another host is not a full text
    text = fixture("oai_dc_kluedo_page.xml")
    closed = read_all(text.replace(OPEN, "info:eu-repo/semantics/closedAccess"), OAI_DC,
                      "ddc:624")
    assert closed.none()
    moved = read_all(text.replace("https://kluedo.ub.rptu.de/files/",
                                  "https://cdn.elsewhere.org/files/"), OAI_DC, "ddc:624")
    assert moved.none()
    # outside the dedicated set the term gate applies (German AEC terms in the title)
    gated = read_all(text, OAI_DC, "ddc:620")
    assert gated["Einsatz der dynamischen Simulation als Be"] is None
    assert gated["Modellierung der Verteilung ungenutzter i"]   # 'Abwasser'


ACCESS_RIGHTS = '<dcterms:accessRights xmlns:dcterms="http://purl.org/dc/terms/">{}' \
                '</dcterms:accessRights>'


@pytest.mark.parametrize("statement,kept", [
    (ACCESS_RIGHTS.format("Campus only"), False),                  # access prose: closed
    (ACCESS_RIGHTS.format(""), False),                             # blank statement: closed
    (ACCESS_RIGHTS.format("embargoed access"), False),
    (ACCESS_RIGHTS.format("open access"), True),                   # a recognised open term
    (ACCESS_RIGHTS.format("http://purl.org/coar/access_right/c_abf2"), True),
    (ACCESS_RIGHTS.format("http://purl.org/coar/access_right/c_14cb"), False),
    ("<dc:rights>info:eu-repo/semantics/openAccess; info:eu-repo/semantics/restrictedAccess"
     "</dc:rights>", False),                                       # every token is read
    ("<dc:rights>Open Access (restricted access to the appendix)</dc:rights>", False),
    # Codex round 6: every COAR access URI of a compound value is read too
    ("<dc:rights>info:eu-repo/semantics/openAccess; "
     "http://purl.org/coar/access_right/c_16ec</dc:rights>", False),
    ("<dc:rights>http://purl.org/coar/access_right/c_abf2; "
     "http://purl.org/coar/access_right/c_f1cf</dc:rights>", False),
    ("<dc:rights>http://purl.org/coar/access_right/c_abf2</dc:rights>", True),
])
def test_oai_dc_access_statements_fail_closed(statement, kept):
    """Codex round 5: an explicit access field must be a recognised open statement, and every
    access token of a rights / access value is read."""
    text = fixture("oai_dc_kluedo_page.xml").replace(
        "<dc:rights>info:eu-repo/semantics/openAccess</dc:rights>",
        f"<dc:rights>info:eu-repo/semantics/openAccess</dc:rights>{statement}")
    got = read_all(text, OAI_DC, "ddc:624")
    if kept:
        assert all(got.values())
    else:
        assert got.none()
    # the reviewed live KLUEDO configuration reads it the same way
    live = read_all(text, find_repo.load_config()["kluedo"], "ddc:624")
    assert (sum(1 for e in live.values() if e) == 3) == kept


def test_every_access_token_of_a_dspace_value_is_read():
    title = "Timber structures for multi-storey buildings"
    assert one(record(1, title, dc__rights="openAccess"))
    assert one(record(2, title, dc__rights="openAccess; restrictedAccess")) is None
    assert find_repo.open_statement("info:eu-repo/semantics/openAccess")
    assert find_repo.open_statement("free") and not find_repo.open_statement("free for staff")
    assert not find_repo.open_statement("?") and not find_repo.open_statement("Public")


def test_opus_licence_names_need_both_names_and_versions_to_agree():
    kind = find_repo.licence_name_kind
    assert kind("Creative Commons 4.0 - Namensnennung (CC BY 4.0)") == "by"
    assert kind("Creative Commons 4.0 - Namensnennung, nicht kommerziell, keine Bearbeitung "
                "(CC BY-NC-ND 4.0)") == "by-nc-nd"
    assert kind("Creative Commons 4.0 - Namensnennung, Weitergabe unter gleichen Bedingungen "
                "(CC BY-SA 4.0)") == "by-sa"
    assert kind("Namensnennung, nicht kommerziell 4.0 International") == "by-nc"
    for text in ("Creative Commons 4.0 - Namensnennung (CC BY-NC 4.0)",     # names disagree
                 "Creative Commons 3.0 - Namensnennung (CC BY 4.0)",        # versions disagree
                 "Creative Commons 4.0 - Namensnennung (CC BY)",            # no version
                 "Creative Commons 4.0 - Namensnennung (CC BY 4.0) gilt nicht",
                 "Creative Commons 4.0 - Lizenz nach Originalpublikation (CC BY 4.0)",
                 "Creative Commons 4.0 - Namensnennung, keine Bearbeitung, Weitergabe unter "
                 "gleichen Bedingungen (CC BY-ND-SA 4.0)"):
        assert kind(text) is None, text
    # a URL and a name for different licences stay unverified
    fields = {"dc.rights": ["Creative Commons 4.0 - Namensnennung (CC BY 4.0)",
                            "https://creativecommons.org/licenses/by-nc/4.0/deed.de"]}
    assert find_repo.licence_of(fields)[0] == "unverified"


def test_student_projects_skip_assessment_forms_and_gate_by_education():
    got = read_all(fixture("oai_dc_aau_projects_page.xml"), PROJECTS)
    bridge = got["Letbanebro over Djurslandmotorvejen"]
    assert bridge["url"].endswith("_Grundlag.pdf") and bridge["document_type"] == "thesis"
    assert bridge["language"] == "da" and bridge["license"] == "unverified"
    assert got["Byggeledelse - Kompetenceudvikling af frem"]["url"].endswith("_Kopi.pdf")
    # a graded assessment form is the only file of this record: never taken for the work
    assert got["Implementering af afsluttende forløbstest"] is None
    assert got["Aalborgs monumentale udvikling fra 1816 t"] is None      # History
    text = fixture("oai_dc_aau_projects_page.xml")
    renamed = text.replace(">Letbanebro over Djurslandmotorvejen<", ">Speciale<")
    entry = read_all(renamed, PROJECTS)["Speciale"]
    # a generic title is unique by construction (the round merger drops equal titles)
    assert entry["title"].startswith("Speciale [oai:pure.atira.dk:studentproject/")
    assert registry.norm(entry["title"]) != registry.norm("Speciale")


@pytest.mark.parametrize("title,generic", [
    ("Speciale", True), ("Master thesis", True), ("Masters thesis", True),
    ("Master's Thesis", True), ("Master’s thesis", True), ("Bachelor thesis", True),
    ("Bachelors project", True), ("Final report", True), ("Thesis 2", True),
    ("Afgangsprojekt", True), ("MASTER THESIS", True), ("Masterarbeit", True),
    ("Examensarbete", True), ("Tesis doctoral", True), ("Tesi doctoral", True),
    ("Master thesis on timber bridges", False), ("Report on concrete durability", False),
    ("Masterplan Aalborg", False), ("Examensarbete om betong", False),
])
def test_generic_titles_of_two_records_never_collide(title, generic):
    assert bool(find_repo.GENERIC_TITLE.fullmatch(registry.norm(title))) == generic
    text = fixture("oai_dc_aau_projects_page.xml")
    first = text.replace(">Letbanebro over Djurslandmotorvejen<", f">{title}<")
    second = first.replace("studentproject/faad907a", "studentproject/0000aaaa").replace(
        "/ws/files/225398959/", "/ws/files/999999999/")
    titles = {read_all(page_, PROJECTS)[title]["title"] for page_ in (first, second)}
    # two distinct records with the same generic title keep distinct dedup titles
    assert len({registry.norm(t) for t in titles}) == (2 if generic else 1), titles


def test_an_impossible_embargo_date_is_still_embargoed():
    assert find_repo._embargo_over("2020-01-01", TODAY)
    assert not find_repo._embargo_over("2999-01-01", TODAY)
    for value in ("2020-99-99", "2020-02-30", "2020-13-01"):
        assert not find_repo._embargo_over(value, TODAY), value
    assert one(record(1, "Timber structures for multi-storey buildings",
                      dc__date__embargo="2020-02-30")) is None


def test_xmetadissplus_upgrades_reviewed_http_transfers_and_needs_free_rights():
    got = read_all(fixture("xmetadissplus_rwth_page.xml"), XMD)
    concrete = got["Zum Einfluss der Kontaktzone bei der Mode"]
    assert concrete["url"] == ("https://publications.rwth-aachen.de/record/49915/files/"
                               "Meyer_Lars.pdf")                   # ddb:transfer said http://
    assert concrete["topic"] == "materials" and concrete["document_type"] == "thesis"
    assert got["Freiräume in neuen Wohnsiedlungen"]["published_at"] == "2008"
    assert got["Kommunikation in Clusterrechnern und Clust"] is None   # no AEC faculty / term
    text = fixture("xmetadissplus_rwth_page.xml")
    rights = '<ddb:rights ddb:kind="free"></ddb:rights>'
    access = 'ddb:type="ddb:noScheme" ddb:kind="free"></dcterms:accessRights>'
    for old, new in ((rights, rights.replace("free", "domain")),
                     (rights, '<ddb:rights ddb:kind="blocked"></ddb:rights>'),
                     (rights, "<ddb:rights></ddb:rights>"),            # no kind stated
                     # ddb:rights free but dcterms:accessRights restricted: closed (Codex r1)
                     (access, access.replace("free", "domain")),
                     (access, access.replace('ddb:kind="free"', "")),
                     # Codex round 3: text inside either element is access evidence too
                     (rights, rights.replace("></", ">info:eu-repo/semantics/restrictedAccess</")),
                     (access, access.replace("></", ">Campus only</")),
                     (access, access.replace('ddb:kind="free"></', ">free</")),   # no kind
                     # Codex round 4: a blank kind is no kind, in either element
                     (rights, rights.replace('"free"', '" "')),
                     (access, access.replace('"free"', '"  "')),
                     ("http://publications.rwth-aachen.de/record/",
                      "http://mirror.example.org/record/")):
        changed = read_all(text.replace(old, new), XMD)
        assert changed.none(), (old, new)
    # without any access statement the open_access rule fails closed
    neither = text.replace(rights, "").replace(
        '<dcterms:accessRights xsi:type="ddb:access" ' + access, "")
    assert "accessRights" not in neither and read_all(neither, XMD).none()


def test_live_new_repositories_read_their_recorded_pages():
    live = find_repo.load_config()
    expect = {"aau-vbn": ("pure_mods_page.xml", "publications:withFiles", 3),
              "kluedo": ("oai_dc_kluedo_page.xml", "ddc:624", 3),
              "aau-projects": ("oai_dc_aau_projects_page.xml", "studentproject:withFiles", 2),
              "rwth-publications": ("xmetadissplus_rwth_page.xml", "dnbdelivery", 2)}
    for key, (name, setspec, kept) in expect.items():
        cfg = live[key]
        assert cfg["enabled"] and cfg["rights"]["decision"] == "go", key
        got = read_all(fixture(name), cfg, setspec)
        assert sum(1 for e in got.values() if e) == kept, (key, got)


def test_walk_asks_the_platforms_format_and_ends_in_a_watch_state(monkeypatch, tmp_path):
    today = datetime.now(timezone.utc).date()
    text = fixture("oai_dc_kluedo_page.xml")
    last = text.replace('<resumptionToken cursor="0" completeListSize="9">tok/2'
                        "</resumptionToken>", "")
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [text.encode(), last.encode()],
                                       repos={"kl": OAI_DC})
    _run(monkeypatch, "--cursor", "START", "--pages", "2", "--append")
    assert [c[1] for c in calls] == [
        {"verb": "ListRecords", "metadataPrefix": "oai_dc", "set": "ddc:624"},
        {"verb": "ListRecords", "resumptionToken": "tok/2"}]
    assert len(appended) == 3 and {e["source"] for e in appended} == {"repo_dc_x"}
    assert _next(files)["s"]["kl"] == {"i": 0, "w": today.isoformat(),
                                       "p": (today - timedelta(days=1)).isoformat()}
    # an xoai page answered to an oai_dc request keeps the state (never an empty page)
    state = {"i": 0, "t": "tok/2", "d": "2026-10-20"}
    _, _, appended, files = _setup(monkeypatch, tmp_path, [page([record(1, "Beton")], "")],
                                   repos={"kl": OAI_DC})
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"kl": state}}), "--append")
    assert appended == [] and _next(files)["s"]["kl"] == state


def _emptied(text: str, keep_title: bool = False) -> str:
    """The recorded KLUEDO page, last page (no token), with every record's metadata emptied
    (or reduced to its dc:date when keep_title is False but the root keeps a child)."""
    import re as re_
    last = text.replace('<resumptionToken cursor="0" completeListSize="9">tok/2'
                        "</resumptionToken>", "")
    return re_.sub(r"(<oai_dc:dc [^>]*>).*?(</oai_dc:dc>)",
                   (lambda m: m.group(1) + "<dc:date>2020</dc:date>" + m.group(2))
                   if not keep_title else (lambda m: m.group(0)), last, flags=re_.S)


def test_an_empty_or_untitled_payload_page_never_completes_the_history(monkeypatch, tmp_path):
    """Codex round 2: a last page whose records carry empty metadata roots (or roots with no
    readable title) must raise, keep the cursor and never turn into a watch state."""
    text = fixture("oai_dc_kluedo_page.xml")
    import re as re_
    empty = re_.sub(r"(<oai_dc:dc [^>]*?)>.*?</oai_dc:dc>", r"\1/>", _emptied(text),
                    flags=re_.S)
    assert empty.count("/>") >= 3 and "<dc:title" not in empty
    with pytest.raises(find_repo.Unexpected, match="empty oai_dc metadata"):
        find_repo.parse_page(empty.encode(), has_token=True, platform="oai-dc")
    untitled = _emptied(text)
    assert "<dc:title" not in untitled and "<dc:date>2020</dc:date>" in untitled
    with pytest.raises(find_repo.Unexpected, match="readable oai_dc title"):
        find_repo.parse_page(untitled.encode(), has_token=True, platform="oai-dc")
    # one untitled record among readable ones is skipped, the page is fine
    one_untitled = text.replace(">Einsatz der dynamischen Simulation als Bemessungshilfe für "
                                "Kläranlagen in Weinbaugebieten<", "><")
    records, _ = find_repo.parse_page(one_untitled.encode(), has_token=False,
                                      platform="oai-dc")
    assert len(records) == 3
    for body in (empty, untitled):
        state = {"i": 0, "t": "tok/2", "d": "2026-10-20"}
        _, _, appended, files = _setup(monkeypatch, tmp_path, [body.encode()],
                                       repos={"kl": OAI_DC})
        _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"kl": state}}), "--append")
        assert appended == [] and _next(files)["s"]["kl"] == state     # no watch state


def _rep_hops(monkeypatch, hosts=frozenset({"repo.example.edu"})):
    import robots_policy
    monkeypatch.setattr(build_corpus, "HOST_POLICY", {})
    asked = []
    monkeypatch.setattr(robots_policy, "decision", lambda url: (asked.append(url), (True, None))[1])
    monkeypatch.setattr(robots_policy, "ai_training_refused", lambda url: None)
    start = "https://repo.example.edu/files/1/thesis.pdf"
    hops = build_corpus.Hops(start, False, robots_checked=True, sid="rep-example-x")
    hops.hosts = hosts
    return hops, start, asked


def test_rep_rows_never_leave_their_repositorys_reviewed_hosts(monkeypatch):
    """Codex round 2: every hop of a repository row and every robots.txt redirect stays on
    the hosts of THAT repository; elsewhere is refused before any request (also robots.txt)."""
    hops, start, asked = _rep_hops(monkeypatch)
    build_corpus.check_hop(start, hops)
    build_corpus.check_hop("http://repo.example.edu/deliver/1/thesis.pdf", hops)  # same host
    assert len(asked) == 2
    for away in ("https://cdn.elsewhere.org/thesis.pdf", "https://other.example.edu/x.pdf"):
        with pytest.raises(build_corpus.RouteRefused, match="not a reviewed host"):
            build_corpus.check_hop(away, hops)
    assert len(asked) == 2 and hops.chain == [start, "http://repo.example.edu/deliver/1/"
                                                     "thesis.pdf"]
    # robots.txt redirects of a repository row: only its own hosts
    monkeypatch.setattr(build_corpus._hops, "value", hops, raising=False)
    assert build_corpus._robots_hop_allowed("https://repo.example.edu/robots.txt")
    assert not build_corpus._robots_hop_allowed("https://cdn.elsewhere.org/robots.txt")
    # other robots-checked rows (OJS) keep their rule: any host
    ojs = build_corpus.Hops(start, False, robots_checked=True, sid="ojs-j-x")
    monkeypatch.setattr(build_corpus._hops, "value", ojs, raising=False)
    assert ojs.hosts is None and build_corpus._robots_hop_allowed("https://cdn.elsewhere.org/r")


def test_download_one_confines_a_rep_row_to_its_sources_hosts(monkeypatch):
    url = "https://repo.example.edu/files/1/thesis.pdf"
    monkeypatch.setattr(build_corpus, "REPOSITORY_HOSTS", {"repo.example.edu", "b.example.edu"})
    monkeypatch.setattr(build_corpus, "REPOSITORY_SOURCE_HOSTS",
                        {"repo_example": frozenset({"repo.example.edu"}),
                         "repo_b": frozenset({"b.example.edu"})})
    monkeypatch.setattr(build_corpus, "REPOSITORY_CONFIG_ERROR", "")
    # the start URL on another configured repository's host: deferred, never requested
    assert "repository of source repo_b" in build_corpus.repository_deferral(
        "rep-b-x", url, "repo_b")
    assert build_corpus.repository_deferral("rep-example-x", url, "repo_example") is None
    assert "repository of source repo_gone" in build_corpus.repository_deferral(
        "rep-gone-x", url, "repo_gone")
    seen = []

    def stop(hop, *args, **kwargs):
        seen.append(build_corpus._current_hops().hosts)
        raise build_corpus.RouteRefused(hop, "test stop")

    monkeypatch.setattr(build_corpus, "_get_hops", stop)
    rec = build_corpus.download_one({"id": "rep-example-x", "url": url,
                                     "source": "repo_example", "license": "unverified",
                                     "topic": "materials", "format": "pdf", "title": "x"})
    assert seen == [frozenset({"repo.example.edu"})] and "test stop" in rec["error"]
    rec = build_corpus.download_one({"id": "rep-b-x", "url": url, "source": "repo_b",
                                     "license": "unverified", "topic": "materials",
                                     "format": "pdf", "title": "x"})
    assert "_deferred" in rec and len(seen) == 1


def test_every_live_repository_source_has_its_reviewed_hosts():
    live = find_repo.load_config()
    assert not build_corpus.REPOSITORY_CONFIG_ERROR
    assert build_corpus.REPOSITORY_SOURCE_HOSTS == {
        cfg["source"]: frozenset(cfg["hosts"]) for cfg in live.values()}


# --------------------------------------------------------------------------------------------
# dspace-mets (METS files + DIM fields, two formats read in step) and lund-mods
METS_PAGE, DIM_PAGE, LUND_PAGE = ("mets_nottingham_page.xml", "dim_nottingham_page.xml",
                                  "lund_mods_page.xml")
AIR = "Experimental investigation of an indoor air purification"
PLACES = "Public places: the retail-oriented public realm"
BYGG = "Bygg- och rivningsavfall"
STATUS = 'access-status">unknown<'
NO = '<mods:accessCondition type="restrictionOnAccess">no</mods:accessCondition>'


def _pair(mets: str, dim: str, platform: str = "dspace-mets") -> list:
    heads, more_heads = [], []
    records, token = find_repo.parse_page(mets.encode(), has_token=False, platform=platform,
                                          headers=heads)
    extra, more = find_repo.parse_page(dim.encode(), has_token=False, platform=platform,
                                       supplement=True, headers=more_heads)
    find_repo.pair_pages(records, extra, token, more, find_repo.ADAPTERS[platform], heads,
                         more_heads)
    return records


def read_pair(mets: str, dim: str, cfg: dict, setspec: str = "x") -> Titles:
    out = Titles()
    for element in _pair(mets, dim, cfg["platform"]):
        fields, _ = find_repo.adapter_of(cfg).read(element, TODAY)
        out[fields["dc.title"][0]] = find_repo.candidate(element, "x", cfg, TODAY, setspec)
    return out


def _last(text: str) -> str:
    """A recorded page as the last page of its list (no resumption token)."""
    out = re.sub(r"<resumptionToken[^>]*>[^<]*</resumptionToken>", "", text)
    assert out != text
    return out


def _without(text: str, ident: str) -> str:
    """A recorded page without the record whose OAI identifier ends with `ident`."""
    out = re.sub(r"<record>\s*<header[^>]*>\s*<identifier>[^<]*" + re.escape(ident)
                 + r"</identifier>.*?</record>", "", text, flags=re.S)
    assert out != text
    return out


def _in_record(text: str, ident: str, old: str, new: str) -> str:
    """`old` replaced once, inside the record whose OAI identifier ends with `ident`."""
    start = text.index(ident + "</identifier>")
    end = text.index("</record>", start)
    assert old in text[start:end], (ident, old)
    return text[:start] + text[start:end].replace(old, new, 1) + text[end:]


def test_dspace_mets_reads_dim_fields_and_the_original_pdf():
    got = read_pair(fixture(METS_PAGE), fixture(DIM_PAGE), METS)
    assert len(got) == 4                                  # the deleted record is no record
    air = got[AIR]
    # the PDF of the ORIGINAL file group, never the extracted-text derivative of the TEXT group
    assert air["url"] == (f"https://{NOTT}/bitstreams/d6ce1ff7-b3b3-4d87-b972-58c08790ffe6/"
                          "download")
    assert air["license"] == "cc-by"                      # dc.rights 'CC-BY' + dc.rights.uri
    assert air["license_url"] == "https://creativecommons.org/licenses/by/4.0"
    assert "CC-BY" in air["license_evidence"]
    assert air["document_type"] == "thesis" and air["language"] == "en"
    assert air["published_at"] == "2023-12-14" and air["source"] == "repo_mets_x"
    assert registry.shard_filename(air["id"]) == "repositories.yaml"
    assert not lint_registry.entry_errors(air, "repositories.yaml")
    places = got[PLACES]
    assert places["license"] == "unverified" and "license_url" not in places
    assert "All Rights Reserved" in places["license_evidence"]
    # another school, and a faculty that is no built-environment unit: no field, no title term
    assert got["Factors associated with breakfast skipping"] is None
    assert got["Pre-combustion CO2 capture"] is None
    # the fields are DIM's, under the paths xoai gives them; computed and embedded values stay out
    air_element = next(e for e in _pair(fixture(METS_PAGE), fixture(DIM_PAGE))
                       if e.get("oai-identifier").endswith("/57124"))
    fields, files = find_repo.read_mets_dim(air_element, TODAY)
    assert fields["dc.relation.orgunit"] == [
        "Department of Architecture and Built Environment (UK)"]
    assert fields["dc.rights.uri"] == ["https://creativecommons.org/licenses/by/4.0"]
    assert fields["dspace.accessStatus"] == ["unknown"]   # stated twice, kept once
    assert not any(path.startswith(("others.", "cerif.")) for path in fields)
    assert len(files) == 1


def _statuses(dim: str, *statuses: str) -> str:
    """The DIM page with the access statuses of every record replaced, in turn, by `statuses`
    (each record states its status twice)."""
    values = itertools.cycle(statuses)
    return re.sub(re.escape(STATUS), lambda m: f'access-status">{next(values)}<', dim)


CLOSED_STATUSES = ("embargo", "restricted", "metadata.only", "", "open", "UNKNOWN",
                   "unknown status", "open.access until 2030", "campus only")


def test_dspace_access_status_is_an_access_statement_and_fails_closed():
    """`unknown` is not an open statement: without a reviewed exemption nothing passes. The
    exemption (ignore_values) is for EXACTLY that value: a restriction, a blank or an
    unfamiliar status still closes the record, also next to an `unknown` (Codex round 1)."""
    strict = {k: v for k, v in METS.items() if k != "ignore_values"}
    mets, dim = fixture(METS_PAGE), fixture(DIM_PAGE)
    assert dim.count(STATUS) == 8 and read_pair(mets, dim, strict).none()
    for cfg in (strict, METS):
        got = read_pair(mets, _statuses(dim, "open.access"), cfg)
        assert got[AIR] and got[PLACES]
        for status in CLOSED_STATUSES:
            for values in ((status,), ("open.access", status), ("unknown", status),
                           (status, "unknown")):
                assert read_pair(mets, _statuses(dim, *values), cfg).none(), (values, cfg)
    got = read_pair(mets, dim, METS)                        # the reviewed exemption itself
    assert got[AIR] and got[PLACES]
    # the exemption is one value of one field: an embargo FIELD still closes the record
    embargoed = _in_record(dim, "/57124", '<dim:field mdschema="dc" element="type">',
                           '<dim:field mdschema="dc" element="date" qualifier="embargo">'
                           '2031-01-01</dim:field><dim:field mdschema="dc" element="type">')
    got = read_pair(mets, embargoed, METS)
    assert got[AIR] is None and got[PLACES]
    # a field-wide exemption would let a restriction through: the exact-value one does not
    wide = dict(strict, ignore_fields=["dspace.accessStatus"])
    assert read_pair(mets, _statuses(dim, "embargo"), wide)[AIR]
    assert read_pair(mets, _statuses(dim, "embargo"), METS).none()


RIGHTS = '<dim:field mdschema="dcterms" element="accessRights">{}</dim:field>'
TYPE = '<dim:field mdschema="dc" element="type">'


@pytest.mark.parametrize("statement,kept", [
    ("info:eu-repo/semantics/openAccess", True), ("openAccess", True),
    ("http://purl.org/coar/access_right/c_abf2", True),
    ("", False),                                        # a blank statement is not understood
    ("   ", False),
    ("#PLACEHOLDER_PARENT_METADATA_VALUE#", False),     # DSpace-CRIS filler in an access field
    ("Campus only", False), ("info:eu-repo/semantics/embargoedAccess", False),
    ("http://purl.org/coar/access_right/c_16ec", False),
])
def test_dim_access_statements_fail_closed_also_when_blank(statement, kept):
    """Codex round 1: a blank or placeholder value of a field that IS an access statement is a
    statement that was not understood, never a missing field."""
    mets, dim = fixture(METS_PAGE), fixture(DIM_PAGE)
    changed = _in_record(dim, "/57124", TYPE, RIGHTS.format(statement) + TYPE)
    got = read_pair(mets, changed, METS)
    assert bool(got[AIR]) is kept and got[PLACES], statement
    # a blank value of an ordinary field stays what it was: no value
    blank = _in_record(dim, "/57124", TYPE,
                       '<dim:field mdschema="dc" element="subject"></dim:field>' + TYPE)
    assert read_pair(mets, blank, METS)[AIR]


def test_a_mets_record_without_its_dim_record_proposes_nothing():
    got = read_all(fixture(METS_PAGE), METS)      # a readable page (MODS titles) ...
    assert len(got) == 4 and got.none()           # ... of records without a file
    records, _ = find_repo.parse_page(fixture(METS_PAGE).encode(), has_token=False,
                                      platform="dspace-mets")
    assert all(find_repo.read_mets_dim(r, TODAY)[1] == [] for r in records)


def test_dspace_mets_takes_only_pdf_url_locators_of_the_original_group():
    mets, dim = fixture(METS_PAGE), fixture(DIM_PAGE)
    original = '<mets:fileGrp USE="ORIGINAL">'
    for old, new in ((original, '<mets:fileGrp USE="TEXT">'),
                     (original, '<mets:fileGrp USE="LICENSE">'),
                     ('MIMETYPE="application/pdf"', 'MIMETYPE="application/zip"'),
                     ('LOCTYPE="URL"', 'LOCTYPE="OTHER"'),
                     (f"https://{NOTT}/bitstreams/d6ce1ff7",
                      "https://mirror.example.org/bitstreams/d6ce1ff7")):
        got = read_pair(_in_record(mets, "/57124", old, new), dim, METS)
        assert got[AIR] is None and got[PLACES], (old, new)


@pytest.mark.parametrize("change,needle", [
    (lambda mets, dim: (mets, _without(dim, "/57124")), "different records"),
    (lambda mets, dim: (_without(mets, "/57124"), dim), "different records"),
    (lambda mets, dim: (mets, dim.replace("123456789/46775</identifier>",
                                          "123456789/57124</identifier>")), "repeats or lacks"),
    (lambda mets, dim: (mets, _last(dim)), "end on different pages"),
    (lambda mets, dim: (_last(mets), dim), "end on different pages"),
    (lambda mets, dim: (mets, re.sub(r'<dim:field mdschema="dc" element="title">[^<]*'
                                     r"</dim:field>", "", dim)), "readable dim title"),
    (lambda mets, dim: (mets, mets), "not dim"),
    (lambda mets, dim: (dim, dim), "not mets"),
    # Codex round 1: the same identifiers are not enough, the REVISIONS must be the same —
    # a record changed between the two requests (its datestamp moved) ...
    (lambda mets, dim: (mets, _in_record(dim, "/57124", "<datestamp>2", "<datestamp>3")),
     "different revisions"),
    (lambda mets, dim: (_in_record(mets, "/46775", "<datestamp>2", "<datestamp>1"), dim),
     "different revisions"),
    # ... a deleted record that changed, a record deleted in one format only, or a deleted
    # record that only one page lists
    (lambda mets, dim: (mets, _in_record(dim, "/51538", "<datestamp>2", "<datestamp>3")),
     "different revisions"),
    (lambda mets, dim: (mets, dim.replace('<header status="deleted">', "<header>")),
     "no metadata"),
    (lambda mets, dim: (_without(mets, "/51538"), dim), "different records"),
    (lambda mets, dim: (mets, _deleted(dim, "/46775")), "different revisions"),
    # Codex round 2: equal MISSING revision evidence is no evidence — every header of both
    # pages (also of the deleted record) needs a valid OAI datestamp
    (lambda mets, dim: (_stamps(mets, None), _stamps(dim, None)), "valid OAI datestamp"),
    (lambda mets, dim: (_stamps(mets, ""), _stamps(dim, "")), "valid OAI datestamp"),
    (lambda mets, dim: (_stamps(mets, "  "), _stamps(dim, "  ")), "valid OAI datestamp"),
    (lambda mets, dim: (_stamps(mets, "yesterday"), _stamps(dim, "yesterday")),
     "valid OAI datestamp"),
    (lambda mets, dim: (_stamps(mets, "2026-02-30T00:00:00Z"),
                        _stamps(dim, "2026-02-30T00:00:00Z")), "valid OAI datestamp"),
    (lambda mets, dim: (_stamps(mets, "2026-02-22T21:54:56+01:00"),
                        _stamps(dim, "2026-02-22T21:54:56+01:00")), "valid OAI datestamp"),
    (lambda mets, dim: (_stamps(mets, None, "/57124"), _stamps(dim, None, "/57124")),
     "valid OAI datestamp"),
    (lambda mets, dim: (_stamps(mets, "", "/51538"), _stamps(dim, "", "/51538")),
     "valid OAI datestamp"),                               # the deleted record's header
    (lambda mets, dim: (mets, _stamps(dim, None)), "valid OAI datestamp"),
])
def test_pages_of_the_two_formats_out_of_step_are_unexpected(change, needle):
    mets, dim = change(fixture(METS_PAGE), fixture(DIM_PAGE))
    with pytest.raises(find_repo.Unexpected, match=needle):
        _pair(mets, dim)


def _stamps(text: str, value: str | None, ident: str = "") -> str:
    """A recorded page whose header datestamps (of the record ending with `ident`, else of
    every record) are replaced by `value`, or removed when it is None."""
    new = "" if value is None else f"<datestamp>{value}</datestamp>"
    pattern = re.compile(r"<datestamp>[^<]*</datestamp>")
    if not ident:
        out = pattern.sub(new, text)
    else:
        start = text.index(ident + "</identifier>")
        end = text.index("</header>", start)
        out = text[:start] + pattern.sub(new, text[start:end]) + text[end:]
    assert out != text
    return out


@pytest.mark.parametrize("value,valid", [
    ("2026-02-22T21:54:56Z", True), ("2026-02-22", True), ("1903-01-01T00:00:00Z", True),
    ("", False), (" ", False), ("2026-02-22T21:54:56", False), ("2026-02-22 21:54:56Z", False),
    ("2026-02-22T21:54:56+01:00", False), ("2026-2-2", False), ("2026-02-30", False),
    ("2026-13-01T00:00:00Z", False), ("yesterday", False), ("20260222", False),
])
def test_oai_datestamps_are_validated(value, valid):
    assert find_repo._oai_datestamp(value) is valid


def _deleted(text: str, ident: str) -> str:
    """A recorded page in which the record ending with `ident` is a deleted record."""
    out = re.sub(r"<record>\s*<header>(\s*<identifier>[^<]*" + re.escape(ident)
                 + r"</identifier>.*?</header>).*?</record>",
                 r'<record><header status="deleted">\1</record>', text, flags=re.S)
    assert out != text
    return out


def test_parse_page_collects_every_header_also_of_deleted_records():
    heads = []
    records, _ = find_repo.parse_page(fixture(METS_PAGE).encode(), has_token=False,
                                      platform="dspace-mets", headers=heads)
    assert len(records) == 4 and len(heads) == 5
    assert [status for _, _, status in heads].count("deleted") == 1
    assert all(name.startswith("oai:repository.nottingham.ac.uk:") and stamp.endswith("Z")
               for name, stamp, _ in heads)
    other = []
    find_repo.parse_page(fixture(DIM_PAGE).encode(), has_token=False, platform="dspace-mets",
                         supplement=True, headers=other)
    assert sorted(heads) == sorted(other)      # the recorded window: one revision of each record


def test_a_record_changed_between_the_two_requests_is_read_again_next_turn(monkeypatch,
                                                                           tmp_path):
    """Codex round 1: files of one revision and rights of another are never joined. The window
    is refused (state kept, nothing proposed) and read whole on the next turn."""
    today = datetime.now(timezone.utc).date()
    mets, dim = fixture(METS_PAGE), fixture(DIM_PAGE)
    # the item was edited after the METS page was served: its DIM carries a later datestamp
    # and, here, another licence
    moved = _in_record(dim, "/57124", "<datestamp>2", "<datestamp>3").replace(
        "https://creativecommons.org/licenses/by/4.0", "https://example.org/all-rights-reserved")
    state = {"i": 0, "t": "tok/1", "u": "dimtok/1", "d": "2026-11-20"}
    cursor = json.dumps({"r": 0, "s": {"nt": state}})
    _, _, appended, files = _setup(monkeypatch, tmp_path, [mets.encode(), moved.encode()],
                                   repos={"nt": METS})
    _run(monkeypatch, "--cursor", cursor, "--append")
    assert appended == [] and _next(files)["s"]["nt"] == state
    # next turn: both pages show the new revision; the window is read and the walk goes on
    newer = _in_record(mets, "/57124", "<datestamp>2", "<datestamp>3")
    calls, _, appended, files = _setup(monkeypatch, tmp_path,
                                       [_last(newer).encode(), _last(moved).encode()],
                                       repos={"nt": METS})
    _run(monkeypatch, "--cursor", cursor, "--append")
    assert [c[1].get("resumptionToken") for c in calls] == ["tok/1", "dimtok/1"]
    assert sorted(e["license"] for e in appended) == ["unverified", "unverified"]
    assert _next(files)["s"]["nt"] == {"i": 0, "w": today.isoformat(), "p": "2026-11-19"}


@pytest.mark.parametrize("value", [None, "", "yesterday", "2026-02-30T00:00:00Z"])
def test_a_window_without_valid_datestamps_proposes_nothing_and_keeps_the_cursor(
        monkeypatch, tmp_path, value):
    """Codex round 2: a malformed export whose headers carry no (valid) datestamp in BOTH
    formats cannot show that files and rights belong to one revision — also on the last page,
    where accepting it would end the history."""
    today = datetime.now(timezone.utc).date()
    mets, dim = _last(fixture(METS_PAGE)), _last(fixture(DIM_PAGE))
    state = {"i": 0, "t": "tok/1", "u": "dimtok/1", "d": "2026-11-20"}
    cursor = json.dumps({"r": 0, "s": {"nt": state}})
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [_stamps(mets, value).encode(), _stamps(dim, value).encode()],
        repos={"nt": METS})
    _run(monkeypatch, "--cursor", cursor, "--append")
    assert len(calls) == 2 and appended == [] and _next(files)["s"]["nt"] == state
    assert not files["exhausted"].exists()
    # the next turn, with a well-formed export, reads the same window and goes on
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [mets.encode(), dim.encode()],
                                       repos={"nt": METS})
    _run(monkeypatch, "--cursor", cursor, "--append")
    assert [c[1].get("resumptionToken") for c in calls] == ["tok/1", "dimtok/1"]
    assert sorted(e["license"] for e in appended) == ["cc-by", "unverified"]
    assert _next(files)["s"]["nt"] == {"i": 0, "w": today.isoformat(), "p": "2026-11-19"}


def test_walk_reads_both_formats_in_step_and_moves_both_tokens(monkeypatch, tmp_path):
    today = datetime.now(timezone.utc).date()
    mets, dim = fixture(METS_PAGE), fixture(DIM_PAGE).replace(">tok/2<", ">dimtok/2<")
    calls, sleeps, appended, files = _setup(monkeypatch, tmp_path,
                                            [mets.encode(), dim.encode()], repos={"nt": METS})
    _run(monkeypatch, "--cursor", "START", "--pages", "1", "--append")
    assert [c[1] for c in calls] == [
        {"verb": "ListRecords", "metadataPrefix": "mets", "set": "col_theses"},
        {"verb": "ListRecords", "metadataPrefix": "dim", "set": "col_theses"}]
    assert len(sleeps) == 1 and 3.9 < sleeps[0] <= 4.0     # one host clock for both formats
    assert len(calls.robots) == 2
    assert sorted(e["license"] for e in appended) == ["cc-by", "unverified"]
    state = _next(files)["s"]["nt"]
    assert state == {"i": 0, "t": "tok/2", "u": "dimtok/2", "d": today.isoformat()}

    calls, _, appended, files = _setup(monkeypatch, tmp_path,
                                       [_last(mets).encode(), _last(dim).encode()],
                                       repos={"nt": METS})
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"nt": state}}), "--append")
    assert [c[1] for c in calls] == [{"verb": "ListRecords", "resumptionToken": "tok/2"},
                                     {"verb": "ListRecords", "resumptionToken": "dimtok/2"}]
    assert len(appended) == 2
    assert _next(files)["s"]["nt"] == {"i": 0, "w": today.isoformat(),
                                       "p": (today - timedelta(days=1)).isoformat()}
    assert not files["exhausted"].exists() and not files["hold"].exists()


@pytest.mark.parametrize("second", ["http503", "missing", "ended", "challenge", "timeout",
                                    "error"])
def test_a_failing_second_format_keeps_the_state_and_proposes_nothing(monkeypatch, tmp_path,
                                                                      second):
    mets, dim = fixture(METS_PAGE), fixture(DIM_PAGE)
    answer = {"http503": SimpleNamespace(status_code=503, content=b"", headers={}),
              "missing": _without(dim, "/57124").encode(),
              "ended": _last(dim).encode(),
              "challenge": b"<html><title>Just a moment...</title></html>",
              "timeout": requests.ConnectTimeout("timed out"),
              "error": error("cannotDisseminateFormat")}[second]
    state = {"i": 0, "t": "tok/1", "u": "dimtok/1", "d": "2026-11-20"}
    calls, _, appended, files = _setup(monkeypatch, tmp_path, [mets.encode(), answer],
                                       repos={"nt": METS})
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"nt": state}}), "--append")
    assert [c[1].get("resumptionToken") for c in calls] == ["tok/1", "dimtok/1"]
    assert appended == [] and _next(files)["s"]["nt"] == state


def test_a_rejected_or_lone_token_restarts_both_formats(monkeypatch, tmp_path):
    today = datetime.now(timezone.utc).date()
    mets, dim = fixture(METS_PAGE), fixture(DIM_PAGE)
    fresh = [{"verb": "ListRecords", "metadataPrefix": "mets", "set": "col_theses"},
             {"verb": "ListRecords", "metadataPrefix": "dim", "set": "col_theses"}]
    done = {"i": 0, "w": today.isoformat(), "p": "2026-11-19"}
    state = {"i": 0, "t": "old", "u": "olddim", "d": "2026-11-20"}
    cursor = json.dumps({"r": 0, "s": {"nt": state}})
    # the first format's token is rejected: both lists start again (once)
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [error("badResumptionToken"), _last(mets).encode(),
                                _last(dim).encode()], repos={"nt": METS})
    _run(monkeypatch, "--cursor", cursor, "--append")
    assert [c[1] for c in calls] == [{"verb": "ListRecords", "resumptionToken": "old"}, *fresh]
    assert len(appended) == 2 and _next(files)["s"]["nt"] == done
    # the second format's token is rejected: the same restart
    calls, _, appended, files = _setup(
        monkeypatch, tmp_path, [mets.encode(), error("badResumptionToken"),
                                _last(mets).encode(), _last(dim).encode()], repos={"nt": METS})
    _run(monkeypatch, "--cursor", cursor, "--append")
    assert [c[1] for c in calls] == [{"verb": "ListRecords", "resumptionToken": "old"},
                                     {"verb": "ListRecords", "resumptionToken": "olddim"},
                                     *fresh]
    assert len(appended) == 2 and _next(files)["s"]["nt"] == done
    # a second rejection is not retried: the state stays
    _, _, appended, files = _setup(
        monkeypatch, tmp_path, [error("badResumptionToken"), error("badResumptionToken")],
        repos={"nt": METS})
    _run(monkeypatch, "--cursor", cursor, "--append")
    assert appended == [] and _next(files)["s"]["nt"] == state
    # one token without the other names no window: no token is sent, the set starts again
    for lone in ({"i": 0, "t": "old", "d": "2026-11-20"},
                 {"i": 0, "u": "olddim", "d": "2026-11-20"}):
        calls, _, appended, files = _setup(
            monkeypatch, tmp_path, [_last(mets).encode(), _last(dim).encode()],
            repos={"nt": METS})
        _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"nt": lone}}), "--append")
        assert [c[1] for c in calls] == fresh and _next(files)["s"]["nt"] == done


def test_cursor_carries_the_second_token_only_for_a_two_format_platform(monkeypatch, tmp_path):
    cursor = json.dumps({"r": 1, "s": {"nt": {"i": 0, "t": "a", "u": "b", "d": "2026-11-20"}}})
    position, states = find_repo.parse_cursor(cursor)
    assert json.loads(find_repo.dump_cursor(position, states))["s"]["nt"]["u"] == "b"
    with pytest.raises(ValueError):
        find_repo.parse_cursor(json.dumps({"r": 0, "s": {"nt": {"i": 0, "u": 5}}}))
    # a one-format repository drops a second token it finds and never writes one
    state = {"i": 0, "t": "tok1", "u": "stray", "d": "2026-11-20"}
    calls, _, _, files = _setup(monkeypatch, tmp_path,
                                [page([record(1, "Concrete slab bridges")], "tok2")])
    _run(monkeypatch, "--cursor", json.dumps({"r": 0, "s": {"example": state}}), "--pages", "1")
    assert [c[1] for c in calls] == [{"verb": "ListRecords", "resumptionToken": "tok1"}]
    assert _next(files)["s"]["example"] == {"i": 0, "t": "tok2", "d": "2026-11-20"}


def test_lund_mods_takes_unrestricted_pdfs_of_built_environment_departments():
    got = read_all(fixture(LUND_PAGE), LUND, "Technology")
    assert len(got) == 7
    bygg = got[BYGG]                                  # a civil engineering programme
    assert bygg["url"] == "https://lup.lub.lu.se/student-papers/record/1322047/file/1322048.pdf"
    assert bygg["license"] == "unverified" and "states no rights" in bygg["license_evidence"]
    assert bygg["document_type"] == "thesis" and bygg["language"] == "sv"
    assert bygg["published_at"] == "2006" and bygg["source"] == "repo_lund_x"
    assert not lint_registry.entry_errors(bygg, "repositories.yaml")
    # fire protection is no dedicated department: the Swedish title gate decides
    assert got["Brandskyddsindex Visby innerstad"]["language"] == "sv"
    assert got["Militärt stöd till samhället"] is None
    assert got["Inköps- och lageroptimering"] is None           # another programme
    assert got["Termisk analys av kompakta jordvärmesystem"] is None
    assert got["ARKITEKTUR + FUNKTION"] is None                 # the right department, no file
    assert got["CFD Simulations of Flow"] is None               # its only file is no PDF
    fields, files = find_repo.read_lund_mods(
        next(e for e in find_repo.parse_page(fixture(LUND_PAGE).encode(), has_token=False,
                                             platform="lund-mods")[0]
             if e.get("oai-identifier").endswith(":1322047")), TODAY)
    assert fields["lup.department"] == ["Civil Engineering - Architecture (BSc)"]
    assert fields["dc.type"] == ["studentPublicationsM2"] and len(files) == 1
    assert "mods.accessCondition" not in fields


@pytest.mark.parametrize("old,new", [
    (NO, NO.replace(">no<", ">yes<")),
    (NO, NO.replace(">no<", ">LU/LTH access<")),
    (NO, NO.replace(">no<", "><")),
    (NO, ""),                                                    # no condition stated
    (NO, NO + '<mods:accessCondition type="embargo">2031-01-01</mods:accessCondition>'),
    (NO, NO + NO),                                               # stated twice
    (NO, NO.replace("restrictionOnAccess", "useAndReproduction")),
    ("<mods:internetMediaType>application/pdf<", "<mods:internetMediaType>application/msword<"),
    ("https://lup.lub.lu.se/student-papers/record/1322047/",
     "https://mirror.example.org/student-papers/record/1322047/"),
    ("/file/1322048.pdf", "/file/1322048.docx"),
    # a RECORD-level access condition is not expected: it closes the record, whatever it says
    ("<mods:originInfo>", NO + "<mods:originInfo>"),
    ("<mods:originInfo>", NO.replace(">no<", ">yes<") + "<mods:originInfo>"),
    ("<mods:originInfo>", '<mods:accessCondition type="useAndReproduction">All rights '
                          "reserved</mods:accessCondition><mods:originInfo>"),
])
def test_lund_files_and_access_conditions_fail_closed(old, new):
    text = fixture(LUND_PAGE)
    assert read_all(text, LUND, "Technology")[BYGG]
    got = read_all(_in_record(text, ":1322047", old, new), LUND, "Technology")
    assert got[BYGG] is None and got["Brandskyddsindex Visby innerstad"], (old, new)


@pytest.mark.parametrize("title,kept", [
    ("Brandteknisk riskanalys vid analytisk dimensionering", True),
    ("Acceptabel kötid i samband med utrymning", True),
    ("Brandsäkerhet i småhus", True),
    ("Skogsbränder och klimat", False),              # wildfires are no fire-safety engineering
    ("Kommunal samverkan mellan räddningscentral och POSOM", False),
])
def test_swedish_fire_safety_terms(title, kept):
    assert bool(one(record(1, title, lang="swe"))) is kept, title


def test_live_two_format_and_lund_repositories_read_their_recorded_pages():
    live = find_repo.load_config()
    nott, lund = live["nottingham-etheses"], live["lund-student-papers"]
    for cfg in (lund, live["tdx"], live["hcu-hamburg"]):
        assert cfg["enabled"] and cfg["rights"]["decision"] == "go", cfg["source"]
        assert cfg["rights"]["reviewed_at"] >= "2026-11-28"
    # Nottingham is configured but NOT enabled: its agreement incorporates policies that were
    # not read (Codex round 1). Its reviewed gates are still held to the recorded pages.
    assert not nott["enabled"] and nott["rights"]["decision"] == "later"
    assert "ACTIVATION NEEDS" in nott["rights"]["terms_excerpt"]
    mets, dim = fixture(METS_PAGE), fixture(DIM_PAGE)
    got = read_pair(mets, dim, nott, nott["sets"][0])
    assert sorted(e["license"] for e in got.values() if e) == ["cc-by", "unverified"], got
    # the live exemption is for exactly `unknown`: every other status closes the record
    assert nott["ignore_values"] == {"dspace.accessStatus": "unknown"}
    assert "ignore_fields" not in nott
    for status in CLOSED_STATUSES:
        for values in ((status,), ("unknown", status), (status, "unknown")):
            assert read_pair(mets, _statuses(dim, *values), nott, nott["sets"][0]).none(), values
    got = read_all(fixture(LUND_PAGE), lund, lund["sets"][0])
    assert sum(1 for e in got.values() if e) == 2, got
    # reviewed per repository: this field is a duration, not an access statement, there
    assert live["tdx"]["ignore_fields"] == ["dc.embargo.terms"]
    assert live["tdx"]["open_access"]["field"] == "dc.rights.accessLevel"
    assert live["hcu-hamburg"]["platform"] == "xmetadissplus"
