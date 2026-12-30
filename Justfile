workers := env("RINGLEADER_TEST_WORKERS", "")

[private]
default:
    @just --list

# Prepare this checkout for work: dependencies, hooks, then verify.
setup:
    @uv sync
    @lefthook install
    @just doctor

# Verify the tools and checkout state this repo needs.
doctor:
    #!/usr/bin/env bash
    set -uo pipefail
    fail=0
    need() {
        if command -v "$1" >/dev/null 2>&1; then
            printf '  ok       %s\n' "$1"
        else
            printf '  MISSING  %-12s install: %s\n' "$1" "$2"; fail=1
        fi
    }
    need uv "https://docs.astral.sh/uv/getting-started/installation/"
    need lefthook "brew install lefthook"
    if [ -f "$(git rev-parse --git-path hooks/pre-commit)" ]; then
        printf '  ok       git hooks\n'
    else
        printf '  MISSING  %-12s run: just setup\n' 'git hooks'; fail=1
    fi
    [ "$fail" -eq 0 ] && printf 'Everything in place.\n'
    exit $fail

[private]
[positional-arguments]
_pytest workers *ARGS:
    #!/usr/bin/env bash
    set -euo pipefail
    w="$1"
    shift
    case "$w" in
        "")           exec uv run python -m pytest -n auto --maxprocesses 6 "$@" ;;
        0)            exec uv run python -m pytest "$@" ;;
        auto|logical) exec uv run python -m pytest -n "$w" "$@" ;;
        *)
            if [[ "$w" =~ ^[1-9][0-9]*$ ]]; then
                exec uv run python -m pytest -n "$w" "$@"
            else
                printf "invalid workers value '%s': expected 0, a positive integer, auto, or logical\n" "$w" >&2
                exit 1
            fi
            ;;
    esac

# A stale shebang (a moved checkout) makes uv skip the console script in favour of
# whatever is on PATH, which then fails with a missing project dependency rather than
# saying the venv is broken.
# Run the test suite through `python -m`.
test:
    @just _pytest {{quote(workers)}} -q

coverage:
    @just _pytest {{quote(workers)}} --cov --cov-report=term-missing -q

lint:
    @uv run ruff check

format:
    @uv run ruff format

# Everything CI runs.
check:
    @uv run ruff check
    @uv run ruff format --check
    @uv run python -m mypy
    @just _pytest {{quote(workers)}} -q

typecheck:
    @uv run python -m mypy

# --reinstall because the version never changes: without it uv audits the existing
# install and keeps shipping the old code.
# Migrate legacy repo state, then install the global `rl`.
install:
    @uv run rl data migrate
    @just vendor
    @uv tool install --reinstall --force .
    @rl update all --yes
    -@rl data presence install --yes
    @echo "Installed: $(which rl)"

# Install `rl` editable: it tracks the working tree, so it never goes stale.
install-editable:
    @uv run rl data migrate
    @just vendor
    @uv tool install --reinstall --force --editable .
    @rl update all --yes
    -@rl data presence install --yes
    @echo "Installed (editable): $(which rl)"

# `vendor TOOL --dist DIR`, or $HOOKLINESINKER_DIST / $SLIMETRAIL_DIST, stages a local build
# instead. Offline, `rl` still installs, just without the binaries.
# Stage the hooklinesinker and slimetrail releases pinned in scripts/pins.json into _vendor.
vendor *ARGS:
    -@uv run python scripts/vendored.py vendor {{ARGS}}

# Pin a published hooklinesinker release: the latest, or the given version.
update-hooklinesinker *ARGS:
    @curtains pins update hooklinesinker {{ARGS}}

# Pin a published slimetrail release: the latest, or the given version.
update-slimetrail *ARGS:
    @curtains pins update slimetrail {{ARGS}}

# Warn when a newer hooklinesinker release is published than the one pinned.
check-hooklinesinker:
    @curtains pins check hooklinesinker

# Warn when a newer slimetrail release is published than the one pinned.
check-slimetrail:
    @curtains pins check slimetrail

# Vendor the pinned binaries (replacing any staged in _vendor), build the wheel and sdist, assemble .cache/release/assets.
check-dist:
    @uv run python scripts/vendored.py vendor
    @rm -rf dist .cache/release/assets
    @uv build --sdist --wheel --out-dir dist
    @uv run python scripts/release.py assets --dist dist --out .cache/release/assets

uninstall:
    @uv tool uninstall ringleader

# Cut a release with curtains: --dry-run, patch|minor|major or X.Y.Z, --yes.
# The policy's checks already ran `just check`, so the release commit and push skip the hooks.
release *ARGS:
    @LEFTHOOK=0 curtains {{ARGS}}

# Enter the throwaway skill-testing world without resetting its state.
sandbox:
    @uv run python scripts/sandbox.py --shell

# Reset the sandbox to the frozen fixture and empty registry.
sandbox-reset *ARGS:
    @uv run python scripts/sandbox.py {{ARGS}}

clean:
    @rm -rf .pytest_cache .ruff_cache .coverage htmlcov

# Copy the playbook to each skill whose SKILL.md asks for it.
sync-playbook:
    @for d in skills/ringleader-*; do \
      if grep -qs 'references/playbook.md' "$d/SKILL.md"; then \
        mkdir -p "$d/references"; \
        cp skills/PLAYBOOK.md "$d/references/playbook.md"; \
      fi; \
    done
