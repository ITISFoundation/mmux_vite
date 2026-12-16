#!/usr/bin/env bash
# Runs the read-only Playwright e2e suite (SuMo/UQ/MOGA) INSIDE the pinned Playwright
# docker image (root SPEC §T12 / §V12). Defaults to regenerating the pixel
# baselines; set E2E_MAKE_TARGET=test-e2e to instead verify the committed
# baselines (the same pixel diff CI enforces). Invoke it through the Makefile,
# which resolves the image from node/package-lock.json (§V12), rather than
# naming a tag here:
#
#   make test-e2e-update-docker   # regenerate
#   make test-e2e-docker          # verify against the committed baselines
#
# Python venv, text-file storage and Dakota runs are redirected to /tmp so the
# host dev tree stays clean; generated files are chowned back to uid/gid 1000.
set -euo pipefail
trap 'chown -R 1000:1000 /work/tests /work/node 2>/dev/null || true' EXIT

E2E_MAKE_TARGET="${E2E_MAKE_TARGET:-test-e2e-update}"

apt-get update -qq
# openjdk-21-jre-headless: the Playwright image ships no JRE, but `build:e2e`
# regenerates the generated client through openapi-generator, which requires
# `java` (mirrors the CI e2e-tests job's "Install Java runtime" step).
apt-get install -y -qq --no-install-recommends make python3-pip openjdk-21-jre-headless >/dev/null

# uv drives the Flask backend (uv sync / uv run). Install without piping a remote
# script into a shell.
python3 -m pip install --break-system-packages --quiet uv
export PATH="${HOME}/.local/bin:${PATH}"

export UV_PROJECT_ENVIRONMENT=/tmp/flaskapi-venv
export TEXT_FILES_DIR=/tmp/e2e-text-files
export LOCAL_STORE_DIR=/tmp/e2e-local-store
export DAKOTA_RUNS_DIR=/tmp/dakota_runs
# No `uv python install` here: flaskapi's `requires-python` is the authority, and
# uv resolves it (apt's python3 on noble is already 3.12). A hand-warmed version
# here went stale when the floor moved to 3.12 and pulled a 3.11 the project
# cannot use — §V5's fanout and §V12's image derivation cover those pins, not this.

echo "=== installing flaskapi deps (uv sync) ==="
make install-flaskapi-deps

echo "=== node $(node --version) ; running make ${E2E_MAKE_TARGET} ==="
make "${E2E_MAKE_TARGET}"
