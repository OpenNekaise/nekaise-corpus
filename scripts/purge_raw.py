#!/usr/bin/env python3
"""purge_raw.py — delete raw originals whose extracted text is held.

Operator decision 2026-11-27: raw originals are not stored. The loader releases each raw file once
its text is extracted and its manifest row is committed (build_corpus.release_raw). This tool
applies the same rule to the files already on disk: a machine that fetched under the old policy,
or the leftovers of an interrupted or rolled-back round.

  python scripts/purge_raw.py                         # dry run: judge and record, delete nothing
  python scripts/purge_raw.py --apply --backup DIR    # delete; DIR = a verified backup archive
  python scripts/purge_raw.py --apply --without-backup
  python scripts/purge_raw.py --apply --backup DIR --delete-unclaimed   # leftovers no row claims too

A raw file is deleted only when ALL of this holds for the ok manifest row that claims it:

  * the raw path is a regular file below raw/, on raw/'s filesystem, reached through no link;
  * the row claims a text payload, and that file is a regular file with the loader's provenance
    header naming the row's url, and a non-empty body (build_corpus.row_text_verdict, the
    verifier the loader uses);
  * when the row records text_sha256, the text file hashes to it;
  * the text file and its directory are fsynced (the text is durable before the raw file goes);
  * with --backup DIR, the backup archive holds that text file with the same sha256 (the whole
    archive is read, its SHA256SUMS confirmed, every text member hashed);
  * every other manifest row that claims the same raw path verifies too;
  * the raw file is unchanged (inode, size, mtime) between the judgment and the unlink.

Every other raw file stays and its reason is recorded: a row with no text claim (the raw file is
that document's only payload), a failed check, or a file no manifest row claims. A file no row
claims is the leftover of a pruned or rolled-back document: no corpus document depends on it.
It is listed and kept, except a loader staging file (`*.incoming`), unless the operator passes
--delete-unclaimed; then its sha256 is recorded and it is deleted.

Records, written under workspace/ (durable, the directory entry included, before anything is
deleted):

  raw-purge-<UTC>.ledger.jsonl      while the run is in progress: an append-only journal, one
                                    JSON line per raw file (id, paths, sizes, the manifest
                                    sha256, the text sha256 computed now, the outcome and its
                                    reason), fsynced before each batch of deletions. A killed
                                    run leaves it readable line by line.
  raw-purge-<UTC>.ledger.jsonl.gz   the same journal, compressed once the run has completed
  raw-purge-<UTC>.json              the receipt: counts, bytes, measured free space, HEAD, the
                                    store version, the backup archive and its digest

The computed text hashes are a present-day baseline for rows that record none; they do not prove
what the text was when it was extracted.

The run holds the canonical round lock for its whole duration and needs file authority. It refuses
to start while a round recovery, a store transaction or a prune quarantine is pending: settling
those can move files back under raw/. Tracked state is read through the store, never written.

Deleting is not reversible. A deleted original can only come back by a re-fetch
(build_corpus.py --force --fresh-extract), which the manifest sha256 checks for upstream drift.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import stat
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import backup_corpus
import build_corpus
import ops
import prune_corpus
import store
import store_authority

ROOT = Path(__file__).resolve().parents[1]
FIELDS = ("id", "status", "url", "sha256", "bytes", "raw_path", "text_path", "text_sha256")
LISTED = 1000              # rows listed per reason in the receipt (the counts are always complete)
STAGING_SUFFIX = ".incoming"   # build_corpus stages a held document's refresh under this name


class PurgeError(RuntimeError):
    """The purge cannot run safely; nothing was deleted."""


# --- backup coverage ------------------------------------------------------------------------------

class _HashingReader:
    """A read-only file object that hashes every byte read from it (the compressed archive)."""

    def __init__(self, raw):
        self.raw, self.digest, self.size = raw, hashlib.sha256(), 0

    def read(self, n=-1):
        data = self.raw.read(n)
        self.digest.update(data)
        self.size += len(data)
        return data

    def drain(self) -> None:
        while self.read(4 * 1024 * 1024):
            pass


def backup_inventory(directory: Path, *, log=print) -> dict:
    """Read one backup archive completely and return {"archive", "sha256", "text": {path:
    sha256 bytes}} for its text/ members. Raises PurgeError unless the directory is an archive of
    the current scope whose scope holds text/ and whose bytes match its SHA256SUMS. Reading the
    whole stream is a full restore of every text file into a hash, not a sample."""
    directory = Path(directory)
    try:
        scope = json.loads((directory / "SCOPE.json").read_text())
        recorded = (directory / "SHA256SUMS").read_text().split()[0]
    except (OSError, ValueError, IndexError) as exc:
        raise PurgeError(f"{directory} is not a readable backup archive: {exc}") from None
    if not isinstance(scope, dict) or scope.get("format") != backup_corpus.SCOPE_FORMAT \
            or scope.get("scope") != backup_corpus.SCOPE \
            or backup_corpus.TEXT_DIR not in (scope.get("text") or []):
        raise PurgeError(f"{directory} does not hold text/: its scope is "
                         f"{scope.get('scope') if isinstance(scope, dict) else scope!r} "
                         f"(format {scope.get('format') if isinstance(scope, dict) else None})")
    archive = directory / "corpus.tar.gz"
    text: dict[str, bytes] = {}
    prefix = backup_corpus.TEXT_DIR + "/"
    started = last = time.monotonic()
    with archive.open("rb") as raw:
        reader = _HashingReader(raw)
        with gzip.GzipFile(fileobj=reader, mode="rb") as plain, \
                tarfile.open(fileobj=plain, mode="r|") as tar:
            for member in tar:
                if not member.name.startswith(prefix):
                    continue
                if not member.isreg():
                    raise PurgeError(f"backup member {member.name} is not a regular file")
                digest = hashlib.sha256()
                stream = tar.extractfile(member)
                for chunk in iter(lambda: stream.read(1 << 20), b""):
                    digest.update(chunk)
                text[member.name] = digest.digest()
                if time.monotonic() - last >= 30:
                    log(f"  backup: {len(text):,} text members read "
                        f"({reader.size / 2**30:.1f} GiB of the archive)")
                    last = time.monotonic()
        reader.drain()   # the rest of the archive, so the digest covers every byte
        got = reader.digest.hexdigest()
    if got != recorded:
        raise PurgeError(f"{archive} does not match its SHA256SUMS; it is not a verified backup")
    log(f"backup {directory.name}: verified, {len(text):,} text files "
        f"({time.monotonic() - started:.0f} s)")
    return {"archive": str(directory), "sha256": got, "text": text}


# --- judging one raw file -------------------------------------------------------------------------

class _Judge:
    def __init__(self, root: Path, backup: dict | None):
        self.root = root
        self.raw_root = root / build_corpus.RAW.name
        self.backup = backup
        self.device = os.stat(self.raw_root).st_dev if self.raw_root.is_dir() else None
        self.real_raw = os.path.realpath(self.raw_root)
        self._parents: dict[str, bool] = {}

    def confined(self, path: Path) -> bool:
        """Whether `path`'s directory really is below raw/ (no link leads elsewhere)."""
        parent = str(path.parent)
        known = self._parents.get(parent)
        if known is None:
            real = os.path.realpath(parent)
            known = real == self.real_raw or real.startswith(self.real_raw + os.sep)
            self._parents[parent] = known
        return known

    def __call__(self, row: dict) -> dict:
        """The ledger line of one row whose raw path exists."""
        raw = self.root / row["raw_path"]
        info = os.lstat(raw)
        out = {"id": row["id"], "raw_path": row["raw_path"], "raw_bytes": info.st_size,
               "raw_allocated": info.st_blocks * 512, "raw_links": info.st_nlink,
               "sha256": row.get("sha256"), "text_path": row.get("text_path"),
               "text_sha256": None, "text_hash_recorded": bool(row.get("text_sha256")),
               "identity": [info.st_ino, info.st_size, info.st_mtime_ns]}

        def keep(reason: str) -> dict:
            out.update(outcome="keep", reason=reason)
            return out

        if not stat.S_ISREG(info.st_mode):
            return keep("raw path is not a regular file")
        if info.st_dev != self.device or not self.confined(raw):
            return keep("raw path leaves raw/ (a link or another filesystem)")
        if row.get("status") != "ok":
            return keep("row is not ok")
        text_rel = row.get("text_path")
        if not text_rel:
            return keep("no text claim (the raw file is the only payload)")
        # the loader's verifier, on one opened file: regular, header naming the row's url,
        # non-empty body, the recorded hash — and fsynced, so the verdict survives a power loss
        got, why = build_corpus.row_text_verdict(self.root, row, durable=True)
        out["text_sha256"] = got
        if why is not None:
            return keep(why)
        if self.backup is not None:
            held = self.backup["text"].get(text_rel)
            if held is None:
                return keep("text is not in the backup archive")
            if held.hex() != got:
                return keep("backup copy of the text differs")
        out.update(outcome="release", reason=None)
        return out


