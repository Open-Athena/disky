# cw: age history as change intervals (a parity gap)

Status: cw-meta appends to its age store after every scan and the dev stack reads it (production doesn't yet); the primary's first build started 2026-12-11 (step 3 below). Opened 2026-12-09, when Ryan asked why cw has no age store (#117). `specs/deployment-cs3-harmonization.md` has listed cw's age history as not landed since 2026-11-12, with no reason for the primary. For cw-meta it says the profile skips interval and age history "by design; the site reads meta per scan": that fits the interval store, but the age store stands alone, and gcs-meta, hf-meta and r2-meta run it. Nothing below blocks either.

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

## What it costs (measured 2026-12-09, `job/cw-age-submit.sh bench`, n2-highmem-8)

| run | wall | peak RSS | store after |
|---|---|---|---|
| build over 1 scan | 117 s | 11 GB | 454 MB |
| build over 10 | 586 s | 23 GB | 809 MB |
| append 1, 8 threads / 40 GB | 132 s | 13 GB | 942 MB |
| append 1, 4 threads / 16 GB (the `post` task's size) | 153 s | 12 GB | 942 MB |

Every scan was compared cell for cell. The bench read its inputs from local disk, so a scan adds the fetch and the mirror of the store.

- **Append:** ~3–4 min in `post`, after the map and the digest. To check on the first real run.
- **First build:** one pass over all pending scans, whose memory doubles from 1 scan to 10, so not 390 at once: a base over ~20, then `-t` chunks (~2 min a scan, ~13 h, ~$7) in its own job, restartable between chunks.
- **Size:** unknown for the full history. The bench's scans include floor flips (below), which is most of its growth. Measure after the first chunks.

**The floor flipped.** The pyramids keep folders over 2^(round(log2 total) − 24) bytes. cw's total sits at 2^50.5 (1,448 TiB), so the floor moved between 64 and 128 MiB 14 times from 11-24 to 12-09, each time closing or reopening ~2.8M cells. Fixed at 64 MiB (`options.index.age_floor`) from the next image on; the scans already written keep their flips.

## Order

1. **cw-meta.** It saves almost nothing (0.02 GB); it's the rehearsal. Add `age-store` to `job/profiles/cw-meta.yml` (`skip` has no bearing on it) with `execute: false`, and the meta store's `AGE_STORE_PREFIX` in `[env.preview]` only. Compare `/api/age-pyramid?store=meta` on dev and prod at the oldest, a middle and the newest scan, then prod.
2. **Primary, measured.** Done (above), and `2026-12-11T1301` is the first scan on the fixed floor, so the store's newest state is the one later scans append to.
3. **Primary, on dev.** The full build in its own job (`job/cw-age-submit.sh build`: 392 scans, 20 at a time, to `history/primary-age` on R2, its real size checked after the first few chunks), then `AGE_STORE_PREFIX` on the dev stack. Same answers as prod at the root and several drilled paths, and an old-versus-new cold latency table, since the Map's age chart reads this.
4. **Prod reads it**, with the per-scan files still written and kept.
5. **Retire the per-scan files**: `execute: true`, newest 2 kept. It deletes ~138 GB over both copies, so it needs Ryan's go with the exact list first.
