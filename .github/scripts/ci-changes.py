"""Decide which CI test jobs a change needs.

Usage: python3 .github/scripts/ci-changes.py <base-sha> [<head-ref>]
Prints `backend=true|false` and `frontend=true|false` (append to $GITHUB_OUTPUT).

Not code (never trigger tests): Markdown anywhere, and a frontend/package.json /
package-lock.json change that only moves the app's own "version" (a release bump).
A change to the CI workflow or this script runs everything.
"""

from __future__ import annotations

import json
import subprocess
import sys

ALWAYS_ALL = (".github/workflows/ci.yml", ".github/scripts/ci-changes.py")
VERSION_ONLY_FILES = ("frontend/package.json", "frontend/package-lock.json")


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


def file_at(ref: str, path: str) -> dict | None:
    try:
        return json.loads(git("show", f"{ref}:{path}"))
    except subprocess.CalledProcessError:
        return None  # file added or deleted


def without_app_version(data: dict) -> dict:
    data = dict(data)
    data.pop("version", None)
    packages = data.get("packages")
    if isinstance(packages, dict) and isinstance(packages.get(""), dict):
        root = dict(packages[""])
        root.pop("version", None)
        data["packages"] = {**packages, "": root}
    return data


def only_version_changed(base: str, head: str, path: str) -> bool:
    before, after = file_at(base, path), file_at(head, path)
    if before is None or after is None:
        return False
    return without_app_version(before) == without_app_version(after)


def main() -> None:
    base = sys.argv[1]
    head = sys.argv[2] if len(sys.argv) > 2 else "HEAD"
    changed = [p for p in git("diff", "--name-only", base, head).splitlines() if p]

    backend = frontend = False
    for path in changed:
        if path in ALWAYS_ALL:
            backend = frontend = True
        elif path.endswith(".md"):
            continue
        elif path.startswith("backend/"):
            backend = True
        elif path in VERSION_ONLY_FILES:
            if not only_version_changed(base, head, path):
                frontend = True
        elif path.startswith("frontend/"):
            frontend = True

    print(f"backend={str(backend).lower()}")
    print(f"frontend={str(frontend).lower()}")
    print(f"changed files: {len(changed)}", file=sys.stderr)


if __name__ == "__main__":
    main()
