#!/usr/bin/env python3
"""state_codec.py — the pure codecs of the tracked state layout (ADR 0001 stage 3, step 7).

Shared by the store (scripts/store.py, store_pg.py, pg_shadow.py) and the deprecated registry
adapters (scripts/registry.py), so neither imports the other for them and no module needs a
lazy-import workaround. Nothing here performs I/O: routing (id -> registry YAML shard, manifest
JSONL shard, prune-ledger bucket), normalization (URLs, titles, slugs), the YAML shard text
(emit, parse, in-place removal), the canonical manifest shard text and the eligibility-policy
schema. Byte formats are exactly what the legacy writers produced; changing any of them changes
tracked bytes and needs an ADR decision.
"""
from __future__ import annotations

import json
import re
import zlib

import yaml

CURATED = "curated.yaml"
# id prefix -> shard file. Anything not matching is hand-curated (curated.yaml).
SHARDS = {
    "oer-": "books.yaml",      # find_books (OAPEN CC-BY books)
    "arc-": "archive.yaml",    # find_archive (pre-1929 public-domain texts)
    "gh-": "github.yaml",      # find_github (repo docs + source code)
    "crawl-": "crawl.yaml",    # crawl_docs (doc-site pages)
    "ost-": "reports.yaml",    # find_osti + find_sources OSTI backend
    "eud-": "deliverables.yaml",  # find_cordis / find_openaire (EU project deliverables)
    "nst-": "nist.yaml",       # find_nist (NIST/NBS technical series via Crossref DOI prefix)
    "pat-": "patents.yaml",    # find_patents (Google Patents sitemap, building/HVAC CPC classes);
                               # base name only — _shard_stem adds country + hash buckets
    "wik-": "wiki.yaml",       # find_wiki (multilingual Wikipedia articles via langlinks/categories)
    "doa-": "doaj.yaml",       # find_doaj (DOAJ open-access articles, all languages)
    "sdz-": "austria.yaml",    # find_sdz (Austrian Stadt/Haus der Zukunft building-research reports, German)
    "kit-": "kitopen.yaml",    # find_kitopen (KIT OAI repository, ddc:690 Bauwesen, German+English)
    "adm-": "ademe.yaml",      # find_ademe (French energy-agency reports, librairie.ademe.fr)
    "jpn-": "japan.yaml",      # find_japan (BRI kenken.go.jp + NILIM research reports, Japanese)
    "ibp-": "ibpsa.yaml",      # find_ibpsa (Building Simulation proceedings)
    "mod-": "modelica.yaml",   # find_modelica_conf (Modelica Conference proceedings, LiU E-Press 10.3384)
    "pur-": "purdue.yaml",     # find_purdue (Purdue e-Pubs Herrick conferences: icec/iracc/ihpbc)
    "zen-": "zenodo.yaml",     # find_zenodo (open CC-licensed records)
    "wbd-": "worldbank.yaml",  # find_worldbank (World Bank Documents & Reports API, open)
    "jrc-": "jrc.yaml",        # find_jrc (EU JRC science-for-policy reports via OpenAIRE, cc-by)
    "guk-": "govuk.yaml",      # find_govuk (UK gov.uk publications via Search/Content APIs, OGL v3);
                               # base name only — hash-bucketed into govuk-0…3
    "jst-": "jstage.yaml",     # find_jstage (AIJ journals via the J-STAGE search API, Japanese)
    "iag-": "iea.yaml",        # find_iea (IEA agency analysis reports, CC BY 4.0, Azure-blob PDFs).
                               # NOT "iea-": that prefix shadows hand-curated iea-ebc-* ids in
                               # curated.yaml and the pruner ate 15 of them (2026-07-24, repaired).
    "bov-": "nordic.yaml",     # find_boverket (Swedish building authority; shard shared by Nordic sources)
    "sci-": "scielo.yaml",     # find_scielo (SciELO AEC journals, pt/es/en, licence per article)
    "vnd-": "vendor.yaml",     # find_vendor (manufacturer product literature via sitemaps/listings;
                               # config registry/vendors.json, license=open by operator decision 2026-08-28)
    "ojs-": "ojs.yaml",        # find_ojs (OA journals/proceedings on Open Journal Systems, OAI-PMH)
    "esc-": "escholarship.yaml",  # find_escholarship (LBNL + UC Berkeley CBE via eScholarship GraphQL, CC BY/BY-SA/CC0)
    "nlr-": "nlr.yaml",        # find_nlr (National Laboratory of the Rockies, ex-NREL, reports via Pure OAI)
    "osm-": "ostisim.yaml",    # find_osti_sim (OSTI building energy / physical simulation query family)
    "osa-": "ostiaec.yaml",    # find_osti_aec (OSTI general built-environment query family; hash-bucketed)
    "umh-": "unmethours.yaml",  # find_unmethours (Unmet Hours simulation Q&A pages, CC BY-SA 3.0)
    "rep-": "repositories.yaml",  # find_repo (university / institute repositories over OAI-PMH,
                                  # config registry/repositories.json; licence per record)
    "crf-": "crossref.yaml",   # find_crossref (open AEC proceedings / journals listed through
                               # Crossref, config registry/crossref_venues.json; licence per work)
    "dva-": "diva.yaml",       # find_diva (DiVA Swedish theses/reports on building simulation, OAI-PMH)
    "zns-": "zenodosim.yaml",  # find_zenodo_sim (Zenodo building simulation publications, all licences)
    "eur-": "eurlex.yaml",     # find_eurlex (EU acts via the Publications Office Cellar, 24 languages)
    "esf-": "esef.yaml",       # find_esef (AEC issuers' ESEF annual reports via filings.xbrl.org)
    "reg-": "regdocs.yaml",    # find_regdocs (building-code / ESG-framework / BIM guidance documents,
                               # config registry/regdocs.json); Boverket BFS stay bov-bfs- (nordic)
    "ope-": "papers.yaml",     # find_sources OpenAlex backend
    "oas-": "papers.yaml",     # find_sources OpenAlex families with persistent identity ids
                               # (dedup.identity_id: one id per DOI / OpenAlex work)
    "oa-": "papers.yaml",
    "arx-": "papers.yaml",     # find_arxiv (arXiv OAI-PMH; earlier: find_sources arXiv backend)
    "epm-": "europepmc.yaml",  # find_europepmc (Europe PMC open-access subset, JATS full text)
}
DISCOVERED_PREFIXES = tuple(SHARDS)  # the pruner's gate: machine-discovered ids
# The compliance/ESG programme's id families (scripts/compliance_common.py): robots-checked,
# budgeted fetches; a held row without local text is locally unavailable, not failed.
PROGRAMME_PREFIXES = ("bov-bfs-", "reg-", "eur-", "esf-")
# Id families of a BOUNDED PILOT whose per-run host cap is a traffic promise to the host: it
# bounds restorations and forced refreshes exactly like new work (build_corpus.cap_per_host).
# As for the programme, a held row without local text is locally unavailable, not failed, and
# its restoration resumes in a later round.
#   epm-: find_europepmc (Europe PMC REST full texts; Codex decision 2026-11-28)
BUDGETED_PREFIXES = ("epm-",)
REQUIRED_FIELDS = ("id", "title", "url", "source", "license", "topic", "format")
# Optional metadata is appended gradually by new/updated finders. Existing 100k+ entries stay valid
# and are not mass-rewritten merely because the schema learned a new field.
OPTIONAL_FIELDS = (
    "language", "published_at", "jurisdiction", "document_type", "persistent_id",
    "license_url", "license_evidence", "rights_verified_at",
    # scholarly-metadata resolution provenance (scripts/oa_resolution.py): which version the
    # fetched copy is, every normalized identifier of the work it stands for (space separated),
    # and how the copy was chosen
    "selected_version", "origin_ids", "resolution",
)
FIELDS = REQUIRED_FIELDS + OPTIONAL_FIELDS
# --- use classification (operator directive 2026-09-25: collect regardless of licence) ---------
#
# A licence never decides whether bytes are COLLECTED (fetched, extracted, cleaned, backed up);
# it decides which materialized VIEW they belong to. Only an explicit eligibility.json rule with
# effects.collection = "deny" stops collection (and host/access policy stops individual
# requests). The default corpus/ view keeps the project's existing use policy: the "open" class.
#
# licence tag -> use class. Unknown or missing tags classify as "unverified" (fail closed for
# the default view, never for collection).
OPEN_USE_LICENSES = frozenset({"public-domain", "cc-by", "cc-by-sa", "cc0", "open"})
LICENSE_CLASSES = {
    **{tag: "open" for tag in sorted(OPEN_USE_LICENSES)},
    "cc-by-nc": "nc", "cc-by-nc-sa": "nc", "cc-by-nd": "nd", "cc-by-nc-nd": "nc-nd",
    "arxiv-nonexclusive": "arxiv-nonexclusive",   # arXiv's default: distribution by arXiv only
    "publisher-oa": "publisher-oa",               # free to read, no open reuse licence
    "unverified": "unverified",                   # rights not established for the held copy
    "proprietary": "proprietary",                 # proprietary material with public bytes
    # a pointer with no obtainable public full text: an explicit collection-deny rule in
    # eligibility.json (not the tag) keeps it unfetched; audit_licence_evidence.py
    # pointer-transition re-tags rows that do have public bytes as "proprietary"
    "proprietary-internal": "proprietary",
}
KNOWN_LICENSES = frozenset(LICENSE_CLASSES)
# Licences whose rows are collected but never in the default view (was EXCLUDED_LICENSES).
RESTRICTED_USE_LICENSES = frozenset(t for t, c in LICENSE_CLASSES.items() if c != "open")
# "policy-held": an eligibility.json rule denies the default view (and maybe collection) while
# the row's underlying licence metadata stays as recorded.
USE_CLASSES = ("open", "nc", "nd", "nc-nd", "arxiv-nonexclusive", "publisher-oa", "unverified",
               "proprietary", "policy-held")
