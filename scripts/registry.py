#!/usr/bin/env python3
"""registry.py — registry vocabulary, policy helpers, the finder proposal protocol, and the
DEPRECATED list/set adapters over the store (ADR 0001 stage 3, step 7).

Tracked state (registry shards, manifest, prune ledger, blocklist, control documents, journal) is
read and written through scripts/store.py only. This module keeps:

* the layout vocabulary every caller shares, re-exported from scripts/state_codec.py (routing,
  normalization, YAML/manifest shard text, eligibility schema) — pure functions, no I/O;
* git-owned policy loaders (eligibility, host policy; located by store.config_path);
* the finder proposal protocol: append_entries() stages a finder's entries (and find_github's
  passes) in NEKAISE_PROPOSAL_FILE during a round's discovery phase, which run_round merges in
  its discovery transaction;
* deprecated compatibility adapters with the old list/set API — load_entries, load_manifest_rows,
  write_manifest_rows, existing_keys, remove_ids, load_prune_ledger_rows, and append_entries
  outside proposal mode — each one store view or one store transaction (store_broker.run_batch:
  through the broker of the round or maintenance window it runs in, else under its own writer).
  No production caller uses the read/rewrite adapters (tests/test_architecture.py); they exist
  for ad-hoc operator scripts and go away with the stage-4 cutover.
"""
from __future__ import annotations

import json
import os
import re
import warnings
from pathlib import Path

import ops
import store
from state_codec import (  # noqa: F401 — the shared vocabulary, re-exported for callers
    BUDGETED_PREFIXES, CLASS_POLICY_VERSION, CLASSIFIED_VIEWS, COLLECTION_DIR, CORPUS_FIELDS,
    CURATED,
    DEFAULT_VIEW, DISCOVERED_PREFIXES, ENTRY_RE, FIELDS, HASH_BUCKETS, KNOWN_LICENSES,
    LICENSE_CLASSES, OPEN_USE_LICENSES, OPTIONAL_FIELDS, PROGRAMME_PREFIXES, PRUNE_LEDGER_BUCKETS,
    REQUIRED_FIELDS,
    RESTRICTED_USE_LICENSES, SHARDS, USE_CLASSES, VIEWS, collection_view_path, corpus_path_for,
    discovered, emit_entry, is_collection_eligible, is_corpus_view_member,
    is_default_corpus_eligible, is_policy_held, is_training_eligible, manifest_shard,
    manifest_shard_text, matching_rules, norm, parse_yaml, prune_ledger_name,
    remove_ids_from_text, restriction_for, rule_effects, shard_filename, shard_header, slug,
    uniquify_ids, use_class, validate_eligibility, view_of, view_root,
)

ROOT = Path(__file__).resolve().parents[1]  # repo root (this file lives in scripts/)
# One-shot registration tools that an eligibility restriction may name in `backends` although
# they have no registry/backends.json entry (they never run in rounds). crawl_docs refuses to
# register pages whose source a restriction covers.
MANUAL_TOOLS = frozenset({"crawl_docs"})
# How long a deprecated adapter waits for a running round (its own writer or read lock).
LOCK_TIMEOUT = 30.0


# Eligibility restrictions and host fetch policy are read ONLY from a store view's pinned
# configuration — store.pinned_policy(view): validated, failing closed, and consistent with the
# data the same view serves (tests/test_architecture.py). Restrictions are an overlay, not a
# destructive registry rewrite: provenance stays intact while policy-blocked material is kept
# out of fetches and the training-ready corpus. This module keeps the pure policy functions.


def suspended_unavailable(row: dict, policy: dict[str, dict], root: Path | None = None) -> bool:
    """A successful row on a fetch-SUSPENDED host whose extracted text is not on this machine.

    Its provenance stays committed and it stays TRAINING-ELIGIBLE (a fetch suspension is not an
    exclusion; committed statistics count it on every machine), but the loader may not re-fetch
    it (e.g. on a fresh clone), so it is "locally unavailable, suspended": the cleaner does not
    expect it in corpus/, local-availability reports list it, and it may never claim a title or
    bytes over an available copy.

    The suspended host is the row's own (its url) or the destination its last fetch was refused
    at: a row whose url is on an allowed host that REDIRECTS to a suspended one carries the
    loader's `suspended_redirect` hint (build_corpus.keep_ok_provenance), and counts while that
    suspension stands.
    """
    if row.get("status") != "ok" or not policy:
        return False
    url = row.get("url") or ""
    hinted = bool(row.get("suspended_redirect"))  # rare: checked before the url pre-filter
    if not hinted and not any(host in url for host in policy):  # cheap, over 1.6M rows
        return False
    import host_policy

    if not host_policy.row_suspended(row, policy):
        return False
    text_path = row.get("text_path")
    return not text_path or not ((root or ROOT) / text_path).exists()


