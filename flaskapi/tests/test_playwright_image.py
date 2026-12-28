"""
Guard tests for SPEC.md §V12 / §T56pl: the e2e Playwright IMAGE is DERIVED from
`node/package-lock.json` by `scripts/playwright_image.py`, because Dependabot
bumps that lockfile and cannot edit workflow YAML (its docker ecosystem parses
Dockerfiles and Kubernetes/Helm manifests only; dependabot-core #5819 is still
open). A stale image tag is not a warning: browsers ship INSIDE the image, so
the lanes die on `browserType.launch: Executable doesn't exist` and the coverage
step then reports zero app files because no test ever ran (#781 arrived red that
way).

Nothing under `scripts/` is importable application code, so every decision that
pin cost is asserted here instead:

* the derived ref equals the `playwright-core` the lockfile resolved;
* no guard file restates a Playwright version — in either spelling, image ref or
  cache key (a stale cache key is the quiet failure: a lane restores
  `node_modules` warmed under a DIFFERENT image and everything still passes);
* `ci.yml` still consumes the derived outputs and declares the `needs` that makes
  them legal, and the Makefile still chains the resolve with `&&` (with `;` a
  failed resolve reaches `docker run` with an EMPTY image, #785 review);
* each failure branch of the resolver says WHICH thing failed — an unpublished
  tag, a registry that answered oddly, and a registry we could not reach are
  three different fixes and must not share one message;
* the guard's own MATCHING is exercised, not just asserted on repo state, in
  both spellings — a guard silently regressed to the colon-only form, or
  silently cleared by a test helper, is what the second review round caught.
"""

import http.client
import importlib.util
import json
import re
import urllib.error
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "playwright_image.py"
LOCKFILE = REPO_ROOT / "node" / "package-lock.json"

# `--check` reads these; the drift guard is worthless if the list and ci.yml ever
# stop agreeing on which files may not hold a literal.
GUARD_FILES = (
    ".github/workflows/ci.yml",
    "Makefile",
    "tests/e2e/scripts/gen-baselines.sh",
)


