#!/usr/bin/env python
"""Copy an interval-store generation from one store to another (`job/cw-interval-submit.sh` `SEED_GEN`): a scratch
store at the base's scans, for an `add` to re-append from, e.g. to size a compaction off the live store; with `-r`, its
runs and manifests too, the generation as it stood before a compaction, for one to re-run (a race of `add`'s
compaction). Never its `successor.json` (the copy is no one's predecessor) or a lease; never `verify/` output.

    job/iv-seed.py SRC DST GEN       # base files only, server-side when SRC and DST share an endpoint
    job/iv-seed.py -r SRC DST GEN    # + `deltas/`, `manifests/`; SRC on R2, DST on GCS streams through this host
"""
from concurrent.futures import ThreadPoolExecutor
from shutil import copyfileobj

from click import argument, command, option

from disk_tree.blobfs import fs_for

RUN_DIRS = ("deltas", "manifests")
NEVER = ("successor.json",)


def keep(rel: str, runs: bool) -> bool:
    top = rel.split("/")[0]
    if top == "verify" or rel in NEVER or rel.endswith(".lease.json"):
        return False
    return runs or top not in RUN_DIRS


@command()
@option("-j", "--jobs", default=8, help="Files copied at once")
@option("-r", "--runs", is_flag=True, help="Also the runs (`deltas/`) and manifests: the generation as it stands")
@argument("src")
@argument("dst")
@argument("gen")
def main(jobs: int, runs: bool, src: str, dst: str, gen: str) -> None:
    fs, sp = fs_for(src)
    ft, dp = fs_for(dst)
    s = f"{sp.rstrip('/')}/interval-store/{gen}"
    d = f"{dp.rstrip('/')}/interval-store/{gen}"
    if ft.exists(f"{d}/scans.json"):
        raise SystemExit(f"{dst}: interval-store/{gen} exists; not seeding over it")
    keys = [k for k in fs.find(s) if keep(k[len(s) + 1:], runs)]
    same = fs is ft  # fsspec caches its instances: one endpoint, one fs (else streamed: correct, slower)

    def copy(k: str) -> None:
        t = d + k[len(s):]
        if "file" in ft.protocol:  # a local store (the tests); object stores have no dirs
            ft.makedirs(t.rsplit("/", 1)[0], exist_ok=True)
        if same:
            fs.copy(k, t)
        else:
            with fs.open(k, "rb") as i, ft.open(t, "wb") as o:
                copyfileobj(i, o, 16 << 20)

    last = [k for k in keys if k.endswith("/scans.json")]  # the generation exists once its scans.json lands
    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(copy, [k for k in keys if k not in last]))
    for k in last:
        copy(k)
    print(f"seeded {len(keys)} files{' (with runs)' if runs else ''}: {s} -> {d}", flush=True)


if __name__ == "__main__":
    main()
