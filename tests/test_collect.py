"""Tests for the search slicing, the batch halving and the ranking in collect.py, against fake GitHub answers."""

from __future__ import annotations

import datetime as dt
import json
import re
import time
from typing import TYPE_CHECKING, Any

import pytest

import collect
import ghapi
import top

if TYPE_CHECKING:
    import pathlib


def make_users(count: int, day: dt.date) -> list[dict[str, Any]]:
    return [{"id": f"{day.isoformat()}-{i}", "login": f"u{day.isoformat()}-{i}", "followers": i} for i in range(count)]


class Flaky:
    """Wraps a fake GitHub call so its first `failures` calls fail in passing."""

    def __init__(self, inner: FakeSearch, failures: int) -> None:
        self.inner = inner
        self.failures = failures

    def __call__(self, query: str, after: str | None) -> collect.Page:
        if self.failures:
            self.failures -= 1
            raise ghapi.TransientError("Something went wrong")
        return self.inner(query, after)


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


def test_search_retries_a_page_that_fails_in_passing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collect, "RETRY_WAIT", 0)
    monkeypatch.setattr(collect, "PERIOD_WAIT", 0)
    users = collect.search_users(Flaky(FakeSearch({DAY: 250}), 2), "q", DAY, DAY, None)
    assert len(users) == 250


def test_search_stops_at_the_limit() -> None:
    per_day = {DAY + dt.timedelta(days=d): 300 for d in range(10)}
    users = collect.search_users(FakeSearch(per_day), "q", DAY, DAY + dt.timedelta(days=9), 50)
    assert len(users) == 50


START = dt.datetime(2025, 1, 1, tzinfo=dt.UTC)
PERIOD = (START, START + dt.timedelta(days=365))


class FakeBatch:
    """Answers contribution lookups: one contribution per user per day of the period.

    Batches larger than max_size fail like a GitHub timeout. For the users in
    heavy, GitHub refuses any period longer than max_days or containing a
    day in refused, like RESOURCE_LIMITS_EXCEEDED.
    """

    def __init__(
        self,
        max_size: int,
        gone: frozenset[str] = frozenset(),
        heavy: frozenset[str] = frozenset(),
        max_days: int = 365,
        refused: frozenset[dt.date] = frozenset(),
        error: type[ghapi.TransientError] = collect.ResourceLimitError,
    ) -> None:
        self.max_size = max_size
        self.gone = gone
        self.heavy = heavy
        self.max_days = max_days
        self.refused = refused
        self.error = error
        self.sizes: list[int] = []

    def __call__(self, ids: list[str], period: collect.Period) -> dict[str, collect.Counts | None]:
        self.sizes.append(len(ids))
        if len(ids) > self.max_size:
            raise ghapi.TransientError("timeout")
        start, end = period
        days = (end - start).days
        if self.heavy.intersection(ids):
            covered = {(start + dt.timedelta(days=d)).date() for d in range(days)}
            if days > self.max_days or covered & self.refused:
                raise self.error("too much")
        return {i: None if i in self.gone else {"total": days, "private": 0} for i in ids}


def test_contributions_come_back_for_every_id() -> None:
    ids = [str(i) for i in range(25)]
    fake = FakeBatch(max_size=10)
    result = collect.fetch_contributions(fake, ids, PERIOD, 1)
    assert result == {i: {"total": 365, "private": 0} for i in ids}
    assert fake.sizes == [10, 10, 5]


def test_failing_batches_are_halved() -> None:
    ids = [str(i) for i in range(10)]
    fake = FakeBatch(max_size=3)
    result = collect.fetch_contributions(fake, ids, PERIOD, 1)
    assert set(result) == set(ids)
    assert fake.sizes == [10, 5, 2, 3, 5, 2, 3]


def test_workers_share_the_ids_and_results_merge() -> None:
    ids = [str(i) for i in range(47)]
    fake = FakeBatch(max_size=10)
    result = collect.fetch_contributions(fake, ids, PERIOD, 3)
    assert result == {i: {"total": 365, "private": 0} for i in ids}
    assert sum(fake.sizes) == 47


def test_a_user_github_fails_on_every_day_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collect, "RETRY_WAIT", 0)
    monkeypatch.setattr(collect, "PERIOD_WAIT", 0)
    fake = FakeBatch(max_size=0)
    with pytest.raises(RuntimeError, match=f"would not count over {collect.MAX_MISSING_DAYS} days"):
        collect.fetch_contributions(fake, ["x"], PERIOD, 1)