DEFAULT_VIEW = "default"                    # corpus/: the open class's cleaned view
CLASSIFIED_VIEWS = tuple(c for c in USE_CLASSES if c != "open")
VIEWS = (DEFAULT_VIEW, *CLASSIFIED_VIEWS)
COLLECTION_DIR = "collection"               # collection/<class>/{raw,text,corpus}/
# Bumped whenever the licence -> class mapping or the view layout changes: materialization
# stamps record it, so a reclassification invalidates a view even when no hash changed.
CLASS_POLICY_VERSION = 1
# eligibility.json rule effects; a version-1 rule (no "effects") keeps its historical meaning
EFFECT_KEYS = ("collection", "default_corpus")
LEGACY_EFFECTS = {"collection": "deny", "default_corpus": "deny"}
SELECTORS = ("id_prefix", "source", "license")
CORPUS_FIELDS = ("corpus_path", "corpus_chars", "corpus_sha256", "cleaner_version",
                 "corpus_source_sha256")  # the last: stage 4 step 3 (versioned cleaning only)
ENTRY_RE = re.compile(r"^  - id:\s*['\"]?(.+?)['\"]?\s*$")
_FIELD_RE = re.compile(r"^    \s*\S")  # continuation lines of one entry
# Quality decisions grow independently of the live registry because pruned sources can be
# rediscovered after transient failures. Keep that append-only provenance in stable hash buckets,
# just like the heavy patent veins, so no single publication file approaches GitHub's 100 MiB
# hard limit. The original registry/pruned.jsonl is migration input only.
PRUNE_LEDGER_BUCKETS = 16

