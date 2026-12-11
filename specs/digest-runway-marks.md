# Digest quota marks by runway, as admin-page knobs

Status: design agreed with Ryan 2026-11-03 (phases 1–3); phase 2's emoji upload pending. Affects the `cw` digest template (`cloud/src/dt_cloud/digest_cw.py`, the daily replies), the site's OP renderer (`site/src/digest/pools.ts`, `cw.ts`, `codec.ts`) and `/admin/slack` (`site/src/SlackPage.tsx`).

## 1. Problem

Each pool's mark is set by fill alone (`_mark`: 🔴 at `mark_pct`, 🟠 within 10 points, 🟡 within 40, 🟢 below), and the clauses sort fullest first. A pool held flat near its quota on purpose (archival, fully used) reads as urgent; a pool at 60% filling several TiB a day reads as calm. What matters is how soon a pool runs out.

## 2. Runway (phase 1)

For each quota group (a bucket, or a zone's buckets summed), at a scan:

- `rate_p`: net change per day since each earlier scan `p`, from the latest scan at or before `t − 7d` on (the template holds 30 days back: `Month.pre + lead + rows`; the site's `CwRows` the same). A `p` under a day back (whole hours, `_span`'s rounding: a scan that drifted a minute still reads `1d`) counts only once the pool has grown by at least a quarter of what's free at `t` since it (`RUNWAY_SHORT_SHARE`): one checkpoint's write over 6 hours isn't a trend; a quarter of the headroom is. Such a span can only show a runway under 4 days, so it speaks only when time is short. Until 2026-12-02 the look-backs were fixed at 1, 3 and 7 days, which hid a burst under a day old: e04a added 13.1 Ti in the 12 h to 12/2 00:04Z (29.3 Ti free, ≈1.1 d at that pace) while the alert read `+9.6 Ti/d over 1d, ≈3d` (Ryan, 2026-12-02; a backtest over 10/15–12/2: 25 alert episodes vs 22, vs 41 with no share rule).
- A `p` a day or more back that reads a fill (the pool holds more now than at `p`) counts only while the pool's recent rate is at least 1% of `rate_p`. The recent rate is the larger of two: since the latest scan at least a day back, and since the latest scan (#122, replacing #114's bar of 1/100,000 of the quota a day or a scan). One that reads none (flat, or draining) always counts, so a draining pool's arrow still points down. Without the rule, an old burst holds the rate, and the alert, until it ages out of the 7 days: up to ~5 days after a pool stops writing.
  - **Why not a share of the quota:** a trickle over that bar let the old burst back at its full rate (hf's private pool: 80 TB on 12-05, then 9.3 GB by 12-09, read "≈1d to full"), and a small pool's slow climb under it read flat (w04a).
  - **Between bursts** (Ryan, 2026-12-11): when this rule drops a look-back, the pool's writes of the last 14 days say whether it stopped. A write is a scan that added at least half of what the biggest one did. With two or more, and a quiet no longer than 1.5 times the longest gap between them (or a day, if longer), the end of each write a day or more back counts as a look-back: the fill since an earlier burst, over the time since it. One burst is no pattern, and a pool that misses its own next write has stopped. Scored on every cw and hf pool from 10-29 to 12-05 as a 3.5-day warning, it is 2 points more precise than the 1% rule alone at equal recall; averages with a 1 to 4 day half-life are 6 to 11 points worse, since one big jump takes days to decay. Not fixed: bursts 4 or more days apart, and a jump followed by steady growth above 1% of its pace, which still reads the jump for up to 7 days.
  - **Replayed on every cw and hf pool from 11-01 to 12-09** (`tmp/runway-replay.py`): against no rule, three cw episodes go to no alert (e01a after its 0 → 66.4 Ti jump on 11-10 alerts for one day, not seven; 08a on 11-07 12Z, after a −40 Ti cleanup; rno2a on 11-04, after an −8 Ti drop). Against #114's bar, no cw alert changes.
- **Each rule is a config knob** (Ryan, 2026-12-09: each deployment can configure them), the quota digest's `runway` block (`digest.RunwayRules`; absent keys keep their defaults): `reach_days` (7), `short_days` (1), `short_share` (0.25), `trend_share` (0.01; `null` turns that rule, and so the next, off), `repeat_days` (14; `null` turns the between-bursts rule off), `repeat_share` (0.5), `repeat_quiet` (1.5). `cfg_json` carries the ones that differ, so the site's OP and replies (`digest/pools.ts` `runwayRules`) follow the same rules.
- `growth` = max over the counted `p` (the fastest recent fill: a pool flat for the month that jumped yesterday still shows), with the span it was measured over (`12h`, `3d`, `1d6h`). A tie names the longest span. A longer span at the same runway is the stronger signal: the pool has already grown by `free × span ÷ runway` over it.
- `runway` = free ÷ growth, in days; ∞ when growth ≤ 0 or unknown; 0 when over quota.
- Mark: 🔴 runway < 3 d or over quota; 🟠 runway < 14 d or fill ≥ 95%; 🟡 runway < 30 d; 🟢 otherwise.
- Text: a clause whose runway is under 60 d gains `, +4.1 Ti/d over 3d, ≈8d to full`: the rate, the span it was measured over, the runway (commas: ` · ` separates the pools). Ryan, 2026-11-17: the spans differ by pool and by day, so the text names the one behind each rate.
- **Order stays fixed** (config order, as before the circles): a reply series reads by position; the marks draw the eye.

Knobs: Python `quota_marks: runway` (beside `warning`, `circles`); the site's OP params `q=r` (beside `q=o` off, `q=c` circles). The quota alert keeps `alert_pct` as its threshold.

**The quota alert** (`digest_cw.alert_body`; Ryan, 2026-11-17): each pool at or over `alert_pct` with its runway text as above, under whatever `quota_marks` the replies use (e.g. `**Quota alert**: [02a](…): 96.5% of 1P (31.6 Ti free), +12.9 Ti/d over 1d, ≈2d to full · _as of 11/17 12:02Z_`). A pool not filling within 60 days, or already over, has none; its clause says so. The trailing "(≥ 90% of a quota; removed once every quota is back under)" is gone. A posted alert is edited in place when its text changes (`digest.converge_slack`).

## 3. Hue sweep (phase 2, built)

Runway → one of 8 custom workspace emoji, `:runway-1:` (red, least runway) … `:runway-8:` (deep green), uploaded 2026-11-03 (circles: `#e01e1e #ec4e0c #f27c00 #f2a900 #ddc800 #9cc41a #4fae34 #1e8e4a`, hand-picked; `tmp/emoji/gen.py`). A bot can't upload emoji (`admin.emoji.add` is Enterprise Grid only): they were added at slack.com/customize/emoji in Chrome.

- Step N = 1 + the number of cut points (days to full) the runway reaches, `RUNWAY_HUE_D = (1.8, 3, 6, 10, 19, 33, 60)` (log-spaced, 60^(k/7)): over quota or under 1.8 d → 1; not filling or ≥ 60 d → 8.
- A pool ≥ 95% full is never calmer than step 3 (`RUNWAY_HUE_FULL_N`), as `runway` holds it at 🟠.
- The names are a plain 1–8 scale and carry no thresholds, so the cut points can move without re-uploading.
- Order and rate text as `runway`. Knobs: `quota_marks: runway-hue` (`digest_cw._runway_hue`); the OP's params `q=h` (`pools.ts` `runwayHue`); the admin page's quota select.

**Per-pool shapes (built; emoji not uploaded):** color is the runway, shape names the pool, so a reply series reads by shape as well as position. An optional per-bucket `shape` in the digest config: `circle` (default), `square`, `diamond`, `triangle`, `star`. A non-circle pool's mark is `:runway-<shape>-N:`, a circle's stays `:runway-N:`; steps and colors are unchanged, and `runway` / `circles` ignore shapes.

- A zone is one pool with one mark: its buckets must state the same shape, as they do its quota (`digest._check_zones` raises otherwise), so no rule about which member wins can differ between the replies' order (scan meta) and the OP's (config).
- `cfg_json` sends `shape` only when it isn't the circle: a config without shapes sends exactly what it did, and bundles written before it read as circles.
- The admin page draws each by `.hue.<shape>` (`slack.scss`), the triangle, diamond and star scaled past their box so their area is near the circle's.
- cw assigns 02a circle, the 08a zone square, 06a diamond, 04a triangle, the rno2a zone star (`job/digest.yml`), with `quota_marks` still `runway`. Flipping it needs the 32 `:runway-<shape>-N:` emoji uploaded first: Slack shows an unknown name as text.

**Seeing a config or renderer change before posting:** `dt-cloud digest -W/--preview-only <key>` (a lowercase slug, so never a channel id) writes only the month's bundle under `digest/preview/<key>/…`, listed in `/admin/slack`'s thread selector: no Slack client, no plot hosted, no converge state; `op_ts` is null and the page says "never posted" and hides Live settings and Re-apply (whose form it would seed with the try-out's params). Its OP is rendered by `site_url`'s `/api/digest-op`, so a renderer not yet in prod needs `-u <dev host>`: `job/cw-digest-local -m 2026-11 -W shapes-preview -q runway-hue -p qh,pp -u https://dev.cw.oa.dev`. The bundle has no plot URL, so its Live column draws no plot; a candidate column does.

## 4. Admin page knobs and push (phase 3)

`/admin/slack` already previews the OP under any params (`codec.ts`). It gains:

- **Live params**: the deployment's chosen params (OP and replies) stored where both the job and the site read them, so a toggle sticks and the next cron converges to it instead of reverting to `job/digest.yml` (`params` there becomes the default).
- **Replies preview**: the replies under the chosen params (today only Python renders them; the site gets a TS port, as it did for the OP).
- **Push**: for a chosen month, edit its OP (the site renders it and holds the bot token: `chat.update`) and its replies (a Batch job, `dt-cloud digest -m M -E`, or the site directly once replies render in TS), all of them or one day's reply. Admin-only, with a confirm showing what changes.
- **Selectors (built):** the push re-applies exactly what's chosen, never a whole-thread sweep. `dt-cloud digest -o/--op` (the OP, its plot re-rendered), `-d/--reply DAY` (repeatable) and `-y/--replies A..B` (an inclusive UTC-day range) edit only those already-posted messages to their current rendering: no new replies, no provisional reply, no alert, no plot unless `-o`; `-n` lists each message's ts and new body (`digest.apply_slack`). From a laptop: `job/cw-digest-local` (the CLI with cw's config, this checkout's code and its secrets from Secret Manager), e.g. `job/cw-digest-local -m 2026-11 -y 2026-11-01..2026-11-02 -c <channel> -n`.

**Built (phase 3; D1 recipe `site/migrations/digest-settings.sql` pending Ryan's apply):**

- **Live settings:** D1 `digest_settings` (one row per template: `params`, `quota_marks`, who/when; each change logged in `admin_edits`). `GET /api/digest-settings?template=cw` (viewer: the job's grant), `PUT` (admin). The job reads it before rendering (`digest.live_settings` → `with_settings`), over `job/digest.yml`'s values; no row, no token or an unreachable site keep the file's. CLI: `-L/--file-settings` ignores the live row; `-p/--params` and `-q/--quota-marks` override both for one run (a DM try-out).
- **Re-apply:** `POST /api/digest-reapply {month, channel?, target, dry_run, params?, quota_marks?}` (admin) submits a Batch job on the scan image running `dt-cloud digest -T cw -C job/digest.yml` with the selectors (`target`: `op` → `-o`, a day or `A..B` → `-y`, `thread` → a full converge), `-n` for a preview, `-p`/`-q` for candidate settings; output at `gs://<data>/digest/reapply/<job>.txt`, runs in D1 `digest_reapply`. `channel` defaults to `DIGEST_CHANNEL`; any channel id (a DM) is allowed.
- **Admin page:** `/admin/slack` gains a "Live settings" panel (params, optionally from a candidate column; reply marks; save with a second click) and a "Re-apply" panel (channel, the OP / a day range / the whole thread, under the form's settings or the live ones; preview, then apply with a second click; recent runs with their status and output). `:runway-N:` marks draw as their circle colors.
- **Replies preview:** still Python-only: a re-apply's dry run shows the replies' new bodies.

## 5. Phases

1. Runway marks + fixed order + rate text, Python and TS together, golden tests on both sides; cw flips to `runway`; re-edit November (`-E`).
2. Hue emoji (generate + upload), `runway-hue` (built; cw stays on `runway` until Ryan picks from a preview).
3. Admin knobs: live params, push (built; replies preview via the re-apply dry run).
