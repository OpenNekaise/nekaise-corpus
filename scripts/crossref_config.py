#!/usr/bin/env python3
"""crossref_config.py — registry/crossref_venues.json: schema, loader and loader-host settings.

The reviewed configuration of the Crossref venue vein (scripts/find_crossref.py): open
proceedings and journals of the built environment, enumerated through the Crossref REST API and
downloaded from the venue's own reviewed hosts. It lives outside the finder so that the contracts
gate (scripts/check_contracts.py) and the loader (scripts/build_corpus.py) can validate and read
it without importing a finder — the pattern of scripts/repo_config.py.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import oa_resolution
import registry
import store

CONFIG_PATH = store.config_path("crossref_venues.json", registry.ROOT)
MIN_DELAY = 2.0        # seconds between requests to a venue host (robots Crawl-delay may raise it)
RUN_SECONDS = 270.0    # loader budget per host and run (HOST_RUN_CAP = RUN_SECONDS / delay)
# Crossref work types a venue may harvest -> the registry document_type
TYPES = {"proceedings-article": "conference-paper", "journal-article": "journal-article"}
# how a work's PDF URL is obtained (find_crossref.pdf_url):
#   link      a Crossref `link` of content-type application/pdf
#   template  a regular-expression rewrite of the DOI or of the Crossref landing URL
#   landing   one polite read of the landing page; its citation_pdf_url meta element
PDF_MODES = ("link", "template", "landing")
DECISIONS = ("go", "rejected", "later")
TOPICS = ("controls_bas", "equipment_systems", "building_energy", "commissioning_fdd",
          "standards_protocols", "structures_civil", "construction", "materials",
          "architecture", "infrastructure", "urban", "simulation_modeling")  # lint_registry.TOPICS
BY_TITLE = "by-title"   # topic from the title (bes_relevance.topic_for)
KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,15}")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
PREFIX = re.compile(r"10\.\d{4,9}")
ISSN = re.compile(r"\d{4}-\d{3}[\dX]")
HOST = re.compile(r"[a-z0-9.-]+")
SOURCE = re.compile(r"crossref_[a-z0-9_]{2,24}")


def _pattern(value: object) -> re.Pattern | None:
    try:
        return re.compile(value) if isinstance(value, str) and value else None
    except re.error:
        return None


def _on_host(pattern: re.Pattern, hosts: list[str]) -> bool:
    plain = pattern.pattern.replace("\\", "")
    return any(plain.startswith(f"^https://{host}/") for host in hosts)


def validate(data: object) -> list[str]:
    """Schema errors of registry/crossref_venues.json (the contracts gate calls this too)."""
    if not isinstance(data, dict):
        return ["top level must be an object"]
    venues = data.get("venues")
    if not isinstance(venues, dict):
        return ["venues must be an object keyed by venue key"]
    errors: list[str] = []
    sources: dict[str, str] = {}
    for key, cfg in venues.items():
        label = f"venues.{key}"
        if not isinstance(key, str) or not KEY.fullmatch(key):
            errors.append(f"{label}: key must be a short lowercase slug")
        if not isinstance(cfg, dict):
            errors.append(f"{label}: must be an object")
            continue
        for field in ("name", "source", "filter", "hosts", "pdf", "pdf_pattern", "topic",
                      "rights"):
            if not cfg.get(field):
                errors.append(f"{label}: missing {field}")
        source = cfg.get("source")
        if not isinstance(source, str) or not SOURCE.fullmatch(source):
            errors.append(f"{label}: source must look like crossref_<name>")
        elif sources.setdefault(source, key) != key:
            errors.append(f"{label}: source {source} is also used by {sources[source]}")
        flt = cfg.get("filter")
        if not isinstance(flt, dict) or not (flt.get("prefix") or flt.get("issn")):
            errors.append(f"{label}: filter needs a DOI prefix and / or ISSNs")
            flt = {}
        if set(flt) - {"prefix", "issn"}:
            errors.append(f"{label}: filter knows only prefix and issn")
        if "prefix" in flt and not (isinstance(flt["prefix"], str)
                                    and PREFIX.fullmatch(flt["prefix"])):
            errors.append(f"{label}: filter.prefix must be a DOI prefix (10.NNNN)")
        issn = flt.get("issn", [])
        if (not isinstance(issn, list) or len(set(issn)) != len(issn)
                or not all(isinstance(i, str) and ISSN.fullmatch(i) for i in issn)):
            errors.append(f"{label}: filter.issn must be a list of distinct ISSNs (NNNN-NNNN)")
        types = cfg.get("types", list(TYPES))
        if (not isinstance(types, list) or not types or len(set(types)) != len(types)
                or not all(t in TYPES for t in types)):
            errors.append(f"{label}: types must be a non-empty list from {list(TYPES)}")
        hosts = cfg.get("hosts")
        if (not isinstance(hosts, list) or not hosts or len(set(hosts)) != len(hosts)
                or not all(isinstance(h, str) and HOST.fullmatch(h) for h in hosts)):
            errors.append(f"{label}: hosts must list the reviewed host names")
            hosts = []
        pdf_pattern = _pattern(cfg.get("pdf_pattern"))
        if pdf_pattern is None:
            errors.append(f"{label}: pdf_pattern must be a regular expression")
        elif not _on_host(pdf_pattern, hosts):
            errors.append(f"{label}: pdf_pattern must start with ^https://<a listed host>/ "
                          "(escaped)")
        pdf = cfg.get("pdf")
        if not isinstance(pdf, dict) or pdf.get("mode") not in PDF_MODES:
            errors.append(f"{label}: pdf.mode must be one of {PDF_MODES}")
        else:
            mode = pdf["mode"]
            allowed = {"link": {"mode"}, "template": {"mode", "from", "match", "url"},
                       "landing": {"mode", "match", "url", "landing_pattern"}}[mode]
            if set(pdf) - allowed:
                errors.append(f"{label}: pdf ({mode}) knows only {sorted(allowed)}")
            if mode in ("template", "landing"):
                if _pattern(pdf.get("match")) is None:
                    errors.append(f"{label}: pdf.match must be a regular expression")
                if not isinstance(pdf.get("url"), str) or not pdf["url"].startswith("https://"):
                    errors.append(f"{label}: pdf.url must be an https URL template")
                elif not any(pdf["url"].startswith(f"https://{host}/") for host in hosts):
                    errors.append(f"{label}: pdf.url must be on a listed host")
            if mode == "template" and pdf.get("from") not in ("doi", "landing"):
                errors.append(f"{label}: pdf.from must be 'doi' or 'landing'")
            if mode == "landing":
                landing = _pattern(pdf.get("landing_pattern"))
                if landing is None:
                    errors.append(f"{label}: pdf.landing_pattern must be a regular expression")
                elif not _on_host(landing, hosts):
                    errors.append(f"{label}: pdf.landing_pattern must start with "
                                  "^https://<a listed host>/ (escaped)")
        delay = cfg.get("crawl_delay")
        if not isinstance(delay, (int, float)) or isinstance(delay, bool) or delay < MIN_DELAY:
            errors.append(f"{label}: crawl_delay must be a number >= {MIN_DELAY}")
        if cfg.get("topic") not in (*TOPICS, BY_TITLE):
            errors.append(f"{label}: topic must be a registry topic or '{BY_TITLE}'")
        if cfg.get("relevance", "gate") not in ("gate", "all"):
            errors.append(f"{label}: relevance must be 'gate' or 'all'")
        if not re.fullmatch(r"[a-z]{2}", str(cfg.get("language", "en"))):
            errors.append(f"{label}: language must be a two-letter code")
        for field in ("container", "skip_container", "skip_titles"):
            if field in cfg and _pattern(cfg[field]) is None:
                errors.append(f"{label}: {field} must be a regular expression")
        statement = cfg.get("licence_statement")
        if statement is not None:
            if not isinstance(statement, dict):
                errors.append(f"{label}: licence_statement must be an object")
            else:
                for field in ("url", "evidence", "source_url"):
                    if not isinstance(statement.get(field), str) or not statement[field].strip():
                        errors.append(f"{label}: licence_statement.{field} is required")
                stated = oa_resolution.structured_licence(
                    "venue", str(statement.get("url") or ""))
                if (stated is None or stated.status not in ("accepted", "restricted")
                        or not stated.url or stated.tag != statement.get("tag")):
                    errors.append(f"{label}: licence_statement.url must be a canonical Creative "
                                  "Commons URL that names licence_statement.tag")
                year = statement.get("from_year")
                if year is not None and (not isinstance(year, int) or isinstance(year, bool)
                                         or not 1900 <= year <= 2100):
                    errors.append(f"{label}: licence_statement.from_year must be a year")
        if not isinstance(cfg.get("enabled"), bool):
            errors.append(f"{label}: enabled must be true or false")
        rights = cfg.get("rights")
        if not isinstance(rights, dict):
            errors.append(f"{label}: rights must be an object")
            continue
        for field in ("robots", "terms_url", "terms_excerpt", "reviewed_at", "decision"):
            if not isinstance(rights.get(field), str) or not rights[field].strip():
                errors.append(f"{label}: rights.{field} is required")
        samples = rights.get("samples")
        if (not isinstance(samples, list)
                or not all(isinstance(s, str) and s.strip() for s in samples)):
            errors.append(f"{label}: rights.samples must list the sample downloads")
        if rights.get("decision") not in DECISIONS:
            errors.append(f"{label}: rights.decision must be one of {DECISIONS}")
        if not DATE.fullmatch(str(rights.get("reviewed_at") or "")):
            errors.append(f"{label}: rights.reviewed_at must be YYYY-MM-DD")
        if cfg.get("enabled"):
            if rights.get("decision") != "go":
                errors.append(f"{label}: an enabled venue needs rights.decision 'go'")
            if isinstance(samples, list) and len(samples) < 2:
                errors.append(f"{label}: an enabled venue needs at least 2 sample downloads")
    backlog = data.get("backlog", [])
    if not isinstance(backlog, list):
        errors.append("backlog must be a list")
    else:
        for index, row in enumerate(backlog):
            if (not isinstance(row, dict) or not row.get("name") or not row.get("reason")
                    or row.get("status") not in ("later", "rejected")):
                errors.append(f"backlog[{index}]: needs name, status later|rejected and reason")
    return errors


def load_config(path: Path | None = None) -> dict[str, dict]:
    """Venue configs keyed by key; fails closed on schema problems."""
    path = Path(path or CONFIG_PATH)
    data = json.loads(path.read_text())
    errors = validate(data)
    if errors:
        raise ValueError(f"invalid {path}: " + "; ".join(errors))
    return data["venues"]


def source_hosts(venues: dict[str, dict]) -> dict[str, frozenset[str]]:
    """source -> the reviewed hosts of that venue (enabled or not): the loader keeps a venue
    row's every hop and robots.txt redirect on them."""
    return {cfg["source"]: frozenset(cfg["hosts"]) for cfg in venues.values()}


def loader_hosts(venues: dict[str, dict]) -> dict[str, dict]:
    """host -> {"delay": seconds, "cap": downloads per run} for EVERY configured venue, enabled
    or not: rows registered before a venue was disabled are still fetched, and must keep the
    same protections (serial, paced, honest UA, per-run cap)."""
    out: dict[str, dict] = {}
    for cfg in venues.values():
        delay = max(float(cfg["crawl_delay"]), MIN_DELAY)
        for host in cfg["hosts"]:
            delay_ = max(delay, out.get(host, {}).get("delay", 0.0))
            out[host] = {"delay": delay_, "cap": max(1, int(RUN_SECONDS // delay_))}
    return out
