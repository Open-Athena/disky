import { beforeAll, describe, expect, it } from 'vitest'
import type { Env } from './auth'
import { loadLedger } from './ledger'
import { foldLatest } from './ownerBands'
import type { ClassScope, OwnerScope } from './scope'
import { sqliteD1, withLedger } from './testD1'
import { fixtureR2, readJson } from './testStore'
import { rollupOnly } from './testVmd'
import { seriesPoints, subtreeBody, type VmAnswer, type VmNode, type VmOwners, type VmSeries } from './vmAdapter'
import { effectiveBands, type VmRegion, viewRegions, vmOwnerScope } from './vmRegions'
import { buildDiff, buildView, readRootAgg, type ViewNode } from './view'
import { vmDiffBody } from './vmServe'

// VM mode's owner scopes and breakdowns (specs/vm-mode.md §2.1, §7.2): on the interval-store fixtures `g2` (multi-owner
// directories) and `g11` (owners × storage classes, `fixtures/iv/gen.py`), each with a ledger of assignments (`LEDGER`:
// a newer ancestor repainting an older assignment, a newer one inside an older, releases, an object), `fixtures/vm-owners/
// answers.json` holds `vmd`'s answers (written by `bench/full-scan/tests/owners.rs`, which holds them to the store's rows):
// plain views, each lens and owner pool with the regions the Worker's fold gives the view (`vmRegions.ts`; checked here
// against what `vmd` was asked), class scopes, a pool with one; diffs under each lens and pool; and `g11`'s class-scoped
// series. Through the adapter, every node both draw is the index reader's (`buildView`): bytes, objects, `owners`,
// `class_bytes`; a diff's totals and rows its (`buildDiff`); and the series' points its (`readRootAgg`). Where they
// differ the index reader estimates and `vmd` doesn't, or the fixtures hold a quirk of their own, each difference is
// classified and counted below.

/** `[w, h, minArea]` by share: each canvas's cell an exact power of 2 of the view. */
const CANVAS: Record<number, [number, number, number]> = { 2: [8, 8, 16], 8: [64, 64, 16] }

/** The cases' ledgers (`owners.rs` `bands` is their fold). `g2`: `bk/m` (alice, 1) repainted by `bk` (bob, 2), `bk/nest`
 *  released (3), `bk/flat/f00016` an object (carol, 4), `bk/s` newer than `bk` (alice, 5), `bk/m/split` newer than both
 *  (carol, 6), `bk/w/d0003` released (7). `g11`: `bk/a` (bob, 1) with `bk/a/x` released (2), `bk/c` (erin, 3), `bk/m/r`
 *  an object (carol, 4), `zz` (alice, 5) over an older `zz/d` (bob, 4), `zz/g` released (6), `bk/b/k` (dave, 8). */
const LEDGER: Record<string, [number, string, string | null, number, 'object'?][]> = {
  g2: [[1, 'gs://bk/m/', 'alice', 1], [2, 'gs://bk/', 'bob', 2], [3, 'gs://bk/nest/', null, 3], [4, 'gs://bk/flat/f00016', 'carol', 4, 'object'], [5, 'gs://bk/s/', 'alice', 5], [6, 'gs://bk/m/split/', 'carol', 6], [7, 'gs://bk/w/d0003/', null, 7]],
  g11: [[1, 'gs://bk/a/', 'bob', 1], [2, 'gs://bk/a/x/', null, 2], [3, 'gs://bk/c/', 'erin', 3], [4, 'gs://bk/m/r', 'carol', 4, 'object'], [5, 'gs://zz/', 'alice', 5], [6, 'gs://zz/g/', null, 6], [7, 'gs://zz/d/', 'bob', 4], [8, 'gs://bk/b/k/', 'dave', 8]],
}

