# Build the English and Simplified Chinese docs into docs/site/.
docs:
    uv run --locked --group docs python docs/scripts/build.py

# Build and serve both languages at http://127.0.0.1:8000/.
docs-serve: docs
    uv run --locked python -m http.server 8000 --bind 127.0.0.1 --directory docs/site

# Publish the current checkout as dev using your Git credentials.
docs-deploy-dev:
    uv run --locked --group docs python docs/scripts/build.py --version dev --push

# Publish a release from its tagged checkout. Pass the version without the v.
docs-deploy-release version:
    uv run --locked --group docs python docs/scripts/build.py --version {{quote(version)}} --push

# Commit and tag a patch, minor, or major release locally.
release bump="patch":
    #!/usr/bin/env bash
    set -euo pipefail
    bump={{quote(bump)}}
    case "$bump" in
        patch|minor|major) ;;
        *) echo "Usage: just release [patch|minor|major]" >&2; exit 1 ;;
    esac
    changes=$(git status --porcelain --untracked-files=normal)
    if [[ -n "$changes" ]]; then
        echo "Release requires a clean working tree." >&2
        exit 1
    fi
    version=$(uv version --bump "$bump" --dry-run --short)
    if git show-ref --verify --quiet "refs/tags/v$version"; then
        echo "Tag v$version already exists." >&2
        exit 1
    fi
    uv version --no-sync "$version"
    git add -- pyproject.toml uv.lock
    git commit -m "Bump version to $version"
    git tag -a "v$version" -m "Release $version"
