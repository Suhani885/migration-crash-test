# Migration Crash Test

**Other tools guess. We measure.**

A one-line database migration can lock a table and take your app offline. Linters read the SQL and guess. This tool runs your migration on a copy of your database with production-sized data while simulated users keep reading and writing. It tells you how many of their requests were blocked, for how long, and which statement caused it.

With an AI key, an agent then rewrites the migration (for a migration with several statements, only the statements that block users, worst first), runs the rewrite under the same traffic, and keeps going until nothing is blocked. Every rewrite is checked to leave **the same final schema and the same data** as your original: a row count and checksum of every table. A "fix" can't cheat by doing less or by losing rows. On a pull request, the proven rewrite arrives as a GitHub suggestion that you apply with one click.

**Benchmark:** on 14 common migrations at 2 million rows, the AI made 7 of the 8 that blocked users safe (6 to zero blocked requests), cutting blocked requests by 92%, with 0 false alarms on the 4 safe controls. The checks also rejected AI rewrites that changed the wrong rows or left the schema different. See [benchmark/RESULTS.md](benchmark/RESULTS.md).

Real result on 5 million rows:

```
🔴 Original migration blocked 2,003 of 2,031 user requests (worst wait 10,106 ms)
🤖 Attempt 1: add a bigint column, backfill it in batches, then a short final rename
🟠 blocked 53 of 4,439 user requests (worst wait 455 ms) (final schema matches ✓)
✅ Best rewrite (attempt 1): 2,003 → 53 blocked requests.
```

## On every pull request (GitHub Action)

Add `.github/workflows/crashtest.yml`:

```yaml
name: Migration crash test
on:
  pull_request:
    paths: ["db/migrations/**"]
permissions:
  contents: read
  pull-requests: write
  issues: write
jobs:
  crashtest:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: Suhani885/migration-crash-test@main
        with:
          schema: db/schema.sql          # your tables, read from the base branch
          migrations: db/migrations      # new .sql files in the PR are tested
          rows: 5000000
          groq-api-key: ${{ secrets.GROQ_API_KEY }}            # optional: AI rewrites
          dashboard-url: ${{ vars.CRASHTEST_DASHBOARD_URL }}   # optional
          dashboard-token: ${{ secrets.CRASHTEST_DASHBOARD_TOKEN }}
```

The action starts Postgres 17 on the runner, tests each migration the pull request adds, and comments on the pull request with the numbers, the statement at fault and the AI's safer SQL. When there's a proven rewrite, it also posts it as a **suggested change** on the migration file, so you can apply it with **Commit suggestion**. The check fails if a migration blocks users.

Rewrites that must commit in batches start with a `-- no-transaction` line, the same convention [sqlx](https://github.com/launchbadge/sqlx) uses. If your migration tool wraps every file in a transaction, run those statements separately. Prisma migrations (`prisma/migrations/*/migration.sql`) work as they are: set `migrations: prisma/migrations`.

## From the command line

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pgserver
.venv/bin/python crashtest.py examples/schema.sql examples/add_index.sql --rows 5000000
```

- **Database:** with no `DATABASE_URL`, it starts a throwaway local Postgres through `pgserver`. Otherwise it uses `DATABASE_URL`, which must allow creating databases.
- **Several migrations:** list them in order. Each one is tested on top of the ones before it.
- **AI rewrites:** add `--fix` and set `GROQ_API_KEY` (free from the [Groq console](https://console.groq.com/keys)). The default model is `openai/gpt-oss-120b`; set `GROQ_MODEL` to change it.
- **When there's no safe rewrite:** it measures the migration again at lower traffic, so you can see how much less it hurts at a quiet time. Pass `--hourly-rps` (24 comma-separated numbers of requests a second from 00:00 UTC; the action's `hourly-rps` input) and it tests your quietest hour and names it.
- **Outputs:** `--json report.json` (everything, including a timeline), `--markdown comment.md` (the pull-request comment), `--dashboard URL` (sends the report, needs `DASHBOARD_TOKEN`).
- **Exit code:** `1` if any migration blocked requests or failed.

## Dashboard

`dashboard/` is a small app with no dependencies: Python's standard library, SQLite, and Chart.js from a CDN. It stores reports and shows each run with a chart of blocked requests over time, your migration against the AI's rewrite, and what each step did.

```bash
cd dashboard && DASHBOARD_TOKEN=pick-a-long-secret python app.py   # or: docker build -t crashtest-dash .
```

Environment variables: `DASHBOARD_TOKEN` (required to receive reports), `PORT` (default 8080), `DATA_DIR` (where `runs.db` lives), and `PUBLIC_URL` (optional, used in links).

## How it measures

1. Copies your schema and fills every table with fake rows (`--rows`), choosing values from each column's type.
2. Users arrive at a fixed rate (`--rps`, default 200 per second): 70% reads and 30% updates, by primary key, on every table. Requests keep arriving while the database is stuck, and each one's wait is timed from when it arrived, as with real users. This avoids "coordinated omission", which hides queues.
3. Runs the migration the way migration tools do: in one transaction, unless it uses `CONCURRENTLY` or has a `-- no-transaction` line.
4. A request slower than `--slow-ms` (default 200 ms) counts as blocked. Each blocked request is blamed on the statement that was running when it arrived. It also samples `pg_stat_activity` for requests stuck waiting on a lock.

5. For AI rewrites, it compares the final schema (columns, types, nullability, defaults, indexes and constraints, ignoring names) and the data (row count and an order-independent hash of each table's rows, with columns hashed in name order) with the original's.

`python test_crashtest.py` runs the self-check. `python benchmark/run.py --rows 2000000 [--fix]` runs the benchmark.
