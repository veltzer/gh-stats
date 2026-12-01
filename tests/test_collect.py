"""Tests for the search slicing, the batch halving and the ranking in collect.py, against fake GitHub answers."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

import pytest

import collect
import ghapi


def make_users(count: int, day: dt.date) -> list[dict[str, Any]]:
    return [{"id": f"{day.isoformat()}-{i}", "login": f"u{day.isoformat()}-{i}", "followers": i} for i in range(count)]


class FakeSearch:
    """A search index of users per creation day, paging 100 at a time like GitHub, capped at 1,000."""

    def __init__(self, per_day: dict[dt.date, int]) -> None:
        self.users = {day: make_users(count, day) for day, count in per_day.items()}
        self.queries: list[str] = []

    def __call__(self, query: str, after: str | None) -> collect.Page:
        self.queries.append(query)
        match = re.search(r"created:(\S+)\.\.(\S+)", query)
        assert match is not None
        first, last = (dt.date.fromisoformat(part) for part in match.groups())
        hits = [user for day, users in sorted(self.users.items()) if first <= day <= last for user in users]
        offset = 0 if after is None else int(after)
        reachable = hits[: collect.SEARCH_CAP]
        page = reachable[offset : offset + 100]
        following = offset + 100
        return len(hits), page, str(following) if following < len(reachable) else None


DAY = dt.date(2020, 1, 1)


def test_search_query_quotes_terms_with_spaces() -> None:
    assert collect.search_query(["israel", "tel aviv"]) == 'location:israel location:"tel aviv" type:user'


def test_search_reads_a_small_range_in_one_slice() -> None:
    fake = FakeSearch({DAY: 250})
    users = collect.search_users(fake, "q", DAY, DAY + dt.timedelta(days=30), None)
    assert len(users) == 250
    # three pages, no split
    assert len(fake.queries) == 3


def test_search_splits_past_the_cap_and_finds_everyone() -> None:
    per_day = {DAY + dt.timedelta(days=d): 300 for d in range(10)}
    fake = FakeSearch(per_day)
    users = collect.search_users(fake, "q", DAY, DAY + dt.timedelta(days=9), None)
    assert len(users) == 3000
    assert len({user["id"] for user in users}) == 3000
    # read earliest first
    assert users[0]["id"].startswith(DAY.isoformat())


def test_search_fails_when_one_day_exceeds_the_cap() -> None:
    fake = FakeSearch({DAY: 1500})
    with pytest.raises(RuntimeError, match="1500 users created on 2020-01-01"):
        collect.search_users(fake, "q", DAY, DAY, None)


def test_search_stops_at_the_limit() -> None:
    per_day = {DAY + dt.timedelta(days=d): 300 for d in range(10)}
    users = collect.search_users(FakeSearch(per_day), "q", DAY, DAY + dt.timedelta(days=9), 50)
    assert len(users) == 50


class FakeBatch:
    """Answers contribution lookups; batches larger than max_size fail like a GitHub timeout."""

    def __init__(self, max_size: int, gone: frozenset[str] = frozenset()) -> None:
        self.max_size = max_size
        self.gone = gone
        self.sizes: list[int] = []

    def __call__(self, ids: list[str]) -> dict[str, dict[str, Any] | None]:
        self.sizes.append(len(ids))
        if len(ids) > self.max_size:
            raise ghapi.TransientError("timeout")
        return {i: None if i in self.gone else {"n": i} for i in ids}


def test_contributions_come_back_for_every_id() -> None:
    ids = [str(i) for i in range(25)]
    fake = FakeBatch(max_size=10)
    result = collect.fetch_contributions(fake, ids, 1)
    assert result == {i: {"n": i} for i in ids}
    assert fake.sizes == [10, 10, 5]


def test_failing_batches_are_halved() -> None:
    ids = [str(i) for i in range(10)]
    fake = FakeBatch(max_size=3)
    result = collect.fetch_contributions(fake, ids, 1)
    assert set(result) == set(ids)
    assert fake.sizes == [10, 5, 2, 3, 5, 2, 3]


def test_workers_share_the_ids_and_results_merge() -> None:
    ids = [str(i) for i in range(47)]
    fake = FakeBatch(max_size=10)
    result = collect.fetch_contributions(fake, ids, 3)
    assert result == {i: {"n": i} for i in ids}
    assert sum(fake.sizes) == 47


def test_a_single_user_that_keeps_failing_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collect, "RETRY_WAIT", 0)
    fake = FakeBatch(max_size=0)
    with pytest.raises(RuntimeError, match=f"lookup failed {collect.RETRIES} times"):
        collect.fetch_contributions(fake, ["x"], 1)
    assert fake.sizes == [1] * collect.RETRIES


def contribution(total: int, private: int) -> dict[str, Any]:
    return {"contributionCalendar": {"totalContributions": total}, "restrictedContributionsCount": private}


def test_rank_orders_by_public_contributions_and_drops_vanished_users() -> None:
    users = [
        {"id": "a", "login": "a", "followers": 5},
        {"id": "b", "login": "b", "followers": 1},
        {"id": "c", "login": "c", "followers": 9},
        {"id": "d", "login": "D", "followers": 9},
    ]
    contributions = {"a": contribution(100, 90), "b": contribution(50, 0), "c": None, "d": contribution(10, 0)}
    ranked, vanished = collect.rank(users, contributions)
    # a and D tie on 10 public contributions; D has more followers
    assert [entry["login"] for entry in ranked] == ["b", "D", "a"]
    assert ranked[2] == {"login": "a", "followers": 5, "public": 10, "private": 90}
    assert vanished == ["c"]


def test_dedupe_keeps_first_occurrence() -> None:
    users = [{"id": "a", "n": 1}, {"id": "b", "n": 2}, {"id": "a", "n": 3}]
    assert collect.dedupe(users) == [{"id": "a", "n": 1}, {"id": "b", "n": 2}]
