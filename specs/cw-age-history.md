# cw: age history as change intervals (a parity gap)

Status: gap, not started (2026-12-09; Ryan asked why cw has no age store, #117). `specs/deployment-cs3-harmonization.md` has listed cw's age history as not landed since 2026-11-12, with no reason for the primary. For cw-meta it says the profile skips interval and age history "by design; the site reads meta per scan": that fits the interval store, but the age store stands alone, and gcs-meta, hf-meta and r2-meta run it. Nothing below blocks either.

## What the others do

The `age-store` step (`specs/done/age-store.md`) keeps each scan's eight age histograms as change intervals over exact cells, on R2, and the site reads them there (`AGE_STORE_PREFIX`). hf, r2, both their meta stores and gcs-meta run it. cw, cw-meta and gcs's primary don't. gcs's primary writes no histograms at all, so its gap is larger (`specs/gcs-age-nonlive-rollout.md` phase 3, on `gcs`). cw already writes them, for every scan.

## What cw pays today

Every scan writes all eight histograms in full to GCS, and `publish-r2` copies them to R2. `retire` drops a scan's sorts but keeps these files, so they accumulate.

| | cw primary (`cw-l2`) | cw-meta (`meta-l2`) |
|---|---|---|
| scans kept | 390 (2026-08-19 on) | 77 (2026-09-30 on) |
| GCS, all scans | 69.2 GB | 0.02 GB |
| newest scan | 149 MB, 14.7M cells | 0.5 MB |
| a month earlier (11-10) | 8.4M cells | |

Measured 2026-12-09 from the GCS listing and the parquet footers. R2 holds the same files; /meta shows 75 GB for all of its `cw-l2`, so ~69 GB there too, not measured by file. At 6-hourly scans that is ~0.3 GB a scan over both copies, ~1.2 GB a day, and rising with the cell count.

Very little of it changes. Cells new or changed from one scan to the next, all eight tiers:

| step | cells written | share |
|---|---|---|
| 12-07 06Z → 12Z | 58,477 | 0.4% |
| 11-21 19Z → 11-22 00Z (a median step by object count) | 80,829 | 0.6% |
| 11-14 18Z → 11-15 00Z (the second-largest step since 11-01) | 257,471 | 2.7% |

## What it would cost (estimates, not measured)

- **Size:** about 15M open cells plus ~0.1M versions a scan over 390 scans: ~50M rows, so low single-digit GB on R2, against ~138 GB now. Later scans add megabytes.
- **First build:** the step exports and compares every covered scan before it publishes. Over 390 scans that is ~6.8 billion input cells (69 GB at ~10 bytes a cell): hours, so its own Batch job, never a scan's `post` task. Building only the newest scans first, or thinning the oldest, is the way to shorten it.
- **Each append:** 14.7M cells to read, append and verify, ~54× hf's ~270K. Minutes, at a `threads` / `mem` well above the 2 / 2 GB defaults (`options.age-store`). To be measured before it joins the scan.

## Order

1. **cw-meta.** It saves almost nothing (0.02 GB); it's the rehearsal. Add `age-store` to `job/profiles/cw-meta.yml` (`skip` has no bearing on it) with `execute: false`, and the meta store's `AGE_STORE_PREFIX` in `[env.preview]` only. Compare `/api/age-pyramid?store=meta` on dev and prod at the oldest, a middle and the newest scan, then prod.
2. **Primary, measured on scratch.** One Batch job over ~10 recent scans, writing to the scratch bucket: rows, bytes, wall time, peak memory and disk, for the build and for one append. Go only if an append fits the `post` task without lengthening the scan by more than a few minutes.
3. **Primary, on dev.** The full build in its own job to a new prefix on R2, then `AGE_STORE_PREFIX` on the dev stack. Same answers as prod at the root and several drilled paths, and an old-versus-new cold latency table, since the Map's age chart reads this.
4. **Prod reads it**, with the per-scan files still written and kept.
5. **Retire the per-scan files**: `execute: true`, newest 2 kept. It deletes ~138 GB over both copies, so it needs Ryan's go with the exact list first.