# --- the purge ------------------------------------------------------------------------------------

def pending_work(st, root: Path) -> list[str]:
    """Unsettled state whose settlement can move files back under raw/ (each as one sentence)."""
    out = []
    snap_root = root / "workspace" / ops.SNAPSHOTS.name   # ops.StateSnapshot.pending, per root
    snapshots = (sorted(p.name for p in snap_root.iterdir() if (p / "snapshot.json").exists())
                 if snap_root.exists() else [])
    if snapshots:
        out.append(f"round recovery pending for {', '.join(snapshots)} "
                   "(run_round.py --recover latest)")
    transactions = st.pending_transactions()
    if transactions:
        out.append(f"{len(transactions)} store transaction(s) pending")
    qroot = prune_corpus.quarantine_root(root)
    quarantines = sorted(p.name for p in qroot.iterdir() if p.is_dir()) if qroot.exists() else []
    if quarantines:
        out.append(f"prune quarantine pending: {', '.join(quarantines[:5])}")
    return out


class _Ledger:
    """The per-file record: an append-only JSON-lines journal. `sync()` makes every line written
    so far durable (the first one also the journal's directory entry); nothing is deleted before
    the lines that justify it are synced. `finish()` compresses the completed journal."""

    def __init__(self, path: Path):
        self.path = path                       # .../raw-purge-<stamp>.ledger.jsonl
        self._f = open(path, "xb")
        self._dir_synced = False

    def write(self, line: dict) -> None:
        self._f.write((json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n").encode())

    def sync(self) -> None:
        self._f.flush()
        os.fsync(self._f.fileno())
        if not self._dir_synced:
            build_corpus.fsync_dir(self.path.parent)
            self._dir_synced = True

    def close(self) -> None:
        if not self._f.closed:
            self.sync()
            self._f.close()

    def finish(self) -> Path:
        """Compress the completed journal (durably) and drop the plain file; returns the .gz."""
        self.close()
        packed = self.path.with_name(self.path.name + ".gz")
        with open(self.path, "rb") as src, open(packed, "xb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6) as gz:
                for chunk in iter(lambda: src.read(1 << 20), b""):
                    gz.write(chunk)
            raw.flush()
            os.fsync(raw.fileno())
        build_corpus.fsync_dir(packed.parent)
        self.path.unlink()
        self.path = packed
        return packed


def purge(root: Path, view, ledger: _Ledger, *, apply: bool, backup: dict | None = None,
          delete_unclaimed: bool = False, workers: int = 16, log=print) -> dict:
    """Judge every raw file under `root`/raw against the manifest rows of `view`, record each
    verdict in `ledger` and, with `apply`, delete what the policy releases. The caller holds the
    round lock. Returns the receipt's counts (see the module docstring)."""
    root = Path(root)
    raw_root = root / build_corpus.RAW.name
    out = {
        "apply": apply, "rows": 0, "ok_rows": 0, "raw_claims": 0, "already_released": 0,
        "unsafe_claims": 0, "judged": 0,
        "released": 0, "released_bytes": 0, "released_allocated_bytes": 0,
        "released_with_other_links": 0,
        "kept": 0, "kept_bytes": 0, "kept_reasons": {}, "kept_rows": {},
        "text_hash_verified": 0, "text_hash_baseline_only": 0,
        "changed_before_unlink": 0, "shared_raw_paths": 0,
        "unclaimed": 0, "unclaimed_bytes": 0, "unclaimed_kept": 0, "staging_deleted": 0,
        "unclaimed_deleted": 0, "unclaimed_listed": [], "directories_removed": 0,
        "raw_directory_removed": False,
    }

    def kept(line: dict) -> None:
        out["kept"] += 1
        out["kept_bytes"] += line["raw_bytes"]
        reason = line["reason"]
        out["kept_reasons"][reason] = out["kept_reasons"].get(reason, 0) + 1
        listed = out["kept_rows"].setdefault(reason, [])
        if len(listed) < LISTED:
            listed.append(line["id"])

    judge = _Judge(root, backup)
    owners: dict[str, int] = {}          # raw path -> rows claiming it
    refused: set[str] = set()            # raw paths some owner does not verify
    release: list[tuple] = []            # (raw path, identity, bytes, allocated, links)
    text_dirs: set[Path] = set()         # directories of the verified text files
    cursor = None
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        while True:
            page = view.scan(store.Table.MANIFEST, fields=FIELDS, cursor=cursor,
                             limit=store.MAX_PAGE)
            present = []
            for row in page.rows:
                out["rows"] += 1
                out["ok_rows"] += row.get("status") == "ok"
                rel = row.get("raw_path")
                if not rel:
                    continue
                if not build_corpus.is_spool_path(rel):
                    out["unsafe_claims"] += 1   # never deleted, never treated as a leftover
                    continue
                out["raw_claims"] += 1
                owners[rel] = owners.get(rel, 0) + 1
                try:
                    os.lstat(root / rel)
                except OSError:
                    out["already_released"] += 1
                    continue
                present.append(row)
            for line in pool.map(judge, present):
                out["judged"] += 1
                identity = line.pop("identity")
                ledger.write(line)
                if line["outcome"] == "keep":
                    refused.add(line["raw_path"])
                    kept(line)
                    continue
                out["text_hash_verified" if line["text_hash_recorded"]
                    else "text_hash_baseline_only"] += 1
                release.append((line["raw_path"], identity, line["raw_bytes"],
                                line["raw_allocated"], line["raw_links"]))
                text_dirs.add((root / line["text_path"]).parent)
            ledger.sync()
            if out["rows"] % 200_000 < len(page.rows):
                log(f"  {out['rows']:,} rows read | {len(release):,} raw originals verified "
                    f"for release | {out['kept']:,} kept")
            if page.next_cursor is None:
                break
            cursor = page.next_cursor

    out["shared_raw_paths"] = sum(1 for n in owners.values() if n > 1)
    # every verdict is in the journal and every verified text file was fsynced by its judge:
    # make the journal and the text files' directory entries durable before the first unlink
    ledger.sync()
    for directory in sorted(text_dirs):
        build_corpus.fsync_dir(directory)
    done = 0
    shared_done: set[str] = set()        # a path every one of whose owners verified: once
    for rel, identity, size, allocated, links in release:
        if rel in refused:   # a shared path one of whose owners does not verify
            line = {"id": None, "raw_path": rel, "raw_bytes": size, "outcome": "keep",
                    "reason": "another row that claims this raw path does not verify"}
            ledger.write(line)
            kept(line)
            continue
        if owners[rel] > 1:
            if rel in shared_done:
                continue
            shared_done.add(rel)
        if apply:
            try:
                now = os.lstat(root / rel)
            except FileNotFoundError:
                continue   # gone since it was judged: nothing left to delete
            if [now.st_ino, now.st_size, now.st_mtime_ns] != identity:
                out["changed_before_unlink"] += 1
                line = {"id": None, "raw_path": rel, "raw_bytes": size, "outcome": "keep",
                        "reason": "raw file changed after it was judged"}
                ledger.write(line)
                kept(line)
                continue
            os.unlink(root / rel)
        out["released"] += 1
        out["released_bytes"] += size
        out["released_allocated_bytes"] += allocated
        out["released_with_other_links"] += links > 1
        done += 1
        if apply and done % 100_000 == 0:
            ledger.write({"progress": "unlinked", "count": done})
            ledger.sync()
            log(f"  {done:,} raw originals deleted ({out['released_bytes'] / 1e9:,.1f} GB)")
    ledger.write({"progress": "unlinked" if apply else "dry-run", "count": done, "final": True})
    ledger.sync()

    if raw_root.is_dir():
        doomed: list[Path] = []
        for dirpath, _dirs, files in os.walk(raw_root):
            for name in files:
                path = Path(dirpath) / name
                rel = str(path.relative_to(root))
                if rel in owners:
                    continue
                info = os.lstat(path)
                out["unclaimed"] += 1
                out["unclaimed_bytes"] += info.st_size
                regular = stat.S_ISREG(info.st_mode) and info.st_dev == judge.device \
                    and judge.confined(path)
                staging = regular and name.endswith(STAGING_SUFFIX)
                line = {"id": None, "raw_path": rel, "raw_bytes": info.st_size}
                if staging:
                    line.update(outcome="release", reason="loader staging file")
                    out["staging_deleted"] += 1
                elif delete_unclaimed and regular:
                    # the operator's disposition of leftovers: identity recorded, then deleted
                    line.update(outcome="release", sha256=_sha256_file(path),
                                reason="no manifest row claims this file (--delete-unclaimed)")
                    out["unclaimed_deleted"] += 1
                else:
                    line.update(outcome="keep", reason="no manifest row claims this file")
                    out["unclaimed_kept"] += 1
                    if len(out["unclaimed_listed"]) < LISTED:
                        out["unclaimed_listed"].append(rel)
                ledger.write(line)
                if line["outcome"] == "release":
                    doomed.append(path)
        ledger.sync()   # their records are durable before any of them goes
        if apply:
            for path in doomed:
                path.unlink()
            for dirpath, _dirs, _files in os.walk(raw_root, topdown=False):
                try:
                    os.rmdir(dirpath)   # only an empty directory goes; raw/ itself last
                    out["directories_removed"] += Path(dirpath) != raw_root
                except OSError:
                    pass
            out["raw_directory_removed"] = not raw_root.exists()
    ledger.sync()
    return out


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _head(root: Path) -> str | None:
    try:
        return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def _say(*args) -> None:
    print(*args, flush=True)   # progress of a long run, also when stdout is a file


def _free(root: Path) -> int:
    info = os.statvfs(root)
    return info.f_bavail * info.f_frsize


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="delete (default: dry run, judge and record only)")
    ap.add_argument("--backup", type=Path, metavar="DIR",
                    help="a backup archive directory (backup_corpus.py) that must hold every "
                         "text file whose raw original is deleted")
    ap.add_argument("--without-backup", action="store_true",
                    help="with --apply: delete although no backup of text/ is checked")
    ap.add_argument("--delete-unclaimed", action="store_true",
                    help="with --apply: also delete files under raw/ that no manifest row "
                         "claims (leftovers of pruned or rolled-back documents); each one's "
                         "sha256 is recorded first")
    ap.add_argument("--workers", type=int, default=16, help="text verification threads")
    ap.add_argument("--lock-timeout", type=float, default=30,
                    help="seconds to wait for the round lock (default 30)")
    ap.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if args.backup and args.without_backup:
        ap.error("--backup and --without-backup exclude each other")
    if args.apply and not (args.backup or args.without_backup):
        ap.error("--apply needs --backup DIR (a verified archive that holds text/) or an "
                 "explicit --without-backup")

    started = time.time()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(started))
    suffix = "" if args.apply else "-dry-run"
    workspace = root / "workspace"
    try:
        st = store.open(root=root)
        with st.writer(timeout=args.lock_timeout) as writer, st.read(writer=writer) as view:
            # under the lock: authority can move while this process waits for it
            store_authority.require_file_mode(root, "purge_raw.py")
            pending = pending_work(st, root)
            if pending:
                raise PurgeError("; ".join(pending) + " — settle it first; nothing was deleted")
            version = getattr(view, "version", None)
            print(f"raw purge ({'APPLY' if args.apply else 'dry run'}) under the round lock, "
                  f"{args.workers} verification threads", flush=True)
            backup = backup_inventory(args.backup, log=_say) if args.backup else None
            workspace.mkdir(parents=True, exist_ok=True)
            ledger = _Ledger(workspace / f"raw-purge-{stamp}{suffix}.ledger.jsonl")
            free_before = _free(root)
            try:
                receipt = purge(root, view, ledger, apply=args.apply, backup=backup,
                                delete_unclaimed=args.delete_unclaimed, workers=args.workers,
                                log=_say)
            finally:
                ledger.close()   # a failed run leaves the plain journal, readable line by line
            ledger.finish()
            if args.apply:
                os.sync()
            free_after = _free(root)
    except (PurgeError, store.StoreError, RuntimeError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    receipt.update({
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "seconds": round(time.time() - started, 1), "head": _head(root),
        "store_version": version if isinstance(version, (str, int)) else None,
        "backup_archive": backup["archive"] if backup else None,
        "backup_sha256": backup["sha256"] if backup else None,
        "backup_text_files": len(backup["text"]) if backup else None,
        "free_bytes_before": free_before, "free_bytes_after": free_after,
        "ledger": str(ledger.path.relative_to(root)),
        "policy": "operator decision 2026-11-27: raw originals are not stored",
    })
    path = workspace / f"raw-purge-{stamp}{suffix}.json"
    ops.atomic_write_text(path, json.dumps(receipt, indent=2, sort_keys=True) + "\n")

    verb = "deleted" if args.apply else "would delete"
    print(f"rows: {receipt['rows']:,} ({receipt['ok_rows']:,} ok) | raw claims "
          f"{receipt['raw_claims']:,} | already released {receipt['already_released']:,}")
    print(f"{verb}: {receipt['released']:,} raw originals, "
          f"{receipt['released_bytes'] / 1e9:,.1f} GB "
          f"({receipt['text_hash_verified']:,} against a recorded text hash, "
          f"{receipt['text_hash_baseline_only']:,} with a baseline hash only)")
    if receipt["released_with_other_links"]:
        print(f"note: {receipt['released_with_other_links']:,} of them have other hard links; "
              "their space is not reclaimed")
    print(f"kept: {receipt['kept']:,} raw originals ({receipt['kept_bytes'] / 1e9:,.2f} GB)")
    for reason, n in sorted(receipt["kept_reasons"].items(), key=lambda kv: -kv[1]):
        print(f"  {n:,}  {reason}")
    print(f"unclaimed files under raw/: {receipt['unclaimed']:,} "
          f"({receipt['unclaimed_bytes'] / 1e9:,.2f} GB): {receipt['unclaimed_kept']:,} kept "
          f"and listed, {receipt['unclaimed_deleted']:,} leftovers and "
          f"{receipt['staging_deleted']:,} staging files {verb}")
    if receipt["raw_directory_removed"]:
        print("raw/ is empty and was removed (the loader recreates it for each download)")
    if receipt["unsafe_claims"]:
        print(f"note: {receipt['unsafe_claims']:,} raw claims are not paths under raw/; untouched")
    if args.apply:
        print(f"free space: {free_before / 1e9:,.1f} GB -> {free_after / 1e9:,.1f} GB")
    print(f"receipt: {path.relative_to(root)} | ledger: {receipt['ledger']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
