#!/usr/bin/env python
"""Write the file the page loads: each country's first users only.

A country's data/<key>.json lists every user, tens of thousands of them and
megabytes to download. The page shows the top of the ranking, so beside each
such file this writes data/<key>.top.json: the same, with only the first TOP
users and the number of users there are in all.

collect.py calls this for the data it has just written; page.yml runs it on
the data it takes off the live site. Only the standard library, so it runs
on a bare runner.
"""

from __future__ import annotations

import argparse
import json
import pathlib
from typing import Any

# How many users the page shows.
TOP = 100


def top(result: dict[str, Any]) -> dict[str, Any]:
    """A country's result cut to its first TOP users, with the count of all of them as "total"."""
    return {**result, "total": len(result["users"]), "users": result["users"][:TOP]}


def write_top(data_dir: pathlib.Path) -> list[pathlib.Path]:
    """Write <key>.top.json for every country data/index.json names; returns the files written."""
    written = []
    for country in json.loads((data_dir / "index.json").read_text()):
        result = json.loads((data_dir / f"{country['key']}.json").read_text())
        path = data_dir / f"{country['key']}.top.json"
        path.write_text(json.dumps(top(result), ensure_ascii=False, separators=(",", ":")))
        written.append(path)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("data_dir", type=pathlib.Path, help="the directory holding index.json and the countries' files")
    args = parser.parse_args()
    for path in write_top(args.data_dir):
        print(path)


if __name__ == "__main__":
    main()
