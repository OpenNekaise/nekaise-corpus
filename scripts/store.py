#!/usr/bin/env python3
"""store.py — the storage interface for all tracked corpus state (ADR 0001, stage 1).

docs/decisions/0001-storage-architecture.md moves the registry, manifest, prune ledger, blocklist
and control state out of git into PostgreSQL. This module is the seam that makes the move
incremental: every reader and writer will talk to a Store, and FileStore implements the interface
over today's files (registry/*.yaml, manifest/*.jsonl, registry/pruned-*.jsonl, pruned_urls.txt,
registry/rotation.json, registry/backend_state.json). Stage 2 adds a PostgreSQL store that must
pass tests/test_store_contract.py and produce byte-identical canonical exports.

Contract
--------
Views. Reads happen in a ReadView that is consistent for its whole lifetime: it serves one
generation (Version) and raises once the store moves past it or the view is closed. A view never
opens while an interrupted transaction or round is unrecovered, so readers cannot see a half-written
state. FileStore gets consistency from the canonical round lock; PostgreSQL will use a snapshot.

Transactions. transaction(run_id, expected_version, writer) gives read-your-writes and commits on
clean exit, all-or-nothing across every table; any exception discards everything. Transactions do
not nest. The WriterToken proves ownership (the round lock here, a fencing epoch in PostgreSQL) and
is re-verified before commit.

Replay versus retry. A run id commits at most once. The commit records a digest of the run's
REQUESTS (each mutation call and its arguments), not of its effects, so running the same run id
again with the same requests is a no-op (mutations return 0) even though the effects would now
differ; different requests under a committed run id raise.

Mutations validate the whole batch before changing anything, return the number of rows actually
changed, and are journaled: every deletion leaves a tombstone (id, reason, digest of the deleted
row) and every transaction a receipt (request digest, operation counts); see EVENT_VERSION.

Values. Rows are JSON objects. Missing and null are distinct: predicates are two-valued and every
leaf is False on a missing field except Exists. URLs normalize as strip() then trailing '/' removed
(blocklist.normalize); titles as registry.norm; empty values are never "known". Aggregates group
missing and null together as None; sums add int/float (never bool) and ignore everything else.

Scans are ordered and keyset-paginated: entries/manifest by id, blocklist by URL, ledger by its
canonical JSON, events by sequence. A cursor is bound to one view and one query.

Runtime backend state (exhaustion, outages) lives apart from git-owned backend configuration. A
backend runs only if both its configuration and its runtime state enable it; runtime state can
never override an operator's pause.

FileStore limitation: it holds every table it touches in memory for a view's lifetime (24.5 GB and
~6 minutes at 1.6M documents, measured 2026-09-24). That is today's cost, not a scalable one; the
PostgreSQL store removes it. known() avoids it through the SQLite index (30 ms per 10k candidates).

Authority (stage 4, step 1). open() is the only way production code gets a store: it asks the host
authority record (scripts/store_authority.py) which backend is authoritative for the root, and
every disagreement between that record, the environment and the database raises AuthorityError —
nothing falls back from PostgreSQL to the files. FileStore itself refuses a root whose record (or
fence) says PostgreSQL. tests/test_architecture.py forbids constructing stores anywhere else.
"""
from __future__ import annotations

import copy
import dataclasses
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

import ops
import state_codec as codec

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PAGE = 2000
MAX_PAGE = 10_000
MAX_KNOWN = 10_000
ROUND_LOCK = "corpus-round"
# A parent holding the round lock (run_round, from stage 3 on) sets this to "<pid>:<run_id>" for
# the children it spawns. A child may then open read views without the lock, but only after
# verifying that <pid> is its ancestor and really holds the lock; <run_id>'s own in-flight round
# snapshot does not count as unsettled state for it.
INHERITED_LOCK_ENV = ops.INHERITED_LOCK_ENV
# Git-owned configuration and policy documents; a store never writes them.
CONFIG_FILES = ("backends.json", "eligibility.json", "vendors.json", "host_policy.json",
                "regdocs.json", "eurlex.json", "esef.json", "repositories.json",
                "crossref_venues.json",
                "domains/modelica.json",
                "domains/energy-physical-modeling.json", "domains/sources.json",
                "domains/building-controls.json", "domains/expansion.json")
BACKEND_STATE_FILE = "backend_state.json"
# Runtime control documents: whole JSON objects that the loop maintains (not configuration, not
# rows), stored and replicated as-is. github_passes.json records find_github's completed passes;
# use_view_changes.json the cumulative default-view changes of licence reclassifications
# (scripts/audit_licence_evidence.py apply: baseline, change sets, the 1% escalation limit).
CONTROL_FILES = ("github_passes.json", "use_view_changes.json")
# The tracked layout the file store owns, relative to the repository root: what a round's git
# snapshot copies and its commit stages (run_round), and what backups archive. Nothing outside the
# store and its import/export/backup tooling spells these paths (tests/test_architecture.py).
TRACKED_PATHS = ("registry", "manifest", "pruned_urls.txt")
# Tables small enough to read unfenced for display and diagnostics (FileStore.peek).
PEEK_TABLES = ("rotation", "blocklist", "backend_state", "control")


def config_path(name: str, root: Path = ROOT) -> Path:
    """Where a git-owned configuration document (CONFIG_FILES) lives. Policy stays in git after
    the stage-4 cutover (ADR 0001: "Git owns code and policy"), so its schema-owning loaders read
    it directly; they locate it here and nowhere else. Mutable state never has a path here."""
    if name not in CONFIG_FILES:
        raise StoreError(f"{name!r} is not a configuration document")
    return Path(root) / "registry" / name
# A journal file rolls over to the next one of the same UTC day beyond this size, so no file nears
# the 80 MiB publication gate (check_contracts.MAX_CONTROL_FILE_BYTES) and no transaction rewrites
# a large file. Callers keep single transactions far below it (bounded batches).
JOURNAL_ROLL_BYTES = 32 * 1024 * 1024


class Table(str, Enum):
    ENTRIES = "entries"
    MANIFEST = "manifest"
    BLOCKLIST = "blocklist"
    LEDGER = "ledger"
    EVENTS = "events"


class Stage(str, Enum):
    RAW = "raw"
    TEXT = "text"
    CORPUS = "corpus"


MANIFEST_ONLY_FIELDS = (
    "status", "http_status", "sha256", "bytes", "raw_path", "text_path", "text_chars", "error",
    "fetched_at", "text_sha256", "extractor_version", "quality",
) + codec.CORPUS_FIELDS
LEDGER_FIELDS = (
    "id", "url", "title", "reason", "source", "topic", "license", "http_status", "error",
    "sha256", "quality", "blocklisted", "pruned_at", "run_id",
)
EVENT_FIELDS = (
    "seq", "event_id", "run_id", "at", "table", "op", "id", "before", "after", "reason", "digest",
    "v", "counts", "before_sha256",
)
# The journal's event contract (ADR 0001 stage 3, step 6; shared by every backend). Version 1
# events (no "v") carried whole before/after rows for every mutation; they stay valid as written.
# Version 2 journals only (a) a tombstone per deleted row — table, id, reason and the sha256 of
# the deleted row's canonical JSON — and (b) one receipt per transaction: the commit row with the
# request digest (the replay identity) and the number of operations per table and op. Inserted
# and updated rows are not imaged: their state is the tables themselves, and a full re-clean
# would otherwise journal gigabytes.
EVENT_VERSION = 2


def journal_op(table: str, op: str, sid, before=None, reason=None) -> dict:
    """The compact in-transaction record of one mutation (what journal_events needs)."""
    rec = {"table": table, "op": op, "id": sid}
    if op == "delete":
        rec["reason"] = reason
        rec["before_sha256"] = None if before is None else hashlib.sha256(
            canonical_row(before).encode()).hexdigest()
    return rec


def journal_events(ops: Sequence[Mapping], run_id: str, at: str, last_seq: int,
                   digest: str) -> list[dict]:
    """A committed transaction's version-2 journal rows: its tombstones, then its receipt."""
    rows, counts, n, seq = [], {}, 0, last_seq
    for op in ops:
        per = counts.setdefault(op["table"], {})
        per[op["op"]] = per.get(op["op"], 0) + 1
        if op["op"] == "delete":
            n += 1
            seq += 1
            rows.append({"v": EVENT_VERSION, "seq": seq, "event_id": f"{run_id}:{n}",
                         "run_id": run_id, "at": at, "table": op["table"], "op": "delete",
                         "id": op["id"], "reason": op["reason"],
                         "before_sha256": op["before_sha256"]})
    rows.append({"v": EVENT_VERSION, "seq": seq + 1, "event_id": f"{run_id}:commit",
                 "run_id": run_id, "at": at, "table": None, "op": "commit", "id": None,
                 "digest": digest, "counts": counts})
    return rows
TABLE_FIELDS: dict[Table, frozenset[str]] = {
    Table.ENTRIES: frozenset(codec.FIELDS),
    Table.MANIFEST: frozenset(codec.FIELDS + MANIFEST_ONLY_FIELDS),
    Table.BLOCKLIST: frozenset({"url"}),
    Table.LEDGER: frozenset(LEDGER_FIELDS),
    Table.EVENTS: frozenset(EVENT_FIELDS),
}


class StoreError(RuntimeError):
    """Base class for storage contract violations."""


class VersionConflict(StoreError):
    """The store changed since the caller read its expected version."""


class WriterError(StoreError):
    """The writer token does not (or no longer) prove ownership."""


class PendingTransaction(StoreError):
    """An interrupted transaction or round must be recovered first."""


class StaleView(StoreError):
    """The view is closed or the store has moved past its generation."""


class AuthorityError(StoreError):
    """The host authority record forbids this backend here, or the environment, the record and
    the database disagree (scripts/store_authority.py). Never answered by falling back."""


# --- predicates --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Eq:
    field: str
    value: Any


@dataclass(frozen=True)
class In:
    field: str
    values: tuple

    def __init__(self, field: str, values: Iterable):
        object.__setattr__(self, "field", field)
        object.__setattr__(self, "values", tuple(values))


@dataclass(frozen=True)
class Prefix:
    field: str
    prefix: str


@dataclass(frozen=True)
class Exists:
    field: str


@dataclass(frozen=True)
class And:
    parts: tuple

    def __init__(self, *parts):
        object.__setattr__(self, "parts", tuple(parts))


@dataclass(frozen=True)
class Or:
    parts: tuple

    def __init__(self, *parts):
        object.__setattr__(self, "parts", tuple(parts))


@dataclass(frozen=True)
class Not:
    part: Any


Predicate = Eq | In | Prefix | Exists | And | Or | Not


def predicate_fields(pred: Predicate) -> set[str]:
    if isinstance(pred, (Eq, In, Prefix, Exists)):
        return {pred.field}
    if isinstance(pred, (And, Or)):
        return set().union(*(predicate_fields(p) for p in pred.parts)) if pred.parts else set()
    if isinstance(pred, Not):
        return predicate_fields(pred.part)
    raise StoreError(f"unsupported predicate {type(pred).__name__}")


def _exact(v: int | float):
    """The exact rational value of a JSON number as its text states it (a float's shortest repr,
    which is what the canonical JSON and PostgreSQL's numeric both see)."""
    import decimal
    import fractions
    return fractions.Fraction(decimal.Decimal(repr(v))) if isinstance(v, float) else \
        fractions.Fraction(v)


def legacy_manifest_key(row: Mapping) -> tuple[str, str, str]:
    """registry.load_manifest_rows' order: shard files by name, then (topic, id) within a shard.
    First-seen rules (the pruner's title-duplicate winner, sampling ties) depend on it, so scans
    can request it explicitly with order="legacy"."""
    topic = row.get("topic")
    return (f"{codec.manifest_shard(row['id'])}.jsonl", "" if topic is None else str(topic),
            row["id"])


