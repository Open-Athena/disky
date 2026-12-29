#!/usr/bin/env bash
# The hourly static-names catch-up's Batch job (the `cw-static-names-ensure` cron, infra/gcp): `cw-static-submit.sh`'s
# `ENSURE=1` body (`runs add -c -l -B`), so the static index follows published scans on its own, not on the scans'
# cadence. It needs no CoreWeave key: it reads only the data bucket. Nothing pending, or another coordinator holding
# the lease: it ends in about a minute.
#
#   PIN=1 DRY=1 job/cw-static-ensure-submit.sh   # the cron's body
#   job/cw-static-ensure-submit.sh               # submit one now
exec env ENSURE=1 bash "$(dirname "$0")/cw-static-submit.sh" "$@"
