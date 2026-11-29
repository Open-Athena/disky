# hf deletion: staged deletes on the Hub, dispatched by an admin

**Status:** proposed 2026-11-27 (Ryan: "a hf deletion executor is worth building … It should not try to execute automatically"). Go on the plan (Ryan, 2026-11-28): phase 1 (staging, dev first), then phase 2 (the executor, against a test namespace), then phase 0 (the store's object versions). Phase 1 built, on the dev stack; phase 0 done (2026-11-29); phase 2 built (review source, run summary) and its live test passing against the test namespace (2026-11-29).

Order of work: 1 → 2 → 0 → 3 → 4. Phase 1 is config plus a shared refusal rule; phase 2 is built and tested against a namespace of our own before anything touches the org; phase 0 is a store migration whose pointer move is proposed separately (a store change: dev first, benchmarked).

## Goal

Free space in the `open-athena` org the same way other deployments do: people stage what they want gone on `/staged`, an admin reviews and dispatches a job, and the job deletes exactly what was reviewed. Nothing runs automatically. A quota alert or runway mark is a reason for people to stage things, never a trigger.

disky doesn't decide what to keep. Choosing checkpoints (every Nth step, the newest K) is the owners' call. They can stage by hand or script it with a personal agent token against the staging API, as on other deployments.

## Undo

The Hub has no restore. A deleted bucket file, a purged LFS object or a squashed history is gone. That's fine: undo is off or unsupported on every deployment now, and deletion doesn't depend on it.

No new abstraction is needed. Run records already carry an undo state that the shared UI reads (`softDelete.ts`: `runHasNoUndo`, `runNoUndoText`). An hf run records no retention and shows "no undo" like any run without soft delete. I'm not adding a `NopUndoExecutor`, because there is no `UndoExecutor` interface to implement: undo is a separate GCS-only route (`sweep_exec.undo_run`) gated by what the run recorded. The dispatch dialog states the run is irreversible.

## What a staged path means

hf's listing (`find/bulk_hf.py`) puts the org's storage under four kinds of path. Each maps to one Hub operation:

| staged path | operation | frees billed bytes? | precondition |
|---|---|---|---|
| `buckets/<b>/<path>` | `POST /api/buckets/<ns>/<b>/batch`, `deleteFile` lines (≤1000 per call) | yes, immediately | the file's `xetHash` now (`paths-info`) equals the reviewed one; checked just before the call (the batch has no per-file precondition, so this leaves a small race window, as R2's per-key path does) |
| `{models,datasets,spaces}/<repo>/<file>` (the current tree) | a commit of `deletedFile` ops with `parentCommit = H`, then purging each file's LFS oid that no kept ref still references (`POST …/lfs-files/batch`, `rewriteHistory: true`) | only through the purge: a deletion commit alone frees nothing | each staged file's oid at `H` equals the reviewed one; if the commit is refused because the head moved, re-read `H` and re-check every staged file (delete-preconditions.md §4) |
| `<repo>/@history/<ref>/<filename>[/<oid>]` (old LFS versions) | purge those oids (`lfs-files/batch`, `rewriteHistory: true`) | yes; the Hub says quota reflects it within ~36 h | each oid is a content hash, so it either exists or doesn't; it's kept if any file at the head of a kept ref references it |
| `<repo>/@history/<ref>/` whole, `<ref>` ≠ the default branch | the purge above, then `DELETE …/branch/<ref>` | yes (the purge) | as above; a ref with files at its head that aren't staged isn't deleted |
| `<repo>/@history/@unlisted`, a whole repo, the default branch | refused | | |

Mochi's ~58 checkpoint branches (62 TB under `models/Marin-Mochi-535B-A23B/@history`) are the fourth row: staging `@history/step-N/` purges that checkpoint's objects and removes the branch.

A purge can hit other refs, because LFS storage is deduplicated by content. So the reference check reads the tree at the head of every ref the run keeps: every ref of the repo except the ones being deleted. Any oid found there is kept and reported as `kept_referenced` with the ref that holds it. It is never deleted.

Deleting a whole repo (`DELETE /api/repos/delete`) is out of scope until someone asks for it.

## Phases

### 0. Each file's hash through the listing and the interval store

The executor checks a file against the hash it was reviewed at, so staging has to record that hash.
- `bulk_hf.py` writes the `version` column: each object's content id, the LFS oid, else `xetHash`, else the git blob oid. Done on cloud (change metrics, #100, 2026-11-27); it reaches hf's interval store only once a generation carries `version`.
- hf's interval store adopts the string `object_version` (`interval-store migrate-object-version` into a new generation). Historical rows stay NULL. Verify the new generation, then move `CURRENT`, dev first.
- A row with no `version` can't be deleted. The executor refuses the manifest, as cw's does, and the stager re-stages after a fresh scan.

