#!/usr/bin/env python
"""Rank every GitHub user of a country by their public contributions.

For each [[country]] in gh_stats.toml:

1. Find every user whose profile location matches one of the country's terms.
   GitHub search returns at most 1,000 results per query, so the query is
   cut into account-creation date ranges, halved until each range holds at
   most 1,000 users, and every range is read in full.
2. Look up each user's contributions over the last year, ten users per
   request: a request asking for more often runs past the ~10 seconds
   GitHub allows a query and comes back empty. A request that still fails
   is halved and retried, down to a single user.
3. Write <out>/data/<key>.json, every user sorted by public contributions,
   and <out>/data/index.json listing the countries.

Public contributions are the year's total minus restrictedContributionsCount,
the contributions made in private repositories (counted only for users who
chose to show them on their profile).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import functools
import json
import logging
import pathlib
import sys
import time
import tomllib
from typing import TYPE_CHECKING, Any

import ghapi

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger("collect")

# The most results GitHub search returns for one query, however it is paged.
SEARCH_CAP = 1000
BATCH_SIZE = 10
# Requests in flight at once (see fetch_contributions).
WORKERS = 3
# The day GitHub opened: no account was created before it.
FIRST_DAY = dt.date(2007, 10, 1)
# A single user whose lookup keeps failing is retried this many times, this
# many seconds apart, before the run fails.
RETRIES = 5
RETRY_WAIT = 30
PROGRESS_EVERY = 100

SEARCH_QUERY = """
query($q: String!, $after: String) {
  RATE_LIMIT
  search(type: USER, query: $q, first: 100, after: $after) {
    userCount
    pageInfo { hasNextPage endCursor }
    nodes {
      __typename
      ... on User {
        id login name avatarUrl location company createdAt
        followers { totalCount }
      }
    }
  }
}
""".replace("RATE_LIMIT", ghapi.RATE_LIMIT_FIELDS)

CONTRIBUTIONS_QUERY = """
query($ids: [ID!]!) {
  RATE_LIMIT
  nodes(ids: $ids) {
    ... on User {
      id
      contributionsCollection {
        startedAt endedAt
        contributionCalendar { totalContributions }
        restrictedContributionsCount
      }
    }
  }
}
""".replace("RATE_LIMIT", ghapi.RATE_LIMIT_FIELDS)

# One page of search results: (userCount of the whole query, the users on
# this page, the cursor of the next page or None on the last page).
type Page = tuple[int, list[dict[str, Any]], str | None]
type PageFn = Callable[[str, str | None], Page]
# Contributions by node id; None for a user that no longer exists.
type BatchFn = Callable[[list[str]], dict[str, dict[str, Any] | None]]


def search_query(terms: list[str]) -> str:
    """The search string matching any of the location terms (GitHub ORs them)."""
    parts = [f'location:"{term}"' if " " in term else f"location:{term}" for term in terms]
    return " ".join([*parts, "type:user"])


def search_users(page_fn: PageFn, query: str, first: dt.date, last: dt.date, limit: int | None) -> list[dict[str, Any]]:
    """Every user the query matches with an account created from first to last, inclusive.

    The range is halved until each part fits under GitHub's 1,000 result cap.
    With limit, stops once that many users are found (for trying it out).
    """
    users: list[dict[str, Any]] = []
    ranges = [(first, last)]
    while ranges and (limit is None or len(users) < limit):
        start, end = ranges.pop()
        sliced = f"{query} created:{start.isoformat()}..{end.isoformat()} sort:joined-asc"
        count, nodes, cursor = page_fn(sliced, None)
        if count > SEARCH_CAP:
            if start == end:
                raise RuntimeError(f"{count} users created on {start} alone: more than search can list")
            middle = start + dt.timedelta(days=(end - start).days // 2)
            # Pushed so the earlier half is read first.
            ranges.extend([(middle + dt.timedelta(days=1), end), (start, middle)])
            logger.info("%s..%s: %d users, splitting", start, end, count)
            continue
        users.extend(nodes)
        while cursor is not None:
            _, nodes, cursor = page_fn(sliced, cursor)
            users.extend(nodes)
        logger.info("%s..%s: %d users (%d so far)", start, end, count, len(users))
    return users if limit is None else users[:limit]


def fetch_contributions(batch_fn: BatchFn, ids: list[str], workers: int) -> dict[str, dict[str, Any] | None]:
    """Contributions for every id, the ids dealt out to workers that each send one request at a time.

    A request for active users takes GitHub up to ~6 seconds, so one at a time
    a country of 30,000 users would take most of the 6 hours a job may run.
    Three in parallel take about two hours. More do not help: GitHub's
    secondary rate limit caps the server time a token may use per minute,
    and five in parallel hit it (HTTP 403) within a minute.
    """
    shares = [ids[i::workers] for i in range(workers)]
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        parts = list(pool.map(functools.partial(_fetch_share, batch_fn), shares))
    return {key: value for part in parts for key, value in part.items()}


def _fetch_share(batch_fn: BatchFn, ids: list[str]) -> dict[str, dict[str, Any] | None]:
    """One worker's ids, BATCH_SIZE per request, halving a batch that fails."""
    result: dict[str, dict[str, Any] | None] = {}
    pending = [ids[i : i + BATCH_SIZE] for i in range(0, len(ids), BATCH_SIZE)]
    pending.reverse()
    done = 0
    while pending:
        batch = pending.pop()
        try:
            result.update(_attempt(batch_fn, batch))
        except ghapi.TransientError as error:
            half = len(batch) // 2
            logger.info("batch of %d failed (%s), halving", len(batch), error)
            pending.extend([batch[half:], batch[:half]])
            continue
        done += 1
        if done % PROGRESS_EVERY == 0:
            logger.info("contributions: %d/%d users of this worker", len(result), len(ids))
    return result