# Growing shard families use stable hash buckets. patents-cn.jsonl crossed GitHub's 100MB limit
# at 152MB (2026-08-05), registry/patents.yaml later hit 89MB (2026-08-17), and the first 16-way
# CN split plus the vendor monolith were both on course to cross the 80 MiB safety gate in
# September 2026. crc32 keeps routing stable across runs and platforms and identical between one
# id's registry YAML shard and manifest JSONL shard. Power-of-two refinements split every old
# bucket cleanly, which makes future migrations deterministic.
HASH_BUCKETS = {
    "patents-cn": 64,
    "patents-us": 8,
    "vendor": 16,
    "ostiaec": 4,  # find_osti_aec: bucketed from its first row (tens of thousands expected)
    "ojs": 8,       # 80 MiB publication gate reached 2026-10-28
    "govuk": 4,     # manifest/govuk.jsonl reached 71.4 MiB of the 80 MiB gate (split 2026-10-12)
}


# --- routing --------------------------------------------------------------------------------------

def discovered(sid: str) -> bool:
    return sid.startswith(DISCOVERED_PREFIXES)


def _bucketed_stem(stem: str, sid: str) -> str:
    n = HASH_BUCKETS.get(stem)
    return f"{stem}-{zlib.crc32(sid.encode()) % n}" if n else stem


