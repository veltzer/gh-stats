#!/usr/bin/env python
"""Rank every GitHub user of a country by their public contributions.

For each [[country]] in gh_stats.toml:

1. Find every user whose profile location matches one of the country's terms.
   GitHub search returns at most 1,000 results per query, so the query is
   cut into account-creation date ranges, halved until each range holds at
   most 1,000 users, and every range is read in full.
2. Look up each user's contributions over the last 365 days, ten users per
   request: a request asking for more often runs past the ~10 seconds
   GitHub allows a query and comes back empty. A request that still fails
   is halved and retried, down to a single user. For a few users with
   enormous activity GitHub fails to count a whole year at all, every time
   (RESOURCE_LIMITS_EXCEEDED, or "Something went wrong"); their year is
   counted in halves, down to single days, and a day GitHub still fails on
   is left out and reported.
3. Write <out>/data/<key>.json, every user sorted by public contributions,
   <out>/data/<key>.top.json, the first of them (what the page loads, see
   top.py), and <out>/data/index.json listing the countries.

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
import threading
import time
import tomllib
from typing import TYPE_CHECKING, Any

import ghapi
import top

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
# One user's period is tried this many times, this many seconds apart,
# before it is split (or, at a single day, left out). The failures that
# reach a single user are mostly tied to the period and repeat however long
# one waits: passing ones were already retried by halving the batch.
PERIOD_ATTEMPTS = 2
PERIOD_WAIT = 5
# More days than this left out of one user means GitHub is failing in
# general, not on that user's history: the run fails rather than publish
# counts with holes in them.
MAX_MISSING_DAYS = 30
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
query($ids: [ID!]!, $from: DateTime!, $to: DateTime!) {
  RATE_LIMIT
  nodes(ids: $ids) {
    ... on User {
      id
      contributionsCollection(from: $from, to: $to) {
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
# A user's counts: "total" and "private" contributions, and "missing_days"
# when GitHub refused to count some days.
type Counts = dict[str, int]
# The half-open time range [start, end) contributions are counted over.
type Period = tuple[dt.datetime, dt.datetime]
# Counts by node id over a period; None for a user that no longer exists.
type BatchFn = Callable[[list[str], Period], dict[str, Counts | None]]


class ResourceLimitError(ghapi.TransientError):
    """GitHub refused to count this much activity in one query; a shorter period may pass."""


class RetriesExhaustedError(RuntimeError):
    """A request kept failing in a way that looked passing."""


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
        count, nodes, cursor = _retry(functools.partial(page_fn, sliced, None), f"search {sliced}")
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
            _, nodes, cursor = _retry(functools.partial(page_fn, sliced, cursor), f"search {sliced}")
            users.extend(nodes)
        logger.info("%s..%s: %d users (%d so far)", start, end, count, len(users))
    return users if limit is None else users[:limit]


def fetch_contributions(batch_fn: BatchFn, ids: list[str], period: Period, workers: int) -> dict[str, Counts | None]:
    """Counts for every id, the ids dealt out to workers that each send one request at a time.

    A request for active users takes GitHub up to ~6 seconds, so one at a time
    a country of 30,000 users would take most of the 6 hours a job may run.
    Three in parallel take about an hour. More do not help: GitHub's
    secondary rate limit caps the server time a token may use per minute,
    and five in parallel hit it (HTTP 403) within a minute.

    The first worker to fail stops the others, so a doomed run ends at once
    rather than when the slowest worker finishes.
    """
    shares = [ids[i::workers] for i in range(workers)]
    stop = threading.Event()
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        futures = [pool.submit(_fetch_share, batch_fn, period, share, stop) for share in shares]
        try:
            for future in concurrent.futures.as_completed(futures):
                future.result()
        except BaseException:
            stop.set()
            raise
    return {key: value for future in futures for key, value in future.result().items()}


def _fetch_share(batch_fn: BatchFn, period: Period, ids: list[str], stop: threading.Event) -> dict[str, Counts | None]:
    """One worker's ids, BATCH_SIZE per request, halving a batch that fails; gives up when stop is set."""
    result: dict[str, Counts | None] = {}
    pending = [ids[i : i + BATCH_SIZE] for i in range(0, len(ids), BATCH_SIZE)]
    pending.reverse()
    done = 0
    while pending and not stop.is_set():
        batch = pending.pop()
        if len(batch) == 1:
            result[batch[0]] = _single(batch_fn, batch[0], period)
        else:
            try:
                result.update(batch_fn(batch, period))
            except ghapi.TransientError as error:
                half = len(batch) // 2
                logger.info("batch of %d failed (%s), halving", len(batch), error)
                pending.extend([batch[half:], batch[:half]])
                continue
        done += 1
        if done % PROGRESS_EVERY == 0:
            logger.info("contributions: %d/%d users of this worker", len(result), len(ids))
    return result


