"""Refuse a push that would publish a private e-mail address as the author or committer of a commit.

pre-commit runs this before every push and names the commits in
PRE_COMMIT_FROM_REF and PRE_COMMIT_TO_REF. GitHub's no-reply addresses pass. To
publish another address on purpose, allow it in this clone:

    git config --add publicauthor.email you@example.org
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

_NO_REPLY = re.compile(r"(?:.+@users\.noreply\.github\.com|noreply@github\.com)", re.IGNORECASE)


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)  # noqa: S603


def main() -> int:
    last = os.environ.get("PRE_COMMIT_TO_REF") or "HEAD"
    first = os.environ.get("PRE_COMMIT_FROM_REF")
    log = _git("log", "--format=%h%x00%ae%x00%ce", f"{first}..{last}" if first else last)
    if log.returncode:
        print(f"The commits to push cannot be read: {log.stderr.strip()}", file=sys.stderr)
        return 2
    allowed = {line.casefold() for line in _git("config", "--get-all", "publicauthor.email").stdout.splitlines()}
    problems = []
    for line in log.stdout.splitlines():
        commit, author, committer = line.split("\0")
        for role, address in (("author", author), ("committer", committer)):
            if not _NO_REPLY.fullmatch(address) and address.casefold() not in allowed:
                problems.append(f"  {commit}: the {role} address is not a GitHub no-reply address")
    if not problems:
        return 0
    print("This push would publish a private e-mail address:")
    print("\n".join(problems))
    print(
        "Set your no-reply address (<id>+<login>@users.noreply.github.com, on GitHub under Settings, Emails) "
        "with `git config user.email`, then write the commits again, for example with "
        "`git rebase --exec 'git commit --amend --no-edit --reset-author' <first good commit>`. "
        "To publish another address on purpose: `git config --add publicauthor.email <address>`."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