def _load_module():
    spec = importlib.util.spec_from_file_location("playwright_image", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


resolver = _load_module()


def _write_lock(tmp_path: Path, versions: dict) -> Path:
    """Minimal lockfileV3 tree carrying `node_modules/<name>` resolved versions."""
    node_dir = tmp_path / "node"
    node_dir.mkdir(parents=True)
    packages = {"": {"name": "mmux-vite"}}
    for name, version in versions.items():
        packages["node_modules/" + name] = {"version": version}
    lock = node_dir / "package-lock.json"
    lock.write_text(json.dumps({"lockfileVersion": 3, "packages": packages}))
    return lock


def test_script_exists_and_is_stdlib_only():
    """The resolver runs on the HOST and in the pin job, never inside a lane:
    the Playwright image ships no python3, so any third-party import would make
    the whole derivation unusable exactly where it is needed."""
    source = SCRIPT.read_text()
    assert "import http.client" in source and "import urllib.request" in source
    assert not re.search(
        r"^\s*(?:from|import) (?!http\.|json|re|sys|urllib\.|pathlib|__future__)",
        source,
        re.MULTILINE,
    ), "scripts/playwright_image.py must stay stdlib-only"


def test_derived_ref_matches_the_lockfile():
    """Independent re-derivation: what the script prints must be what the
    lockfile says, read here with a different parser."""
    lock = json.loads(LOCKFILE.read_text())
    core = lock["packages"]["node_modules/playwright-core"]["version"]
    assert core == resolver.image_ref().rsplit(":v", 1)[1].removesuffix("-noble")
    assert resolver.image_ref() == f"mcr.microsoft.com/playwright:v{core}-noble"


def test_lock_resolves_one_playwright_version_across_all_three_names():
    """`playwright-core` is what launches a browser, so its version is the image
    tag; the other two must agree or the lock is half-migrated."""
    versions = resolver.resolved_versions()
    assert len(set(versions.values())) == 1, versions


def test_no_guard_file_restates_a_playwright_version():
    """The invariant §V12 exists to hold, asserted on the repo as it stands."""
    for relative in GUARD_FILES:
        assert relative in resolver.GUARD_FILES, f"{relative} left the guard list"
        text = (REPO_ROOT / relative).read_text()
        hits = resolver.HARD_TAG.findall(text)
        assert not hits, f"{relative} hardcodes a Playwright version {hits}; §V12 derives it"


def test_cache_keys_use_the_derived_tag_and_not_a_literal():
    """Both spellings matter: the image ref uses `playwright:v`, a cache key uses
    `playwright-v`, and a literal key silently crosses images."""
    ci = (REPO_ROOT / ".github/workflows/ci.yml").read_text()
    assert ci.count("${{ needs.playwright-pin.outputs.image }}") == 2
    assert ci.count("${{ needs.playwright-pin.outputs.tag }}") == 3
    assert "playwright-v" not in ci, "a cache key restates the tag"


@pytest.mark.parametrize(
    "job,needs_line",
    [
        # container.image may only read the `needs` context for jobs listed under
        # `needs:`; drop the declaration and the job gets an EMPTY image.
        ("e2e-prep", "needs: playwright-pin"),
        ("e2e-tests", "needs: [e2e-prep, playwright-pin]"),
    ],
)
def test_e2e_jobs_declare_the_pin_job_they_read(job, needs_line):
    ci = (REPO_ROOT / ".github/workflows/ci.yml").read_text()
    block = re.search(rf"^  {re.escape(job)}:\n(?:^(?!  \S).*$\n?)*", ci, re.MULTILINE)
    assert block, f"job {job} not found in ci.yml"
    body = block.group(0)
    assert needs_line in body, f"{job} must declare {needs_line!r} to use its outputs"
    assert "image: ${{ needs.playwright-pin.outputs.image }}" in body


def test_make_recipes_chain_the_resolve_with_and_and_not_semicolon():
    """`;` discards the resolver's exit status, so `docker run` still executes —
    with an EMPTY image — and docker's error replaces the real reason."""
    makefile = (REPO_ROOT / "Makefile").read_text()
    assert makefile.count('IMAGE="$$(python3 scripts/playwright_image.py)" && \\') == 2
    assert 'python3 scripts/playwright_image.py)";' not in makefile


def test_inconsistent_lock_exits_naming_every_name(monkeypatch, tmp_path):
    """A half-migrated lock must not silently pick a winner."""
    _write_lock(
        tmp_path,
        {"@playwright/test": "1.66.0", "playwright": "1.66.0", "playwright-core": "1.65.2"},
    )
    monkeypatch.setattr(resolver, "REPO", tmp_path)
    with pytest.raises(SystemExit) as caught:
        resolver.image_ref()
    message = str(caught.value)
    assert "playwright-core=1.65.2" in message and "@playwright/test=1.66.0" in message


def test_missing_lockfile_fails_with_a_spec_sentence_not_a_traceback(monkeypatch, tmp_path):
    (tmp_path / "node").mkdir()
    monkeypatch.setattr(resolver, "REPO", tmp_path)
    with pytest.raises(SystemExit) as caught:
        resolver.resolved_versions()
    message = str(caught.value)
    assert message.startswith("cannot read") and "§V12" in message


def test_unparsable_lockfile_is_reported_not_raised(monkeypatch, tmp_path):
    lock = tmp_path / "node" / "package-lock.json"
    lock.parent.mkdir()
    lock.write_text("{ not json")
    monkeypatch.setattr(resolver, "REPO", tmp_path)
    with pytest.raises(SystemExit) as caught:
        resolver.resolved_versions()
    assert "not valid JSON" in str(caught.value)


@pytest.mark.parametrize(
    "spelling",
    [
        "PLAYWRIGHT := mcr.microsoft.com/playwright:v1.66.0-noble",
        "PLAYWRIGHT_CACHE := playwright-v1.66.0-noble",
    ],
    ids=["image-colon", "cache-key-dash"],
)
def test_guard_catches_both_spellings_and_names_the_file(monkeypatch, tmp_path, spelling):
    """A restated literal fails the check in EITHER spelling — the image form
    (`playwright:v`) and the cache-key form (`playwright-v`), the one Copilot
    caught re-hardcoded in the first review round. The repo-state test above
    cannot pin this: with a colon-only guard it stays green on a clean repo,
    and the hole only shows when someone re-adds a literal — by which time the
    guard already let it through. So the guard's MATCHING is exercised here."""
    _write_lock(tmp_path, {n: "1.66.0" for n in resolver.LOCK_PACKAGES})
    (tmp_path / "Makefile").write_text(f"# probe\n{spelling}\n")
    monkeypatch.setattr(resolver, "REPO", tmp_path)
    monkeypatch.setattr(resolver, "GUARD_FILES", ("Makefile",))
    monkeypatch.setattr(resolver.urllib.request, "urlopen", lambda *a, **k: _Ok())
    with pytest.raises(SystemExit) as caught:
        resolver.check()
    assert "Makefile restates a Playwright version" in str(caught.value)


class _Ok:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _check_with(monkeypatch, response, guard=()):
    """Run `--check` against a stubbed registry. `guard` defaults to () because
    the registry-branch tests target the probe, not the drift guard — but it is
    now a PARAMETER on purpose: an earlier version cleared the guard
    unconditionally here and thereby silently disarmed the ordering test below
    (Copilot's second review round)."""
    monkeypatch.setattr(resolver, "GUARD_FILES", guard)
    monkeypatch.setattr(resolver.urllib.request, "urlopen", response)
    resolver.check()


def _http_error(code):
    return urllib.error.HTTPError("https://mcr.microsoft.com", code, "err", {}, None)


def test_unpublished_tag_says_not_published(monkeypatch):
    def respond(*args, **kwargs):
        raise _http_error(404)

    with pytest.raises(SystemExit) as caught:
        _check_with(monkeypatch, respond)
    message = str(caught.value)
    assert "is not published yet" in message and "404" in message


@pytest.mark.parametrize("code", [401, 403, 429, 500])
def test_any_other_registry_answer_is_not_called_a_missing_tag(monkeypatch, code):
    """The old blanket `except Exception` printed "not pullable" for all of these,
    which sends the reader to hold a bump that was never the problem."""

    def respond(*args, **kwargs):
        raise _http_error(code)

    with pytest.raises(SystemExit) as caught:
        _check_with(monkeypatch, respond)
    message = str(caught.value)
    assert f"HTTP {code}" in message and "not published" not in message


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("name resolution failed"),
        TimeoutError("timed out"),
        http.client.BadStatusLine("garbage"),
    ],
    ids=["unreachable", "timeout", "bad-status-line"],
)
def test_a_probe_that_never_completed_says_cannot_reach(monkeypatch, error):
    """Distinct from 404 on purpose: nothing was learned about the tag, so the
    fix is the probe's environment, not the Playwright bump."""

    def respond(*args, **kwargs):
        raise error

    with pytest.raises(SystemExit) as caught:
        _check_with(monkeypatch, respond)
    message = str(caught.value)
    assert "cannot reach mcr.microsoft.com" in message and "fails closed" in message