def _single(batch_fn: BatchFn, user_id: str, period: Period) -> Counts | None:
    """One user, cutting the period in halves where GitHub keeps failing to count it whole.

    A day GitHub fails on even alone is left out and counted in missing_days.
    """
    counts = {"total": 0, "private": 0, "missing_days": 0}
    windows = [period]
    while windows:
        start, end = windows.pop()
        days = (end - start).days
        what = f"user {user_id} {start.date()}..{end.date()}"
        try:
            found = _retry(functools.partial(_one, batch_fn, user_id, (start, end)), what, PERIOD_ATTEMPTS, PERIOD_WAIT)
        except (ResourceLimitError, RetriesExhaustedError) as error:
            if days <= 1:
                logger.info("user %s: GitHub will not count %s (%s), left out", user_id, start.date(), error)
                counts["missing_days"] += 1
                if counts["missing_days"] > MAX_MISSING_DAYS:
                    raise RuntimeError(f"user {user_id}: GitHub would not count over {MAX_MISSING_DAYS} days, last: {error}") from error
                continue
            middle = start + dt.timedelta(days=days // 2)
            # Pushed so the earlier half is read first.
            windows.extend([(middle, end), (start, middle)])
            continue
        if found is None:
            return None
        counts["total"] += found["total"]
        counts["private"] += found["private"]
    return counts


def _one(batch_fn: BatchFn, user_id: str, period: Period) -> Counts | None:
    return batch_fn([user_id], period)[user_id]


def _retry[T](call: Callable[[], T], what: str, attempts: int = RETRIES, wait: int = RETRY_WAIT) -> T:
    """call(), tried up to attempts times while GitHub fails in passing; ResourceLimitError is the caller's to handle."""
    for attempt in range(1, attempts + 1):
        try:
            return call()
        except ResourceLimitError:
            raise
        except ghapi.TransientError as error:
            if attempt == attempts:
                raise RetriesExhaustedError(f"{what}: lookup failed {attempts} times, last: {error}") from error
            logger.info("%s failed (%s), retry %d in %ds", what, error, attempt, wait)
            time.sleep(wait)
    raise AssertionError("unreachable")


def github_page_fn(client: ghapi.Client) -> PageFn:
    def page(query: str, after: str | None) -> Page:
        search = client.query(SEARCH_QUERY, {"q": query, "after": after})["data"]["search"]
        users = [_user(node) for node in search["nodes"] if node["__typename"] == "User"]
        info = search["pageInfo"]
        return search["userCount"], users, info["endCursor"] if info["hasNextPage"] else None

    return page


def github_batch_fn(client: ghapi.Client) -> BatchFn:
    def batch(ids: list[str], period: Period) -> dict[str, Counts | None]:
        start, end = period
        body = client.query(CONTRIBUTIONS_QUERY, {"ids": ids, "from": _timestamp(start), "to": _timestamp(end)})
        errors = body.get("errors", [])
        kinds = {error.get("type") for error in errors}
        if "RESOURCE_LIMITS_EXCEEDED" in kinds:
            raise ResourceLimitError(json.dumps(errors))
        if kinds - {"NOT_FOUND"}:
            raise ghapi.TransientError(json.dumps(errors))
        found: dict[str, Counts | None] = dict.fromkeys(ids)
        for node in body["data"]["nodes"]:
            if node is None:
                continue
            collection = node["contributionsCollection"]
            found[node["id"]] = {
                "total": collection["contributionCalendar"]["totalContributions"],
                "private": collection["restrictedContributionsCount"],
            }
        return found

    return batch


def _timestamp(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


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


def rank(users: list[dict[str, Any]], contributions: dict[str, Counts | None]) -> tuple[list[dict[str, Any]], list[str]]:
    """Users with their contribution counts, best first, and the logins of users who vanished meanwhile."""
    ranked = []
    vanished = []
    for user in users:
        counts = contributions[user["id"]]
        if counts is None:
            vanished.append(user["login"])
            continue
        entry = {key: value for key, value in user.items() if key != "id"}
        entry["public"] = counts["total"] - counts["private"]
        entry["private"] = counts["private"]
        if counts.get("missing_days"):
            entry["missing_days"] = counts["missing_days"]
        ranked.append(entry)
    ranked.sort(key=lambda entry: (-entry["public"], -entry["followers"], entry["login"].lower()))
    return ranked, vanished


def dedupe(users: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each user once, in first-seen order (date slices are disjoint, but a page can shift under us)."""
    seen: dict[str, dict[str, Any]] = {}
    for user in users:
        seen.setdefault(user["id"], user)
    return list(seen.values())


def collect_country(client: ghapi.Client, country: dict[str, Any], period: Period, limit: int | None) -> dict[str, Any]:
    query = search_query(country["terms"])
    logger.info("%s: searching %s", country["name"], query)
    users = dedupe(search_users(github_page_fn(client), query, FIRST_DAY, period[1].date(), limit))
    logger.info("%s: %d users found, fetching contributions", country["name"], len(users))
    contributions = fetch_contributions(github_batch_fn(client), [user["id"] for user in users], period, WORKERS)
    ranked, vanished = rank(users, contributions)
    return {
        "key": country["key"],
        "name": country["name"],
        "terms": country["terms"],
        "query": query,
        "generated": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "period": {"from": _timestamp(period[0]), "to": _timestamp(period[1])},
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
    # The 365 days before today's midnight, the same for every user however
    # long the run takes (GitHub counts at most a year per query).
    end = dt.datetime.now(dt.UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    period = (end - dt.timedelta(days=365), end)
    index = []
    for country in countries:
        result = collect_country(client, country, period, args.limit)
        (data_dir / f"{country['key']}.json").write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        index.append({"key": result["key"], "name": result["name"], "users": len(result["users"]), "generated": result["generated"]})
        logger.info("%s: %d users written (%d vanished)", country["name"], len(result["users"]), len(result["vanished"]))
    (data_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1))
    top.write_top(data_dir)
    logger.info("done: %d requests, %d points", client.requests, client.points)


if __name__ == "__main__":
    main()