const sql = (rows: (typeof LEDGER)[string]) => rows.map(([id, prefix, owner, ts, kind]) => {
  const o = owner == null ? 'NULL' : `'${owner}'`
  const k = kind ? `'${kind}'` : 'NULL'
  return `INSERT INTO actions (id, actor, ts, scan, pattern, set_owner, owner, kind) VALUES (${id}, 'ops', ${ts}, 's', '${prefix}', 1, ${o}, ${k});
    INSERT INTO owner_prefixes (action_id, prefix, owner, ts, kind) VALUES (${id}, '${prefix}', ${o}, ${ts}, ${k});`
}).join('\n')

type Case = { gen: string; scan: string; path: string; scope: string; owners: VmOwners | null; classes: number[] | null; regions: VmRegion[]; answer: Pick<VmAnswer, 'cell' | 'total' | 'nodes' | 'tree'> }
type SeriesCase = { gen: string; path: string; classes: number[]; answer: Pick<VmSeries, 'scans' | 'bytes' | 'objects' | 'cl_objects' | 'live'> }
type DiffCase = { gen: string; from: string; to: string; path: string; scope: string; owners: VmOwners; regions: VmRegion[]; answer: Pick<VmAnswer, 'cell' | 'total' | 'nodes' | 'tree'> }

const envs = new Map<string, Env>()
const env = (gen: string) => envs.get(gen)!
/** `g2`'s second scan (the per-scan fixture `v2-lens`). */
const G2_S2 = '2026-09-30T0008'
const twins = new Map<string, Promise<Set<string>>>()
const twinsOf = (gen: string, date: string) => {
  const k = `${gen}/${date}`
  if (!twins.has(k)) twins.set(k, rollupOnly(env(gen), date))
  return twins.get(k)!
}

beforeAll(async () => {
  ;(globalThis as unknown as { caches: unknown }).caches = { default: { match: async () => undefined, put: async () => {} } }
  for (const gen of ['g2', 'g11']) {
    const { db, raw } = await sqliteD1()
    withLedger(raw)
    raw.exec(sql(LEDGER[gen]))
    envs.set(gen, { DB: db, ROOT_LABEL: 'all buckets', PATH_STORE: 'intervals', INTERVAL_STORE_GEN: gen, INDEX_R2: fixtureR2('iv') } as Env)
  }
})

/** A case's scope as the index reader takes it. */
function scopeOf(c: Pick<Case, 'scope'>): { lens?: { key: string }; owner?: OwnerScope; classes?: ClassScope } {
  const [who, cl] = c.scope.split('+')
  const out: { lens?: { key: string }; owner?: OwnerScope; classes?: ClassScope } = {}
  const letters: Record<string, '1' | '2' | '3' | '4'> = { s: '1', n: '2', c: '3', a: '4' }
  for (const part of [who, cl].filter(Boolean)) {
    if (part.startsWith('lens:')) out.lens = { key: part.slice(5) }
    else if (part === 'owned' || part === 'unowned') out.owner = part
    else if (part.startsWith('not:')) out.owner = { not: part.slice(4).split(',') }
    else if (part.startsWith('cl:')) out.classes = new Set([...part.slice(3)].map(x => letters[x]))
  }
  return out
}

/** A drawn node's fields: `[path, bytes, objects, owners (largest first, then by name), class_bytes]`. */
type Drawn = [string, number, number, [string, number][], Record<string, number>]

const ownersOf = (n: ViewNode | VmNode) => [...(n.owners ?? [])].sort((x, y) => y[1] - x[1] || (x[0] < y[0] ? -1 : 1))

/** A tree's drawn nodes by path (the folder's first) and each `(other)` by its parent's path. */
function drawn(t: ViewNode, path: string): { nodes: Map<string, Drawn>; others: Map<string, Drawn> } {
  const nodes = new Map<string, Drawn>([[path, [path, t.bytes, t.objects, ownersOf(t), t.class_bytes ?? {}]]])
  const others = new Map<string, Drawn>()
  const walk = (n: ViewNode, p: string) => {
    for (const c of n.children ?? []) {
      if (c.name === '(other)' && c.folded !== undefined) {
        others.set(p, [p, c.bytes, c.objects, ownersOf(c), c.class_bytes ?? {}])
        continue
      }
      const q = p ? `${p}/${c.name}` : c.name
      nodes.set(q, [q, c.bytes, c.objects, ownersOf(c), c.class_bytes ?? {}])
      walk(c, q)
    }
  }
  walk(t, path)
  return { nodes, others }
}