@pytest.mark.parametrize(
    "stated", [False, True], ids=["clean-tree-passes", "restated-literal-trips"]
)
def test_a_green_probe_reaches_the_drift_guard(monkeypatch, tmp_path, stated):
    """Ordering, pinned NON-VACUOUSLY: after a 200 the guard decides the
    outcome — a clean tree must not raise and a restated literal must. Both
    halves are needed: the earlier version handed the guard list to a helper
    that cleared it, so the loop ran over zero files and the test passed on a
    file the guard exists to reject (Copilot's second review round)."""
    _write_lock(tmp_path, {name: "1.66.0" for name in resolver.LOCK_PACKAGES})
    body = (
        "PLAYWRIGHT := mcr.microsoft.com/playwright:v1.66.0-noble\n"
        if stated
        else "test-e2e-docker:\n\techo clean\n"
    )
    (tmp_path / "Makefile").write_text(body)
    monkeypatch.setattr(resolver, "REPO", tmp_path)
    if stated:
        with pytest.raises(SystemExit) as caught:
            _check_with(monkeypatch, lambda *a, **k: _Ok(), guard=("Makefile",))
        assert "Makefile restates a Playwright version" in str(caught.value)
    else:
        _check_with(monkeypatch, lambda *a, **k: _Ok(), guard=("Makefile",))  # no SystemExit