def json_equal(a: Any, b: Any) -> bool:
    """Equality of JSON values as PostgreSQL jsonb defines it: numbers compare by their decimal
    value (1 == 1.0), a boolean never equals a number, containers compare element-wise."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return _exact(a) == _exact(b)
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def id_prefix(pred: Predicate | None) -> str | None:
    """The id prefix every row matching `pred` must carry (a Prefix("id", p), possibly as a
    conjunct of an And), or None."""
    if isinstance(pred, Prefix) and pred.field == "id":
        return pred.prefix
    if isinstance(pred, And):
        for part in pred.parts:
            if (found := id_prefix(part)) is not None:
                return found
    return None


def evaluate(pred: Predicate | None, row: Mapping) -> bool:
    if pred is None:
        return True
    if isinstance(pred, Eq):
        return pred.field in row and json_equal(row[pred.field], pred.value)
    if isinstance(pred, In):
        return pred.field in row and any(json_equal(row[pred.field], v) for v in pred.values)
    if isinstance(pred, Prefix):
        value = row.get(pred.field)
        return isinstance(value, str) and value.startswith(pred.prefix)
    if isinstance(pred, Exists):
        return pred.field in row
    if isinstance(pred, And):
        return all(evaluate(p, row) for p in pred.parts)
    if isinstance(pred, Or):
        return any(evaluate(p, row) for p in pred.parts)
    if isinstance(pred, Not):
        return not evaluate(pred.part, row)
    raise StoreError(f"unsupported predicate {type(pred).__name__}")


def compile_python(pred: Predicate | None):
    """A fast row -> bool closure with exactly evaluate()'s semantics (FileStore evaluates
    predicates over millions of in-memory rows; walking the tree per row costs minutes)."""
    if pred is None:
        return lambda row: True
    if isinstance(pred, Eq):
        f, v = pred.field, pred.value
        if isinstance(v, str):  # the common case: plain string equality
            return lambda row: row.get(f, _MISSING) == v and isinstance(row[f], str)
        return lambda row: f in row and json_equal(row[f], v)
    if isinstance(pred, In):
        f, vals = pred.field, pred.values
        if all(isinstance(v, str) for v in vals):
            svals = frozenset(vals)
            return lambda row: isinstance(row.get(f), str) and row[f] in svals
        return lambda row: f in row and any(json_equal(row[f], v) for v in vals)
    if isinstance(pred, Prefix):
        f, pre = pred.field, pred.prefix
        return lambda row: isinstance(row.get(f), str) and row[f].startswith(pre)
    if isinstance(pred, Exists):
        f = pred.field
        return lambda row: f in row
    if isinstance(pred, And):
        parts = [compile_python(p) for p in pred.parts]
        return lambda row: all(p(row) for p in parts)
    if isinstance(pred, Or):
        parts = [compile_python(p) for p in pred.parts]
        return lambda row: any(p(row) for p in parts)
    if isinstance(pred, Not):
        inner = compile_python(pred.part)
        return lambda row: not inner(row)
    raise StoreError(f"unsupported predicate {type(pred).__name__}")


_MISSING = object()


def rule_where(rule: Mapping) -> Predicate:
    """codec.rule_matches as a predicate: a rule's selectors, ANDed."""
    leaves = []
    for key, value in rule["match"].items():
        if key == "id_prefix":
            leaves.append(Prefix("id", value))
        elif key in ("source", "license"):
            leaves.append(Eq(key, value))
        else:
            raise StoreError(f"unsupported eligibility selector {key!r}")
    return And(*leaves)


def restriction_where(restrictions: Mapping[str, Mapping]) -> Predicate:
    """registry.restriction_for(...) is not None, as a predicate: any rule matches."""
    return Or(*(rule_where(rule) for rule in restrictions.values()))


def _held_where(restrictions: Mapping[str, Mapping]) -> Predicate:
    """codec.is_policy_held: a matching rule denies the default view."""
    return Or(*(rule_where(rule) for rule in restrictions.values()
                if codec.rule_effects(rule)["default_corpus"] == "deny"))


def collection_where(restrictions: Mapping[str, Mapping]) -> Predicate:
    """registry.is_collection_eligible as a predicate: no matching rule denies collection."""
    return Not(Or(*(rule_where(rule) for rule in restrictions.values()
                    if codec.rule_effects(rule)["collection"] == "deny")))


def class_where(cls: str, restrictions: Mapping[str, Mapping]) -> Predicate:
    """registry.use_class(row) == cls as a predicate."""
    if cls not in codec.USE_CLASSES:
        raise StoreError(f"unknown use class {cls!r}")
    held = _held_where(restrictions)
    if cls == "policy-held":
        return held
    tags = sorted(t for t, c in codec.LICENSE_CLASSES.items() if c == cls)
    licensed = In("license", tags)
    if cls == "unverified":   # an unknown or missing licence tag classifies as unverified
        licensed = Or(licensed, Not(In("license", sorted(codec.KNOWN_LICENSES))))
    return And(Not(held), licensed)


def default_corpus_where(restrictions: Mapping[str, Mapping]) -> Predicate:
    """registry.is_default_corpus_eligible as a predicate (the open class)."""
    return class_where("open", restrictions)


def view_where(view: str, restrictions: Mapping[str, Mapping]) -> Predicate:
    """registry.view_of(row) == view as a predicate."""
    return class_where("open" if view == codec.DEFAULT_VIEW else view, restrictions)


def corpus_view_where(view: str, restrictions: Mapping[str, Mapping]) -> Predicate:
    """registry.is_corpus_view_member(row, view) as a predicate."""
    return And(Eq("status", "ok"), Exists("corpus_path"), Not(Eq("corpus_path", "")),
               Not(Eq("corpus_path", None)), view_where(view, restrictions))


def pinned_policy(view) -> tuple[dict, dict]:
    """(eligibility restrictions, host fetch policy) from the view's PINNED configuration,
    validated and failing closed — what registry.load_eligibility() and host_policy.load() read
    from the working tree, but consistent with the data the view serves (an operator editing the
    files meanwhile cannot change a running step's policy)."""
    import host_policy

    docs = view.config_get().documents
    for name in ("eligibility.json", "host_policy.json"):
        if name not in docs:
            raise StoreError(f"pinned configuration lacks registry/{name}")
    if errors := codec.validate_eligibility(docs["eligibility.json"]):
        raise StoreError(f"invalid pinned eligibility.json: {'; '.join(errors)}")
    if errors := host_policy.validate(docs["host_policy.json"]):
        raise StoreError(f"invalid pinned host_policy.json: {'; '.join(errors)}")
    return docs["eligibility.json"]["restrictions"], docs["host_policy.json"]["hosts"]


