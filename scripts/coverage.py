#!/usr/bin/env python3
"""coverage.py — what the corpus HAS vs. what it's MISSING, straight from the manifest.

The mission is to find *all* open building-energy data, so the agent needs a live denominator:
which KINDS of data we already hold and which are gaps. This reads the manifest, buckets every
fetched doc into a genre (the "universe" of building-energy data below), and prints have-vs-target
with the gaps flagged. It is self-updating: run it after every load and the numbers refresh. A
source it does not recognize is reported as "uncategorized" so the map can't silently drift -- add
that source to SOURCE_GENRE (one line) when it shows up.

    python scripts/coverage.py            # print the coverage table (gaps first)
    python scripts/coverage.py --sources  # also dump the raw per-source counts
"""
from __future__ import annotations

import argparse
import re
from collections import Counter
from pathlib import Path

import corpus_stats
import registry
import store

HERE = Path(__file__).resolve().parents[1]  # repo root (this file lives in scripts/)

# The UNIVERSE of building-energy data kinds (the target list). Curated + slowly grown: add a row
# only when a genuinely new KIND of source appears. The "have" count is computed, never hand-typed.
GENRES = [
    ("research_papers",      "arXiv · OpenAlex · OA journals"),
    ("books_textbooks",      "OAPEN / IntechOpen CC-BY books · OER textbooks"),
    ("us_gov_lab_reports",   "OSTI · NREL · PNNL · LBNL · ORNL · DOE/FEMP"),
    ("international_bodies",  "IEA EBC · EU JRC · IPEEC · REHVA"),
    ("codes_standards",      "IECC · ASHRAE 90.1 / G36 · Title 24 · ISO/EN"),
    ("public_datasets",      "ResStock/ComStock · OpenEI · EIA CBECS/RECS · Bldg Data Genome"),
    ("equipment_mfr_docs",
     "manufacturer product literature (HVAC/controls equipment + construction products; "
     "open per operator 2026-08-28)"),
    ("software_sim_docs",    "EnergyPlus · OpenStudio · Modelica · DOE-2 · VOLTTRON"),
    ("ontology_dataspec",    "Brick · Haystack · ASHRAE 223P · BACnet · gbXML · IFC"),
    ("practitioner_qa",      "Unmet Hours · HVAC-Talk · StackExchange"),
    ("encyclopedic",         "Wikipedia · glossaries"),
    ("industry_ngo_utility", "ACEEE · RMI · USGBC/LEED · utility programs"),
    ("patents",              "Google Patents · USPTO (public-domain text)"),
]

# source bucket -> genre. Add a line whenever coverage.py reports an uncategorized source.
SOURCE_GENRE = {
    "arxiv": "research_papers", "openalex": "research_papers", "academic": "research_papers",
    "jstage_aij": "research_papers", "modelica_conf": "research_papers",
    "scielo_scl": "research_papers", "scielo_mex": "research_papers",
    "scielo_arg": "research_papers", "scielo_prt": "research_papers",
    "scielo_cri": "research_papers", "scielo_sza": "research_papers",
    "scielo_col": "research_papers",
    "osti": "us_gov_lab_reports", "osti_sim": "us_gov_lab_reports", "osti_aec": "us_gov_lab_reports", "gov_osti": "us_gov_lab_reports", "gov_pnnl": "us_gov_lab_reports",
    "gov_lbnl": "us_gov_lab_reports", "gov_doe": "us_gov_lab_reports", "gov_ca": "us_gov_lab_reports",
    "nist": "us_gov_lab_reports", "gsa": "us_gov_lab_reports", "naseo": "us_gov_lab_reports",
    "calnext": "us_gov_lab_reports", "wbdg": "us_gov_lab_reports", "energystar": "us_gov_lab_reports",
    "web": "us_gov_lab_reports", "eere": "us_gov_lab_reports",
    "iea_ebc": "international_bodies", "eu_jrc": "international_bodies", "iea": "international_bodies",
    "jrc": "international_bodies", "worldbank": "international_bodies",
    "worldbank_wds": "international_bodies", "boverket": "international_bodies",
    "nrcan_oee": "international_bodies", "canada_publications": "international_bodies",
    "nz_mbie": "international_bodies", "seai": "international_bodies",
    "aivc": "international_bodies",
    "ashrae": "codes_standards", "energycodes": "codes_standards",
    "doe_energycodes": "codes_standards", "wbdg_ufc": "codes_standards",
    "access_board": "codes_standards",
    "eia": "public_datasets", "openei": "public_datasets", "datasets": "public_datasets",
    "volttron": "software_sim_docs", "modelica_buildings": "software_sim_docs", "docs": "software_sim_docs",
    "buildingspy": "software_sim_docs", "energyplus-api": "software_sim_docs",
    "energyplus-docs": "software_sim_docs", "eppy": "software_sim_docs",
    "openstudio-docs": "software_sim_docs", "soep": "software_sim_docs",
    "openmodelica-docs": "software_sim_docs", "modelica-spec": "software_sim_docs",
    "brick": "ontology_dataspec", "haystack": "ontology_dataspec", "open223": "ontology_dataspec",
    "unmethours": "practitioner_qa", "diva": "research_papers",
    "zenodo_sim": "research_papers",
    "europepmc": "research_papers",
    "wikipedia": "encyclopedic",
    "aceee": "industry_ngo_utility",
    "ngo_globalabc": "industry_ngo_utility",
    "openaire_deliverable": "international_bodies",
    "cordis_deliverable": "international_bodies",
    "zenodo": "research_papers",
    "cec": "us_gov_lab_reports",
    "patents": "patents",
    "google_patents": "patents",
}