def _attempt(batch_fn: BatchFn, batch: list[str]) -> dict[str, dict[str, Any] | None]:
    """One batch; a single user is retried in place, since it cannot be halved."""
    if len(batch) > 1:
        return batch_fn(batch)
    for attempt in range(1, RETRIES + 1):
        try:
            return batch_fn(batch)
        except ghapi.TransientError as error:
            if attempt == RETRIES:
                raise RuntimeError(f"user {batch[0]}: lookup failed {RETRIES} times, last: {error}") from error
            logger.info("user %s failed (%s), retry %d in %ds", batch[0], error, attempt, RETRY_WAIT)
            time.sleep(RETRY_WAIT)
    raise AssertionError("unreachable")


def github_page_fn(client: ghapi.Client) -> PageFn:
    def page(query: str, after: str | None) -> Page:
        search = client.query(SEARCH_QUERY, {"q": query, "after": after})["data"]["search"]
        users = [_user(node) for node in search["nodes"] if node["__typename"] == "User"]
        info = search["pageInfo"]
        return search["userCount"], users, info["endCursor"] if info["hasNextPage"] else None

    return page


def github_batch_fn(client: ghapi.Client) -> BatchFn:
    def batch(ids: list[str]) -> dict[str, dict[str, Any] | None]:
        body = client.query(CONTRIBUTIONS_QUERY, {"ids": ids})
        errors = body.get("errors", [])
        if any(error.get("type") != "NOT_FOUND" for error in errors):
            raise ghapi.TransientError(json.dumps(errors))
        found: dict[str, dict[str, Any] | None] = dict.fromkeys(ids)
        for node in body["data"]["nodes"]:
            if node is None:
                continue
            found[node["id"]] = node["contributionsCollection"]
        return found

    return batch


def _user(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": node["id"],
        "login": node["login"],
        "name": node["name"],
        "avatar": node["avatarUrl"],
        "location": node["location"],
        "company": node["company"],
        "created": node["createdAt"],
        "followers": node["followers"]["totalCount"],
    }


def rank(users: list[dict[str, Any]], contributions: dict[str, dict[str, Any] | None]) -> tuple[list[dict[str, Any]], list[str]]:
    """Users with their contribution counts, best first, and the logins of users who vanished meanwhile."""
    ranked = []
    vanished = []
    for user in users:
        collection = contributions[user["id"]]
        if collection is None:
            vanished.append(user["login"])
            continue
        total = collection["contributionCalendar"]["totalContributions"]
        private = collection["restrictedContributionsCount"]
        entry = {key: value for key, value in user.items() if key != "id"}
        entry["public"] = total - private
        entry["private"] = private
        ranked.append(entry)
    ranked.sort(key=lambda entry: (-entry["public"], -entry["followers"], entry["login"].lower()))
    return ranked, vanished


def dedupe(users: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each user once, in first-seen order (date slices are disjoint, but a page can shift under us)."""
    seen: dict[str, dict[str, Any]] = {}
    for user in users:
        seen.setdefault(user["id"], user)
    return list(seen.values())


def collect_country(client: ghapi.Client, country: dict[str, Any], today: dt.date, limit: int | None) -> dict[str, Any]:
    query = search_query(country["terms"])
    logger.info("%s: searching %s", country["name"], query)
    users = dedupe(search_users(github_page_fn(client), query, FIRST_DAY, today, limit))
    logger.info("%s: %d users found, fetching contributions", country["name"], len(users))
    contributions = fetch_contributions(github_batch_fn(client), [user["id"] for user in users], WORKERS)
    ranked, vanished = rank(users, contributions)
    period = next((c for c in contributions.values() if c is not None), None)
    return {
        "key": country["key"],
        "name": country["name"],
        "terms": country["terms"],
        "query": query,
        "generated": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "period": None if period is None else {"from": period["startedAt"], "to": period["endedAt"]},
        "limit": limit,
        "vanished": vanished,
        "users": ranked,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=pathlib.Path, default=pathlib.Path("gh_stats.toml"))
    parser.add_argument("--out", type=pathlib.Path, required=True, help="the site directory; data goes to <out>/data")
    parser.add_argument("--limit", type=int, help="stop at this many users per country, to try a run quickly")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)

    countries = tomllib.loads(args.config.read_text())["country"]
    client = ghapi.Client.from_env()
    data_dir = args.out / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    today = dt.datetime.now(dt.UTC).date()
    index = []
    for country in countries:
        result = collect_country(client, country, today, args.limit)
        (data_dir / f"{country['key']}.json").write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        index.append({"key": result["key"], "name": result["name"], "users": len(result["users"]), "generated": result["generated"]})
        logger.info("%s: %d users written (%d vanished)", country["name"], len(result["users"]), len(result["vanished"]))
    (data_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1))
    logger.info("done: %d requests, %d points", client.requests, client.points)


if __name__ == "__main__":
    main()