def shard_stem(sid: str) -> str | None:
    """Shard stem for a machine-discovered id (None = hand-curated): the SHARDS route, except
    patents split further by publication country (pat-us…/pat-cn…), then any growing family in
    HASH_BUCKETS is split again so no file approaches GitHub's 100MB limit."""
    for prefix, fname in SHARDS.items():
        if sid.startswith(prefix):
            stem = fname.rsplit(".", 1)[0]
            if stem == "patents":
                m = re.match(r"pat-([a-z]{2})", sid)
                if m:
                    stem = f"patents-{m.group(1)}"
            return _bucketed_stem(stem, sid)
    return None


def shard_filename(sid: str) -> str:
    """The registry YAML shard an id routes to."""
    stem = shard_stem(sid)
    return f"{stem}.yaml" if stem else CURATED


def manifest_shard(sid: str) -> str:
    """Manifest shard stem for an id — identical to the id's registry shard stem (curated.yaml
    rows land in curated.jsonl), so one doc's YAML and JSONL shards always pair up."""
    return shard_stem(sid) or "curated"


def prune_ledger_name(sid: str) -> str:
    """Stable decision-ledger shard filename for a pruned source id."""
    if not sid:
        raise ValueError("prune ledger row requires a non-empty id")
    return f"pruned-{zlib.crc32(sid.encode()) % PRUNE_LEDGER_BUCKETS}.jsonl"


# --- normalization --------------------------------------------------------------------------------

def slug(s: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (s or "").lower())).strip("-")


_DOI = re.compile(r"^10\.\d{4,9}/\S+$")


def normalize_doi(value) -> str | None:
    """Lower-case bare DOI ("10.x/y") from a DOI, doi: form or doi.org URL; None if not a DOI."""
    if not isinstance(value, str):
        return None
    v = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip(), flags=re.I)
    v = v.strip().lower()
    return v if _DOI.match(v) else None


def normalize_openalex(value) -> str | None:
    """"W123…" from an OpenAlex work URL, "openalex:W…" or bare id; None otherwise."""
    if not isinstance(value, str):
        return None
    m = re.fullmatch(r"(?:https?://openalex\.org/|openalex:)?(W\d+)", value.strip(), re.I)
    return m.group(1).upper() if m else None


def normalize_pid(value) -> str | None:
    """Normalized persistent identifier: "doi:10.x/y" (lower-case) or "openalex:W123"."""
    if doi := normalize_doi(value):
        return f"doi:{doi}"
    if work := normalize_openalex(value):
        return f"openalex:{work}"
    return None


def row_pids(row) -> list[str]:
    """Every normalized persistent identifier a registry/manifest row declares: its
    `persistent_id` and the space-separated (or listed) `origin_ids` aliases."""
    values = [row.get("persistent_id")]
    origin = row.get("origin_ids")
    if isinstance(origin, str):
        values += origin.split()
    elif isinstance(origin, (list, tuple)):
        values += list(origin)
    return list(dict.fromkeys(p for p in map(normalize_pid, values) if p))


