#!/bin/bash
# Web container entrypoint. By the time we run, the `web-init` compose
# service has already (a) waited for Postgres, (b) migrated, (c) run
# collectstatic, and (d) bootstrapped the superuser via start_helper.py.
# Compose's `depends_on: web-init: service_completed_successfully` is
# what guarantees that ordering — if web-init exited non-zero, this
# script never runs. All we need to do here is exec the CMD.
set -e

mkdir -p static media

exec "$@"