def _plain(value: Any) -> Any:
    """JSON-compatible form of request arguments (dataclasses, enums, iterables)."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {k: _plain(v) for k, v in dataclasses.asdict(value).items()}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_plain(v) for v in value]
        return sorted(items, key=_canonical) if isinstance(value, (set, frozenset)) else items
    return value


def copy_json(value: Any) -> Any:
    """Deep copy of a JSON value (dict/list/scalars) — what copy.deepcopy does for rows, several
    times faster because it needs no memo (rows are trees, never cyclic or shared)."""
    if isinstance(value, dict):
        return {k: copy_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [copy_json(v) for v in value]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def key_digest(text: str) -> str:
    """Scan key for unbounded values (URLs, ledger rows): their sha256, because the values
    themselves can exceed a B-tree index entry. Blocklist and ledger scans are ordered by it."""
    return hashlib.sha256(text.encode()).hexdigest()


def validate_json(value: Any, what: str = "value") -> None:
    """Reject what either backend cannot store identically: non-JSON types, non-string keys,
    NaN/Infinity, and NUL characters (PostgreSQL text and jsonb refuse them)."""
    if value is None or isinstance(value, bool) or isinstance(value, int):
        return
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise StoreError(f"{what}: NaN/Infinity is not valid JSON")
        return
    if isinstance(value, str):
        if "\x00" in value:
            raise StoreError(f"{what}: contains a NUL character")
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                raise StoreError(f"{what}: object keys must be strings, got {k!r}")
            validate_json(k, what)
            validate_json(v, f"{what}.{k}")
        return
    if isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            validate_json(v, f"{what}[{i}]")
        return
    raise StoreError(f"{what}: {type(value).__name__} is not a JSON value")


def canonical_row(row: Mapping) -> str:
    """The one serialization of a row every backend stores and exports."""
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def same_row(a: Mapping | None, b: Mapping | None) -> bool:
    """Whether two rows are the same stored value: equal canonical text, so 1 vs 1.0 vs true are
    all different rows (Python's == would call them equal and silently skip the update)."""
    if a is None or b is None:
        return a is b
    return canonical_row(a) == canonical_row(b)


def check_group_value(field: str, value: Any) -> Any:
    """Aggregation groups by strings, booleans and None only (missing and null are both None), so
    grouping is identical in every backend; numbers and containers are rejected."""
    if value is None or isinstance(value, (str, bool)):
        return value
    raise StoreError(f"aggregate_manifest cannot group by {field!r}: value {value!r} is not a "
                     "string, boolean or null")


def check_order(table: "Table", order: str) -> None:
    if order not in ("key", "legacy") or (order == "legacy" and Table(table) is not Table.MANIFEST):
        raise StoreError(f"unsupported scan order {order!r} for {Table(table).value}")


class ExactSum:
    """Streaming exact_sum: ints add as ints, floats as exact rationals; result as exact_sum."""
    __slots__ = ("ints", "floats", "is_float")

    def __init__(self):
        self.ints, self.floats, self.is_float = 0, None, False

    def add(self, v: Any) -> None:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return
        if isinstance(v, int):
            self.ints += v
        else:
            self.is_float = True
            x = _exact(v)
            self.floats = x if self.floats is None else self.floats + x

    def value(self) -> int | float:
        if not self.is_float:
            return self.ints
        return float(self.floats + self.ints)


def exact_sum(values: Iterable[Any]) -> int | float:
    """Sum of the int/float values (bools and everything else ignored), computed exactly from each
    value's shortest repr and then rounded once: an int if every value is an int, else a float.
    PostgreSQL's numeric SUM over the same JSON text yields the same result."""
    import fractions
    total, is_float = fractions.Fraction(0), False
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        is_float |= isinstance(v, float)
        total += _exact(v)
    return float(total) if is_float else int(total)


def validate_patch(updates: Mapping[str, Mapping], unset: Sequence[str], existing) -> None:
    """update_manifest_fields' batch validation, shared by every backend. `existing(ids)` returns
    the subset of ids that exist."""
    allowed = TABLE_FIELDS[Table.MANIFEST]
    if missing := sorted(set(updates) - set(existing(list(updates)))):
        raise StoreError(f"update_manifest_fields: unknown id(s): {', '.join(missing[:5])}")
    if "id" in unset:
        raise StoreError("update_manifest_fields cannot unset id")
    if unknown := sorted(set(unset) - allowed):
        raise StoreError(f"unknown manifest field(s): {', '.join(unknown)}")
    for sid, patch in updates.items():
        validate_json(dict(patch), f"patch for {sid!r}")
        if "id" in patch:
            raise StoreError("update_manifest_fields cannot change id")
        if overlap := sorted(set(patch) & set(unset)):
            raise StoreError(f"{sid}: field(s) both set and unset: {', '.join(overlap)}")
        if unknown := sorted(set(patch) - allowed):
            raise StoreError(f"unknown manifest field(s): {', '.join(unknown)}")


def validate_ledger_rows(rows: Sequence[Mapping]) -> None:
    allowed = TABLE_FIELDS[Table.LEDGER]
    for r in rows:
        validate_json(r, f"ledger row {r.get('id')!r}")
        if not isinstance(r.get("id"), str) or not r["id"]:
            raise StoreError("ledger rows need a non-empty id")
        if unknown := sorted(set(r) - allowed):
            raise StoreError(f"unknown ledger field(s): {', '.join(unknown)}")


def _sha(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


# --- value types -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Version:
    token: str


@dataclass(frozen=True)
class Cursor:
    view: str
    query: str
    last_key: tuple


@dataclass(frozen=True)
class Page:
    rows: list
    next_cursor: Cursor | None


@dataclass(frozen=True)
class KnownHits:
    urls: frozenset
    titles: frozenset
    ids: frozenset


@dataclass(frozen=True)
class ArtifactRef:
    id: str
    stage: Stage
    locator: str
    sha256: str | None
    size: int | None


@dataclass(frozen=True)
class BackendState:
    """Runtime state of one backend (default: enabled, no reason)."""
    enabled: bool = True
    reason: str | None = None


@dataclass(frozen=True)
class ConfigSnapshot:
    """Git-owned configuration/policy documents (parsed) and the sha256 of each file's bytes."""
    documents: dict
    digests: dict

    @property
    def backends(self) -> dict:
        return self.documents.get("backends.json", {})

    @property
    def eligibility(self) -> dict:
        return self.documents.get("eligibility.json", {})


@dataclass(frozen=True)
class WriterToken:
    kind: str
    owner: str
    epoch: int
    lock_path: str
    nonce: str
    round_id: str | None = None  # the in-flight round this writer owns, if any


@dataclass(frozen=True)
class TransactionInfo:
    run_id: str
    state: str
    path: str


@dataclass(frozen=True)
class RecoveryResult:
    run_id: str
    action: str


@dataclass(frozen=True)
class ExportReport:
    directory: str
    files: dict


def open(*, root: Path = ROOT, backend: str | None = None):  # noqa: A001
    """Open the store that is authoritative for `root` (scripts/store_authority.py): the host
    authority record decides; an unbound root follows NEKAISE_STORE (default file) as before.
    Unknown or unavailable backends, and any disagreement between the record, the environment
    and the database, fail explicitly — there is no fallback from PostgreSQL to the files."""
    import store_authority
    sel = store_authority.select(root, backend)
    if sel.backend == "file":
        return FileStore(root)
    import store_pg
    return store_pg.PgStore(root, dsn=sel.dsn, schema=sel.schema,
                            authority=sel.record if sel.record is not None
                            else store_pg.UNBOUND)


def norm_url(url: str | None) -> str:
    return codec.normalize_url(url or "")


def norm_title(title: str | None) -> str:
    return codec.norm(title or "")


# --- durable filesystem primitives ---------------------------------------------------------------

def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_durable(path: Path) -> None:
    """mkdir -p that fsyncs the parent of every directory it creates."""
    path = Path(path)
    missing = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for p in reversed(missing):
        p.mkdir()
        _fsync_dir(p.parent)


def _unlink_durable(path: Path) -> None:
    if path.exists():
        path.unlink()
        _fsync_dir(path.parent)


def _rmtree_durable(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)
        _fsync_dir(path.parent)


def _write_durable(path: Path, data: bytes) -> None:
    _mkdir_durable(path.parent)
    ops.atomic_write_bytes(path, data)  # fsyncs the file and its directory entry


def _last_line(path: Path, chunk: int = 1 << 16) -> bytes:
    """The last non-empty line of a file, read from its end (journal files grow by the day)."""
    with path.open("rb") as f:
        end = f.seek(0, os.SEEK_END)
        buf = b""
        pos = end
        while pos > 0:
            step = min(chunk, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            stripped = buf.rstrip()
            if b"\n" in stripped:
                return stripped.rsplit(b"\n", 1)[-1]
        return buf.rstrip()


_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def _check_run_id(run_id: str) -> str:
    """Run ids become directory names; allow only a plain, bounded name (no '', '.', '..', '/')."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or ".." in run_id:
        raise StoreError(f"invalid run id {run_id!r}")
    return run_id


def uniquify(entries: Sequence[Mapping], is_taken) -> list[dict]:
    """registry.uniquify_ids' suffixing (-2, -3, … on a 50-char base) against `is_taken(id)` and
    the batch itself, without materializing every existing id."""
    out, batch = [copy.deepcopy(dict(e)) for e in entries], set()
    for h in out:
        base, i = h["id"], 2
        while h["id"] in batch or is_taken(h["id"]):
            h["id"] = f"{base[:50]}-{i}"
            i += 1
        batch.add(h["id"])
    return out


def artifact_ref(row: Mapping | None, id: str, stage: "Stage") -> "ArtifactRef | None":  # noqa: A002
    """Where a document's stage payload lives, from its manifest row (shared by every backend)."""
    if row is None:
        return None
    stage = Stage(stage)
    path, sha, size = {
        Stage.RAW: ("raw_path", "sha256", "bytes"),
        Stage.TEXT: ("text_path", "text_sha256", None),
        Stage.CORPUS: ("corpus_path", "corpus_sha256", None),
    }[stage]
    if not row.get(path):
        return None
    return ArtifactRef(id, stage, f"file:{row[path]}", row.get(sha),
                       row.get(size) if size else None)


def _is_ancestor(pid: int) -> bool:
    cur = os.getpid()
    for _ in range(64):
        if cur == pid:
            return True
        try:
            stat = Path(f"/proc/{cur}/stat").read_text()
        except OSError:
            return False
        cur = int(stat.rsplit(")", 1)[1].split()[1])
        if cur <= 1:
            return pid == cur
    return False


# --- routed manifest shards (stage 3, step 6) ------------------------------------------------------

def _manifest_key(row: Mapping) -> tuple:
    """registry.manifest_shard_text's order within a shard."""
    return (row.get("topic", ""), row["id"])


class _ManifestShard:
    """One manifest shard file, read as text and parsed only where asked.

    Keyed reads and targeted writes of a few rows must not parse (or re-serialize) whole shards:
    25 rows of a loader checkpoint touch ~25 shards and ~600 MB (CN patents, 2026-09-24), which
    costs ~14 s to parse and render in full. A shard file is always codec.manifest_shard_text
    output — one canonical json.dumps(row, ensure_ascii=False) line per row, sorted by (topic, id),
    every row routed to the file; FileStore.validate_layout (lint, every round) checks order and
    routing. So a row is found by its canonical `"id": <json>` pair, and a change is spliced in:
    changed rows' lines are removed, new lines are inserted at their sorted position (binary
    search parses O(log n) lines), and every other line is kept byte for byte — exactly the text a
    full re-render would produce."""

    SPLICE_FRACTION = 32  # changes above 1/32 of a shard's lines re-render it in full

    def __init__(self, path: Path, stem: str):
        self.path, self.stem = path, stem
        self.text = path.read_text() if path.exists() else ""
        self._found: dict[str, tuple[dict, int] | None] = {}  # id -> (row, line start offset)
        self._rows: dict[str, dict] | None = None
        self._offsets: dict[str, int] | None = None  # id -> line start, once lookups add up
        self._lookups = 0

    INDEX_AFTER = 8  # lookups before one pass indexes every line (a find per id is O(file))

    def _index(self) -> dict[str, int]:
        """id -> line start offset of every row: read from the id pair a canonical line starts
        with, else from the parsed line."""
        if self._offsets is None:
            offsets: dict[str, int] = {}
            pos = 0
            # JSONL separates records on LF only. str.splitlines() also cuts valid JSON
            # string data at U+0085/U+2028/U+2029 and corrupts the row offsets.
            for line in io.StringIO(self.text):
                sid = None
                if line.startswith('{"id": "'):
                    end = line.find('"', 8)
                    if end > 8 and "\\" not in line[8:end]:
                        sid = line[8:end]
                if sid is None and line.strip():
                    sid = json.loads(line).get("id")
                if sid is not None:
                    offsets[sid] = pos
                pos += len(line)
            self._offsets = offsets
        return self._offsets

    def _locate(self, sid: str) -> tuple[dict, int] | None:
        if sid in self._found:
            return self._found[sid]
        self._lookups += 1
        if self._offsets is not None or self._lookups > self.INDEX_AFTER:
            start = self._index().get(sid)
            hit = None
            if start is not None:
                end = self.text.find("\n", start)
                row = json.loads(self.text[start:end if end >= 0 else len(self.text)])
                if row.get("id") != sid:
                    raise StoreError(f"manifest/{self.stem}.jsonl: row index is corrupt")
                hit = (row, start)
            self._found[sid] = hit
            return hit
        if sid not in self._found:
            needle = f'"id": {json.dumps(sid, ensure_ascii=False)}'
            hit, pos = None, self.text.find(needle)
            while pos >= 0:
                start = self.text.rfind("\n", 0, pos) + 1
                end = self.text.find("\n", pos)
                row = json.loads(self.text[start:end if end >= 0 else len(self.text)])
                if row.get("id") == sid:  # not the same text inside a nested object
                    hit = (row, start)
                    break
                pos = self.text.find(needle, pos + 1)
            self._found[sid] = hit
        return self._found[sid]

    def get(self, sid: str) -> dict | None:
        if self._rows is not None:
            return self._rows.get(sid)
        hit = self._locate(sid)
        return None if hit is None else hit[0]

    def rows(self) -> dict[str, dict]:
        """Every row of the shard (parses it all; the fallback for large changes)."""
        if self._rows is None:
            rows = {}
            for line in io.StringIO(self.text):
                if line.strip():
                    row = json.loads(line)
                    rows[row["id"]] = row
            self._rows = rows
        return self._rows

    def render(self, changes: Mapping[str, dict | None]) -> str | None:
        """The shard's text after `changes` (id -> new row, or None to delete); None when the
        shard becomes empty (its file is deleted, like registry.write_manifest_rows)."""
        lines = list(io.StringIO(self.text))
        if not lines or len(changes) * self.SPLICE_FRACTION > len(lines):
            rows = dict(self.rows())
            for sid, row in changes.items():
                if row is None:
                    rows.pop(sid, None)
                else:
                    rows[sid] = row
            return codec.manifest_shard_text(rows.values()) if rows else None
        import bisect
        import itertools
        starts = [0, *itertools.accumulate(len(line) for line in lines)]
        drop = set()
        for sid in changes:
            if (hit := self._locate(sid)) is not None:
                drop.add(bisect.bisect_right(starts, hit[1]) - 1)
        kept = [line for n, line in enumerate(lines) if n not in drop]
        keys: dict[int, tuple] = {}

        def key_at(n: int) -> tuple:
            if n not in keys:
                keys[n] = _manifest_key(json.loads(kept[n]))
            return keys[n]

        new = sorted(((_manifest_key(row), json.dumps(row, ensure_ascii=False) + "\n")
                      for row in changes.values() if row is not None), key=lambda kl: kl[0])
        out, at = [], 0
        for key, line in new:
            pos = bisect.bisect_left(range(len(kept)), key, lo=at, key=key_at)
            if pos < len(kept) and key_at(pos) == key:
                raise StoreError(f"manifest/{self.stem}.jsonl: row {key[1]} is not where its "
                                 "id says (non-canonical shard)")
            out.extend(kept[at:pos])
            out.append(line)
            at = pos
        out.extend(kept[at:])
        if out and not out[-1].endswith("\n"):
            raise StoreError(f"manifest/{self.stem}.jsonl does not end with a newline")
        return "".join(out) or None


class _RegistryShard:
    """One registry YAML shard, indexed by its `  - id:` lines and parsed only where asked.

    Parsing a whole shard costs ~0.8 s (the YAML constructor is pure Python even with libyaml),
    and a prune touches dozens of shards: 400 drops over 52 shards took 268 s parsing each
    three times (measured 2026-09-24). Entries are located exactly as codec.remove_ids_from_text
    walks them (ENTRY_RE + _entry_span); an entry's block is parsed on its own (and must yield
    exactly that id); removals cut those blocks and keep every other byte; additions are appended
    like registry.append_entries and their block is parsed back as a check. Whole-shard validity
    (parsing, routing, duplicates) is FileStore.validate_layout's job, every round."""

    def __init__(self, path: Path, name: str):
        self.path, self.name = path, name
        self.text = path.read_text() if path.exists() else ""
        self._lines: list[str] = []
        self._spans: dict[str, tuple[int, int]] | None = None
        self._rows: dict[str, dict | None] = {}

    def _index(self) -> dict[str, tuple[int, int]]:
        if self._spans is None:
            lines = self.text.splitlines(keepends=True)
            spans: dict[str, tuple[int, int]] = {}
            i = 0
            while i < len(lines):
                m = codec.ENTRY_RE.match(lines[i])
                if not m:
                    i += 1
                    continue
                j = codec.entry_span(lines, i)
                if m.group(1) in spans:
                    raise StoreError(f"duplicate registry id {m.group(1)} in {self.name}")
                spans[m.group(1)] = (i, j)
                i = j
            self._lines, self._spans = lines, spans
        return self._spans

    def get(self, sid: str) -> dict | None:
        if sid not in self._rows:
            span = self._index().get(sid)
            row = None
            if span is not None:
                block = "".join(self._lines[span[0]:span[1]])
                try:
                    parsed = codec.parse_yaml("sources:\n" + block).get("sources") or []
                except Exception as exc:  # the line walk cut the entry (remove_ids fails too)
                    raise StoreError(f"{self.name}: entry block of {sid} does not parse: "
                                     f"{exc}") from exc
                if len(parsed) != 1 or parsed[0].get("id") != sid:
                    raise StoreError(f"{self.name}: entry block of {sid} does not parse as it")
                row = parsed[0]
            self._rows[sid] = row
        return self._rows[sid]

    def render(self, removed: set[str], added: list[dict]) -> str:
        spans = self._index()
        if removed:
            cut = set()
            for sid in removed:
                cut.update(range(*spans[sid]))
            text = "".join(line for n, line in enumerate(self._lines) if n not in cut)
        else:
            text = self.text or codec.shard_header(Path(self.name).stem)
        if added:
            block = "".join(codec.emit_entry(r) for r in added)
            got = [e.get("id") for e in codec.parse_yaml("sources:\n" + block)["sources"]]
            if got != [r["id"] for r in added]:
                raise StoreError(f"{self.name}: appended entries do not parse back as themselves")
            text += block
        return text


# --- in-memory state ---------------------------------------------------------------------------

@dataclass
class _State:
    entries: dict = field(default_factory=dict)        # id -> row (FIELDS only)
    entry_file: dict = field(default_factory=dict)     # id -> shard filename it lives in
    manifest: dict = field(default_factory=dict)       # id -> row
    blocklist: set = field(default_factory=set)        # normalized urls
    ledger: list = field(default_factory=list)         # rows in canonical file order
    events: list = field(default_factory=list)         # journal rows in seq order
    rotation: dict = field(default_factory=dict)
    backend_state: dict = field(default_factory=dict)  # name -> {"enabled", "reason"}
    control: dict = field(default_factory=dict)        # CONTROL_FILES name -> document


# Transactions in progress in this process, per store root: they must not nest.
_ACTIVE_TRANSACTIONS: set[str] = set()


class FileStore:
    """Store over the git-tracked file layout. Authoritative until the stage-4 cutover."""

    def __init__(self, root: Path = ROOT):
        import store_authority
        # never serve a PostgreSQL-authoritative root; re-checked under the lock by writer(),
        # every writer use (_check_writer) and every locked view, since authority can move later
        store_authority.check_file_access(root)
        self.root = Path(root)
        self.reg = self.root / "registry"
        self.man = self.root / "manifest"
        self.blocklist_path = self.root / "pruned_urls.txt"
        self.rotation_path = self.reg / "rotation.json"
        self.backend_state_path = self.reg / BACKEND_STATE_FILE
        self.journal_dir = self.reg / "journal"
        self.workspace = self.root / "workspace"
        self.txn_dir = self.workspace / "store-transactions"
        self.round_snapshots = self.workspace / "round-snapshots"
        self._live_tokens: set[str] = set()

    # -- versions, ownership, settledness --------------------------------------------------------

    def _tracked_files(self) -> list[Path]:
        files = [p for p in self.reg.rglob("*") if p.is_file()] if self.reg.exists() else []
        files += sorted(self.man.glob("*.jsonl")) if self.man.exists() else []
        if self.blocklist_path.exists():
            files.append(self.blocklist_path)
        return sorted(files)

    def version(self) -> Version:
        """Generation token over every authoritative file and pinned config document."""
        rows = []
        for path in self._tracked_files():
            st = path.stat()
            rows.append((str(path.relative_to(self.root)), st.st_size, st.st_mtime_ns, st.st_ino))
        return Version(_digest(rows))

    @contextmanager
    def writer(self, timeout: float = 0, *, round_id: str | None = None,
               recovering: bool = False) -> Iterator[WriterToken]:
        """Hold the canonical round lock and yield the token that proves it. The token dies with
        this context, even if the same process takes the lock again later. `round_id` declares
        the round this writer is about to run: its snapshot must not exist yet, so ownership is
        only ever granted for a round started under this lock, never for an abandoned one — or,
        with `recovering`, the interrupted round it recovers: its snapshot must exist (run_round
        --recover reads the restored state with it before discarding the snapshot)."""
        if round_id is not None:
            _check_run_id(round_id)
        if recovering and round_id is None:
            raise StoreError("a recovering writer must name the round it recovers")
        with ops.named_lock(ROUND_LOCK, timeout=timeout, workspace=self.workspace) as path:
            # authority may have moved since construction: re-check under the lock
            self._check_authority()
            has_snapshot = round_id is not None and round_id in self._legacy_snapshots()
            if recovering and not has_snapshot:
                raise PendingTransaction(f"round {round_id} has no snapshot to recover")
            if has_snapshot and not recovering:
                raise PendingTransaction(f"round {round_id} already has a snapshot: it was "
                                         "interrupted and must be recovered, not resumed")
            token = WriterToken("file-lock", str(os.getpid()), 0, str(path), uuid.uuid4().hex,
                                round_id)
            self._live_tokens.add(token.nonce)
            try:
                yield token
            finally:
                self._live_tokens.discard(token.nonce)

    @contextmanager
    def recovering(self, writer: WriterToken, round_id: str) -> Iterator[WriterToken]:
        """`writer` scoped to recovering interrupted round `round_id`: a token that may read while
        that round's snapshot still exists (scripts/round_recovery.py settles the round's prune
        quarantine against the recovered state before it discards the snapshot). The maintainer's
        window writer declares no round; run_round's round and --recover writers already declare
        this one. The scoped token lives no longer than `writer` (same lock, same nonce)."""
        self._check_writer(writer)
        _check_run_id(round_id)
        if writer.round_id == round_id:
            yield writer
            return
        if writer.round_id is not None:
            raise WriterError(f"writer belongs to round {writer.round_id}, not {round_id}")
        if round_id not in self._legacy_snapshots():
            raise PendingTransaction(f"round {round_id} has no snapshot to recover")
        yield dataclasses.replace(writer, round_id=round_id)

    def _lock_holder(self) -> str | None:
        """PID recorded in the round lock if the lock is currently held, else None."""
        lock = self.workspace / f".{ROUND_LOCK}.lock"
        if not lock.exists():
            return None
        with lock.open("a+") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                f.seek(0)
                return f.read().strip() or "unknown"
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            return None

    def _check_writer(self, writer: WriterToken) -> None:
        if not isinstance(writer, WriterToken) or writer.kind != "file-lock":
            raise WriterError("FileStore requires a file-lock writer token from FileStore.writer()")
        if writer.lock_path != str(self.workspace / f".{ROUND_LOCK}.lock"):
            raise WriterError("writer token belongs to another store")
        if writer.nonce not in self._live_tokens:
            raise WriterError("writer token is stale: its lock context has ended")
        if self._lock_holder() != writer.owner or writer.owner != str(os.getpid()):
            raise WriterError("writer token is stale: this process no longer holds the round lock")
        # every use of a writer (each transaction, before its commit, recovery, writer views)
        # re-checks that the files are still authoritative
        self._check_authority()

    def _check_authority(self) -> None:
        import store_authority
        store_authority.check_file_access(self.root)

    def _inherited_run(self) -> str | None:
        """The round id inherited for THIS store's lock, verified: an entry naming this lock
        file whose holder is a strict ancestor currently holding it. None when no entry names
        this lock (or the entry is this process's own); raises when an entry is false."""
        lock = str((self.workspace / f".{ROUND_LOCK}.lock").resolve())
        entry = next((h for h in ops.inherited_holders() if h.get("lock") == lock), None)
        if entry is None:
            return None
        pid = entry.get("pid")
        if pid == os.getpid():
            return None  # inheritance is for children; the holder itself reads via its token
        if not isinstance(pid, int) or not _is_ancestor(pid) or self._lock_holder() != str(pid):
            raise WriterError(f"{INHERITED_LOCK_ENV} entry {entry!r} does not name an ancestor "
                              "holding the round lock")
        return str(entry.get("run") or "")

    def _legacy_snapshots(self) -> list[str]:
        if not self.round_snapshots.exists():
            return []
        return sorted(p.name for p in self.round_snapshots.iterdir()
                      if (p / "snapshot.json").exists())

    def _require_settled(self, *, allow_rounds: Iterable[str] = ()) -> None:
        if pending := self.pending_transactions():
            raise PendingTransaction("recover interrupted store transaction(s) first: "
                                     + ", ".join(t.run_id for t in pending))
        allowed = set(allow_rounds)
        if rounds := [r for r in self._legacy_snapshots() if r not in allowed]:
            raise PendingTransaction("interrupted round snapshot(s) pending: "
                                     + ", ".join(rounds) + "; run_round.py --recover first")

    # -- loading -------------------------------------------------------------------------------

    def _shard_names(self) -> list[str]:
        return [codec.CURATED] + sorted(
            p.name for p in self.reg.glob("*.yaml") if p.name != codec.CURATED)

    def validate_layout(self) -> tuple[list[str], dict]:
        """Physical checks of the file layout that keyed store reads cannot see: shards that do
        not parse, entries outside their routed shard, ids repeated across or within shards.
        Returns (errors, facts). When clean, the parsed entries are cached for this version so a
        view opened next does not parse every shard again."""
        version = self.version()
        errors: list[str] = []
        seen: dict[str, int] = {}
        entries: dict[str, dict] = {}
        entry_file: dict[str, str] = {}
        names = self._shard_names()
        for name in names:
            path = self.reg / name
            if not path.exists():
                continue
            try:
                parsed = codec.parse_yaml(path.read_text()).get("sources") or []
            except Exception as exc:
                errors.append(f"{name}: does not parse: {exc}")
                continue
            for e in parsed:
                eid = e.get("id", "<no id>")
                seen[eid] = seen.get(eid, 0) + 1
                want = codec.shard_filename(eid) if isinstance(eid, str) else None
                if want != name:
                    errors.append(f"{name}: {eid}: belongs in {want} (prefix routing)")
                entries[eid] = e
                entry_file[eid] = name
        for eid, n in seen.items():
            if n > 1:
                errors.append(f"duplicate id ({n}x): {eid}")
        # The manifest has the same blind spot: a keyed load keeps only the last row of an id, so a
        # duplicated (possibly corrupt) row would be invisible to every logical check.
        # Routed manifest writes (_ManifestShard) also rely on every shard being canonical: rows
        # routed to their file, sorted by (topic, id), each carrying its canonical "id" pair.
        manifest: dict[str, dict] = {}
        mseen: dict[str, int] = {}
        for path in sorted(self.man.glob("*.jsonl")) if self.man.exists() else []:
            prev = None
            for n, line in enumerate(io.StringIO(path.read_text()), 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    sid = row["id"]
                except (ValueError, KeyError, TypeError) as exc:
                    errors.append(f"manifest/{path.name}:{n}: unreadable row: {exc}")
                    continue
                mseen[sid] = mseen.get(sid, 0) + 1
                manifest[sid] = row
                if not isinstance(sid, str):
                    errors.append(f"manifest/{path.name}:{n}: id is not a string")
                    continue
                if codec.manifest_shard(sid) != path.stem:
                    errors.append(f"manifest/{path.name}:{n}: {sid} belongs in "
                                  f"{codec.manifest_shard(sid)}.jsonl (prefix routing)")
                if f'"id": {json.dumps(sid, ensure_ascii=False)}' not in line:
                    errors.append(f"manifest/{path.name}:{n}: {sid}: not canonical JSON")
                try:
                    key = _manifest_key(row)
                    if prev is not None and not prev < key:
                        errors.append(f"manifest/{path.name}:{n}: {sid}: out of (topic, id) order")
                    prev = key
                except TypeError:
                    errors.append(f"manifest/{path.name}:{n}: {sid}: topic is not comparable")
                    prev = None
        for sid, n in mseen.items():
            if n > 1:
                errors.append(f"duplicate manifest id ({n}x): {sid}")
        if not errors:
            self._entries_cache = (version, entries, entry_file)
            self._manifest_cache = (version, manifest)
        return errors, {"shards": sum((self.reg / n).exists() for n in names),
                        "entries": sum(seen.values()), "manifest_rows": sum(mseen.values())}

    def _load(self, state: _State, table: str) -> None:
        if table == "entries":
            cached = getattr(self, "_entries_cache", None)
            if cached is not None and cached[0] == self.version():
                state.entries.update(cached[1])
                state.entry_file.update(cached[2])
                return
            for name in self._shard_names():
                path = self.reg / name
                if not path.exists():
                    continue
                for e in codec.parse_yaml(path.read_text()).get("sources") or []:
                    if e["id"] in state.entries:
                        raise StoreError(f"duplicate registry id {e['id']} in {name}")
                    state.entries[e["id"]] = e
                    state.entry_file[e["id"]] = name
        elif table == "manifest":
            cached = getattr(self, "_manifest_cache", None)
            if cached is not None and cached[0] == self.version():
                state.manifest.update(cached[1])
                return
            for path in sorted(self.man.glob("*.jsonl")) if self.man.exists() else []:
                for line in io.StringIO(path.read_text()):
                    if line.strip():
                        row = json.loads(line)
                        state.manifest[row["id"]] = row
        elif table == "blocklist":
            if self.blocklist_path.exists():
                state.blocklist = {norm_url(l) for l in self.blocklist_path.read_text().splitlines()
                                   if l.strip()}
        elif table == "ledger":
            legacy = self.reg / "pruned.jsonl"
            paths = [legacy] if legacy.exists() else self._ledger_files()
            for path in paths:
                state.ledger.extend(json.loads(l) for l in io.StringIO(path.read_text()) if l.strip())
        elif table == "events":
            for path in sorted(self.journal_dir.glob("*.jsonl")) if self.journal_dir.exists() else []:
                state.events.extend(json.loads(l) for l in io.StringIO(path.read_text()) if l.strip())
            state.events.sort(key=lambda e: e["seq"])
        elif table == "rotation":
            if self.rotation_path.exists():
                state.rotation = json.loads(self.rotation_path.read_text())
        elif table == "backend_state":
            if self.backend_state_path.exists():
                state.backend_state = json.loads(self.backend_state_path.read_text())
        elif table == "control":
            for name in CONTROL_FILES:
                if (self.reg / name).exists():
                    state.control[name] = json.loads((self.reg / name).read_text())
        else:
            raise StoreError(f"unknown table {table}")

    def _ledger_files(self) -> list[Path]:
        found = []
        for path in self.reg.glob("pruned-*.jsonl"):
            m = re.fullmatch(r"pruned-(\d+)\.jsonl", path.name)
            if m:
                found.append((int(m.group(1)), path))
        return [p for _, p in sorted(found)]

    def _routed_files(self, table: "Table", prefix: str) -> list[Path] | None:
        """The shard files that hold every entries/manifest row whose id starts with `prefix`,
        when registry routing pins them (codec.shard_filename / manifest_shard; registry
        routing and manifest orphans are linted every round), else None. Patents (routed by
        country) and prefixes that a longer shard prefix could claim first are never pinned."""
        route = None
        for key in codec.SHARDS:
            if prefix.startswith(key):
                route = key
                break
            if key.startswith(prefix):
                return None  # some ids with this prefix route to `key`, others elsewhere
        if route is None:
            return None
        stem = codec.SHARDS[route].rsplit(".", 1)[0]
        if stem == "patents":
            return None
        n = codec.HASH_BUCKETS.get(stem)
        stems = [f"{stem}-{i}" for i in range(n)] if n else [stem]
        if table is Table.ENTRIES:
            return [self.reg / f"{s}.yaml" for s in stems]
        if table is Table.MANIFEST:
            return [self.man / f"{s}.jsonl" for s in stems]
        return None

    def _load_files(self, table: "Table", paths: list[Path]) -> dict[str, dict]:
        """Rows of some entries/manifest shard files only (see _routed_files)."""
        rows: dict[str, dict] = {}
        for path in paths:
            if not path.exists():
                continue
            if table is Table.ENTRIES:
                for e in codec.parse_yaml(path.read_text()).get("sources") or []:
                    if e["id"] in rows:
                        raise StoreError(f"duplicate registry id {e['id']} in {path.name}")
                    rows[e["id"]] = e
            else:
                for line in io.StringIO(path.read_text()):
                    if line.strip():
                        row = json.loads(line)
                        rows[row["id"]] = row
        return rows

    def _manifest_shard(self, stem: str) -> "_ManifestShard":
        return _ManifestShard(self.man / f"{stem}.jsonl", stem)

    def _config(self) -> ConfigSnapshot:
        documents, digests = {}, {}
        for name in CONFIG_FILES:
            path = self.reg / name
            if path.exists():
                data = path.read_bytes()
                documents[name] = json.loads(data)
                digests[name] = _sha(data)
        return ConfigSnapshot(documents, digests)

    # -- views ---------------------------------------------------------------------------------

    @contextmanager
    def read(self, *, timeout: float = 0, writer: WriterToken | None = None) -> Iterator["ReadView"]:
        """A consistent read view. Holds the round lock for its lifetime unless the caller passes
        a writer token it holds (whose declared round_id may be in flight), or runs under a verified
        INHERITED_LOCK_ENV parent."""
        if writer is not None:
            self._check_writer(writer)
            self._require_settled(allow_rounds=[writer.round_id] if writer.round_id else [])
            yield from self._view()
        elif (run_id := self._inherited_run()) is not None:
            self._check_authority()
            self._require_settled(allow_rounds=[run_id])
            yield from self._view()
        else:
            with ops.named_lock(ROUND_LOCK, timeout=timeout, workspace=self.workspace):
                self._check_authority()
                self._require_settled()
                yield from self._view()

    def _view(self) -> Iterator["ReadView"]:
        view = ReadView(self, self.version())
        view._config_cache = self._config()  # pinned when the view opens, like its data
        try:
            yield view
        finally:
            view._closed = True

    def peek(self, table: str):
        """UNFENCED read of one small table (PEEK_TABLES) for display and diagnostics — e.g.
        `rotation.py show`, the blocklist a finder's standalone --append filters, the maintainer's
        health snapshot when no view can open. Takes no lock and checks no settledness, so it may
        observe a round in flight or an unrecovered state: never base a mutation on it (mutations
        read their view). Returns the table in its view shape: rotation {name: entry}, blocklist
        {normalized url}, backend_state {name: {"enabled", "reason"}}, control {name: doc}."""
        if table not in PEEK_TABLES:
            raise StoreError(f"peek: {table!r} is not a small table ({', '.join(PEEK_TABLES)})")
        state = _State()
        self._load(state, table)
        return copy.deepcopy(getattr(state, table))

    def config_documents(self) -> dict:
        """The git-owned configuration documents as parsed JSON, read unfenced from the working
        tree (a diagnostic fallback when no view can open; views pin theirs)."""
        return copy.deepcopy(self._config().documents)

    def pending_transactions(self) -> list[TransactionInfo]:
        if not self.txn_dir.exists():
            return []
        out = []
        for path in sorted(self.txn_dir.iterdir()):
            meta = path / "meta.json"
            if meta.exists():
                out.append(TransactionInfo(path.name, json.loads(meta.read_text())["state"], str(path)))
        return out

    @contextmanager
    def transaction(self, run_id: str, *, expected_version: Version,
                    writer: WriterToken) -> Iterator["WriteView"]:
        _check_run_id(run_id)
        key = str(self.root.resolve())
        if key in _ACTIVE_TRANSACTIONS:
            raise StoreError("transactions do not nest")
        self._check_writer(writer)
        # the writer's own in-flight round (declared when it took the lock) is not unsettled state
        self._require_settled(allow_rounds=[writer.round_id] if writer.round_id else [])
        current = self.version()
        committed = self._commit_digest(run_id)
        # A retry of a committed run (e.g. after a lost commit response) cannot know the newer
        # version, so the replay check, not the version check, governs it.
        if committed is None and current != expected_version:
            raise VersionConflict("store changed since the expected version was read")
        view = WriteView(self, current, run_id, replay=committed is not None)
        _ACTIVE_TRANSACTIONS.add(key)
        try:
            yield view  # an exception here discards every buffered change
            view._closed = True
            self._check_writer(writer)
            if self.version() != current:
                raise VersionConflict("store changed during the transaction")
            digest = _digest(view._requests)
            if committed is not None:
                if committed != digest:
                    raise StoreError(f"run {run_id} already committed different requests")
                return  # identical retry of a committed run: no-op
            self._commit(view, digest)
        finally:
            view._closed = True
            _ACTIVE_TRANSACTIONS.discard(key)

    def _journal_files(self) -> list[Path]:
        return sorted(self.journal_dir.glob("*.jsonl")) if self.journal_dir.exists() else []

    def _commit_digest(self, run_id: str) -> str | None:
        # Every transaction asks this (a loader checkpoint every 25 documents), so each journal
        # file's commit rows are parsed once and cached by the file's identity (size, mtime,
        # inode): the journal holds whole before/after rows and grows with every round.
        cache = self.__dict__.setdefault("_commit_cache", {})
        for path in self._journal_files():
            st = path.stat()
            key = (st.st_size, st.st_mtime_ns, st.st_ino)
            hit = cache.get(path)
            if hit is None or hit[0] != key:
                commits = {}
                with path.open("rb") as f:
                    for line in f:
                        if b'"op": "commit"' in line:
                            event = json.loads(line)
                            if event.get("op") == "commit":
                                commits.setdefault(event.get("run_id"), event.get("digest"))
                cache[path] = hit = (key, commits)
            if run_id in hit[1]:
                return hit[1][run_id]
        return None

    def _last_seq(self) -> int:
        """Highest journal sequence number: files are appended in seq order, so each file's last
        row holds its maximum."""
        seq = 0
        for path in self._journal_files():
            last = _last_line(path)
            if last.strip():
                seq = max(seq, json.loads(last)["seq"])
        return seq

    def recover(self, run_id: str, *, writer: WriterToken) -> RecoveryResult:
        """Finish an interrupted transaction: finalize it if it committed, otherwise restore its
        files — but only if nothing else has written them since (never restore an older generation
        over newer work)."""
        _check_run_id(run_id)
        self._check_writer(writer)
        path = self.txn_dir / run_id
        meta_path = path / "meta.json"
        if not meta_path.exists():
            if path.exists():  # preparation died before publishing its marker: nothing applied
                _rmtree_durable(path)
                return RecoveryResult(run_id, "discarded")
            raise StoreError(f"no pending store transaction {run_id}")
        meta = json.loads(meta_path.read_text())
        if meta["state"] == "committed":
            _rmtree_durable(path)
            return RecoveryResult(run_id, "finalized")
        if meta["state"] == "rolled_back":  # restored earlier; only cleanup was interrupted
            _rmtree_durable(path)
            return RecoveryResult(run_id, "rolled_back")
        self._rollback(path, meta)
        return RecoveryResult(run_id, "rolled_back")

    def _rollback(self, txn: Path, meta: dict) -> None:
        for item in meta["files"]:
            target = self.root / item["rel"]
            now = _sha(target.read_bytes()) if target.exists() else None
            if now not in (item["pre_sha"], item["post_sha"]):
                raise StoreError(f"{item['rel']} changed after interrupted transaction "
                                 f"{meta['run_id']}; refusing to restore over newer work")
        for item in meta["files"]:
            target = self.root / item["rel"]
            if item["pre_sha"] is None:
                _unlink_durable(target)
            else:
                data = (txn / "state" / item["backup"]).read_bytes()
                if _sha(data) != item["pre_sha"]:
                    raise StoreError(f"backup of {item['rel']} is corrupt")
                _write_durable(target, data)
        # Publish "restored" before deleting the backups, so a crash during cleanup leaves a
        # marker recover() can finish instead of a "prepared" one whose backups are gone.
        meta = {**meta, "state": "rolled_back"}
        _write_durable(txn / "meta.json", (json.dumps(meta, indent=2) + "\n").encode())
        _rmtree_durable(txn)

    # -- commit --------------------------------------------------------------------------------

    def _commit(self, view: "WriteView", digest: str) -> None:
        if not view._requests:
            return  # nothing was requested: there is no identity to record
        # A run whose requests changed nothing still commits its identity (the journal's commit
        # row), so a later retry of it stays a no-op instead of re-applying over newer runs.
        writes: dict[Path, bytes | None] = {}
        self._render_entries(view, writes)
        self._render_manifest(view, writes)
        self._render_appends(view, writes)
        self._render_journal(view, digest, writes)

        self._apply_files(view.run_id, writes)

    def rebucket_family(self, family: str, *, run_id: str, expected_version: Version,
                        writer: WriterToken | None = None) -> dict[str, int]:
        """Losslessly migrate a monolithic file family to its configured hash buckets.

        Physical layout only: no logical mutations or tombstones. Uses the same durable
        prepare/apply/rollback protocol as row commits. An inherited maintenance lock is
        accepted for this offline operation; the caller must keep the parent's broker idle
        and perform no further row mutations until that window closes (its routing code
        may predate the migration). New processes read the new routing immediately.
        """
        _check_run_id(run_id)
        if writer is not None:
            self._check_writer(writer)
        elif self._inherited_run() is None:
            raise WriterError("rebucketing requires a writer or inherited maintenance lock")
        self._check_authority()
        self._require_settled()
        if self.version() != expected_version:
            raise StaleView("state changed before rebucketing")
        if family not in codec.HASH_BUCKETS:
            raise StoreError(f"no hash buckets configured for {family!r}")
        writes: dict[Path, bytes | None] = {}
        counts = {}
        for directory, suffix, table in ((self.reg, ".yaml", "entries"),
                                          (self.man, ".jsonl", "manifest")):
            legacy = directory / (family + suffix)
            if not legacy.exists():
                raise StoreError(f"missing legacy {legacy.name}; already migrated?")
            if list(directory.glob(f"{family}-*{suffix}")):
                raise StoreError(f"{family}: legacy and bucket files coexist")
            text = legacy.read_text()
            rows = ((codec.parse_yaml(text).get("sources") or []) if table == "entries"
                    else [json.loads(line) for line in io.StringIO(text) if line.strip()])
            groups: dict[str, list] = {}
            seen = set()
            for row in rows:
                sid = row.get("id")
                if not isinstance(sid, str) or not sid:
                    raise StoreError(f"{legacy.name}: missing non-empty id")
                if sid in seen:
                    raise StoreError(f"{legacy.name}: duplicate id {sid}")
                seen.add(sid)
                stem = codec.manifest_shard(sid)
                if stem not in {f"{family}-{i}" for i in range(codec.HASH_BUCKETS[family])}:
                    raise StoreError(f"{legacy.name}: {sid} routes outside {family}")
                groups.setdefault(stem, []).append(row)
            for stem, group in groups.items():
                rendered = (codec.shard_header(stem) + "".join(
                    codec.emit_entry(e) for e in sorted(group, key=lambda e: e["id"]))
                    if table == "entries" else codec.manifest_shard_text(group))
                # Prove serialization retained every field/value before touching any file.
                decoded = ((codec.parse_yaml(rendered).get("sources") or [])
                           if table == "entries" else
                           [json.loads(line) for line in io.StringIO(rendered)])
                if sorted(map(canonical_row, group)) != sorted(map(canonical_row, decoded)):
                    raise StoreError(f"{stem}: serialization changed rows")
                writes[directory / (stem + suffix)] = rendered.encode()
            writes[legacy] = None
            counts[table] = len(rows)
        self._apply_files(run_id, writes)
        return counts

    def _apply_files(self, run_id: str, writes: dict[Path, bytes | None]) -> None:
        """Recoverable physical replacement shared by row commits and layout migrations."""
        # 1. prepare: durable backups of every file we will touch, then the recovery marker
        txn = self.txn_dir / run_id
        if (txn / "meta.json").exists():
            raise PendingTransaction(f"transaction {run_id} is pending recovery")
        # A directory without a published marker is an interrupted preparation: no data file was
        # touched before the marker, so it is always safe to discard.
        if txn.exists():
            _rmtree_durable(txn)
        try:
            _mkdir_durable(txn / "state")
            files = []
            for n, path in enumerate(sorted(writes)):
                pre = path.read_bytes() if path.exists() else None
                item = {"rel": str(path.relative_to(self.root)), "pre_sha": _sha(pre),
                        "post_sha": _sha(writes[path]), "backup": None}
                if pre is not None:
                    item["backup"] = f"{n}.bin"
                    _write_durable(txn / "state" / item["backup"], pre)
                files.append(item)
            meta = {"run_id": run_id, "state": "prepared", "files": files}
            _write_durable(txn / "meta.json", (json.dumps(meta, indent=2) + "\n").encode())
        except BaseException:
            if not (txn / "meta.json").exists():
                try:
                    _rmtree_durable(txn)
                except Exception:
                    pass  # an unmarked directory is discarded by the next commit or recover()
            raise
        # 2. apply; an ordinary failure rolls back at once, a crash leaves "prepared" for recover()
        try:
            for path, data in sorted(writes.items()):
                if data is None:
                    _unlink_durable(path)
                else:
                    _write_durable(path, data)
            meta["state"] = "committed"
            _write_durable(txn / "meta.json", (json.dumps(meta, indent=2) + "\n").encode())
        except BaseException:
            if meta["state"] == "prepared":
                try:
                    self._rollback(txn, meta)
                except Exception:
                    pass  # stays pending: reads and writes are refused until recover()
            raise
        # 3. finalize
        _rmtree_durable(txn)

    def _render_entries(self, view: "WriteView", writes: dict) -> None:
        if "entries" not in view._dirty:
            return
        if "entries" not in view._loaded_tables:  # routed changes: edit only their shards
            for name, changes in view._rchanges.items():
                shard = view._rshards[name]
                removed, added = set(), []
                for sid, row in changes.items():
                    before = shard.get(sid)
                    if row is not None and same_row(before, row):
                        continue  # deleted and inserted again unchanged: stays in place
                    if before is not None:
                        removed.add(sid)
                    if row is not None:
                        added.append(row)
                if removed or added:
                    writes[self.reg / name] = shard.render(removed, added).encode()
            return
        base, state = view._base, view._state
        removed = {sid for sid in base.entries
                   if sid not in state.entries or not same_row(state.entries[sid], base.entries[sid])}
        # insertion order, exactly like registry.append_entries appends its batch
        added = [state.entries[sid] for sid in state.entries
                 if sid not in base.entries or not same_row(state.entries[sid], base.entries[sid])]
        texts: dict[str, str] = {}
        drop_by_file: dict[str, set] = {}
        for sid in removed:
            drop_by_file.setdefault(base.entry_file[sid], set()).add(sid)
        for name, drop in sorted(drop_by_file.items()):
            texts[name], n = codec.remove_ids_from_text(
                (self.reg / name).read_text(), drop, name)
            if n != len(drop):
                raise StoreError(f"{name}: removed {n} of {len(drop)} entries")
        for e in added:
            name = codec.shard_filename(e["id"])
            if name not in texts:
                path = self.reg / name
                texts[name] = path.read_text() if path.exists() else codec.shard_header(
                    Path(name).stem)
            texts[name] += codec.emit_entry(e)
        targets: dict[str, list] = {}
        for sid, name in view._entry_files().items():
            targets.setdefault(name, []).append(sid)
        for name, text in texts.items():
            got = sorted(e["id"] for e in codec.parse_yaml(text).get("sources") or [])
            if got != sorted(targets.get(name, [])):
                raise StoreError(f"{name}: rendered shard does not match the transaction state")
            writes[self.reg / name] = text.encode()

    def _render_manifest(self, view: "WriteView", writes: dict) -> None:
        if "manifest" not in view._dirty:
            return
        if "manifest" not in view._loaded_tables:  # routed changes: rewrite only their shards
            for stem, changes in view._mchanges.items():
                base = view._manifest_base(stem)
                real = {sid: row for sid, row in changes.items()
                        if not same_row(base.get(sid), row)}
                if real:
                    text = base.render(real)
                    writes[self.man / f"{stem}.jsonl"] = None if text is None else text.encode()
            return
        base, state = view._base, view._state
        changed = {sid for sid in set(base.manifest) | set(state.manifest)
                   if not same_row(base.manifest.get(sid), state.manifest.get(sid))}
        groups: dict[str, list] = {codec.manifest_shard(sid): [] for sid in changed}
        for sid, row in state.manifest.items():
            stem = codec.manifest_shard(sid)
            if stem in groups:
                groups[stem].append(row)
        for stem, rows in groups.items():
            writes[self.man / f"{stem}.jsonl"] = (
                codec.manifest_shard_text(rows).encode() if rows else None)

    def _render_appends(self, view: "WriteView", writes: dict) -> None:
        base, state = view._base, view._state
        if "blocklist" in view._dirty:
            new = sorted(state.blocklist - base.blocklist)
            old = self.blocklist_path.read_text() if self.blocklist_path.exists() else ""
            if old and not old.endswith("\n"):
                old += "\n"
            writes[self.blocklist_path] = (old + "".join(f"{u}\n" for u in new)).encode()
        if "ledger" in view._dirty:
            by_file: dict[Path, list] = {}
            for row in state.ledger[len(base.ledger):]:
                by_file.setdefault(self.reg / codec.prune_ledger_name(row["id"]), []).append(row)
            for path, rows in by_file.items():
                old = path.read_bytes() if path.exists() else b""
                writes[path] = old + "".join(
                    json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows).encode()
        if "rotation" in view._dirty:
            writes[self.rotation_path] = (
                json.dumps(state.rotation, indent=2, ensure_ascii=False) + "\n").encode()
        if "backend_state" in view._dirty:
            writes[self.backend_state_path] = (json.dumps(
                state.backend_state, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()
        if "control" in view._dirty:
            for name in CONTROL_FILES:
                if not same_row(base.control.get(name), state.control.get(name)):
                    doc = state.control.get(name)
                    writes[self.reg / name] = None if doc is None else (json.dumps(
                        doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode()

    def _render_journal(self, view: "WriteView", digest: str, writes: dict) -> None:
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        rows = journal_events(view._ops, view.run_id, at, self._last_seq(), digest)
        # Files per UTC day, rolled by size: the journal carries whole rows, and since step 6 every
        # loader checkpoint, cleaner batch and prune journals its manifest rows, so one file per
        # day would outgrow the per-file publication limit (check_contracts'
        # oversized_control_files guards it) and every transaction would rewrite (and back up) it.
        # A day's files are <day>.jsonl, <day>.001.jsonl, <day>.002.jsonl, ...; order is by seq.
        day = at[:10]
        index = 0
        for p in self._journal_files():
            m = re.fullmatch(re.escape(day) + r"(?:\.(\d{3,}))?\.jsonl", p.name)
            if m:
                index = max(index, int(m.group(1) or 0))
        path = self._journal_path(day, index)
        data = bytearray(path.read_bytes() if path.exists() else b"")
        for r in rows:
            line = (json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n").encode()
            if data and len(data) + len(line) > JOURNAL_ROLL_BYTES:
                writes[path] = bytes(data)
                index += 1
                path = self._journal_path(day, index)
                data = bytearray(path.read_bytes() if path.exists() else b"")
            data += line
        writes[path] = bytes(data)

    def _journal_path(self, day: str, index: int) -> Path:
        return self.journal_dir / (f"{day}.jsonl" if index == 0 else f"{day}.{index:03d}.jsonl")

    def export(self, directory: Path, *, view: "ReadView") -> ExportReport:
        return export(directory, view=view)


# --- canonical export (public API only, so every backend shares it) ------------------------------

class _StreamFile:
    """Write-through file that hashes and counts lines, published atomically on close."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        self.tmp = Path(tmp)
        self.f = os.fdopen(fd, "wb")
        self.hash = hashlib.sha256()
        self.lines = 0

    def write(self, text: str) -> None:
        data = text.encode()
        self.f.write(data)
        self.hash.update(data)
        self.lines += text.count("\n")

    def close(self) -> dict:
        self.f.flush()
        os.fsync(self.f.fileno())
        self.f.close()
        os.replace(self.tmp, self.path)
        return {"sha256": self.hash.hexdigest(), "rows": self.lines}


def export(directory: Path, *, view: "ReadView") -> ExportReport:
    """Deterministic canonical export of every table, the runtime state and the pinned
    configuration, streamed page by page through the public view API. Two stores holding the same
    state produce byte-identical directories."""
    directory = Path(directory)
    files: dict[str, dict] = {}

    def dump(obj) -> str:
        return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n"

    for name, table in (("entries.jsonl", Table.ENTRIES), ("manifest.jsonl", Table.MANIFEST),
                        ("blocklist.txt", Table.BLOCKLIST), ("ledger.jsonl", Table.LEDGER),
                        ("events.jsonl", Table.EVENTS)):
        out = _StreamFile(directory / name)
        cursor = None
        while True:
            page = view.scan(table, cursor=cursor, limit=MAX_PAGE)
            for row in page.rows:
                out.write(f"{row['url']}\n" if table is Table.BLOCKLIST else
                          json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        files[name] = out.close()
    config = view.config_get()
    singles = {
        "rotation.json": view.rotation_get(),
        "backend_state.json": {k: _plain(v) for k, v in view.backend_state_get().items()},
        **{f"control/{name}": doc for name in CONTROL_FILES
           if (doc := view.control_get(name)) is not None},
        **{f"config/{name}": doc for name, doc in config.documents.items()},
    }
    for name, obj in singles.items():
        out = _StreamFile(directory / name)
        out.write(dump(obj))
        files[name] = {**out.close(), "rows": None}
    summary = _StreamFile(directory / "EXPORT.json")
    summary.write(dump({"schema": 1, "files": files, "config_digests": config.digests}))
    summary.close()
    return ExportReport(str(directory), files)


# --- read view -----------------------------------------------------------------------------------

class ReadView:
    def __init__(self, store: FileStore, version: Version):
        self._store = store
        self._state = _State()
        self._version = version
        self._id = uuid.uuid4().hex
        self._closed = False
        self._loaded_tables: set[str] = set()
        self._known_cache: tuple[set, set, set] | None = None
        self._config_cache: ConfigSnapshot | None = None
        self._mbase: dict[str, _ManifestShard] = {}  # manifest shard stem -> committed shard

    def _check_open(self) -> None:
        if self._closed:
            raise StaleView("view is closed")

    def _check_generation(self) -> None:
        # Under the round lock the generation can only move if this same process wrote through
        # another view (e.g. read(writer=w) across a transaction committed with w).
        if self._store.version() != self._version:
            raise StaleView("store moved past this view's generation")

    def _get(self, table: str) -> _State:
        self._check_open()
        if table not in self._loaded_tables:
            self._check_generation()
            self._store._load(self._state, table)
            self._loaded_tables.add(table)
        return self._state

    def version(self) -> Version:
        self._check_open()
        return self._version

    def _keyed(self, table: Table) -> list[tuple[tuple, dict]]:
        """Each table's scan key and order — the single definition every backend matches. Cached
        per view (a write view drops the cache on every mutation) so paging stays linear."""
        cache = self.__dict__.setdefault("_keyed_cache", {})
        if table not in cache:
            cache[table] = self._keyed_uncached(table)
        return cache[table]

    # FileStore pushdown for id-prefix scans (e.g. find_github's gh- rows): read only the shard
    # files the prefix routes to instead of parsing every shard. Write views never use it, so
    # their buffered changes always participate.
    _pushdown = True

    def _keyed_scoped(self, table: Table, where: Predicate | None) -> list[tuple[tuple, dict]]:
        """Same rows and order as _keyed(table) for every row `where` can match."""
        name = {Table.ENTRIES: "entries", Table.MANIFEST: "manifest"}.get(table)
        if (name is None or not self._pushdown or name in self._loaded_tables
                or (prefix := id_prefix(where)) is None
                or (paths := self._store._routed_files(table, prefix)) is None):
            return self._keyed(table)
        cache = self.__dict__.setdefault("_keyed_cache", {})
        key = (table, tuple(str(p) for p in paths))
        if key not in cache:
            self._check_open()
            self._check_generation()
            rows = self._store._load_files(table, paths)
            cache[key] = [((sid,), rows[sid]) for sid in sorted(rows)]
        return cache[key]

    def _keyed_legacy(self) -> list[tuple[tuple, dict]]:
        cache = self.__dict__.setdefault("_keyed_cache", {})
        if "legacy" not in cache:
            rows = self._get("manifest").manifest
            cache["legacy"] = sorted(((legacy_manifest_key(r), r) for r in rows.values()),
                                     key=lambda kr: kr[0])
        return cache["legacy"]

    def _keyed_uncached(self, table: Table) -> list[tuple[tuple, dict]]:
        if table is Table.ENTRIES:
            rows = self._get("entries").entries
            return [((sid,), rows[sid]) for sid in sorted(rows)]
        if table is Table.MANIFEST:
            rows = self._get("manifest").manifest
            return [((sid,), rows[sid]) for sid in sorted(rows)]
        if table is Table.BLOCKLIST:
            return sorted(((key_digest(u),), {"url": u}) for u in self._get("blocklist").blocklist)
        if table is Table.LEDGER:
            out, seen = [], {}
            for digest, row in sorted(((key_digest(_canonical(r)), r)
                                       for r in self._get("ledger").ledger), key=lambda t: t[0]):
                n = seen[digest] = seen.get(digest, -1) + 1  # identical rows stay distinct
                out.append(((digest, n), row))
            return out
        if table is Table.EVENTS:
            return [((e["seq"],), e) for e in self._get("events").events]
        raise StoreError(f"unknown table {table}")

    def _validate(self, table: Table, where: Predicate | None, fields) -> None:
        allowed = TABLE_FIELDS[Table(table)]
        used = (predicate_fields(where) if where is not None else set()) | set(fields or ())
        if unknown := sorted(used - allowed):
            raise StoreError(f"unknown {Table(table).value} field(s): {', '.join(unknown)}")

    def _cursor_scope(self) -> str:
        return self._id

    def scan(self, table: Table, *, where: Predicate | None = None,
             fields: tuple[str, ...] | None = None, cursor: Cursor | None = None,
             limit: int = DEFAULT_PAGE, order: str = "key") -> Page:
        """order="key" (default) is the table's scan key; order="legacy" (manifest only) is
        registry.load_manifest_rows' order, see legacy_manifest_key."""
        self._check_open()  # before any cache: a closed view never answers, warmed or not
        table = Table(table)
        self._validate(table, where, fields)
        check_order(table, order)
        if not 1 <= limit <= MAX_PAGE:
            raise StoreError(f"limit must be within 1..{MAX_PAGE}")
        query = _digest([table.value, repr(where), list(fields) if fields else None, order])
        if cursor is not None and (cursor.view != self._cursor_scope() or cursor.query != query):
            raise StoreError("cursor belongs to a different view, generation or query")
        rows, last = [], None
        keyed = self._keyed_legacy() if order == "legacy" else self._keyed_scoped(table, where)
        start = 0
        if cursor is not None:
            import bisect
            start = bisect.bisect_right(keyed, cursor.last_key, key=lambda kr: kr[0])
        match = compile_python(where)
        for key, row in keyed[start:] if start else keyed:
            if not match(row):
                continue
            if len(rows) == limit:
                return Page(rows, Cursor(self._cursor_scope(), query, last))
            rows.append(copy_json({f: row[f] for f in fields if f in row} if fields else row))
            last = key
        return Page(rows, None)

    def _manifest_base(self, stem: str) -> _ManifestShard:
        """One committed manifest shard, read on its own (FileStore: keyed lookups need not parse
        the whole 2 GB manifest)."""
        if stem not in self._mbase:
            self._check_open()
            self._check_generation()
            self._mbase[stem] = self._store._manifest_shard(stem)
        return self._mbase[stem]

    def _manifest_row(self, sid: str) -> dict | None:
        """The view's current row for `sid` (not a copy), from the whole table when it is loaded,
        else from the one shard the id routes to."""
        if "manifest" in self._loaded_tables:
            return self._state.manifest.get(sid)
        if not isinstance(sid, str) or not sid:
            return None
        return self._manifest_base(codec.manifest_shard(sid)).get(sid)

    def get_manifest(self, ids: Iterable[str]) -> dict[str, dict]:
        self._check_open()
        out = {}
        for sid in dict.fromkeys(ids):
            if (row := self._manifest_row(sid)) is not None:
                out[sid] = copy_json(row)
        return out

    def get_entries(self, ids: Iterable[str]) -> dict[str, dict]:
        rows = self._get("entries").entries
        return {sid: copy_json(rows[sid]) for sid in dict.fromkeys(ids) if sid in rows}

    def _blocklist_set(self) -> set:
        if type(self) is ReadView:  # committed state: share it like _known_sets
            cached = getattr(self._store, "_blocklist_shared", None)
            if cached is not None and cached[0] == self._version:
                return cached[1]
            bl = self._get("blocklist").blocklist
            self._store._blocklist_shared = (self._version, bl)
            return bl
        return self._get("blocklist").blocklist

    def _known_sets(self) -> tuple[set, set, set]:
        # Committed membership is shared by every read view of the same generation on this store
        # instance, so callers that open a view per lookup (dedup) build it once, not per batch.
        # Write views have transaction-local additions and always build their own.
        shared = type(self) is ReadView
        if self._known_cache is None and shared:
            cached = getattr(self._store, "_membership", None)
            if cached is not None and cached[0] == self._version:
                self._known_cache = cached[1]
        if self._known_cache is None:
            urls, titles, ids = set(), set(), set()
            for rows in (self._get("manifest").manifest, self._get("entries").entries):
                for row in rows.values():
                    if u := norm_url(row.get("url")):
                        urls.add(u)
                    if t := norm_title(row.get("title")):
                        titles.add(t)
                    if row.get("id"):
                        ids.add(row["id"])
            self._known_cache = (urls, titles, ids)
            if shared:
                self._store._membership = (self._version, self._known_cache)
        return self._known_cache

    def known(self, *, urls: Iterable[str] = (), titles: Iterable[str] = (),
              ids: Iterable[str] = (), include_blocklist: bool = True) -> KnownHits:
        """Which candidates are already known (normalized as in the module contract). At most
        MAX_KNOWN candidates per kind. Uncommitted local additions participate."""
        self._check_open()
        cand_u = {u for u in map(norm_url, urls) if u}
        cand_t = {t for t in map(norm_title, titles) if t}
        cand_i = {i for i in ids if i}
        for label, values in (("urls", cand_u), ("titles", cand_t), ("ids", cand_i)):
            if len(values) > MAX_KNOWN:
                raise StoreError(f"known(): at most {MAX_KNOWN} {label} per call")
        if indexed := self._known_indexed(cand_u, cand_t, cand_i, include_blocklist):
            return indexed
        known_u, known_t, known_i = self._known_sets()
        hit_u = cand_u & known_u
        if include_blocklist:
            hit_u |= cand_u & self._blocklist_set()
        return KnownHits(frozenset(hit_u), frozenset(cand_t & known_t), frozenset(cand_i & known_i))

    def known_pids(self, pids: Iterable[str]) -> frozenset:
        """Which normalized persistent identifiers (codec.normalize_pid: "doi:10.x/y",
        "openalex:W1") some registry or manifest row declares, as its persistent_id or among its
        origin_ids aliases (codec.row_pids). At most MAX_KNOWN candidates. Uncommitted local
        additions participate. Values that are not their own normal form are never known."""
        self._check_open()
        cand = {p for p in pids if p and codec.normalize_pid(p) == p}
        if len(cand) > MAX_KNOWN:
            raise StoreError(f"known_pids(): at most {MAX_KNOWN} per call")
        if not cand:
            return frozenset()
        if not self._dirty_keys() and os.environ.get("NEKAISE_DISABLE_INDEX") != "1":
            self._check_generation()
            try:
                import corpus_index
                args = (self._store.reg, self._store.man, self._store.blocklist_path)
                return frozenset(corpus_index.lookup(*args, "pid", cand))
            except Exception as exc:
                if type(exc).__name__ == "IndexBusy":  # never parse every shard while it rebuilds
                    raise StoreError(str(exc)) from exc
                # otherwise the index is a cache, never a correctness dependency
        hits: set = set()
        for rows in (self._get("manifest").manifest, self._get("entries").entries):
            for row in rows.values():
                if row.get("persistent_id") or row.get("origin_ids"):
                    hits.update(cand.intersection(codec.row_pids(row)))
        return frozenset(hits)

    def _known_indexed(self, urls, titles, ids, include_blocklist) -> KnownHits | None:
        """Answer from the SQLite acceleration index when it can: it covers registry + manifest +
        blocklist together, so it serves include_blocklist=True reads with no uncommitted local
        changes. Parsing every shard instead costs minutes (246 s at 1.6M docs, 2026-09-24)."""
        if (not include_blocklist or self._dirty_keys()
                or os.environ.get("NEKAISE_DISABLE_INDEX") == "1"):
            return None
        self._check_generation()
        try:
            import corpus_index
            args = (self._store.reg, self._store.man, self._store.blocklist_path)
            return KnownHits(frozenset(corpus_index.lookup(*args, "url", urls)),
                             frozenset(corpus_index.lookup(*args, "title", titles)),
                             frozenset(corpus_index.lookup(*args, "id", ids)))
        except Exception as exc:
            if type(exc).__name__ == "IndexBusy":  # never parse every shard while it rebuilds
                raise StoreError(str(exc)) from exc
            return None  # the index is a cache, never a correctness dependency

    def _dirty_keys(self) -> bool:
        return False

    def aggregate_manifest(self, *, group_by: tuple[str, ...], where: Predicate | None = None,
                           sums: tuple[str, ...] = (), count: bool = True) -> Iterator[dict]:
        """Group manifest rows by string/boolean/None fields (missing and null are both None; any
        other value raises). Sums follow exact_sum. Output: the group_by fields, then "count" and
        "sum_<field>", ordered by the canonical JSON of the group key."""
        self._validate(Table.MANIFEST, where, tuple(group_by) + tuple(sums))
        groups: dict[tuple, list] = {}  # group key -> [count, {field: ExactSum}]
        match = compile_python(where)
        for row in self._get("manifest").manifest.values():
            if not match(row):
                continue
            key = tuple(check_group_value(f, row.get(f)) for f in group_by)
            g = groups.get(key)
            if g is None:
                g = groups[key] = [0, {f: ExactSum() for f in sums}]
            g[0] += 1
            for f in sums:
                g[1][f].add(row.get(f))
        for k, key in sorted((_canonical(key), key) for key in groups):
            n, acc = groups[key]
            yield {**dict(zip(group_by, key)), **({"count": n} if count else {}),
                   **{f"sum_{f}": acc[f].value() for f in sums}}

    def iter_duplicate_sha256(self, *, where: Predicate | None = None,
                              batch_size: int = DEFAULT_PAGE) -> Iterator[dict]:
        """Rows whose non-empty sha256 is shared with another matching row, ordered (sha256, id)."""
        self._validate(Table.MANIFEST, where, ("sha256",))
        if not 1 <= batch_size <= MAX_PAGE:
            raise StoreError(f"batch_size must be within 1..{MAX_PAGE}")
        rows = self._get("manifest").manifest
        by_sha: dict[str, list] = {}
        match = compile_python(where)
        for sid, row in rows.items():
            sha = row.get("sha256")
            if sha and match(row):
                by_sha.setdefault(sha, []).append(sid)
        for sha in sorted(by_sha):
            if len(by_sha[sha]) > 1:
                for sid in sorted(by_sha[sha]):
                    yield copy_json(rows[sid])

    def rotation_get(self, name: str | None = None) -> dict:
        rotation = self._get("rotation").rotation
        return copy.deepcopy(rotation if name is None else rotation[name])

    def control_get(self, name: str) -> dict | None:
        """A runtime control document (CONTROL_FILES), or None when it does not exist."""
        if name not in CONTROL_FILES:
            raise StoreError(f"unknown control document {name!r}")
        return copy.deepcopy(self._get("control").control.get(name))

    def config_get(self) -> ConfigSnapshot:
        self._check_open()
        if self._config_cache is None:  # write views pin it on first use, generation-checked
            self._check_generation()
            self._config_cache = self._store._config()
        return copy.deepcopy(self._config_cache)

    def backend_state_get(self, name: str | None = None):
        """Runtime state (never the git-owned configuration) of every configured backend, or of
        one; backends without recorded runtime state are enabled."""
        runtime = self._get("backend_state").backend_state
        names = [k for k in self.config_get().backends if not k.startswith("_")]
        states = {k: BackendState(**runtime[k]) if k in runtime else BackendState()
                  for k in sorted(set(names) | set(runtime))}
        return states if name is None else states.get(name, BackendState())

    def backend_enabled(self, name: str) -> bool:
        """Effective enablement: the configuration AND the runtime state must both allow it."""
        cfg = self.config_get().backends.get(name)
        if cfg is None or name.startswith("_"):
            raise StoreError(f"unknown backend {name}")
        return bool(cfg.get("enabled", True)) and self.backend_state_get(name).enabled

    def resolve_artifact(self, id: str, stage: Stage) -> ArtifactRef | None:  # noqa: A002
        """Where a document's stage payload lives, from its manifest row. Reads no payload and
        grants no eligibility."""
        self._check_open()
        return artifact_ref(self._manifest_row(id), id, stage)


# --- write view -----------------------------------------------------------------------------------

def _materialize(value: Any) -> Any:
    """Lists for one-shot or view iterables (generators, dict views, map objects), so a request
    can be both recorded and applied; values _plain already understands pass through."""
    if isinstance(value, (str, bytes, Mapping, list, tuple, set, frozenset, Enum)) or (
            dataclasses.is_dataclass(value) and not isinstance(value, type)):
        return value
    if isinstance(value, Iterable):
        return list(value)
    return value


def _mutation(fn):
    """Record the call as a request (the replay identity), then apply it unless replaying."""
    def wrapper(self, *args, **kwargs):
        self._check_open()
        args = [_materialize(a) for a in args]
        kwargs = {k: _materialize(v) for k, v in kwargs.items()}
        self._requests.append({"call": fn.__name__, "args": _plain(args), "kwargs": _plain(kwargs)})
        if self._replay:
            return None if fn.__name__ in ("rotation_set", "backend_state_set", "control_set") else 0
        mark = len(self._ops)
        try:
            return fn(self, *args, **kwargs)
        except BaseException:
            del self._ops[mark:]  # a failed batch leaves no journal trace (its data is undone too)
            raise
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    wrapper.__wrapped__ = fn  # inspect.signature (the round broker binds requests) sees fn's
    return wrapper


class WriteView(ReadView):
    """Buffered mutations over a copy of the loaded state; nothing touches disk until commit.
    A cursor from this view is invalidated by any later mutation in it."""

    _pushdown = False

    def __init__(self, store: FileStore, version: Version, run_id: str, *, replay: bool = False):
        super().__init__(store, version)
        self.run_id = run_id
        self._replay = replay
        self._base = _State()
        self._dirty: set[str] = set()
        self._ops: list[dict] = []
        self._requests: list[dict] = []
        # Routed entries: while the entries table is not loaded, insert_entries and delete_entries
        # read only the shard each id routes to (codec.shard_filename), like
        # registry.append_entries. Parsing every shard costs ~2 minutes and ~2 GB at 1.6M entries
        # (measured 2026-09-24); a round's discovery merge or prune must not pay that.
        self._rshards: dict[str, _RegistryShard] = {}              # shard -> committed shard
        self._rchanges: dict[str, dict[str, dict | None]] = {}   # shard -> id -> row / None
        # Routed manifest (stage 3, step 6): upsert/update/delete of manifest rows read only the
        # manifest shards their ids route to (codec.manifest_shard) while the table is not
        # loaded. self._mbase (ReadView) holds each committed shard, this the changed rows
        # (stem -> id -> row, or None for a deletion).
        self._mchanges: dict[str, dict[str, dict | None]] = {}

    def _get(self, table: str) -> _State:
        self._check_open()
        if table not in self._loaded_tables:
            self._check_generation()
            self._store._load(self._base, table)
            # Shallow copy: rows are only ever replaced, never mutated in place, so base rows stay
            # the pre-transaction truth without deep-copying the whole manifest.
            setattr(self._state, table, copy.copy(getattr(self._base, table)))
            if table == "entries":
                self._state.entry_file = dict(self._base.entry_file)
                # Routed changes join the full state as ordinary additions and deletions.
                pending, self._rchanges = self._rchanges, {}
                for name, changes in pending.items():
                    shard = self._rshards[name]
                    for sid, row in changes.items():
                        if row is None:
                            self._state.entries.pop(sid, None)
                            continue
                        if shard.get(sid) is None and sid in self._state.entries:
                            # an existing id outside its routed shard
                            raise StoreError(f"insert_entries: id(s) already exist: {sid}")
                        self._state.entries[sid] = row
            elif table == "manifest":
                pending, self._mchanges = self._mchanges, {}
                for changes in pending.values():
                    for sid, row in changes.items():
                        if row is None:
                            self._state.manifest.pop(sid, None)
                        else:
                            self._state.manifest[sid] = row
            self._loaded_tables.add(table)
        return self._state

    def _routed_shard(self, name: str) -> _RegistryShard:
        if name not in self._rshards:
            self._check_generation()
            self._rshards[name] = _RegistryShard(self._store.reg / name, name)
        return self._rshards[name]

    def _routed_entry(self, sid: str) -> dict | None:
        """The transaction's current entry `sid` from its routed shard (entries not loaded)."""
        name = codec.shard_filename(sid)
        changes = self._rchanges.get(name, {})
        return changes[sid] if sid in changes else self._routed_shard(name).get(sid)

    def _routed_put(self, sid: str, row: dict | None) -> None:
        changes = self._rchanges.setdefault(codec.shard_filename(sid), {})
        changes.pop(sid, None)  # a re-insert goes last, like an append
        changes[sid] = row

    def _manifest_row(self, sid: str) -> dict | None:
        if "manifest" not in self._loaded_tables and isinstance(sid, str) and sid:
            changes = self._mchanges.get(codec.manifest_shard(sid))
            if changes is not None and sid in changes:
                return changes[sid]
        return super()._manifest_row(sid)

    def _manifest_put(self, sid: str, row: dict | None) -> None:
        """Replace (or with None delete) one manifest row in the transaction state."""
        if "manifest" in self._loaded_tables:
            if row is None:
                self._state.manifest.pop(sid, None)
            else:
                self._state.manifest[sid] = row
        else:
            self._mchanges.setdefault(codec.manifest_shard(sid), {})[sid] = row

    def _cursor_scope(self) -> str:
        return f"{self._id}:{len(self._ops)}"

    def _dirty_keys(self) -> bool:
        return bool(self._dirty & {"entries", "manifest", "blocklist"})

    def _entry_files(self) -> dict[str, str]:
        state = self._state  # commit-time only: entries are loaded whenever they are dirty
        return {sid: codec.shard_filename(sid) if (
                    sid not in self._base.entries
                    or not same_row(state.entries[sid], self._base.entries[sid]))
                else self._base.entry_file[sid] for sid in state.entries}

    def _touch(self, table: str) -> None:
        self._dirty.add(table)
        self._known_cache = None
        self.__dict__.pop("_keyed_cache", None)

    def _record(self, table: str, op: str, sid, before=None, after=None, reason=None) -> None:
        self._ops.append(journal_op(table, op, sid, before, reason))

    @staticmethod
    def _unique_ids(rows: Sequence[Mapping], what: str) -> None:
        for r in rows:
            validate_json(r, f"{what} row {r.get('id')!r}")
        ids = [r.get("id") for r in rows]
        if any(not isinstance(i, str) or not i for i in ids):
            raise StoreError(f"{what}: every row needs a non-empty string id")
        if len(set(ids)) != len(ids):
            raise StoreError(f"{what}: duplicate ids in one batch")

    @staticmethod
    def _entry_row(e: Mapping) -> dict:
        missing = [f for f in codec.REQUIRED_FIELDS if not e.get(f)]
        if missing:
            raise StoreError(f"entry {e.get('id')!r} lacks {', '.join(missing)}")
        validate_json(dict(e), f"entry {e.get('id')!r}")
        return copy.deepcopy({k: e[k] for k in codec.FIELDS if k in e and e[k] not in (None, "")})

    def uniquify_ids(self, entries: Sequence[Mapping]) -> list[dict]:
        """Copies of `entries` with registry.uniquify_ids' suffixing against every known id and the
        batch itself. Computes names only; insert_entries remains the collision authority."""
        taken = self._known_sets()[2]
        return uniquify(entries, taken.__contains__)

    @_mutation
    def insert_entries(self, entries: Iterable[Mapping]) -> int:
        rows = [self._entry_row(e) for e in entries]
        self._unique_ids(rows, "insert_entries")
        if "entries" not in self._loaded_tables:
            return self._insert_routed(rows)
        state = self._get("entries")
        if clash := sorted(r["id"] for r in rows if r["id"] in state.entries):
            raise StoreError(f"insert_entries: id(s) already exist: {', '.join(clash[:5])}")
        for r in rows:
            state.entries[r["id"]] = r
            self._record("entries", "insert", r["id"], after=r)
        if rows:
            self._touch("entries")
        return len(rows)

    def _insert_routed(self, rows: list[dict]) -> int:
        """insert_entries against the routed shards only. Registry routing is linted every round
        (FileStore.validate_layout), so an existing id lives in the shard its id routes to."""
        if clash := sorted(r["id"] for r in rows if self._routed_entry(r["id"]) is not None):
            raise StoreError(f"insert_entries: id(s) already exist: {', '.join(clash[:5])}")
        for r in rows:
            self._routed_put(r["id"], r)
            self._record("entries", "insert", r["id"], after=r)
        if rows:
            self._touch("entries")
        return len(rows)

    def _delete_routed(self, ids: Iterable[str], reason: str) -> int:
        """delete_entries against the routed shards only (like _insert_routed; routing is linted
        every round, so an existing id lives in the shard its id routes to)."""
        changed = 0
        for sid in dict.fromkeys(ids):
            if not isinstance(sid, str) or not sid:
                continue  # no such entry (the full path ignores it the same way)
            before = self._routed_entry(sid)
            if before is not None:
                self._routed_put(sid, None)
                self._record("entries", "delete", sid, before=before, reason=reason)
                changed += 1
        if changed:
            self._touch("entries")
        return changed

    @_mutation
    def upsert_entries(self, entries: Iterable[Mapping]) -> int:
        rows = [self._entry_row(e) for e in entries]
        self._unique_ids(rows, "upsert_entries")
        state = self._get("entries")
        changed = 0
        for r in rows:
            before = state.entries.get(r["id"])
            if same_row(before, r):
                continue
            state.entries[r["id"]] = r
            self._record("entries", "upsert", r["id"], before=before, after=r)
            changed += 1
        if changed:
            self._touch("entries")
        return changed

    @_mutation
    def delete_entries(self, ids: Iterable[str], *, reason: str) -> int:
        if not reason:
            raise StoreError("delete_entries requires a reason")
        if "entries" not in self._loaded_tables:
            return self._delete_routed(ids, reason)
        state = self._get("entries")
        changed = 0
        for sid in dict.fromkeys(ids):
            if sid in state.entries:
                self._record("entries", "delete", sid, before=state.entries.pop(sid), reason=reason)
                changed += 1
        if changed:
            self._touch("entries")
        return changed

    # Manifest mutations touch only the shards their ids route to until something needs the whole
    # table (replace_manifest, scans, aggregates, membership), which then absorbs them.

    def _upsert_manifest(self, rows: list[dict]) -> int:
        self._unique_ids(rows, "upsert_manifest")
        changed = 0
        for r in rows:
            before = self._manifest_row(r["id"])
            if same_row(before, r):
                continue
            self._manifest_put(r["id"], r)
            self._record("manifest", "upsert", r["id"], before=before, after=r)
            changed += 1
        if changed:
            self._touch("manifest")
        return changed

    def _delete_manifest(self, ids: Iterable[str], reason: str) -> int:
        if not reason:
            raise StoreError("delete_manifest requires a reason")
        changed = 0
        for sid in dict.fromkeys(ids):
            if not isinstance(sid, str) or not sid:
                continue
            before = self._manifest_row(sid)
            if before is not None:
                self._manifest_put(sid, None)
                self._record("manifest", "delete", sid, before=before, reason=reason)
                changed += 1
        if changed:
            self._touch("manifest")
        return changed

    @_mutation
    def upsert_manifest(self, rows: Iterable[Mapping]) -> int:
        return self._upsert_manifest([copy.deepcopy(dict(r)) for r in rows])

    @_mutation
    def replace_manifest(self, rows: Iterable[Mapping], *, reason: str) -> int:
        """write_manifest_rows semantics: `rows` becomes the whole manifest; omitted ids are
        deleted with tombstones carrying `reason`. On the file store this loads (and may rewrite)
        every manifest shard — ~30-40 s at 1.6M rows; targeted callers use upsert_manifest,
        update_manifest_fields and delete_manifest, which read only the shards their ids route
        to."""
        if not reason:
            raise StoreError("replace_manifest requires a reason")
        rows = [copy.deepcopy(dict(r)) for r in rows]
        self._unique_ids(rows, "replace_manifest")
        keep = {r["id"] for r in rows}
        gone = [sid for sid in self._get("manifest").manifest if sid not in keep]
        return self._delete_manifest(gone, reason) + self._upsert_manifest(rows)

    @_mutation
    def update_manifest_fields(self, updates: Mapping[str, Mapping[str, Any]], *,
                               unset: tuple[str, ...] = ()) -> int:
        validate_patch(updates, unset, lambda ids: [
            i for i in ids if isinstance(i, str) and i and self._manifest_row(i) is not None])
        changed = 0
        for sid, patch in updates.items():
            before = self._manifest_row(sid)
            after = {k: v for k, v in before.items() if k not in unset}
            after.update(copy.deepcopy(dict(patch)))
            if same_row(after, before):
                continue
            self._manifest_put(sid, after)
            self._record("manifest", "update", sid, before=before, after=after)
            changed += 1
        if changed:
            self._touch("manifest")
        return changed

    @_mutation
    def delete_manifest(self, ids: Iterable[str], *, reason: str) -> int:
        return self._delete_manifest(ids, reason)

    @_mutation
    def blocklist_add(self, urls: Iterable[str]) -> int:
        state = self._get("blocklist")
        cands = {u for u in map(norm_url, urls) if u}
        for u in cands:
            validate_json(u, "blocklist url")
        new = sorted(cands - state.blocklist)
        for u in new:
            state.blocklist.add(u)
            self._record("blocklist", "insert", u, after={"url": u})
        if new:
            self._touch("blocklist")
        return len(new)

    @_mutation
    def ledger_append(self, rows: Iterable[Mapping]) -> int:
        rows = [copy.deepcopy(dict(r)) for r in rows]
        validate_ledger_rows(rows)
        state = self._get("ledger")
        for r in rows:
            state.ledger.append(r)
            self._record("ledger", "insert", r["id"], after=r)
        if rows:
            self._touch("ledger")
        return len(rows)

    @_mutation
    def rotation_set(self, name: str, value: Mapping) -> None:
        if not isinstance(value, Mapping):
            raise StoreError("rotation value must be a mapping")
        state = self._get("rotation")
        before = state.rotation.get(name)
        after = copy.deepcopy(dict(value))
        validate_json(after, f"rotation {name}")
        if same_row(before, after):
            return
        state.rotation[name] = after
        self._record("rotation", "upsert", name, before=before, after=after)
        self._touch("rotation")

    @_mutation
    def control_set(self, name: str, doc: Mapping | None) -> None:
        """Replace (or with None delete) a runtime control document."""
        if name not in CONTROL_FILES:
            raise StoreError(f"unknown control document {name!r}")
        if doc is not None:
            if not isinstance(doc, Mapping):
                raise StoreError("a control document must be a JSON object")
            doc = copy.deepcopy(dict(doc))
            validate_json(doc, f"control {name}")
        state = self._get("control")
        before = state.control.get(name)
        if same_row(before, doc):
            return
        if doc is None:
            del state.control[name]
        else:
            state.control[name] = doc
        self._record("control", "upsert" if doc is not None else "delete", name, before=before,
                     after=doc)
        self._touch("control")

    @_mutation
    def backend_state_set(self, name: str, value: BackendState) -> None:
        """Record runtime state (e.g. exhaustion). Never touches the git-owned configuration."""
        if name.startswith("_") or name not in self.config_get().backends:
            raise StoreError(f"unknown backend {name}")
        state = self._get("backend_state")
        before = state.backend_state.get(name)
        after = {"enabled": bool(value.enabled), "reason": value.reason}
        if (before or {"enabled": True, "reason": None}) == after:
            return
        state.backend_state[name] = after
        self._record("backend_state", "upsert", name, before=before, after=after)
        self._touch("backend_state")