def norm(s: str) -> str:
    """Title normal form used by every dedup key."""
    return re.sub(r"\W+", " ", (s or "").lower()).strip()


def normalize_url(u: str) -> str:
    """URL normal form used by every dedup key and the blocklist."""
    return (u or "").strip().rstrip("/")


def uniquify_ids(entries: list[dict], reserved: set) -> None:
    """Suffix -2/-3/… onto any id already in `reserved` (registry + manifest ids) or repeated
    within the batch. Mutates entries and grows `reserved`. Truncated title slugs WILL collide
    across runs — this is the guard that keeps a collision from silently overwriting a doc."""
    for h in entries:
        base, i = h["id"], 2
        while h["id"] in reserved:
            h["id"] = f"{base[:50]}-{i}"
            i += 1
        reserved.add(h["id"])


# --- registry YAML shard text ---------------------------------------------------------------------

# PyYAML's pure-Python SafeLoader parses the 251MB registry in ~210 s; libyaml's CSafeLoader does
# the same in ~42 s (measured 2026-08-28 over all 49 shards, resulting objects identical). Every
# registry-shard parse goes through here so the whole loop shares that one decision; the fallback
# keeps hosts without the C extension correct, only slower.
YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def parse_yaml(text: str):
    """yaml.safe_load semantics, C-accelerated when libyaml is available."""
    return yaml.load(text, Loader=YAML_LOADER)


def emit_entry(e: dict) -> str:
    d = yaml.safe_dump(
        [{k: e[k] for k in FIELDS if k in e and e[k] not in (None, "")}],
        sort_keys=False,
        allow_unicode=True,
    )
    return "".join(("  " + ln + "\n") if ln else "\n" for ln in d.splitlines())


def shard_header(stem: str) -> str:
    """Opening lines of a newly created machine shard."""
    return (f"# {stem} — machine-appended shard (see AGENTS.md); "
            f"prune_corpus edits it in place\nsources:\n")


def entry_span(lines: list[str], i: int) -> int:
    """lines[i] is an entry's `  - id:` line; return one past the entry's last line. Blank lines
    are part of the entry when more field lines follow — yaml allows blank lines INSIDE a quoted
    multi-line scalar (a real OSTI title bit us: the naive parser cut the entry in half)."""
    j = i + 1
    while j < len(lines):
        if _FIELD_RE.match(lines[j]):
            j += 1
        elif lines[j].strip() == "" and j + 1 < len(lines) and _FIELD_RE.match(lines[j + 1]):
            j += 1
        else:
            break
    return j


