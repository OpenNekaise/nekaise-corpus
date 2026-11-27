---
name: load-corpus
description: Download / refresh the corpus on this machine from the registry (registry/*.yaml) via build_corpus.py, then verify it (failures, text quality, hashes). Use when asked to load, fetch, build, or refresh the corpus, or after adding sources to the registry.
---

# Skill: load-corpus

Assemble (or refresh) the corpus on this machine from the curated registry. You (the agent) drive
the download and **verify** it; fetch/extract/dedup lives in `scripts/build_corpus.py`; cleaning is a separate stage.
This repo ships the RECIPE (registry + loader), never the copyrighted bytes — each user fetches
their own copy.

For a routine complete refresh, prefer `python scripts/run_round.py --skip-discovery --commit`:
it owns the lock, rollback, quality gate, cleaning and all checks. The individual stages below are
for targeted diagnosis; hold the canonical round lock across any manual mutation sequence.

## To load / refresh the corpus

1. **Run the loader** (needs network; run outside any sandbox):
   ```
   python scripts/build_corpus.py
   ```
   It reads the registry (`registry/*.yaml`) plus `registry/eligibility.json`, downloads any missing
   eligible source into `raw/<source>/`, extracts plain text into `text/<id>.md`, dedups by sha256,
   and writes the sharded manifest (`manifest/*.jsonl`). Idempotent — re-running only fetches what
   is missing. `--force` re-fetches everything; `--only <topic>` limits scope.

   **Raw originals are not stored** (operator decision 2026-11-27). `raw/` is a download spool:
   the loader deletes each raw file once its text is verified and its manifest row is committed.
   A document is "held" when its `text/<id>.md` is there; only a document with no extracted text
   keeps its raw file. Do not copy or keep `raw/`. To re-extract with a better extractor, re-fetch:
   `--force --fresh-extract`. Leftover raw files (an old machine, an interrupted run):
   `python scripts/purge_raw.py` (dry run first).

   `text/` is the **verbatim** extraction and must stay that way — never clean or edit it in place.
   The cleaned copy is a separate stage ([`clean-corpus`](../clean-corpus/SKILL.md), step 3 below).

2. **Verify** (your job, not the script's):
   - Read the printed summary: how many `ok` vs `failed`, by topic.
   - Investigate every failure. A 404 = a moved/dead URL → fix it in the registry. A DNS error may
     be the environment (some hosts are blocked in sandboxes). Report failures, do not hide them.
   - Spot-check quality: open a few `text/*.md` and confirm they are real content, not error pages or
     near-empty stubs. Flag thin extractions (a few hundred chars) for a better source or re-extract.
   - Optionally re-hash the held text against the manifest (`python scripts/build_corpus.py
     --verify` re-hashes every `text/` file against its `text_sha256`, and any raw file still
     held against its `sha256`; it exits 1 on a mismatch).

3. **Build `corpus/`** — the cleaned, training-ready stage:
   ```
   python scripts/clean_corpus.py && python scripts/clean_corpus.py --check
   ```
   Writes `corpus/<id>.md` from each eligible manifest row's `text/` file and records `corpus_path` /
   `corpus_chars`. Policy-restricted provenance remains in registry/manifest and text/, while its
   derived corpus copy is kept outside the training directory. Incremental; `--check` must pass.

   **Do not change the cleaning ruleset here.** An argument-less refresh reuses the ruleset recorded
   in `corpus/.ruleset`; the maintained corpus currently uses
   `toc_leaders,patent_id_soup,patent_furniture,site_chrome,ocr_debris,code_annotations`. A fresh
   checkout with no stamp defaults to faithful pass-through. The
   [`clean-corpus`](../clean-corpus/SKILL.md) skill is the full playbook: measuring rules, proposing
   changes, and the traps (numeric tables are content; never write a letters-per-character rule).

4. **Summarize** what was fetched (doc count, MB, topics) and any license caveats.

## To grow the corpus

Add entries to `registry/curated.yaml` (`id` / `title` / `url` / `source` / `license` / `topic` / `format`),
then re-run. Record each source's exact licence: it classifies the bytes (default `corpus/` view vs
`collection/<class>/`), it does not decide whether they are collected (AGENTS.md, collect-all
directive). Follow AGENTS.md for manufacturer literature (locally ingestible as `open` under the
operator policy); paywalled standards and other sources without public bytes stay
`proprietary-internal` pointers.

## License discipline (important)

`raw/`, `text/` and `corpus/` are git-ignored and must NEVER be committed — they hold copyrighted
content under mixed licenses. Neither is `collection/` (the classified views). This repo publishes
only the registry, the loader, the cleaner, and the provenance manifest. Every collected document
is classified by its `license` (`registry.use_class`); only the default `corpus/` view carries the
project's training-use policy, and each source's licence still governs any use that leaves this
machine.
