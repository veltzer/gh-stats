# gh-stats

Every GitHub user of a country, ranked by public contributions over the
last year, collected weekly and published at
<https://veltzer.github.io/gh-stats/>.

It does what
[gayanvoice/top-github-users](https://github.com/gayanvoice/top-github-users)
does, without its limits: that list reads one GitHub search, which stops at
1,000 results sorted by followers, so it only ever holds the ~1,000 most
followed users of a country, and anyone with fewer followers is missing
however much they contribute. This one lists everyone.

## How it works

`scripts/collect.py` reads the countries from `gh_stats.toml`. For each:

1. **Find everyone.** A search for users whose profile location matches any
   of the country's terms (`location:israel location:"tel aviv" ...`;
   GitHub ORs them). Search returns at most 1,000 results per query, so the
   query is cut into account-creation date ranges, halved until every range
   holds at most 1,000 users, and each range is read in full.
2. **Count contributions.** Each user's `contributionsCollection` for the
   365 days before the run's day, ten users per GraphQL request, three requests in flight: larger requests run past the
   ~10 seconds GitHub allows a query. A request that fails anyway is halved
   and retried, down to a single user. For a few users GitHub fails to
   count a whole year every time, however often it is asked
   (`RESOURCE_LIMITS_EXCEEDED`, or "Something went wrong while executing
   your query"). Their year is counted in halves, down to single days; a
   day GitHub fails on even alone is left out, and the page shows that
   user's counts as "≥". More than 30 days left out of one user means GitHub
   is failing in general, and the run fails rather than publish holes.
3. **Write** `data/<country>.json`, every user sorted by public
   contributions, `data/<country>.top.json`, the first 100 of them
   (`scripts/top.py`), and `data/index.json`.

*Public contributions* are the profile calendar's total minus
`restrictedContributionsCount`, the part made in private repositories.

The page (`web/`) is static HTML, CSS and JavaScript: a sortable,
filterable table of the first 100 users. It loads only
`data/<country>.top.json`, since the file of everyone is megabytes to
download and tens of thousands of rows to draw; that file stays on the site
for whoever wants all of it.

`?user=<login>` in the address highlights that user's row and scrolls to it
(<https://veltzer.github.io/gh-stats/?user=veltzer>), for a link from a
user's own site to their place in the table. It marks only a user who is
among the first 100.

## Running it

`.github/workflows/collect.yml` runs every Sunday and on demand ("Run
workflow" on the Actions tab), and deploys `web/` and the data to GitHub
Pages. `build.yml`, run on every push, only checks the code.

A change to the page does not wait for a collection: `page.yml` runs on
every push that touches `web/` (and on demand), takes the data files off the
live site, makes the top-100 files from them again, puts the current `web/`
beside them and deploys that, in under a minute.

It collects with a fine-grained personal access token, the secret
`GH_STATS_TOKEN` of the repository's `collect` environment (so only the
collect job can read it): read-only access to public repositories, no
permissions, since everything it reads is public. The original is in pass(1)
at `keys/github.com.gh-stats`. A personal token may spend 5,000 GraphQL
points an hour, and a run of ~35,000 users needs about 4,000. What bounds a
run is GitHub's secondary limit on server time per minute: three requests in
flight stay under it, at ~1,700 requests an hour, so a run takes about two
hours. (The workflow's own `GITHUB_TOKEN` would need no secret, but its
1,000 points an hour would stretch a run to about 4 hours, close to the
6-hour limit of a job.) To replace
the token:

```bash
pass show keys/github.com.gh-stats | head -n 1 | gh secret set GH_STATS_TOKEN --env collect --repo veltzer/gh-stats
```

To try it locally, inside the repo's venv:

```bash
GH_TOKEN=$(gh auth token) scripts/collect.py --out out/site --limit 200
cp web/index.html web/app.js web/style.css out/site/
python -m http.server -d out/site
```

`--limit` stops each country at that many users; the page says so.

## Adding a country

Add a `[[country]]` table to `gh_stats.toml` with a `key`, a `name` and
location `terms`. Each country adds to the run time in proportion to its
users, and the job must stay under 6 hours.

## Build

`rsconstruct build` lints and tests: ruff, pyrefly and pytest for the
scripts, oxlint, tidy and biome for the page, and the workflow, TOML, YAML
and Markdown checkers.