def restoration_budgeted(sid: str) -> bool:
    """Whether restoring this id's bytes from the network is BUDGETED like new work: the
    compliance programme (state_codec.PROGRAMME_PREFIXES) and the bounded pilots
    (state_codec.BUDGETED_PREFIXES). Such a restoration can be deferred to a later round."""
    return str(sid).startswith(PROGRAMME_PREFIXES + BUDGETED_PREFIXES)


def programme_unavailable(row: dict, root: Path | None = None, exists=None) -> bool:
    """A successful row whose restoration is budgeted (restoration_budgeted: the compliance
    programme and the bounded pilots) holding NEITHER its
    extracted text NOR its raw bytes on this machine: its network restoration is budgeted (and
    review-gated) and may be deferred to a later round, and a dated snapshot (URL fragment
    `#tom-…`) may be unrestorable because the upstream serves only the current version. Locally
    unavailable, never re-judged from missing or newer text. A row whose raw bytes ARE held is not
    unavailable: its text is repaired by local re-extraction (build_corpus). `exists(row, stage)`
    answers for versioned staged runs; default: the row's raw_path/text_path under `root`."""
    if row.get("status") != "ok" or not restoration_budgeted(row.get("id", "")):
        return False
    if exists is None:
        def exists(r, stage):
            rel = r.get("raw_path" if stage == "raw" else "text_path")
            return bool(rel) and ((root or ROOT) / rel).exists()
    return not exists(row, "text") and not exists(row, "raw")


def locally_unavailable_rows(rows: list[dict], policy: dict[str, dict],
                             root: Path | None = None) -> list[dict]:
    """Successful suspended-host rows and budgeted/unrestorable programme rows whose payload is missing
    on THIS machine (a local availability report; never an input to committed statistics).
    `policy`: the view-pinned host policy."""
    return [row for row in rows
            if suspended_unavailable(row, policy, root) or programme_unavailable(row, root)]


def partition_manifest_ok_rows(
    rows: list[dict], restrictions: dict[str, dict]
) -> tuple[list[dict], list[dict]]:
    """Split successful provenance rows into DEFAULT-VIEW-eligible and other records (the
    other records are still collected; they belong to classified views).

    Purely manifest-based and therefore identical on every machine: local file availability
    (see locally_unavailable_rows) never changes these counts.
    """
    eligible: list[dict] = []
    excluded: list[dict] = []
    for row in rows:
        if row.get("status") != "ok":
            continue
        target = eligible if is_default_corpus_eligible(row, restrictions) else excluded
        target.append(row)
    return eligible, excluded


def is_fetchable(entry: dict, restrictions: dict[str, dict]) -> bool:
    """Compatibility name for the loader's collection decision (`restrictions`: the view-pinned
    eligibility policy). Host/access policy is checked separately, per request."""
    return is_collection_eligible(entry, restrictions)


PROPOSAL_ENV = "NEKAISE_PROPOSAL_FILE"


def read_proposal(path: Path) -> dict:
    """A finder's staged proposal: {"entries": [...]} plus, when staged, "github_passes"
    ({bucket: {doc kind: date}}, see stage_github_passes). The file is a plain JSON list of
    entries when nothing else was staged, the format every earlier round wrote."""
    data = json.loads(path.read_text()) if path.exists() else []
    if isinstance(data, list):
        return {"entries": data}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError(f"{path}: not a finder proposal")
    if unknown := set(data) - {"entries", "github_passes"}:
        raise ValueError(f"{path}: unknown proposal section(s) {sorted(unknown)}")
    return data