const full = (c: Case): VmAnswer => ({
  v: 1, tenant: 't1', pins: { gen: c.gen, manifest: '' }, scan: c.scan, path: c.path, ...c.answer,
  timing: { pass_ms: 0, merge_ms: 0, total_ms: 0, rows: 0, dirs: 0, shards: 1 },
})

describe('the ledger as owner regions', () => {
  it('folds newest-wins bands, releases and objects, and cuts a view\'s to its folder', async () => {
    const bands = effectiveBands(foldLatest((await loadLedger(env('g11'))).ownerRows).values())
    expect(bands).toEqual([
      { prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }, { prefix: 'bk/b/k', owner: 'dave' }, { prefix: 'bk/c', owner: 'erin' },
      { prefix: 'bk/m/r', owner: 'carol' }, { prefix: 'zz', owner: 'alice' }, { prefix: 'zz/d', owner: 'alice' }, { prefix: 'zz/g', owner: null },
    ])
    expect(['', 'bk', 'bk/a', 'bk/a/x', 'bk/a/x/g1', 'zz', 'zz/d', 'nonesuch'].map(p => [p, viewRegions(bands, p)])).toEqual([
      ['', [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }, { prefix: 'bk/b/k', owner: 'dave' }, { prefix: 'bk/c', owner: 'erin' }, { prefix: 'bk/m/r', owner: 'carol' }, { prefix: 'zz', owner: 'alice' }, { prefix: 'zz/g', owner: null }]],
      ['bk', [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }, { prefix: 'bk/b/k', owner: 'dave' }, { prefix: 'bk/c', owner: 'erin' }, { prefix: 'bk/m/r', owner: 'carol' }]],
      ['bk/a', [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }]],
      // Under a release and nothing else: the rows' own slices, no region at all.
      ['bk/a/x', []],
      ['bk/a/x/g1', []],
      ['zz', [{ prefix: 'zz', owner: 'alice' }, { prefix: 'zz/g', owner: null }]],
      ['zz/d', [{ prefix: 'zz/d', owner: 'alice' }]],
      ['nonesuch', []],
    ])
    // A newer deeper assignment wins over an older ancestor; a newer ancestor over an older deeper one; ties by action.
    const row = (prefix: string, owner: string | null, ts: number, action_id: number) => ({ prefix, owner, ts, action_id })
    expect(effectiveBands([row('gs://b/', 'x', 5, 1), row('gs://b/c/', 'y', 6, 2), row('gs://b/d/', 'z', 4, 3), row('gs://b/e/', 'w', 5, 4)])).toEqual([
      { prefix: 'b', owner: 'x' }, { prefix: 'b/c', owner: 'y' }, { prefix: 'b/d', owner: 'x' }, { prefix: 'b/e', owner: 'w' },
    ])
  })

  it('scopes a request: a lens or a pool with the regions, a deployment without a ledger with none', async () => {
    expect(await vmOwnerScope(env('g11'), { path: 'bk/a', lens: 'bob' })).toEqual({ owners: { in: ['bob'] }, regions: [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }] })
    expect(await vmOwnerScope(env('g11'), { path: 'zz', owner: { not: ['alice'] } })).toEqual({ owners: { not_in: ['', 'alice'] }, regions: [{ prefix: 'zz', owner: 'alice' }, { prefix: 'zz/g', owner: null }] })
    expect(await vmOwnerScope(env('g11'), { path: 'bk/a/x', owner: 'unowned' })).toEqual({ owners: { in: [''] } })
    expect(await vmOwnerScope(env('g11'), { path: '' })).toBeUndefined()
    // No ledger tables (cw's D1): the scan's attribution alone.
    const { db } = await sqliteD1()
    expect(await vmOwnerScope({ DB: db } as Env, { path: '', owner: 'owned' })).toEqual({ owners: { not_in: [''] } })
    // `by=` under a lens: only that assigner's assignments (`user_emails` maps its address to the id); a pool ignores it.
    const { db: db2, raw } = await sqliteD1()
    withLedger(raw)
    raw.exec(`${sql([[1, 'gs://bk/a/', 'bob', 1]])}
      INSERT INTO actions (id, actor, ts, scan, pattern, set_owner, owner) VALUES (2, 'ann@x', 2, 's', 'gs://bk/c/', 1, 'bob');
      INSERT INTO owner_prefixes (action_id, prefix, owner, ts) VALUES (2, 'gs://bk/c/', 'bob', 2);
      CREATE TABLE IF NOT EXISTS user_emails (email TEXT PRIMARY KEY, user TEXT NOT NULL);
      INSERT INTO user_emails (email, user) VALUES ('ann@x', 'ann');`)
    const e2 = { DB: db2 } as Env
    expect(await vmOwnerScope(e2, { path: 'bk', lens: 'bob', by: 'ann' })).toEqual({ owners: { in: ['bob'] }, regions: [{ prefix: 'bk/c', owner: 'bob' }] })
    expect(await vmOwnerScope(e2, { path: 'bk', owner: 'owned', by: 'ann' })).toEqual({ owners: { not_in: [''] }, regions: [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/c', owner: 'bob' }] })
  })
})