def remove_ids_from_text(old_text: str, drop: set, label: str = "shard") -> tuple[str, int]:
    """Delete entries by id from one shard's text IN PLACE, preserving everything else byte for
    byte (comments, hand formatting): (validated new text, removed count). Position-agnostic;
    validates (parses, exactly the dropped ids gone, count arithmetic holds) and raises on any
    mismatch. Pure — no I/O."""
    lines = old_text.splitlines(keepends=True)
    out: list[str] = []
    removed = 0
    i = 0
    while i < len(lines):
        m = ENTRY_RE.match(lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue
        j = entry_span(lines, i)
        if m.group(1) in drop:
            removed += 1
        else:
            out.extend(lines[i:j])
        i = j
    if not removed:
        return old_text, 0
    new_text = "".join(out)
    entries = parse_yaml(new_text).get("sources") or []
    old_count = len(parse_yaml(old_text).get("sources") or [])
    leftover = {e["id"] for e in entries} & drop
    if leftover:
        raise RuntimeError(f"{label}: failed to remove {len(leftover)} ids, "
                           f"e.g. {sorted(leftover)[:3]}")
    if len(entries) != old_count - removed:
        raise RuntimeError(f"{label}: count mismatch {old_count} - {removed} != {len(entries)}")
    return new_text, removed


# --- manifest shard text --------------------------------------------------------------------------

def manifest_shard_text(group) -> str:
    """Canonical text of one manifest shard: rows sorted by (topic, id) for stable diffs."""
    return "".join(json.dumps(r, ensure_ascii=False) + "\n"
                   for r in sorted(group, key=lambda x: (x.get("topic", ""), x["id"])))


# --- eligibility policy schema --------------------------------------------------------------------

def validate_eligibility(data: object) -> list[str]:
    """Return schema errors for registry/eligibility.json.

    Version 2 rules carry ``effects: {"collection": allow|deny, "default_corpus": allow|deny}``
    (at least one deny) and may also select by ``license``; their ``backends`` (the finders a
    collection deny keeps disabled) may be empty. Version 1 rules have no effects and mean
    LEGACY_EFFECTS (deny both)."""
    if not isinstance(data, dict):
        return ["top level must be an object"]
    errors: list[str] = []
    version = data.get("version")
    if version not in (1, 2):
        errors.append("version must be 1 or 2")
    restrictions = data.get("restrictions")
    if not isinstance(restrictions, dict):
        errors.append("restrictions must be an object")
        return errors
    for name, rule in restrictions.items():
        label = f"restrictions.{name}"
        if not name:
            errors.append("restriction names must be non-empty")
        if not isinstance(rule, dict):
            errors.append(f"{label} must be an object")
            continue
        if rule.get("status") != "restricted":
            errors.append(f"{label}.status must be 'restricted'")
        selectors = SELECTORS if version == 2 else ("id_prefix", "source")
        match = rule.get("match")
        if not isinstance(match, dict) or not match:
            errors.append(f"{label}.match must be a non-empty object")
        else:
            unknown = sorted(set(match) - set(selectors))
            if unknown:
                errors.append(f"{label}.match has unknown selector(s): {', '.join(unknown)}")
            for key, value in match.items():
                if not isinstance(value, str) or not value:
                    errors.append(f"{label}.match.{key} must be a non-empty string")
        if version == 2:
            effects = rule.get("effects")
            if not isinstance(effects, dict) or set(effects) != set(EFFECT_KEYS) or any(
                    v not in ("allow", "deny") for v in effects.values()):
                errors.append(f"{label}.effects must map collection and default_corpus to "
                              "'allow' or 'deny'")
            elif "deny" not in effects.values():
                errors.append(f"{label}.effects must deny something")
        elif "effects" in rule:
            errors.append(f"{label}.effects needs version 2")
        backends = rule.get("backends")
        if not isinstance(backends, list) or any(not isinstance(v, str) or not v
                                                 for v in backends) \
                or (version != 2 and not backends):
            errors.append(f"{label}.backends must be a "
                          f"{'' if version == 2 else 'non-empty '}string list")
        for key in ("reason", "decided_at"):
            if not isinstance(rule.get(key), str) or not rule[key]:
                errors.append(f"{label}.{key} must be a non-empty string")
        urls = rule.get("evidence_urls")
        if (not isinstance(urls, list) or not urls
                or any(not isinstance(url, str) or not url.startswith("https://") for url in urls)):
            errors.append(f"{label}.evidence_urls must be a non-empty HTTPS URL list")
    return errors


def rule_matches(entry: dict, rule: dict) -> bool:
    """Every selector of `rule` matches the record (selectors are ANDed)."""
    match = rule["match"]
    if "id_prefix" in match and not str(entry.get("id", "")).startswith(match["id_prefix"]):
        return False
    if "source" in match and entry.get("source") != match["source"]:
        return False
    if "license" in match and entry.get("license") != match["license"]:
        return False
    return True


def rule_effects(rule: dict) -> dict:
    """A rule's effects; a version-1 rule (none recorded) keeps LEGACY_EFFECTS."""
    return rule.get("effects") or LEGACY_EFFECTS


def matching_rules(entry: dict, restrictions: dict[str, dict]) -> list[tuple[str, dict]]:
    """EVERY committed rule matching a record: rules with different effects may overlap, so no
    decision may stop at the first match."""
    return [(name, rule) for name, rule in restrictions.items() if rule_matches(entry, rule)]


def restriction_for(entry: dict, restrictions: dict[str, dict]) -> tuple[str, dict] | None:
    """The first committed rule matching a record, for REPORTING which rule applies. Decisions
    use matching_rules and the predicates below."""
    found = matching_rules(entry, restrictions)
    return found[0] if found else None


def is_collection_eligible(entry: dict, restrictions: dict[str, dict]) -> bool:
    """Whether the record's bytes may be collected (fetched, extracted, cleaned, kept): no
    matching rule denies collection. A licence never makes this false; host/access policy
    (host_policy.suspended, challenges, pacing) still governs each request separately."""
    return not any(rule_effects(rule)["collection"] == "deny"
                   for _, rule in matching_rules(entry, restrictions))


def is_policy_held(entry: dict, restrictions: dict[str, dict]) -> bool:
    """A matching rule denies the record the default view. Collection denial alone only stops
    further downloads: it never revokes default use of what is already held (the two effects are
    independent; Codex review ca1, P2-4)."""
    return any(rule_effects(rule)["default_corpus"] == "deny"
               for _, rule in matching_rules(entry, restrictions))


def use_class(entry: dict, restrictions: dict[str, dict]) -> str:
    """The record's use class (USE_CLASSES): "policy-held" under a matching rule, else the class
    of its licence tag (unknown or missing: "unverified")."""
    if is_policy_held(entry, restrictions):
        return "policy-held"
    return LICENSE_CLASSES.get(entry.get("license"), "unverified")


def is_default_corpus_eligible(entry: dict, restrictions: dict[str, dict]) -> bool:
    """Whether the default corpus/ view (the project's existing use policy) admits the record.
    Independent of collection."""
    return use_class(entry, restrictions) == "open"


def view_of(entry: dict, restrictions: dict[str, dict]) -> str:
    """The materialized view a record's cleaned payload belongs to: DEFAULT_VIEW or its class."""
    cls = use_class(entry, restrictions)
    return DEFAULT_VIEW if cls == "open" else cls


def view_root(view: str) -> str:
    """The directory (relative to the data root) holding a view's cleaned files."""
    if view == DEFAULT_VIEW:
        return "corpus"
    if view not in CLASSIFIED_VIEWS:
        raise ValueError(f"unknown view {view!r}")
    return f"{COLLECTION_DIR}/{view}/corpus"


def corpus_path_for(entry: dict, restrictions: dict[str, dict]) -> str:
    """The logical path of a record's cleaned payload: corpus/<id>.md in the default view,
    collection/<class>/corpus/<id>.md otherwise. The one place this is computed."""
    return f"{view_root(view_of(entry, restrictions))}/{entry['id']}.md"


def collection_view_path(entry: dict, stage: str, cls: str) -> str | None:
    """Where class `cls`'s rebuildable raw/text view presents a record's canonical payload
    (collection/<class>/<raw_path or text_path>); None without a usable claim."""
    field = {"raw": "raw_path", "text": "text_path"}[stage]
    path = entry.get(field)
    if not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/"):
        return None
    return f"{COLLECTION_DIR}/{cls}/{path}"


def is_corpus_view_member(row: dict, view: str, restrictions: dict[str, dict]) -> bool:
    """A successful record with a cleaned-payload claim that belongs to `view`."""
    return (row.get("status") == "ok" and bool(row.get("corpus_path"))
            and view_of(row, restrictions) == view)


def is_training_eligible(entry: dict, restrictions: dict[str, dict]) -> bool:
    """DEPRECATED alias of is_default_corpus_eligible (default-view eligibility). It no longer
    says anything about collection: fetching asks is_collection_eligible."""
    return is_default_corpus_eligible(entry, restrictions)
