// hf.oa.dev's store: the Hugging Face org `open-athena` (its Storage Buckets and model, dataset and space repos) as
// one bucket, listed daily by the scan's `list` step (`disk-tree bulk-list hf://open-athena`).
import type { ExternalLink, Store } from '../stores'

/** The org's storage allowances, as declared values: no Hub API serves them (the billing page renders them for a
 *  signed-in admin; a token sees the logged-out page). Source: the org's billing page
 *  (huggingface.co/organizations/open-athena/settings/billing), read 2026-12-11: public storage 97.3 TB used of
 *  283 TB (incl. a 245 TB contract add-on, until 2027-09-07), private 80.8 TB of 526 TB (incl. a 500 TB contract
 *  add-on, 2026-12-10 to 2027-12-10, in place of HF's 100 TB grant). The page no longer states an egress allowance.
 *  Update them here and in `job/digest.yml` when the contract changes. Bytes are decimal (TB = 10¹²), as the page shows. */
export const HF_ALLOWANCES = {
  publicStorage: 283e12,
  privateStorage: 526e12,
} as const

const HUB = 'https://huggingface.co'
const REPO_KINDS = new Set(['models', 'datasets', 'spaces'])
const enc = (segs: string[]) => segs.map(encodeURIComponent).join('/')

/** A path's page on the Hub, by the listing's layout (`find/bulk_hf.py`): `<org>/buckets/<b>/…` →
 *  `/buckets/<org>/<b>/tree/…` (files and folders alike); `<org>/{models,datasets,spaces}/<repo>/…` → the repo's
 *  `tree/main/…` (folder) or `blob/main/…` (file), a model repo without the kind prefix; a repo's `@history/<branch>/…`
 *  (versions its tree no longer references, by the branch they were pushed to) → that branch's `tree/…` / `blob/…`
 *  (an `/<oid>` leaf dropped: the file's page), and the rest of `@history` (its root, `@unlisted`, `@no-ref`, `refs/…`)
 *  → the repo's commits; the org and a kind's folder → the org's listing tab. A branch whose name has a `/` links
 *  wrong (its first segment taken as the branch). */
export function hubLink(segs: string[], dir: boolean): ExternalLink | undefined {
  const [org, kind, name, ...rest] = segs
  if (!org) return undefined
  const label = 'on Hugging Face'
  if (!kind) return { href: `${HUB}/${enc([org])}`, label }
  if (kind !== 'buckets' && !REPO_KINDS.has(kind)) return undefined
  if (!name) return { href: `${HUB}/${enc([org, kind])}`, label }
  if (kind === 'buckets') return { href: `${HUB}/${enc(['buckets', org, name])}${rest.length ? `/tree/${enc(rest)}` : ''}`, label }
  const repo = `${HUB}/${enc(kind === 'models' ? [org, name] : [kind, org, name])}`
  if (!rest.length) return { href: repo, label }
  if (rest[0] === '@history') {
    const [, ref, ...file] = rest
    if (!ref || ref.startsWith('@') || ref === 'refs') return { href: `${repo}/commits/main`, label }
    if (!dir && file.length > 1 && /^[0-9a-f]{64}$/.test(file[file.length - 1])) file.pop()
    return { href: `${repo}/${dir || !file.length ? 'tree' : 'blob'}/${enc([ref, ...file])}`, label }
  }
  return { href: `${repo}/${dir ? 'tree' : 'blob'}/main/${enc(rest)}`, label }
}

const TB = (b: number) => `${+(b / 1e12).toFixed(1)} TB`

const store: Store = {
  key: 'hf',
  label: 'Hugging Face',
  title: 'Open Athena Hugging Face usage',
  desc: 'Storage usage of the open-athena Hugging Face org — its Storage Buckets and model, dataset and space repos — treemap and diffs over time.',
  about: (
    <>
      <p>
        Every file in the <code>open-athena</code> org on Hugging Face, listed daily (08:00 UTC) and summed by directory:
        {' '}<code>buckets/&lt;bucket&gt;/…</code> for Storage Buckets, <code>models/</code>, <code>datasets/</code> and <code>spaces/</code> for repos.
        A repo’s sizes add up to what Hugging Face bills it (<code>usedStorage</code>): each stored LFS / Xet object once,
        with older versions the current tree no longer references under <code>@history/&lt;branch&gt;/…</code>,
        by the branch each was pushed to (a repo that keeps a branch per checkpoint shows one folder per checkpoint),
        and anything still unaccounted for in one <code>@history/@unlisted</code> row.
        Plain git files (READMEs, small JSON) are listed at their size but aren’t billed.
      </p>
      <p>
        The org’s allowances (billing page, as of 2026-12-11): public storage {TB(HF_ALLOWANCES.publicStorage)} (245 TB
        of it until 2027-09-07), private storage {TB(HF_ALLOWANCES.privateStorage)} (500 TB of it until 2027-12-10).
      </p>
    </>
  ),
  path: '/',
  // the org is the store's one bucket, mounted at `/` (`/models/…`, no `/open-athena` segment or crumb); `STORE_ROOT` in wrangler.toml
  root: ['open-athena'],
  scheme: 'hf://',
  base: '/data/hf',
  ogImage: '/og.jpg',
  prices: false,
  staging: false,
  owners: false,
  executor: 'plan-sweep',
  buckets: ['open-athena'],
  rootLabel: 'the whole org',
  externalLink: hubLink,
  allowances: {
    rows: [
      { label: 'Public storage', bytes: HF_ALLOWANCES.publicStorage, name: '283 TB', classes: [1] },
      { label: 'Private storage', bytes: HF_ALLOWANCES.privateStorage, name: '526 TB', classes: [5] },
    ],
    source: { label: 'billing page', href: `${HUB}/organizations/open-athena/settings/billing`, asof: '2026-12-11' },
    note: <>Plain git files (READMEs, small JSON) count toward neither. Public storage includes 245 TB until 2027-09-07, private 500 TB until 2027-12-10.</>,
  },
  objectsNote: 'A repo file’s time is its last commit; an old version’s is when it was pushed; a Storage Bucket file’s is its upload.',
  wall: {
    restrict: 'Access is limited to Open Athena staff.',
    signIn: 'Sign in with Open Athena',
    how: 'Use Google with your Open Athena account, or have a one-time code emailed to it (no Google account needed). Invited guests can also use a personal share link.',
  },
}

export default store