As done (2026-11-29, Ryan's go): `migrate-object-version -g 2026-10-18hf.c004 -O 2026-10-18hf.c004v` on R2 (116 scans through
`2026-11-29T0904`); its answers equal the source's at every scan and depth; `CURRENT` moved at 11:52 UTC. Rehearsed first on a
local mirror with the next scan appended: the diff, churn and answers didn't move; that first scan opens a versioned interval for
every live object (467,691 rows vs 315; a 66 MB run once), which nothing reading sizes counts as change (hf has no level index;
`nominal` counts runs). Every version from the next scan on carries the listing's content id. Rollback: `current -s
2026-10-18hf.c004` until `store-gc` collects it (3 days).

### 1. Staging on hf

The parity gap: hf has no `STAGING`, `/staged`, staged-plan Slack thread or `staged-card` step. Turn them on as cw has them: `STAGING = "1"`, `SLACK_STAGED_CHANNEL` = #hf-usage, and the `staged-card` step in `job/profiles/hf.yml`. Dev first, then prod.

The staging UI marks the refused paths from the table above as not stageable on this store.

As built (2026-11-28):
- `[cloud]` `STAGE_REFUSE` (`site/functions/_lib/stageRefuse.ts`): a deployment's JSON list of `{re, why}` over bucket-relative keys (a folder ends in `/`). `POST /api/plans/stage` stages no match and returns it in `refused` with its reason, beside `gone`; the children table shows "not stageable" (the reason in its tooltip) instead of the trash, and the row doesn't select; the map's folder stage is withheld. The build reads the same var, so the page and the API agree.
- `[cloud]` A build's `STAGING = "1"` sets the primary store's `staging` (`withStaging` in `src/stores.ts`), so the dev stack stages while prod's `hf.tsx` keeps `staging: false`.
- `[hf]` `[env.preview.vars]`: `STAGING`, `SLACK_STAGED_CHANNEL` = #hf-usage, `STAGE_REFUSE` refusing: `models/`, `datasets/`, `spaces/`, `buckets/` whole; a whole repo; a repo's whole `@history/`; `@history/@unlisted`; `@history/main/` as a ref (the default branch; repos whose default isn't `main` are the executor's to refuse, from the repo's info). Dev's D1 is prod's, so a plan staged on dev is the one open plan.
- Not yet: prod (`[vars]`, `hf.tsx`), the `staged-card` step (prod only, `STAGED_CARD_GRANT`).

### Test namespace

The executor is built and its real runs rehearsed against Ryan's own Hugging Face user namespace (his OA account; Ryan, 2026-11-28), never the org, until phase 4:
- A fine-grained token with write on his user's repos only and no org permissions (Ryan mints it; `HF_TEST_TOKEN` in the worktree's `.envrc`). Before any use, `whoami-v2` must list that user as the token's only entity, values never printed.
- As minted (2026-11-29): `disky-sweep-test`, one permission, `repo.contribute.write` ("Create repos and read/write/manage repos created by this token"): it can't read or write any repo it didn't create, and it covers the Storage Buckets it creates too. `check-token` passes (scoped to the user alone, no global permissions).
- The live test (`test_hf_sweep_live.py`, 2026-11-29): a repo (main + `step-1` / `step-2`, a shared LFS object, an old version) and a bucket, `hf-sweep run` dry then `-x` on a site-shaped `plan.json`. Both summaries are as expected, the dry run wrote nothing, and after the real run main's tree is `.gitattributes`, `b.bin`, `keep.bin`, `step-2` is gone, `a.bin`'s object stays (held by `step-1`), `d.bin`'s is purged, the bucket keeps `y.bin` only. Fixtures deleted after; nothing left behind. Not exercised: a stale `parentCommit` (the Open question below).
- The executor takes its namespace as an argument and refuses any path outside it.
- Fixtures there: a bucket with a few files; a model repo with two branches sharing one LFS file and a second LFS file only one branch holds; old LFS versions on `main`.
- No hf.rbw.sh demo for this: the tests need the namespace, not a deployment. At most a scratch scan of it (`hf-scratch.yml`'s shape over `hf://<user>`) to drive list → stage → plan → execute end to end.

### 2. The executor: `dt-cloud hf-sweep` (hf branch)

