"""A minimal GitHub GraphQL client that keeps within GitHub's rate limits.

Every query this project sends asks for rateLimit alongside its data, so the
client always knows how many points are left in the hour. When they run out
it sleeps until GitHub resets them, so a long collection finishes instead of
failing in its second hour. When GitHub's secondary limit (too much server
time in a minute) answers 403 or 429, it waits as long as the response asks;
any other 403 (a token without access) fails at once.

The token comes from GH_TOKEN: in GitHub Actions the GH_STATS_TOKEN secret,
on a laptop `GH_TOKEN=$(gh auth token)`.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

URL = "https://api.github.com/graphql"
# GitHub itself gives up on a query after about 10 seconds and answers 502;
# this only bounds a connection that stops answering altogether.
SOCKET_TIMEOUT = 60
# How long to wait before asking again after a 403/429 that names no time.
SECONDARY_WAIT = 60
# Seconds added to a reset time, so the request lands after the reset.
RESET_SLACK = 5
RATE_LIMIT_FIELDS = "rateLimit { cost remaining resetAt }"
# Statuses GitHub answers when a query ran too long or the service hiccuped:
# the query itself is fine and may succeed when asked again or split smaller.
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})


class TransientError(Exception):
    """The request failed in a way that may succeed when retried or made smaller."""


class QueryError(Exception):
    """GitHub rejected the query itself; retrying cannot help."""


class Client:
    def __init__(self, token: str) -> None:
        self.token = token
        self.requests = 0
        self.points = 0
        # query() is called from several threads at once.
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls) -> Client:
        token = os.environ["GH_TOKEN"]
        if not token:
            # What an unset Actions secret looks like: GH_TOKEN set to "".
            raise RuntimeError("GH_TOKEN is empty (in Actions: is the collect environment's GH_STATS_TOKEN secret set?)")
        return cls(token)

    def query(self, text: str, variables: dict[str, Any]) -> dict[str, Any]:
        """Run a query whose top level includes RATE_LIMIT_FIELDS.

        Returns the full response body: "data", and "errors" when GitHub
        answered only part of it (a node that no longer exists, a field that
        timed out). Judging those per-node errors is the caller's business.
        Raises TransientError for timeouts and 5xx, QueryError when there is
        no data at all.
        """
        while True:
            body = self._post(text, variables)
            if body is not None:
                break
        data = body.get("data")
        if data is None:
            errors = body.get("errors")
            if _all_transient(errors):
                raise TransientError(json.dumps(errors))
            raise QueryError(json.dumps(errors))
        rate = data["rateLimit"]
        with self._lock:
            self.requests += 1
            self.points += rate["cost"]
        if rate["remaining"] < rate["cost"] * 2:
            reset = dt.datetime.fromisoformat(rate["resetAt"])
            seconds = (reset - dt.datetime.now(dt.UTC)).total_seconds() + RESET_SLACK
            if seconds > 0:
                logger.info("rate limit: %d points left, sleeping %.0fs until %s", rate["remaining"], seconds, reset)
                time.sleep(seconds)
        return body

    def _post(self, text: str, variables: dict[str, Any]) -> dict[str, Any] | None:
        """One HTTP round trip. None means: secondary rate limit, already waited, ask again."""
        request = urllib.request.Request(
            URL,
            data=json.dumps({"query": text, "variables": variables}).encode(),
            headers={
                "Authorization": f"bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "gh-stats",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=SOCKET_TIMEOUT) as response:
                body: dict[str, Any] = json.load(response)
                return body
        except urllib.error.HTTPError as error:
            text = error.read().decode(errors="replace")
            if error.code in {403, 429} and ("rate limit" in text.lower() or "Retry-After" in error.headers):
                wait = int(error.headers.get("Retry-After", SECONDARY_WAIT))
                logger.info("secondary rate limit (HTTP %d), sleeping %ds", error.code, wait)
                time.sleep(wait)
                return None
            if error.code in TRANSIENT_STATUSES:
                raise TransientError(f"HTTP {error.code}") from error
            raise RuntimeError(f"HTTP {error.code} from GitHub: {text}") from error
        except TimeoutError as error:
            raise TransientError("socket timeout") from error
        except (urllib.error.URLError, ConnectionError) as error:
            # A dropped or refused connection: the network, not the query.
            raise TransientError(f"connection failed: {error}") from error


def _all_transient(errors: list[dict[str, Any]] | None) -> bool:
    """Whether every error is one GitHub reports for a query that took too long or broke on its side.

    "Something went wrong while executing your query" is GitHub's answer when
    a query fails inside GitHub; the same query usually passes when asked again.
    """
    if not errors:
        return False
    return all(_transient(error) for error in errors)


def _transient(error: dict[str, Any]) -> bool:
    message = error.get("message", "").lower()
    return "timeout" in message or "something went wrong" in message or error.get("type") == "INTERNAL"