def _write_proposal(path: Path, doc: dict) -> None:
    payload = doc["entries"] if set(doc) == {"entries"} else doc
    ops.atomic_write_text(path, json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def merge_github_passes(current: dict, records: dict) -> dict:
    """find_github's completed doc-markup passes plus `records`; a recorded pass keeps its
    first date. Both are {bucket: {doc kind: ISO date}}."""
    merged = {bucket: dict(kinds) for bucket, kinds in (current or {}).items()}
    for bucket, kinds in records.items():
        if not isinstance(kinds, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in kinds.items()):
            raise ValueError(f"malformed github pass record for {bucket!r}")
        for kind, day in kinds.items():
            merged.setdefault(bucket, {}).setdefault(kind, day)
    return merged


def stage_github_passes(records: dict) -> bool:
    """In proposal mode (a round's discovery phase), stage find_github's completed passes next to
    its proposed entries, so run_round records them only if the finder succeeded, and return
    True. Outside proposal mode return False: the caller writes them itself."""
    if not (proposal_name := os.environ.get(PROPOSAL_ENV)):
        return False
    proposal = Path(proposal_name)
    doc = read_proposal(proposal)
    staged = merge_github_passes(doc.get("github_passes") or {}, records)
    if staged:
        doc["github_passes"] = staged
    _write_proposal(proposal, doc)
    return True


# Unicode line boundaries that json.dumps(ensure_ascii=False) writes RAW and str.splitlines()
# splits on: LINE SEPARATOR, PARAGRAPH SEPARATOR, NEXT LINE. One of them in a title or an evidence
# string cut a manifest JSONL row in two for the store's line-based shard index (2026-10-12: the
# fetch checkpoint failed with JSONDecodeError and every round rolled back). A registry entry is
# single-line text by definition, so a finder's strings are normalised here, at the one place
# every finder's output passes.
_LINE_BOUNDARIES = re.compile("[\u2028\u2029\u0085]+")
_URL_VALUE = re.compile(r"https?://\S+", re.I)  # \S excludes the three characters themselves


def single_line(value):
    """`value` with Unicode line boundaries removed from every string (nested lists/dicts too).
    In prose they become one space. In a URL they are percent-encoded as UTF-8 instead
    (U+2028 -> %E2%80%A8), which names the SAME resource: the request for it is unchanged."""
    if isinstance(value, str):
        if not _LINE_BOUNDARIES.search(value):
            return value
        if _URL_VALUE.fullmatch(_LINE_BOUNDARIES.sub("x", value)):
            return _LINE_BOUNDARIES.sub(
                lambda m: "".join(f"%{byte:02X}" for byte in m.group(0).encode("utf-8")), value)
        return _LINE_BOUNDARIES.sub(" ", value)
    if isinstance(value, dict):
        return {key: single_line(item) for key, item in value.items()}
    if isinstance(value, list):
        return [single_line(item) for item in value]
    return value


def append_entries(entries: list[dict]) -> dict[str, int]:
    """A finder's output. During a round's discovery phase run_round sets NEKAISE_PROPOSAL_FILE
    separately for each finder: entries are then atomically staged there as JSON and the round
    merges every successful proposal in its discovery transaction (the protocol; not deprecated).

    Outside proposal mode (a standalone `--append`) this is a deprecated adapter: ONE store
    transaction inserting the entries (store insert_entries: routed, validated, appended exactly
    as the legacy writer did; an id that already exists is refused). Returns {shard filename:
    appended}."""
    entries = [single_line(dict(e)) for e in entries]
    if proposal_name := os.environ.get(PROPOSAL_ENV):
        proposal = Path(proposal_name)
        doc = read_proposal(proposal)
        doc["entries"].extend(entries)
        _write_proposal(proposal, doc)
        return {"proposal.json": len(entries)}
    if entries:
        _batch("append", lambda view, batch: batch.insert_entries(entries))
    counts: dict[str, int] = {}
    for e in entries:
        name = shard_filename(e["id"])
        counts[name] = counts.get(name, 0) + 1
    return dict(sorted(counts.items()))


# --- deprecated list/set adapters over the store ---------------------------------------------------

def _deprecated(name: str, instead: str) -> None:
    warnings.warn(f"registry.{name} is a deprecated adapter over the store; use {instead}",
                  DeprecationWarning, stacklevel=3)


def _store():
    return store.open(root=ROOT)


def _batch(step: str, body):
    import store_broker  # store_broker imports store only; kept lazy for finder start-up time

    return store_broker.run_batch(_store(), step, body, timeout=LOCK_TIMEOUT)


def _scan_all(table: "store.Table", *, order: str = "key") -> list[dict]:
    with _store().read(timeout=LOCK_TIMEOUT) as view:
        out, cursor = [], None
        while True:
            page = view.scan(table, cursor=cursor, limit=store.MAX_PAGE, order=order)
            out.extend(page.rows)
            if (cursor := page.next_cursor) is None:
                return out


def load_entries() -> list[dict]:
    """DEPRECATED: every registry entry, in id order (the store keeps no registry file order;
    the legacy reader returned curated.yaml first, then shard files by name)."""
    _deprecated("load_entries", "a store view's scan(Table.ENTRIES)")
    return _scan_all(store.Table.ENTRIES)


def load_manifest_rows() -> list[dict]:
    """DEPRECATED: every manifest row in the legacy order (shard files by name, (topic, id)
    within one) — scan(Table.MANIFEST, order="legacy")."""
    _deprecated("load_manifest_rows", "a store view's scan(Table.MANIFEST, order='legacy')")
    return _scan_all(store.Table.MANIFEST, order="legacy")


def write_manifest_rows(rows, *, reason: str = "write_manifest_rows (deprecated adapter)") -> None:
    """DEPRECATED: `rows` becomes the WHOLE manifest — replacement semantics, never an upsert
    (ADR 0001 section 7, stage 3): one store transaction replace_manifest(rows, reason=reason);
    rows left out are deleted with tombstones carrying `reason`."""
    _deprecated("write_manifest_rows", "upsert_manifest / update_manifest_fields / "
                "delete_manifest (or replace_manifest) in a store transaction")
    rows = [dict(r) for r in rows]
    _batch("manifest", lambda view, batch: batch.replace_manifest(rows, reason=reason))


def remove_ids(drop: set, *, reason: str = "remove_ids (deprecated adapter)") -> int:
    """DEPRECATED: delete registry entries by id (one store transaction delete_entries; the file
    store cuts their blocks in place, every other byte kept). Returns how many existed."""
    _deprecated("remove_ids", "delete_entries in a store transaction")
    ids = sorted(i for i in drop if isinstance(i, str) and i)
    if not ids:
        return 0
    _, results = _batch("remove", lambda view, batch: batch.delete_entries(ids, reason=reason))
    return results[0] if results else 0


def load_prune_ledger_rows() -> list[dict]:
    """DEPRECATED: every prune decision (the store's ledger table in its scan order — canonical
    JSON, not file order)."""
    _deprecated("load_prune_ledger_rows", "a store view's scan(Table.LEDGER)")
    return _scan_all(store.Table.LEDGER)


def existing_keys(include_blocklist: bool = True):
    """DEPRECATED: (urls, titles, ids) already known to the corpus, as whole in-memory sets —
    normalized URLs and titles of every manifest row and registry entry, plus the pruned-URL
    blocklist by default. Finders ask scripts/dedup.py (batched store known()) instead."""
    _deprecated("existing_keys", "scripts/dedup.py (store known())")
    urls, titles, ids = set(), set(), set()
    with _store().read(timeout=LOCK_TIMEOUT) as view:
        for table in (store.Table.MANIFEST, store.Table.ENTRIES):
            cursor = None
            while True:
                page = view.scan(table, fields=("id", "url", "title"), cursor=cursor,
                                 limit=store.MAX_PAGE)
                for r in page.rows:
                    urls.add(store.norm_url(r.get("url")))
                    titles.add(norm(r.get("title")))
                    ids.add(r.get("id") or "")
                if (cursor := page.next_cursor) is None:
                    break
        if include_blocklist:
            cursor = None
            while True:
                page = view.scan(store.Table.BLOCKLIST, cursor=cursor, limit=store.MAX_PAGE)
                urls.update(r["url"] for r in page.rows)
                if (cursor := page.next_cursor) is None:
                    break
    return urls, titles, ids