This code is hf's own (branches carry exactly their code), beside `bulk_hf.py`.
- **Input:** the run dir's `plan.json` (the site's `snapshotPlan`: `bucket` = the namespace, bucket-relative `sweep` / `objects`, `as_of`), each item reviewed from the interval store at the scan it was staged against, else the dispatch's (`sweep_source.review_source`): reviewed paths, sizes and `version`s.
- **Order:** bucket deletes, then current-tree commits per repo, then purges per repo (reference check first), then branch deletes.
- **Dry run by default:** it runs every check and the reference check, and writes the decision log (`deleted` | `skipped_overwritten` | `skipped_gone` | `kept_referenced` | `delete_failed`) and the bytes it expects to free. It writes nothing to the Hub.
- **`-x`:** the real run.
- **Failures:** a failed call is `delete_failed` and the CLI exits nonzero. Nothing is retried with a fresh hash.
- **Records:** hf's D1 is on the plan-first (cw) lineage (`deletion_runs.manifest`), so the site records the run, as cw's: dispatch inserts the row, the job writes its summary to the run dir, `runReflect` reflects it. No retention (no undo). (`sweep_exec.record_run_start` / `record_run` write gcs's lineage and aren't used.)
- **Token:** a fine-grained Hub token scoped to the namespace alone (`check_token`, before anything is read). `hf-usage-hf-lfs-token` doesn't qualify: it's fine-grained but scoped to `open-athena` and a user namespace (checked 2026-11-29, `hf-sweep check-token`), so the executor gets its own, `hf-usage-hf-sweep-token`: write on `open-athena`'s repos and Storage Buckets, nothing else. Minting it is Ryan's (phase 3).

As built (2026-11-29): `dt-cloud hf-sweep run -n NS -d SCAN [-I STORE] [-x] RUN_DIR` (`hf_sweep_cli.py`):
- Reads `RUN_DIR/plan.json` (`load_plan`: the shared `sweep.load_plan`; a plan whose `bucket` isn't the namespace refuses). Each review scan's items go through `review_source` into `RUN_DIR/review/<scan>.parquet` (`-I`, `$SWEEP_INTERVAL_STORE`: hf's is `r2://oa-hf-usage-index`). `-r PARQUET` reads a given review instead (the test namespace has no store).
- Writes `RUN_DIR/decisions.json` (every decision, commit and branch) and `RUN_DIR/<deleted|would-delete>-summary.json`, `runReflect`'s `RunSummary`: `deleted_bytes` is what the run expects to free, `soft_delete_days` 0, plus `kept_referenced` and `refused` counts. Bands are per plan item; an item with any object kept, refused or failed, or whose branch stayed, has no band, so it stays staged (`unstageDeleted`).
- The token check runs before anything is read.
- Checked against hf's store (read-only, one repo, 3 s): rows as of `2026-11-29T0904`, `version` NULL until the next scan opens versioned intervals.

### 3. Dispatch

`/staged`'s "Delete for real…" dispatches the executor as a Batch job (`SWEEP_IMAGE` = the `:hf` digest, `SiteDispatcher` `sweeps`), as on gcs/cw. This needs:
- `infra/gcp` + `infra/cf` applies, Ryan's go;
- `SWEEP_DISPATCH = "0"` on the dev stack, as today.
- The plan-first site code is cw's by name: run dirs under `sweep/cw/runs/`, job ids `cw-sweep-<mode>-`, band prefixes `s3://`. hf's executor (`EXECUTOR = "hf-sweep"`, its own `planDispatch`-shaped module) names its own: `sweep/hf/runs/`, `hf-sweep-<mode>-`, `hf://`; `runReflect` takes them as parameters. The task script: `dt-cloud hf-sweep run -n open-athena -d "$SWEEP_DATE" [-x] "$RUN"` with the R2 read env and `HF_SWEEP_TOKEN` from Secret Manager.

The dispatch dialog says what each kind of path will do (the table above) and that none of it can be undone.

### 4. First real run

1. Ryan's go.
2. A canary on objects we own: a scratch bucket file, and a throwaway repo with two branches sharing one LFS file (the reference check must keep it).
3. Then the first staged plan someone actually wants.

Quota reflects a purge within ~36 h, so the run record shows "expected to free"; the next scans' `usedStorage` confirms it.

## Open

- The status code the commit endpoint returns when `parentCommit` is stale (409 or 412: not documented). Find it on the canary repo.
- Whether deleting a branch alone frees anything (not documented). The design doesn't rely on it.
- A scripted-staging example (agent token → staging API) for checkpoint owners, in the docs.
