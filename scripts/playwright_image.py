#!/usr/bin/env python3
"""Resolve the Playwright e2e docker image from node/package-lock.json (§V12).

The e2e lanes and `make test-e2e-docker` / `make test-e2e-update-docker` must
run in the image whose chromium matches the `playwright-core` the lockfile
resolved: browsers ship INSIDE the image, so a mismatch dies on
`browserType.launch: Executable doesn't exist at /ms-playwright/...` and the
pixel baselines never get compared at all.

The tag is DERIVED rather than restated because Dependabot bumps the lockfile
but cannot see workflow YAML — its docker ecosystem parses Dockerfiles and
Kubernetes/Helm manifests only (dependabot-core issue #5819 is still open on
this). A literal tag in `.github/workflows/ci.yml` therefore goes stale on the
next Playwright bump, which is how #781 arrived red.

    python3 scripts/playwright_image.py            # print the image ref
    python3 scripts/playwright_image.py --check    # + registry probe + drift guard

Runs anywhere Python 3.8+ does. It is deliberately stdlib-only and never needs
the Playwright image itself: that image ships no python3, so this resolver is
called on the host (Makefile) and in CI's `playwright-pin` job, never in a lane.
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
IMAGE_REPO = "mcr.microsoft.com/playwright"
TAG_SUFFIX = "-noble"
REGISTRY_MANIFEST = "https://mcr.microsoft.com/v2/playwright/manifests/{tag}"
MANIFEST_ACCEPT = ", ".join(
    (
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.index.v1+json",
    )
)
# The three names the lockfile must agree on. `playwright-core` is the one that
# actually launches a browser, so its resolved version is the one the image tag
# has to match; the other two are checked to catch a half-migrated lock.
LOCK_PACKAGES = ("@playwright/test", "playwright", "playwright-core")
# Files that must never restate a versioned tag; `--check` enforces this so a
# re-hardcoded literal cannot silently re-open the drift this script closes.
GUARD_FILES = (
    ".github/workflows/ci.yml",
    "Makefile",
    "tests/e2e/scripts/gen-baselines.sh",
)
# Any literal Playwright version in a file that must derive it. Two shapes matter,
# because the tag appears two ways: `playwright:v1.66.0-noble` in a container
# image ref and `playwright-v1.66.0-noble` inside an e2e cache key. Matching only
# the colon form let a re-hardcoded cache key pass `--check` (Copilot, #785) —
# and a stale key is worse than a stale image: it silently restores node_modules
# warmed under a DIFFERENT image, which is the exact drift the key exists to
# prevent, with CI green. Requiring a full X.Y.Z keeps prose ("the Playwright
# image ships no JRE") out of it; real pins are lowercase, prose is not.
HARD_TAG = re.compile(r"playwright[:-]?v?[0-9]+\.[0-9]+\.[0-9]+")


def read_lock() -> dict:
    """Read the lockfile, or say plainly why §V12 cannot be evaluated."""
    path = REPO / "node" / "package-lock.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        sys.exit("cannot read %s (%s); §V12 derives the e2e image from it" % (path, error))
    except ValueError as error:
        sys.exit("%s is not valid JSON (%s); §V12 derives the e2e image from it" % (path, error))


def resolved_versions() -> dict:
    lock = read_lock()
    packages = lock.get("packages", {})
    versions = {}
    for name in LOCK_PACKAGES:
        entry = packages.get("node_modules/" + name)
        if not isinstance(entry, dict) or "version" not in entry:
            sys.exit(
                "node/package-lock.json: no resolved entry for %s; §V12 cannot "
                "derive the e2e image tag" % name
            )
        versions[name] = entry["version"]
    return versions


def image_ref() -> str:
    versions = resolved_versions()
    distinct = sorted(set(versions.values()))
    if len(distinct) != 1:
        detail = ", ".join("%s=%s" % item for item in sorted(versions.items()))
        sys.exit(
            "node/package-lock.json resolved Playwright at %s; §V12 needs one "
            "version across %s, got: %s"
            % (distinct, list(LOCK_PACKAGES), detail)
        )
    return "%s:v%s%s" % (IMAGE_REPO, distinct[0], TAG_SUFFIX)


def check() -> None:
    """Prove the derived tag is publishable and that nothing restates a tag."""
    tag = image_ref().rsplit(":", 1)[1]
    request = urllib.request.Request(
        REGISTRY_MANIFEST.format(tag=tag), headers={"Accept": MANIFEST_ACCEPT}
    )
    try:
        with urllib.request.urlopen(request, timeout=30):
            pass
    except urllib.error.HTTPError as error:
        # The registry ANSWERED. HTTPError subclasses URLError, so this branch
        # must come first or an unpublished tag would be reported as "cannot
        # reach mcr.microsoft.com", which sends the reader to the wrong fix.
        if error.code == 404:
            sys.exit(
                "%s:%s is not published yet (registry answered 404). MCR lags the "
                "npm release: hold the Playwright bump until the image exists, or "
                "every e2e lane dies on a missing chromium." % (IMAGE_REPO, tag)
            )
        sys.exit(
            "%s:%s could not be confirmed (registry answered HTTP %d, not 200/404)."
            % (IMAGE_REPO, tag, error.code)
        )
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException) as error:
        # Nothing to report on the tag itself: the probe never completed. Kept
        # distinct from 404 on purpose, and still fatal — an unverified image
        # must not reach the lanes just because the probe had a bad minute.
        sys.exit(
            "cannot reach mcr.microsoft.com to verify %s (%s); §V12 fails closed "
            "rather than hand the e2e jobs an unverified image." % (tag, error)
        )
    for relative in GUARD_FILES:
        text = (REPO / relative).read_text(encoding="utf-8")
        if HARD_TAG.search(text):
            sys.exit(
                "%s restates a Playwright version. §V12 derives the image and the "
                "cache-key component from node/package-lock.json via "
                "scripts/playwright_image.py." % relative
            )


def main() -> None:
    args = sys.argv[1:]
    if set(args) - {"--check"}:
        sys.exit("usage: playwright_image.py [--check]")
    if "--check" in args:
        check()
    print(image_ref())


if __name__ == "__main__":
    main()