describe('owner scopes and breakdowns through VM mode are the index reader\'s', () => {
  it('vmd\'s answers (`fixtures/vm-owners/answers.json`): the regions the Worker sends, and every node both draw', async () => {
    const { cases } = await readJson<{ cases: Case[] }>('vm-owners/answers.json')
    const counts = { cases: 0, nodes: 0, others: 0, owners: 0, classBytes: 0, regions: 0, equal: 0 }
    const why: Record<string, number> = {}
    const unexplained: string[] = []
    for (const c of cases) {
      const sc = scopeOf(c)
      // What `vmd` was asked is what the Worker sends for the view.
      const scope = await vmOwnerScope(env(c.gen), { path: c.path, lens: sc.lens?.key, owner: sc.owner })
      expect([c.gen, c.path, c.scope, scope?.owners ?? null, scope?.regions ?? []]).toEqual([c.gen, c.path, c.scope, c.owners, c.regions])
      counts.regions += c.regions.length
      const [w, h, minArea] = CANVAS[c.answer.cell.share_log2!]!
      const body = subtreeBody(full(c), { date: c.scan, w, h, minArea, atten: 2, rootLabel: 'all buckets' })
      const idx = await buildView(env(c.gen), { date: c.scan, path: c.path, w, h, minArea, atten: 2, ...sc })
      const [got, want] = [drawn(body.tree, c.path), drawn(idx.tree, c.path)]
      const twin = await twinsOf(c.gen, c.scan)
      const tag = `${c.gen} ${c.scan} ${c.path || '/'} ${c.scope} 2^-${c.answer.cell.share_log2}`
      // Why the index reader's node `p` differs (`a`: vmd's, `b`: its), each a rule of the index reader's own:
      const classify = (p: string, a: Drawn | undefined, b: Drawn | undefined): string => {
        // An object at a directory's own path that the store keeps in that directory's row alone (`g2`'s `bk/m/twin`,
        // `testVmd.ts` `rollupOnly`): vmd, summing object versions, doesn't see it.
        if (twin.has(p)) return 'twin'
        // `g2`'s second scan (`v2-lens`): its `bk` row names no owner over objects that do, so the index reader's
        // folder and `bk` have none, and a lens, reading that user's rows, draws `bk/nest` with no `bk` above it.
        if (c.gen === 'g2' && c.scan === G2_S2 && (p === '' || p === 'bk' || p.startsWith('bk/nest') || p.startsWith('nest'))) return 'unsliced'
        const same = (i: number) => !!a && !!b && JSON.stringify(a[i]) === JSON.stringify(b[i])
        if (c.regions.length) {
          // Under a lens or a pool where the ledger moves bytes the index reader keeps the scan's attribution, scaled to
          // the node's bytes (`poolAgg`, `lensAgg`: owners and classes in proportion, fractional); vmd names the owner
          // each file is under by the ledger and sums its own classes. The sums agree.
          if (same(1) && same(2)) return 'ledger-mix'
          // With a class scope too, the index reader folds the bands' unscoped totals (`ownerAssignments`) into the
          // class-scoped sums (so its total, and the share every node is drawn against, is larger); vmd scopes every
          // file, and groups a node's slices by the owner the ledger names, so its class-scoped objects (each slice's
          // scaled and rounded) are grouped so too.
          if (c.classes) return 'ledger-classes'
          // A lens's unread ancestor of an assigned region: the index reader values it by the bands under it alone (a
          // lower bound: `lensAgg`, `mine` unread); vmd counts the user's own files there too.
          if (sc.lens && a && b && a[1] > b[1] && a[2] >= b[2]) return 'lens-unread'
        }
        return 'unexplained'
      }
      const differs = (kind: string, p: string, a: Drawn | undefined, b: Drawn | undefined) => {
        const k = classify(p, a, b)
        why[`${kind}:${k}`] = (why[`${kind}:${k}`] ?? 0) + 1
        if (k === 'unexplained') unexplained.push(`${tag} ${kind} ${p}: ${JSON.stringify(a)} vs ${JSON.stringify(b)}`)
      }
      counts.cases++
      for (const [p, g] of got.nodes) {
        const x = want.nodes.get(p)
        if (!x) { differs('vm-only', p, g, undefined); continue }
        counts.nodes++
        counts.owners += g[3].length
        counts.classBytes += Object.keys(g[4]).length
        if (JSON.stringify(g) === JSON.stringify(x)) counts.equal++
        else differs('node', p, g, x)
      }
      for (const [p, x] of want.nodes) if (!got.nodes.has(p)) differs('idx-only', p, undefined, x)
      for (const [p, g] of got.others) {
        const x = want.others.get(p)
        if (!x) continue
        counts.others++
        if (JSON.stringify(g.slice(1)) !== JSON.stringify(x.slice(1))) differs('other', p, g, x)
      }
    }
    expect(unexplained).toEqual([])
    // 314 views (846 regions asked), 1,727 nodes both draw (2,488 owners and 1,475 classes listed), 1,147 of them equal
    // field for field, and 39 `(other)`s both draw. Every other one classified: under the ledger, 455 nodes and 10
    // `(other)`s whose owners or classes the index reader scales and vmd sums (their bytes and objects equal), 42 nodes
    // and 3 `(other)`s with a class scope (and 4 nodes only vmd draws, under its smaller total), 3 lens values the index reader bounds; and the
    // fixtures' 76 twins and 38 unsliced.
    expect({ counts, why }).toEqual({
      counts: { cases: 314, nodes: 1727, others: 39, owners: 2488, classBytes: 1475, regions: 846, equal: 1147 },
      why: {
        'node:ledger-mix': 455, 'other:ledger-mix': 10, 'node:ledger-classes': 42, 'other:ledger-classes': 3, 'vm-only:ledger-classes': 4,
        'node:lens-unread': 3, 'node:twin': 64, 'other:twin': 12, 'node:unsliced': 16, 'vm-only:unsliced': 12, 'idx-only:unsliced': 10,
      },
    })
  }, 300_000)

  it('a diff under a lens or a pool: the regions the Worker sends, its totals and every row both list', async () => {
    const { diffs } = await readJson<{ diffs: DiffCase[] }>('vm-owners/answers.json')
    const [w, h, minArea] = CANVAS[8]
    let rows = 0
    const why: Record<string, number> = {}
    const unexplained: string[] = []
    for (const c of diffs) {
      const sc = scopeOf(c)
      const scope = await vmOwnerScope(env(c.gen), { path: c.path, lens: sc.lens?.key, owner: sc.owner })
      expect([c.gen, c.path, c.scope, scope?.owners, scope?.regions ?? []]).toEqual([c.gen, c.path, c.scope, c.owners, c.regions])
      const a: VmAnswer = { v: 1, tenant: 't1', pins: { gen: c.gen, manifest: '' }, from: c.from, to: c.to, path: c.path, ...c.answer, timing: { pass_ms: 0, merge_ms: 0, total_ms: 0, rows: 0, dirs: 0, shards: 1 } }
      const vm = await vmDiffBody(a, { from: c.from, to: c.to, path: c.path, top: 10_000, summary: false })
      const idx = await buildDiff(env(c.gen), { from: c.from, to: c.to, path: c.path, w, h, minArea, atten: 2, top: 10_000, ...sc })
      const twin = new Set([...await twinsOf(c.gen, c.from), ...await twinsOf(c.gen, c.to)])
      const tag = `${c.gen} ${c.from}→${c.to} ${c.path || '/'} ${c.scope}`
      const side = (r: { bytes_before: number; bytes_after: number; objects_before: number; objects_after: number }) => [r.bytes_before, r.bytes_after, r.objects_before, r.objects_after]
      // The folder's totals, then each row both list (by path; `(other)`s are each side's own rest).
      const at = (p: string) => (c.path ? (p ? `${c.path}/${p}` : c.path) : p)
      const theirs = new Map(idx.rows.filter(r => !r.path.endsWith('(other)')).map(r => [r.path, r]))
      const pairs: [string, number[], number[]][] = [['', side(vm), side(idx)]]
      for (const r of vm.rows) {
        const x = theirs.get(r.path)
        if (x && !r.path.endsWith('(other)')) pairs.push([r.path, side(r), side(x)])
      }
      for (const [p, g, x] of pairs) {
        rows++
        if (JSON.stringify(g) === JSON.stringify(x)) continue
        // `g2`'s `bk/m/twin` (an object kept only in its directory's row), as in the views; and `g2`'s second scan, whose
        // `bk` row names no owner over objects that do (a lens reads no row for it, a pool reads it as unowned).
        const k = twin.has(at(p)) ? 'twin' : c.gen === 'g2' && (c.from === G2_S2 || c.to === G2_S2) && (at(p) === '' || at(p) === 'bk') ? 'unsliced' : 'unexplained'
        why[k] = (why[k] ?? 0) + 1
        if (k === 'unexplained') unexplained.push(`${tag} ${p || '/'}: ${JSON.stringify(g)} vs ${JSON.stringify(x)}`)
      }
    }
    expect(unexplained).toEqual([])
    // 48 diffs (each pair of consecutive scans, the root and `bk`, every lens and pool): 205 totals and rows both list,
    // all equal but `g2`'s twin's 24.
    expect([diffs.length, rows, why]).toEqual([48, 205, { twin: 24 }])
  }, 300_000)

  it('a class-scoped series\' points are the index reader\'s', async () => {
    const { series } = await readJson<{ series: SeriesCase[] }>('vm-owners/answers.json')
    let points = 0
    for (const s of series) {
      const a = { v: 1, tenant: 't1', pins: { gen: s.gen, manifest: '' }, path: s.path, ...s.answer, timing: { pass_ms: 0, total_ms: 0, rows: 0, shards: 1 } } as VmSeries
      const got = seriesPoints(a, false).points
      const classes = new Set(s.classes.map(String)) as ClassScope
      const want = []
      for (const date of s.answer.scans) {
        const p = await readRootAgg(env(s.gen), { date, path: s.path, classes })
        if (p) want.push({ date, b: p.b, o: p.o })
      }
      expect([s.path, s.classes, got]).toEqual([s.path, s.classes, want])
      points += got.length
    }
    expect([series.length, points]).toEqual([32, 72])
  }, 120_000)
})
