# Cheap incremental runs

A proposal, written 2026-12-24. Nothing here is built yet, and the time
estimates are derived from the request rate in `README.md`, not measured.

## Summary

gh-stats has no incremental run: every collection counts all 33,304 users
again and takes about 2 hours. The proposal is a refresh that counts only
the first N users of the previous ranking, which for N = 3,000 is about 300
requests and an estimated 11 minutes.

The page shows only the top 100, so a refresh of the previous top few
thousand keeps it almost exactly right. The weekly full run stays as the
source of truth and corrects whatever a refresh missed.

## What a full run costs today

The one completed run of `collect.yml`, on 2026-12-13, took 1 hour 55
minutes for 33,304 users in Israel. It has two phases:

1. **Search.** Find every user whose location matches the country's terms,
   cut into account-creation date ranges of at most 1,000 users. This is the
   small part.
2. **Count.** Ask for each user's contributions over 365 days, 10 users per
   GraphQL request, 3 requests in flight. That is about 3,330 requests, and
   it is nearly all of the run time.

The bound is GitHub's secondary limit on server time per minute, not the
point budget. Three requests in flight give about 1,700 requests an hour;
five hit HTTP 403 within a minute. A run spends about 4,000 of the token's
5,000 GraphQL points an hour.

So the cost of a run is proportional to the number of users counted.
Counting fewer users is the only lever that matters.

## The proposal: refresh the previous top N

A refresh skips the search and counts only the users who could plausibly be
in the top 100.

1. Take `data/<country>.json` off the live site, as `page.yml` already does.
2. Take its first N users, the ranking of the last run.
3. Count their contributions for the 365 days before today, with the
   existing batching, halving and retry code.
4. Put the new counts into the full list, leave every other user's counts as
   they were, and sort again.
5. Write `data/<country>.json`, `data/<country>.top.json` and
   `data/index.json`, and deploy.

The top-100 file then holds only freshly counted users over one period, so
the page stays consistent. The file of everyone becomes mixed: the first N
are fresh, the rest date from the last full run, and the file must say so.

A user GitHub no longer returns is dropped from the list, as a full run
does.

## Choosing N

N = 3,000 is the suggested default: a user at that rank would have to add
about 3,050 public contributions between full runs to reach the top 100.

The figures are from the 2026-12-13 data, where rank 100 has 3,162 public
contributions. Time is API time at about 1,700 requests an hour; a job adds
about a minute of setup.

| N                 | Public contributions at rank N | Gain needed to reach rank 100 | Requests | Estimated time |
| ----------------- | ------------------------------ | ----------------------------- | -------- | -------------- |
| 1,000             | 480                            | 2,682                         | 100      | 4 min          |
| 3,000             | 109                            | 3,053                         | 300      | 11 min         |
| 5,000             | 44                             | 3,118                         | 500      | 18 min         |
| 33,304 (full run) | 0                              | none missed                   | 3,330    | 1 h 55 min     |

Going past 3,000 buys little: the gain a user needs barely moves, because
the ranking is already flat there. Of the 33,304 users, 17,149 had no
contributions at all in the year.

The top N are the most active users, and their requests are the slow ones,
up to about 6 seconds each. The estimates may be somewhat low for that
reason.

## What a refresh misses

A refresh only knows the users of the last full run, so three kinds of user
stay invisible until the next one:

- **New accounts.** An account created after the last full run is not in the
  list.
- **New locations.** An existing account that sets an Israeli location is
  found only by the search.
- **Bursts from below N.** An account that goes from few contributions to
  thousands in days. These exist: the first place of 2026-12-13 has 39,937
  contributions on an account created in July 2026.

It also keeps users it should drop: someone in the top N who removes their
Israeli location stays listed until the next full run.

New accounts can be covered cheaply. The same location search limited to
`created:>` the date of the last full run returns a few pages at most, and
those users join the refresh. The other cases wait for the weekly full run,
at most 7 days.

## Alternatives considered

**A per-day delta.** Store each user's count per day, and on each run fetch
only the new days and drop the days that left the 365-day window. It is not
recommended:

- It still needs one lookup per user, so 33,304 users are still queried.
  Short periods may allow larger batches, but that is unmeasured.
- It needs 365 numbers per user stored between runs, about 12 million values
  for Israel.
- Past days change: backdated commits, repositories made private or deleted.
  The stored days drift from what GitHub reports, and only a full run
  repairs it.

**Skipping inactive users.** Count only the 16,155 users who had any
contribution last time. It halves the user count but saves less than half
the time, since requests for inactive users are the fast ones. It also
misses anyone who becomes active, the same weakness as the refresh for a
much smaller saving.

**More requests in flight.** Not possible: five in flight already hit
GitHub's secondary limit.

## Implementation sketch

**User ids.** The contributions query takes GitHub node ids, and `rank()` in
`scripts/collect.py` removes `id` from what it writes. The published file
therefore cannot drive a refresh as it stands. Two ways out:

- Keep `id` in `data/<country>.json`. Ids are stable across renames, and the
  existing query works unchanged. The first refresh then needs one full run
  after the change.
- Look users up by login with aliased `user(login:)` fields. It works on
  today's data, but a renamed user is lost.

Keeping the id is the better choice.

**`scripts/collect.py`.** A `--refresh N` option with `--from <data dir>`,
the previous data. It reuses `fetch_contributions` and `rank`; the new code
is the merge of fresh counts into the previous list. The query can also
return the profile fields (name, followers, location), so those refresh too.

**Data format.** Each country's file gains two fields: `refreshed`, the
number of users counted in this run (`null` for a full run), and `full`, the
date and period of the last full run. `period` and `generated` describe the
refreshed users.

**The page.** `web/app.js` already prints the period and the collection
date. After a refresh it adds the date of the last full run, as it does for
a trial run with `--limit`.

**Workflow.** A `refresh` job, either in `collect.yml` behind a
`workflow_dispatch` input or as its own `refresh.yml`:

- It fetches the live data with the step `page.yml` uses, and fails if the
  data is missing or malformed, so the site keeps what it has.
- It runs in the `collect` environment for `GH_STATS_TOKEN` and in the
  `collect` concurrency group, so it never deploys over a full run.
- It spends about 300 points of the 5,000 an hour.

**Tests.** `rank` and `fetch_contributions` take their GitHub access as
functions, so the merge can be tested the same way, without the network.

## Open questions

- Which N: 3,000 as suggested, or smaller for a faster run?
- How often: on demand only, or scheduled daily between the Sunday full
  runs?
- Should a refresh also search for accounts created since the last full run?
- Keep `id` in the published data, or look users up by login?
- One workflow with an input, or a separate `refresh.yml`?
- How long does a refresh of 3,000 really take? Measure on the first run and
  correct the table.