# Some registry sources describe the acquisition channel rather than the document's originating
# collection. Keep narrowly reviewed id-prefix overrides here so those documents do not disappear
# into the channel's broader genre. These run before SOURCE_GENRE/PREFIX_GENRE.
ID_PREFIX_GENRE = [
    (("doc-ufc-", "doc-ufgs-", "ufc-", "ufgs-"), "codes_standards"),
    (("iag-globalabc-", "iag-global-status-report-for-buildings-and-constructio"),
     "industry_ngo_utility"),
]

# Some broad government sources also publish the regulations themselves. Match only reviewed,
# source-specific title families: generic terms such as "building regulations" also occur in
# consultations, impact assessments, and guidance that belong in the source's broader genre.
TITLE_GENRE = [
    (("gov_uk",), re.compile(r"\bApproved Documents?\b", re.IGNORECASE), "codes_standards"),
    (
        ("boverket",),
        re.compile(
            r"^(?:Boverkets (?:byggregler|konstruktionsregler|föreskrifter)|"
            r"Allmänna råd|Regelsamling)\b",
            re.IGNORECASE,
        ),
        "codes_standards",
    ),
]

# prefix fallback for the long tail of source buckets (an exact SOURCE_GENRE match wins).
# Order matters: first hit applies.
PREFIX_GENRE = [
    (("vendor_",), "equipment_mfr_docs"),
    (("gh_",), "software_sim_docs"),
    (("oapen", "intechopen", "textbook", "oer", "internet_archive", "wikibooks"), "books_textbooks"),
    (("wikipedia",), "encyclopedic"),
    (("gov_uk", "sdz_at", "hdz_at", "ademe", "bri_jp", "nilim_jp"), "international_bodies"),
    # repo_*: find_repo (registry/repositories.json)
    # crossref_*: find_crossref (registry/crossref_venues.json)
    (("kitopen", "ojs_", "repo_", "crossref_"), "research_papers"),
    (("gov_", "doe", "eere", "epa", "fhwa", "fema", "usgs", "osha", "gsa", "nps", "hud", "usda",
      "wbdg", "nist", "nasa", "ornl", "sandia", "access_board", "noaa", "usbr"), "us_gov_lab_reports"),
]


def genre_of(src: str) -> str | None:
    g = SOURCE_GENRE.get(src)
    if g:
        return g
    for prefixes, genre in PREFIX_GENRE:
        if src.startswith(prefixes):
            return genre
    return None


def genre_of_row(row: dict) -> str | None:
    doc_id = str(row.get("id") or "")
    for prefixes, genre in ID_PREFIX_GENRE:
        if doc_id.startswith(prefixes):
            return genre
    source = str(row.get("source") or "")
    title = str(row.get("title") or "")
    for sources, pattern, genre in TITLE_GENRE:
        if source in sources and pattern.search(title):
            return genre
    return genre_of(source)


def status(n: int) -> str:
    if n == 0:
        return "NONE  ← gap"
    if n < 16:
        return "thin  ← grow"
    if n < 61:
        return "some"
    return "heavy"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", action="store_true", help="also dump raw per-source counts")
    ap.add_argument("--lock-timeout", type=float, default=60)
    args = ap.parse_args()

    with store.open(root=registry.ROOT).read(timeout=args.lock_timeout) as view:
        restrictions, _ = store.pinned_policy(view)
        ok = list(corpus_stats.iter_eligible(view, restrictions, fields=("id", "source", "title")))
        excluded_count = corpus_stats.compute(view, restrictions).excluded
    by_source = Counter(r.get("source") for r in ok)

    counts = {g: 0 for g, _ in GENRES}
    uncategorized: Counter = Counter()
    by_source_genre: dict[str | None, Counter] = {}
    for row in ok:
        src = row.get("source")
        g = genre_of_row(row)
        by_source_genre.setdefault(src, Counter())[g or "??"] += 1
        if g:
            counts[g] += 1
        else:
            uncategorized[src] += 1

    print(f"corpus coverage — {len(ok)} training-eligible docs "
          f"across {len(GENRES)} target genres")
    print(f"  {excluded_count} training-excluded provenance rows omitted\n")
    print(f"  {'genre':22} {'have':>5}  {'status':14} where it lives")
    print("  " + "-" * 92)
    # gaps first: NONE, then thin, then the well-covered ones
    order = sorted(GENRES, key=lambda gh: (counts[gh[0]] >= 16, counts[gh[0]] >= 61, counts[gh[0]]))
    for g, hint in order:
        print(f"  {g:22} {counts[g]:>5}  {status(counts[g]):14} {hint}")

    gaps = [g for g, _ in GENRES if counts[g] == 0]
    thin = [g for g, _ in GENRES if 0 < counts[g] < 16]
    print()
    if gaps:
        print(f"  MISSING entirely : {', '.join(gaps)}")
    if thin:
        print(f"  thin (grow next) : {', '.join(thin)}")
    if uncategorized:
        print(f"  ⚠ uncategorized sources (add to SOURCE_GENRE): {dict(uncategorized)}")

    if args.sources:
        print("\nby source:")
        for s, n in by_source.most_common():
            split = by_source_genre[s]
            labels = ", ".join(
                genre if count == n else f"{genre}:{count}"
                for genre, count in split.most_common()
            )
            print(f"  {s:20} {n:>4}  -> {labels}")


if __name__ == "__main__":
    main()
