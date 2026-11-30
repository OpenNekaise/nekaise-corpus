# nekaise-corpus

An [OpenNekaise](https://github.com/OpenNekaise) corpus of multilingual architecture, engineering,
and construction knowledge for LLM training and evaluation. Sources include papers, technical
reports, books, patents, product literature, and software documentation.

This repository contains the source registry, provenance, and tools. Documents are downloaded
locally and retain their original licenses.

## Corpus

<!-- STATS:START -->
| | |
|---|---|
| **Training tokens** | **≈20.278B** (cleaned, training-ready) |
| **Documents** | **1,665,235** |
| **Extracted text** | ≈21.283B tokens (~85.132B chars) |
| **Raw originals** | not stored: deleted after extraction; the manifest keeps each sha256 |
| **Topics** | 12 |

**By topic:** equipment_systems 537,037 · construction 441,799 · building_energy 220,690 · structures_civil 177,312 · materials 116,762 · infrastructure 77,472 · architecture 51,295 · standards_protocols 12,998 · controls_bas 10,811 · urban 10,159 · simulation_modeling 8,479 · commissioning_fdd 421.

_The default training view, auto-generated from the manifest. Another **132,813** rows (collected and kept) stay outside it: policy-held or restricted licences. The bytes are not shipped; run the loader to fetch your own copy._
<!-- STATS:END -->

### Engine status (2026-11-28)

- **Growth is running.** The continuous dig (cron, one verified round after another) resumed on
  2026-11-27 after a capacity hold that lasted from 2026-11-02.
- **Raw originals are not stored.** Each download is deleted once its text is extracted, verified
  and recorded; the one-time purge freed 1.55 TB. `text/` is the only local copy of a document and
  is in the daily SSD backup.
- **Discovery:** 25 backends are active, every source type except patents. The two OSTI
  query families resumed on 2026-11-27 after an access outage that began on 2026-10-18.
- **New crawlers (2026-11-28):** proceedings and journals listed through Crossref (ISARC
  construction automation, ITcon, IGLC lean construction, IAFSS fire safety science); three more
  university repositories (TDX Catalonia, HafenCity University Hamburg, Lund student papers);
  Europe PMC open-access articles read from the publisher's XML, as a bounded pilot of 24
  articles per round. An article keeps a Creative Commons class only when its machine-readable
  licence states it; all others are collected as `unverified`.
- **No new patents** (operator decision 2026-09-24, made final 2026-11-27). The patent documents
  already collected stay; the patent backends are closed.

## Quick start

```bash
git clone --depth 1 https://github.com/OpenNekaise/nekaise-corpus.git
cd nekaise-corpus
```

Open the repository in Claude Code or Codex and say **“go”**, or run it yourself:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt pytest
python scripts/run_round.py --skip-discovery --commit
```

The runner fetches the registered sources, gates document quality, builds `corpus/`, and verifies
the result before committing provenance locally. Budget disk space for `text/` and `corpus/`;
raw originals are deleted once their text is extracted.

For a capacity investigation that must outlive a maintenance window, write its reason and release
conditions to `workspace/.capacity-hold` while holding the canonical round lock. New rounds then
exit 75 without starting work; recovery and resume remain available. The maintainer does not clear
this operator hold automatically. Remove it under the lock only after checking its release
conditions. Independently of the marker, new rounds require free space strictly above the larger
of 4% of filesystem capacity and 40 GB. `NEKAISE_MIN_FREE_GB` overrides the absolute floor;
it cannot lower the 4% floor. Set it higher when assessed round peak storage plus 40 GB and
explicit background/backup reserves require more headroom. These are preflight checks, not a
reservation against other writers. Keep the operator hold while peak needs or reserves remain
unknown; clearing 4% alone does not establish safe operating capacity. Health thresholds are unchanged.

Rounds record `disk_usage` summaries in `logs/run_history.jsonl` for each command/finder/gate
and the whole locked round (including snapshots, index warmup and rollback). The runner samples
the repository filesystem at scope boundaries and every 10 seconds, recording start/end/minimum
free bytes, maximum used bytes, and `peak_drop_bytes` (start free minus minimum free, floored at
zero). Summaries also survive ordinary failures; sample errors mark them incomplete. These are
observed filesystem peaks: other writers contribute, overlapping step peaks must not be summed,
and short spikes between samples can be missed. Separate payload mounts need separate assessment.
Hard kills can lose the unfinished scope's summary. Sampling neither releases a hold nor changes
the floor; a supervised round and explicit reserves are still required before sustained growth.

PostgreSQL restore drills also check their scratch filesystem before creating a recovery point
and again before extraction. Available space must exceed the uncompressed base estimate, replay
WAL estimate, and a safety floor of max(40 GB, 4% of that filesystem). A refusal is recorded as a
failed drill; existing backups remain available. Provision scratch capacity or set
`NEKAISE_PG_SCRATCH` to a sufficiently provisioned filesystem. This preflight does not reserve
space against other writers or establish a bound on recovery growth.

Health monitoring reports backup freshness separately from coverage of the extracted text:
an archive of scope `text-and-cleaned-views` holds `text/` (the only local copy of each document,
since raw originals are not stored), so `original_backup` is `ok` only for such an archive and a
warning for an older cleaned-views-only one. The daily PostgreSQL shadow
comparison writes `workspace/pg-shadow-verify.json`; health reports failures and receipts older
than 26 hours (critical after 50 hours). A passing receipt covers its recorded commit watermark,
not subsequent commits. Nested domain configurations participate in both replication and comparison.

## How it works

```text
Discover → Fetch → Quality gate → Clean → Verify → Commit
```

`registry/` records sources and discovery progress; `manifest/` records URLs, licenses, hashes,
and processing results. Local files move through three stages:

| Directory | Contents |
|---|---|
| `raw/` | Download spool: each original is deleted once its text is extracted and recorded |
| `text/` | Verbatim extraction with provenance (the only local copy of a document) |
| `corpus/` | Training text from eligible manifest entries |

All three are git-ignored. Raw originals are not stored (operator decision 2026-11-27): the
manifest keeps each one's `sha256` and size, and `python scripts/purge_raw.py` (dry run by
default) removes originals left from an earlier policy or an interrupted run. Cleaning reuses
the selected ruleset; a fresh checkout defaults to pass-through. Policy-excluded sources stay out
of `corpus/`.

To discover more sources and run another verified round:

```bash
python scripts/run_round.py --commit
```

For scheduling, recovery, and curation, see [AGENTS.md](AGENTS.md).

## Contribute

Add sources to [`registry/curated.yaml`](registry/curated.yaml), improve a discovery backend,
or help with quality checks. Prefer public-domain and clearly licensed material. Pull requests
are welcome.

## License

Code, registry, and manifest: [MIT](LICENSE). Referenced documents retain their own terms;
`open` means available to fetch, not unrestricted reuse. Document bytes are never published here.

## Domain collections on external SSD

The isolated physical-modeling, building-energy and controls collections now use a UUID-checked external SSD with a second-device backup. The resumable collection command is `.venv/bin/python scripts/domain_acquire.py --repositories 6 --websites 6`. See [domain operation and coverage](docs/DOMAIN-COLLECTIONS.md#ssd-operation-2026-11-07) for paths, classified cleaned views, discovery limits and failure receipts.
