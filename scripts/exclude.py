#!/usr/bin/env python3
"""Add the repository named in a report (issue body in $BODY) to the exclusions."""

import json
import os
import re
import sys
from pathlib import Path

# The issue body is written by anyone: accept one exact repository address only.
SOURCE = re.compile(
    r"^### Source repository\s+https://github\.com/"
    r"([A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}?)/?\s*$",
    re.MULTILINE,
)


def exclude(body: str, path: Path) -> str:
    found = SOURCE.search(body)
    if not found:
        raise SystemExit("The report names no GitHub repository")
    repo = found.group(1)
    data = json.loads(path.read_text(encoding="utf-8"))
    if repo.casefold() not in {name.casefold() for name in data["repositories"]}:
        data["repositories"].append(repo)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return repo


if __name__ == "__main__":
    print(exclude(os.environ["BODY"], Path(sys.argv[1])))
