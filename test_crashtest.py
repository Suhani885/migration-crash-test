"""Self-check: python test_crashtest.py (needs DATABASE_URL or pgserver)."""
import os

import crashtest as ct

SCHEMA = open(os.path.join(os.path.dirname(__file__), "examples/schema.sql")).read()
ROWS = 10_000

dsn = os.environ.get("DATABASE_URL") or ct.local_postgres()
targets = ct.seed(dsn, SCHEMA, ROWS)

# Holding an exclusive lock for a second must show up as blocked requests...
locked = ct.crash_test(dsn, targets, ROWS, "LOCK TABLE orders IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(1)", settle=0.5)
assert locked["blocked"] > 0 and locked["worst_wait_ms"] >= 500, locked
assert locked["max_lock_waiters"] > 0, locked

# ...and the same second without the lock must not.
idle = ct.crash_test(dsn, targets, ROWS, "SELECT pg_sleep(1)", settle=0.5)
assert idle["blocked"] == 0 and not idle["error"], idle

# The schema check ignores index names and CONCURRENTLY, but not what is indexed.
a = ct.crash_test(dsn, targets, ROWS, "CREATE INDEX a ON orders (customer_id)", settle=0.2)
b = ct.crash_test(dsn, targets, ROWS, "CREATE INDEX CONCURRENTLY b ON orders (customer_id)", settle=0.2)
c = ct.crash_test(dsn, targets, ROWS, "CREATE INDEX c ON orders (status)", settle=0.2)
assert a["schema"] == b["schema"] != c["schema"]

# The data check: a lost row is caught, while recreating a column with the same
# values (in a different column position) still matches.
assert a["data"] == b["data"] == idle["data"]
lost = ct.crash_test(dsn, targets, ROWS, "DELETE FROM orders WHERE id = 1", settle=0.2)
assert lost["schema"] == idle["schema"] and lost["data"] != idle["data"]
recreated = ct.crash_test(dsn, targets, ROWS, """
    ALTER TABLE orders ADD COLUMN s2 varchar(20); UPDATE orders SET s2 = status;
    ALTER TABLE orders DROP COLUMN status; ALTER TABLE orders RENAME COLUMN s2 TO status;
    ALTER TABLE orders ALTER COLUMN status SET NOT NULL""", settle=0.2)
assert recreated["schema"] == idle["schema"] and recreated["data"] == idle["data"], recreated["error"]

# Dollar-quoted blocks stay whole, and `-- no-transaction` lets them COMMIT between batches.
batched = """-- no-transaction
DO $$ BEGIN FOR i IN 1..3 LOOP UPDATE orders SET status = 'x' WHERE id = i; COMMIT; END LOOP; END $$;
SELECT 1;"""
assert len(ct.statements(batched)) == 2 and ct.no_transaction(batched)
assert not ct.no_transaction("SELECT 1")
assert ct.crash_test(dsn, targets, ROWS, batched, settle=0.2)["error"] is None

# Step mode: only the blocking statement is rewritten, the rest is kept, and the
# whole migration is re-run and checked. A stand-in AI replaces the slow step.
assembled = ct.assemble(["SELECT 1", "-- why: x\n-- no-transaction\nCREATE INDEX CONCURRENTLY q ON orders (id)"], "w")
assert assembled.startswith("-- why: w\n-- no-transaction\n") and assembled.count("why:") == 1, assembled
multi = "ALTER TABLE orders ADD COLUMN z int; LOCK TABLE orders IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(1)"
kw = {"slow_ms": 200, "rps": 200, "workers": 8, "settle": 0.5}
orig = ct.crash_test(dsn, targets, ROWS, multi, **kw)
assert len(orig["steps"]) == 3 and ct.worst_step(orig)["sql"].startswith("SELECT pg_sleep"), orig["steps"]
prompts = []
ct.ask_ai = lambda p: prompts.append(p) or "-- why: don't hold the lock while sleeping\nSELECT 1"
tries = ct.fix(dsn, targets, ROWS, SCHEMA, multi, orig, 2, **kw)
assert "Rewrite ONLY statement 3" in prompts[0]
best = ct.best_attempt(orig, tries)
assert best and best["blocked"] == 0 and "ADD COLUMN z" in best["sql"] and "pg_sleep" not in best["sql"], tries
assert best["why"] == "Statement 3: don't hold the lock while sleeping"

# Quiet times: the same lock at a tenth of the traffic blocks fewer requests.
quiet = ct.quiet_times(dsn, targets, ROWS, multi, orig, **kw)
assert [lv["rps"] for lv in quiet["levels"]] == [20, 67] and quiet["levels"][0]["blocked"] < orig["blocked"]
assert ct.quiet_times(dsn, targets, ROWS, "SELECT 1", orig, [9] * 3 + [2] + [9] * 20, **kw)["hour"] == 3

# A failing migration reports its error instead of crashing.
assert "does not exist" in ct.crash_test(dsn, targets, ROWS, "DROP TABLE nope", settle=0.2)["error"]

# The PR comment and dashboard show a suggested rewrite, with AI text escaped.
import json, sys, tempfile
os.environ["DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "dashboard"))
import app

b.update(sql=b["sql"] if "sql" in b else "CREATE INDEX CONCURRENTLY b ON orders (customer_id)",
         why="Build it <b>concurrently</b>", schema_matches=True)
report = {"repo": "demo/shop", "pr": "7", "rows": ROWS, "rps": 200, "slow_ms": 200, "migrations": [
    {"file": "m.sql", "original": {**locked, "sql": "LOCK TABLE orders"}, "attempts": [b], "best": 0}]}
md = ct.markdown(report, "https://dash/runs/x")
assert "Suggested rewrite" in md and "&lt;b&gt;" in md and "https://dash/runs/x" in md, md
assert "Commit suggestion" not in md and "Commit suggestion" in ct.markdown(report, None, {"m.sql"})
assert "```suggestion\nCREATE INDEX CONCURRENTLY" in ct.suggestion_body(report["migrations"][0])
page = app.run_page("x", "now", json.loads(json.dumps(report)))
assert "Suggested rewrite" in page and "&lt;b&gt;concurrently" in page and "<b>concurrently" not in page

report["migrations"][0].update(best=None, quiet={"hour": 3, "levels": [{"rps": 12, "blocked": 4, "worst_wait_ms": 900}]})
md = ct.markdown(report)
assert "When it hurts least" in md and "03:00 UTC" in md, md
assert "When it hurts least" in app.run_page("x", "now", report)
report["migrations"][0]["quiet"] = {"hour": None, "levels": [{"rps": r, "blocked": 0, "worst_wait_ms": 0} for r in (20, 67)]}
for out in (ct.markdown(report), app.run_page("x", "now", report)):
    assert out.index("67 requests a second") < out.index("20 requests a second"), "quiet levels: highest traffic first"
assert "td.n,th.n" in app.STYLE  # number headers line up with their numbers

print("all checks passed")