def test_a_period_that_keeps_failing_in_passing_is_split(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collect, "RETRY_WAIT", 0)
    monkeypatch.setattr(collect, "PERIOD_WAIT", 0)
    refused = frozenset({dt.date(2025, 11, 20)})
    fake = FakeBatch(max_size=10, heavy=frozenset({"h"}), refused=refused, error=ghapi.TransientError)
    result = collect.fetch_contributions(fake, ["h"], PERIOD, 1)
    assert result == {"h": {"total": 364, "private": 0, "missing_days": 1}}


def test_a_user_too_heavy_for_a_year_is_counted_in_parts() -> None:
    fake = FakeBatch(max_size=10, heavy=frozenset({"h"}), max_days=40)
    result = collect.fetch_contributions(fake, ["a", "h"], PERIOD, 1)
    # the pair fails as a whole, so each is then looked up alone
    assert result == {user: {"total": 365, "private": 0, "missing_days": 0} for user in ("a", "h")}


def test_days_github_refuses_even_alone_are_left_out() -> None:
    refused = frozenset({dt.date(2025, 3, 3), dt.date(2025, 7, 7)})
    fake = FakeBatch(max_size=10, heavy=frozenset({"h"}), refused=refused)
    result = collect.fetch_contributions(fake, ["h"], PERIOD, 1)
    assert result == {"h": {"total": 363, "private": 0, "missing_days": 2}}


def contribution(total: int, private: int, missing_days: int = 0) -> collect.Counts:
    return {"total": total, "private": private, "missing_days": missing_days}


def test_rank_orders_by_public_contributions_and_drops_vanished_users() -> None:
    users = [
        {"id": "a", "login": "a", "followers": 5},
        {"id": "b", "login": "b", "followers": 1},
        {"id": "c", "login": "c", "followers": 9},
        {"id": "d", "login": "D", "followers": 9},
    ]
    contributions = {"a": contribution(100, 90), "b": contribution(50, 0), "c": None, "d": contribution(10, 0, 3)}
    ranked, vanished = collect.rank(users, contributions)
    # a and D tie on 10 public contributions; D has more followers
    assert [entry["login"] for entry in ranked] == ["b", "D", "a"]
    assert ranked[2] == {"login": "a", "followers": 5, "public": 10, "private": 90}
    assert ranked[1]["missing_days"] == 3
    assert vanished == ["c"]


def test_dedupe_keeps_first_occurrence() -> None:
    users = [{"id": "a", "n": 1}, {"id": "b", "n": 2}, {"id": "a", "n": 3}]
    assert collect.dedupe(users) == [{"id": "a", "n": 1}, {"id": "b", "n": 2}]


def test_one_failing_worker_stops_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collect, "RETRY_WAIT", 0)
    monkeypatch.setattr(collect, "PERIOD_WAIT", 0)
    calls: list[list[str]] = []

    def batch(ids: list[str], period: collect.Period) -> dict[str, collect.Counts | None]:
        calls.append(ids)
        if "bad" in ids:
            raise ghapi.TransientError("timeout")
        time.sleep(0.01)
        return {i: {"total": (period[1] - period[0]).days, "private": 0} for i in ids}

    # Two workers of 1,000 users, 100 batches each; worker 0's first user always fails.
    share0 = ["bad", *[f"a{i}" for i in range(999)]]
    share1 = [f"b{i}" for i in range(1000)]
    ordered = [user for pair in zip(share0, share1, strict=True) for user in pair]
    with pytest.raises(RuntimeError, match="would not count"):
        collect.fetch_contributions(batch, ordered, PERIOD, 2)
    # Without the stop, both workers would finish: about 200 good batches.
    assert len([c for c in calls if "bad" not in c]) < 100


def test_top_file_holds_the_first_users_and_the_total(tmp_path: pathlib.Path) -> None:
    users = [{"login": f"u{i}", "public": 1000 - i} for i in range(top.TOP + 50)]
    (tmp_path / "index.json").write_text(json.dumps([{"key": "here"}]))
    (tmp_path / "here.json").write_text(json.dumps({"key": "here", "name": "Here", "users": users}))
    assert top.write_top(tmp_path) == [tmp_path / "here.top.json"]
    written = json.loads((tmp_path / "here.top.json").read_text())
    assert written["users"] == users[: top.TOP]
    assert written["total"] == len(users)
    assert written["name"] == "Here"
