# Migration Crash Test

Runs a Postgres migration on a production-sized copy of the schema while simulated users read and write. It measures how many requests the migration blocks and which statement caused it. Optionally, an AI agent (Groq) rewrites the migration, re-runs it, and keeps a rewrite only if it is *proven*: fewer blocked requests, the same final schema and the same data. It ships as a CLI, a composite GitHub Action and a small dashboard.

## Layout

| Path | What it is |
|---|---|
| `crashtest.py` | The whole tool: seeding, traffic, measurement, the agent, outputs and the CLI. A single file on purpose, because `action.yml` runs it straight from the action's checkout. |
| `test_crashtest.py` | The self-check: one runnable script of plain `assert`s against a real Postgres. |
| `action.yml` | A composite GitHub Action. It starts `postgres:17` with `docker run`, tests the `.sql` files a pull request adds, comments on the PR, and posts one-click suggestions. |
| `dashboard/app.py` | The report dashboard. Python's standard library, SQLite and Chart.js from cdnjs. No pip dependencies. Has a `Dockerfile`. |
| `benchmark/` | 14 migrations (`danger_*` are known to lock; `safe_*` are controls), `run.py`, and the generated `RESULTS.md` and `results.json`. |
| `examples/` | A small schema and migrations for trying the tool by hand. |

## Commands

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pgserver   # pgserver = bundled local Postgres
.venv/bin/python test_crashtest.py                                            # self-check, about 1 minute
.venv/bin/python crashtest.py examples/schema.sql examples/add_index.sql --rows 2000000 [--fix]
PYTHONUNBUFFERED=1 .venv/bin/python benchmark/run.py --rows 5000000 [--fix]   # about 45 minutes with --fix
cd dashboard && DASHBOARD_TOKEN=dev DATA_DIR=/tmp PORT=8765 python app.py
```

- With no `DATABASE_URL`, everything uses `pgserver`, with its data in `./.pgdata`.
- `--fix` needs `GROQ_API_KEY`, and `GROQ_MODEL` (default `openai/gpt-oss-120b`) changes the model. Never print, log or commit the key.
- **Never run the self-check while a CLI or benchmark run is going.** They share the same local Postgres, and the self-check drops the `crashtest_*` databases and stops the server, which kills the other run.

## How it works (`crashtest.py`)

1. **`seed()`** creates the `crashtest_tpl` database, runs the schema one statement at a time, and fills every table with `generate_series`. Each value comes from the column type through `FILL`; integers are `g`, so foreign keys into seeded tables stay valid. It returns the traffic targets: tables with a single-column primary key.
2. **`crash_test()`** copies the template to `crashtest_run` (`CREATE DATABASE ... TEMPLATE`, which takes seconds). It starts `workers` traffic threads plus a lock sampler, waits `settle` seconds, runs the migration, waits again, then measures.
   - **Traffic is open-loop.** Requests arrive at a fixed `rps` from a shared `itertools.count`, and each one's latency is timed from its *scheduled arrival*. This avoids coordinated omission, which hides the queue that builds behind a lock. Don't change it to closed-loop: blocked counts collapse.
   - Each worker does 70% `SELECT * WHERE pk = ?` and 30% `UPDATE SET col = col WHERE pk = ?`. **Updates write each value back to itself, and the data check depends on that.**
   - `prepare_threshold=None` on traffic connections, because type changes break cached plans.
   - A request is *blocked* if it waits more than `slow_ms` (default 200). **`steps`** blames each blocked request on the statement that was running when it arrived.
3. **`apply()`** runs the migration like migration tools do: one transaction, unless it contains `CONCURRENTLY` or a `-- no-transaction` line (the sqlx convention), in which case each statement runs on its own. Statements are split with `sqlparse`, so `DO $$ ... $$` blocks stay whole.
4. **Proof.** `fingerprint()` compares columns, types, nullability, defaults, index definitions with names removed, and constraint definitions. `data_fingerprint()` takes a row count plus the `sum(hashtext(...))` of every row, with columns in **name** order, so a recreated column still matches. `proven(r)` means no error, the same schema and the same data.
5. **The agent: `fix()`.**
   - A single-statement migration is rewritten whole (`TASK_WHOLE`).
   - A migration with several statements goes to **`fix_steps()`**, which rewrites only the blocking statements, worst first. `assemble()` stitches the rewrite back in, and the result is still run and checked as a whole migration.
   - Every attempt goes through `check()`. The feedback (errors, a different schema or data, WORSE, the worst step) goes back into the next prompt.
   - `ask_ai()` calls Groq's OpenAI-compatible API through `urllib`. It needs a `User-Agent` header (Groq's firewall), uses `certifi` (python.org's macOS Python has no root certificates), and retries 429s.
6. **`quiet_times()`**: when no proven rewrite exists, it re-measures at lower traffic, or at the quietest hour given by `--hourly-rps`.
7. **Outputs:**
   - `--json`, the full report, with the internal `schema` and `data` keys removed.
   - `--markdown`, the PR comment.
   - `--dashboard URL`, which posts the report with `DASHBOARD_TOKEN`.
   - `--suggest`, which posts GitHub review suggestions and needs `GH_TOKEN`, `GITHUB_REPOSITORY`, `PR_NUMBER` and `HEAD_SHA`.
   - Exit code 1 if any original migration blocked or failed.

## Conventions

- Minimal code and few files. Use the standard library first. The only runtime dependencies are `psycopg[binary]`, `certifi` and `sqlparse`; the dashboard has none. Don't add a dependency for something a few lines can do.
- Known shortcuts are marked with `ponytail:` comments that name the limitation and how to remove it:
  - the action doesn't support file names with spaces;
  - duplicate suggestions are only checked against the first 100 review comments;
  - tables with only generated columns stay empty.
- **Every new behaviour gets an `assert` in `test_crashtest.py`.** Tests use 10,000 rows and short `settle` times. The agent is tested by replacing `ct.ask_ai` with a stand-in, so no AI key is needed.
- AI output is untrusted text: escape it in HTML (`html.escape`) and in the PR comment.
- The dashboard requires `DASHBOARD_TOKEN` for `POST /api/runs`, compared with `secrets.compare_digest`, and has a 5 MB body limit.
- UI text: no line that ends with one or two words alone. The dashboard uses `text-wrap: balance/pretty`; keep that for any new text.
