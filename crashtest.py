#!/usr/bin/env python3
"""Migration crash test.

Runs a Postgres migration against a production-sized copy of your schema while
simulated users keep reading and writing, and measures how many of their
requests it blocks. With --fix, an AI agent rewrites the migration, re-runs it,
and keeps going until nothing is blocked, checking the final schema is
identical to what the original migration produced.
"""
import argparse
import html
import itertools
import json
import os
import random
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request

import certifi
import psycopg
import sqlparse
from psycopg import sql
from psycopg.conninfo import make_conninfo

TPL, RUN = "crashtest_tpl", "crashtest_run"
# certifi: python.org's macOS Python ships without root certificates.
SSL = ssl.create_default_context(cafile=certifi.where())

# How to fake each column type. g is the row number, so integer keys are 1..rows
# and foreign keys into other seeded tables stay valid.
FILL = [
    (("smallint",), "g % 32000"),
    (("integer", "bigint"), "g"),
    (("numeric", "real", "double precision"), "round((random() * 1000)::numeric, 2)"),
    (("boolean",), "random() < 0.5"),
    (("timestamp", "date"), "now() - random() * interval '365 days'"),
    (("uuid",), "gen_random_uuid()"),
    (("json", "jsonb"), "json_build_object('n', g)"),
    (("text", "character"), "md5(g::text)"),
]

COLUMNS_SQL = """
SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
       a.attidentity <> '' OR a.attgenerated <> ''
         OR coalesce(pg_get_expr(d.adbin, d.adrelid), '') LIKE 'nextval%'
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY c.oid, a.attnum
"""

PKEYS_SQL = """
SELECT c.relname, a.attname
FROM pg_index i
JOIN pg_class c ON c.oid = i.indrelid
JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
WHERE i.indisprimary AND i.indnatts = 1 AND c.relnamespace = 'public'::regnamespace
"""

WAITERS_SQL = """
SELECT count(*) FROM pg_stat_activity
WHERE datname = current_database() AND wait_event_type = 'Lock'
"""


def connect(dsn, db, **kw):
    return psycopg.connect(make_conninfo(dsn, dbname=db), autocommit=True, **kw)


def fill_expr(coltype):
    if not coltype.endswith("[]"):
        for prefixes, expr in FILL:
            if coltype.startswith(prefixes):
                return f"({expr})::{coltype}"
    return f"NULL::{coltype}"


def seed(dsn, schema_sql, rows):
    """Build a template database with the schema and `rows` fake rows per table.
    Each test run then copies it, which takes seconds instead of re-seeding."""
    with connect(dsn, "postgres") as c:
        c.execute(f"DROP DATABASE IF EXISTS {RUN} WITH (FORCE)")
        c.execute(f"DROP DATABASE IF EXISTS {TPL} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {TPL}")
    with connect(dsn, TPL) as c:
        for s in statements(schema_sql):  # one by one, so earlier CONCURRENTLY migrations work
            c.execute(s)
        tables = {}
        for table, col, coltype, auto in c.execute(COLUMNS_SQL).fetchall():
            cols = tables.setdefault(table, [])
            if not auto:
                cols.append((col, coltype))
        for table, cols in tables.items():
            if not cols:
                continue  # ponytail: tables with only generated columns stay empty
            c.execute(sql.SQL("INSERT INTO {} ({}) SELECT {} FROM generate_series(1, %s) g").format(
                sql.Identifier(table),
                sql.SQL(", ").join(sql.Identifier(col) for col, _ in cols),
                sql.SQL(", ").join(sql.SQL(fill_expr(t)) for _, t in cols),
            ), [rows])
        c.execute("VACUUM ANALYZE")
        # Traffic hits every table with a single-column primary key.
        targets = []
        for table, pk in c.execute(PKEYS_SQL).fetchall():
            others = [col for col, _ in tables.get(table, []) if col != pk]
            if others:
                targets.append((table, pk, others[0]))
    if not targets:
        sys.exit("No table has a single-column primary key plus another column to simulate traffic on.")
    return targets


def traffic(dsn, targets, rows, stop, log, arrivals, begin, rps):
    """One worker serving simulated users: 70% reads, 30% updates, by primary key.

    Users arrive at a fixed rate whether or not the database is stuck, like real
    traffic, and each request's wait is timed from when it arrived. Timing from
    when a worker got round to it would hide the queue that builds up behind a
    lock (the "coordinated omission" mistake)."""
    # prepare_threshold=None: a migration that changes a column type would
    # otherwise break this connection's cached query plans.
    with connect(dsn, RUN, prepare_threshold=None) as c:
        c.execute("SET statement_timeout = '120s'")
        rnd = random.Random()
        while not stop.is_set():
            t0 = begin + next(arrivals) / rps
            if t0 > time.monotonic():  # ahead of schedule: wait for the user to arrive
                time.sleep(t0 - time.monotonic())
                t0 = time.monotonic()  # don't count the OS oversleeping as database time
            table, pk, col = rnd.choice(targets)
            if rnd.random() < 0.7:
                q = sql.SQL("SELECT * FROM {} WHERE {} = %s").format(sql.Identifier(table), sql.Identifier(pk))
            else:
                q = sql.SQL("UPDATE {t} SET {c} = {c} WHERE {pk} = %s").format(
                    t=sql.Identifier(table), c=sql.Identifier(col), pk=sql.Identifier(pk))
            try:
                c.execute(q, [rnd.randint(1, rows)])
                ok = True
            except psycopg.Error:
                ok = False
            log.append((t0, time.monotonic() - t0, ok))


def watch_locks(dsn, stop, out):
    with connect(dsn, RUN) as c:
        while not stop.is_set():
            out.append((time.monotonic(), c.execute(WAITERS_SQL).fetchone()[0]))
            time.sleep(0.05)


def statements(migration):
    stripped = sqlparse.format(migration, strip_comments=True)
    return [s.rstrip(";").strip() for s in sqlparse.split(stripped) if s.rstrip(";").strip()]


def no_transaction(migration):
    """Like migration tools: a `-- no-transaction` line (or CONCURRENTLY, which
    Postgres forbids inside a transaction) runs each statement on its own."""
    return bool(re.search(r"^\s*--\s*no-transaction\b", migration, re.M | re.I)
                or "concurrently" in migration.lower())


def apply(c, migration, steps):
    """Runs the migration, recording [sql, start, end] per statement in `steps`."""
    def run(s):
        t = time.monotonic()
        c.execute(s)
        steps.append([s, t, time.monotonic()])

    stmts = statements(migration)
    if no_transaction(migration):
        for s in stmts:
            run(s)
    else:
        with c.transaction():
            for s in stmts:
                run(s)


def fingerprint(c):
    """The final schema, ignoring object names, so a rewrite can be checked
    against the original without being penalised for naming."""
    cols = c.execute("""
        SELECT table_name, column_name, data_type, is_nullable, column_default
        FROM information_schema.columns WHERE table_schema = 'public'""").fetchall()
    idx = c.execute(r"""
        SELECT i.indrelid::regclass::text,
               regexp_replace(pg_get_indexdef(i.indexrelid), ' INDEX \S+ ON ', ' INDEX ON '),
               i.indisvalid
        FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid
        WHERE t.relnamespace = 'public'::regnamespace""").fetchall()
    cons = c.execute("""
        SELECT conrelid::regclass::text, contype::text, pg_get_constraintdef(oid), convalidated
        FROM pg_constraint WHERE connamespace = 'public'::regnamespace""").fetchall()
    return [sorted(map(list, x)) for x in (cols, idx, cons)]


def data_fingerprint(c):
    """Row count and an order-independent hash of each table's contents. Columns
    are hashed in name order, so a rewrite that recreates a column still matches."""
    tables = {}
    for table, col in c.execute("""
            SELECT c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
            WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
              AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY 1, 2""").fetchall():
        tables.setdefault(table, []).append(col)
    out = {}
    for table, cols in tables.items():
        row = sql.SQL(", ").join(sql.SQL("coalesce({}::text, '∅')").format(sql.Identifier(x)) for x in cols)
        count, total = c.execute(sql.SQL(
            "SELECT count(*), coalesce(sum(hashtext(concat_ws('|', {}))::bigint), 0) FROM {}"
        ).format(row, sql.Identifier(table))).fetchone()
        out[table] = [count, int(total)]
    return out


def crash_test(dsn, targets, rows, migration, slow_ms=200, rps=200, workers=8, settle=2.0):
    with connect(dsn, "postgres") as c:
        c.execute(f"DROP DATABASE IF EXISTS {RUN} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {RUN} TEMPLATE {TPL}")

    stop, log, waits = threading.Event(), [], []
    arrivals, begin = itertools.count(), time.monotonic() + 0.5  # 0.5 s for workers to connect
    threads = [threading.Thread(target=traffic, args=(dsn, targets, rows, stop, log, arrivals, begin, rps))
               for _ in range(workers)]
    threads.append(threading.Thread(target=watch_locks, args=(dsn, stop, waits)))
    for t in threads:
        t.start()
    time.sleep(0.5 + settle)  # let traffic reach a steady state first

    error, schema, data, steps = None, None, None, []
    with connect(dsn, RUN) as c:
        start = time.monotonic()
        try:
            apply(c, migration, steps)
        except psycopg.Error as e:
            error = str(e).strip()
        end = time.monotonic()
        if not error:
            schema = fingerprint(c)
            data = data_fingerprint(c)  # traffic only rewrites values with themselves, so this is stable

    time.sleep(settle)
    stop.set()
    for t in threads:
        t.join()

    during = [(t0, lat, ok) for t0, lat, ok in log if t0 <= end and t0 + lat >= start]
    blocked = [lat for _, lat, _ in during if lat * 1000 > slow_ms]
    before = sorted(lat for t0, lat, _ in log if t0 + lat < start)
    origin = start - settle
    buckets = {}
    for t0, lat, _ in log:  # 0.25 s buckets for a chart: [time, requests, blocked]
        b = buckets.setdefault(int((t0 - origin) / 0.25), [0, 0])
        b[0] += 1
        b[1] += lat * 1000 > slow_ms
    return {
        "error": error,
        "migration_seconds": round(end - start, 2),
        "requests_during": len(during),
        "blocked": len(blocked),
        "failed": sum(not ok for _, _, ok in during),
        "worst_wait_ms": round(max(blocked, default=0) * 1000),
        "normal_ms": round(before[len(before) // 2] * 1000, 1) if before else None,
        "max_lock_waiters": max((n for _, n in waits), default=0),
        "migration_window": [round(start - origin, 2), round(end - origin, 2)],
        "timeline": [[round(k * 0.25, 2), *v] for k, v in sorted(buckets.items())],
        # A blocked request is blamed on the statement that was running when it arrived.
        "steps": [{"sql": s, "ms": round((e - b) * 1000),
                   "blocked": sum(1 for t0, lat, _ in during if lat * 1000 > slow_ms and b <= t0 <= e)}
                  for s, b, e in steps],
        "schema": schema,
        "data": data,
    }


def worst_step(r):
    return max((s for s in r["steps"] if s["blocked"]), key=lambda s: s["blocked"], default=None)


def describe(r):
    if r["error"]:
        return f"failed with error: {r['error']}"
    text = (f"blocked {r['blocked']:,} of {r['requests_during']:,} user requests "
            f"(worst wait {r['worst_wait_ms']:,} ms, normally {r['normal_ms']} ms), "
            f"took {r['migration_seconds']} s, up to {r['max_lock_waiters']} requests stuck waiting on a lock at once")
    if (w := worst_step(r)) and len(r["steps"]) > 1:
        text += f"\n   worst step ({w['blocked']:,} blocked, {w['ms']:,} ms): {' '.join(w['sql'].split())[:300]}"
    return text


def proven(r):
    return not r["error"] and r["schema_matches"] and r["data_matches"]


def best_attempt(original, attempts):
    good = [r for r in attempts if proven(r) and r["blocked"] < original["blocked"]]
    return min(good, key=lambda r: r["blocked"], default=None)


FINAL_STATE = ("The database must end up in exactly the same final state as with the original migration: same columns, "
               "types, defaults, nullability, indexes and constraints (index and constraint names may differ; drop any "
               "helper constraints, triggers, functions and tables you add), and the same data in every row. "
               "Both are checked automatically.")

TASK_WHOLE = ("Rewrite the migration so it blocks as few user requests as possible. " + FINAL_STATE +
              "\nIf the result above names a worst step, fix that step first.")

PROMPT = """You are a PostgreSQL expert. A migration was run against a production-sized copy of this database while simulated users kept reading and writing.

SCHEMA:
{schema}

ORIGINAL MIGRATION:
{migration}

RESULT: {result}
{history}
{task}

A request counts as blocked if it waits more than {slow_ms} ms. While the migration runs, users keep running `SELECT * ... WHERE id = ?` and single-row `UPDATE ... WHERE id = ?` on every table, {rps} times a second.

How it will be run: by default the whole migration runs in ONE transaction, so every lock it takes is held until the very end. If the migration contains a line `-- no-transaction` (or any statement uses CONCURRENTLY), each statement instead runs and commits on its own; a DO $$ ... $$ block can then COMMIT between batches.

Useful techniques: CREATE INDEX CONCURRENTLY; adding constraints NOT VALID and then VALIDATE CONSTRAINT; adding a CHECK (col IS NOT NULL) NOT VALID, validating it, then SET NOT NULL and dropping the check; avoiding full table rewrites; changing a column's type by adding a new column, keeping it in sync with a trigger, backfilling in batches of at most 10,000 rows with a COMMIT after each batch (never one big UPDATE), then swapping names in a short final step; SET lock_timeout on steps that need a brief exclusive lock. Any step that scans the whole table (SET NOT NULL without a validated CHECK, adding a validated constraint, a type change) while holding a strong lock blocks users for the whole scan.

Reply with only SQL, no markdown fences. The first line must be a SQL comment starting with "-- why:" that explains the change in one plain-English sentence."""


def ask_ai(prompt):
    key = os.environ.get("GROQ_API_KEY")
    if not key:
        sys.exit("--fix needs GROQ_API_KEY (free at https://console.groq.com/keys).")
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps({
            "model": os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"),
            "messages": [{"role": "user", "content": prompt}],
        }).encode(),
        # Groq's firewall rejects Python's default User-Agent.
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}",
                 "User-Agent": "migration-crash-test"},
    )
    for wait in (10, 20, 40, 60, 0):  # Groq's free tier rate-limits; back off and retry
        try:
            with urllib.request.urlopen(req, timeout=120, context=SSL) as r:
                text = json.load(r)["choices"][0]["message"]["content"]
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or not wait:
                raise
            print(f"   (AI rate limit, waiting {wait} s)")
            time.sleep(int(e.headers.get("retry-after") or wait))
    return re.sub(r"^```\w*\s*$", "", text.strip(), flags=re.M).strip()


def why_of(sql_text):
    return next((l.strip()[7:].strip() for l in sql_text.splitlines() if l.strip().startswith("-- why:")), "")


def check(dsn, targets, rows, rewrite, original, label, **kw):
    """Runs a rewrite under the same traffic and compares it with the original."""
    why = why_of(rewrite)
    print(f"\n🤖 {label}: {why}")
    r = crash_test(dsn, targets, rows, rewrite, **kw)
    r["sql"], r["why"] = rewrite, why
    r["schema_matches"] = r["schema"] == original["schema"]
    r["data_matches"] = r["data"] == original["data"]
    if r["error"]:
        outcome = describe(r)
    elif not r["schema_matches"]:
        outcome = "ran, but the final schema is different from what the original migration produces"
    elif not r["data_matches"]:
        outcome = ("ran, but the data afterwards is different from what the original migration produces "
                   "(rows lost, added or changed)")
    elif r["blocked"] >= original["blocked"]:
        outcome = describe(r) + f" (WORSE than the original's {original['blocked']:,} blocked)"
    else:
        outcome = describe(r)
    print(("🟢 " if proven(r) and r["blocked"] == 0 else "🟠 ") + outcome
          + (" (same final schema and data ✓)" if proven(r) else ""))
    return r, outcome


def fix(dsn, targets, rows, schema_sql, migration, original, attempts, **kw):
    """The agent loop: rewrite, run under traffic, check, retry with feedback."""
    blocking = sorted((i for i, s in enumerate(original["steps"]) if s["blocked"]),
                      key=lambda i: -original["steps"][i]["blocked"])
    if len(original["steps"]) > 1 and blocking:
        return fix_steps(dsn, targets, rows, schema_sql, migration, original, attempts, blocking, **kw)
    history, results = "", []
    for i in range(1, attempts + 1):
        rewrite = ask_ai(PROMPT.format(schema=schema_sql, migration=migration, result=describe(original),
                                       history=history, task=TASK_WHOLE, slow_ms=kw["slow_ms"], rps=kw["rps"]))
        r, outcome = check(dsn, targets, rows, rewrite, original, f"Attempt {i}", **kw)
        results.append(r)
        if proven(r) and r["blocked"] == 0:
            break
        history += f"\nPREVIOUS ATTEMPT {i}:\n{rewrite}\nRESULT: {outcome}\n"
    return results


def assemble(parts, why):
    """Joins statements and step rewrites back into one migration file."""
    body = [re.sub(r"^\s*--\s*(why:|no-transaction).*\n?", "", p, flags=re.M | re.I).strip().rstrip(";")
            for p in parts]
    head = [f"-- why: {why}"] + (["-- no-transaction"] if any(no_transaction(p) for p in parts) else [])
    return "\n".join(head) + "\n" + ";\n\n".join(body) + ";\n"


def fix_steps(dsn, targets, rows, schema_sql, migration, original, attempts, blocking, **kw):
    """For a migration with several statements: rewrite only the ones that block
    users, worst first, keeping the rest as they are. Every attempt is still run
    and checked as a whole migration."""
    steps = [s["sql"] for s in original["steps"]]
    current, whys, best, results = list(steps), [], original, []
    numbered = "\n".join(f"{k + 1}. {' '.join(s.split())}" for k, s in enumerate(steps))
    for i in blocking:
        history = ""
        for n in range(1, attempts + 1):
            task = (f"The migration's statements, in order:\n{numbered}\n\n"
                    f"Statement {i + 1} blocked {original['steps'][i]['blocked']:,} requests "
                    f"and took {original['steps'][i]['ms']:,} ms: {' '.join(steps[i].split())}\n\n"
                    f"Rewrite ONLY statement {i + 1}: reply with the SQL that replaces it (one or more statements) "
                    f"and blocks as few user requests as possible. The other statements stay as they are and run "
                    f"before and after yours, so don't repeat them. " + FINAL_STATE)
            if current != steps:
                task += "\n\nOther statements have already been rewritten. The migration currently is:\n" + \
                        assemble(current, "; ".join(whys))
            rewrite = ask_ai(PROMPT.format(schema=schema_sql, migration=migration, result=describe(original),
                                           history=history, task=task, slow_ms=kw["slow_ms"], rps=kw["rps"]))
            candidate = current[:i] + [rewrite] + current[i + 1:]
            step_why = f"Statement {i + 1}: {why_of(rewrite)}"
            r, outcome = check(dsn, targets, rows, assemble(candidate, "; ".join(whys + [step_why])), original,
                               f"Statement {i + 1}, attempt {n}", **kw)
            results.append(r)
            if proven(r) and r["blocked"] < best["blocked"]:
                current, best = candidate, r
                whys.append(step_why)
                break
            history += f"\nPREVIOUS ATTEMPT {n} FOR STATEMENT {i + 1}:\n{rewrite}\nRESULT: {outcome}\n"
        if best["blocked"] == 0:
            break
    return results


def quiet_times(dsn, targets, rows, migration, original, hourly=None, **kw):
    """For a migration that still blocks users: measure it again at lower traffic,
    or at your quietest hour when hourly traffic is given."""
    hour = min(range(24), key=lambda h: hourly[h]) if hourly else None
    levels = [max(1, round(hourly[hour]))] if hourly else sorted({max(1, round(kw["rps"] / 10)),
                                                                   max(1, round(kw["rps"] / 3))})
    out = []
    for rps in levels:
        r = crash_test(dsn, targets, rows, migration, **{**kw, "rps": rps})
        print(f"🕒 At {rps} requests a second it {describe(r).splitlines()[0]}")
        out.append({k: r[k] for k in ("blocked", "requests_during", "worst_wait_ms", "error")} | {"rps": rps})
    return {"hour": hour, "levels": out}


def local_postgres():
    """No DATABASE_URL: start a throwaway local Postgres (pip install pgserver)."""
    try:
        import pgserver
    except ImportError:
        sys.exit("Set DATABASE_URL to a Postgres you can create databases on, or `pip install pgserver`.")
    return pgserver.get_server(os.path.abspath(".pgdata"), cleanup_mode="stop").get_uri()


def fmt_ms(ms):
    return f"{ms:,} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def markdown(report, link=None, suggested=()):
    """The pull-request comment. `suggested`: files that have a one-click suggestion."""
    def row(label, r):
        return (f"| {label} | **{r['blocked']:,}** of {r['requests_during']:,} | "
                f"{fmt_ms(r['worst_wait_ms'])} | {r['migration_seconds']} s |")

    migs = report["migrations"]
    bad = [m for m in migs if m["original"]["error"] or m["original"]["blocked"]]
    out = [f"## 🔴 Migration crash test: {len(bad)} of {len(migs)} migration{'s' * (len(migs) > 1)} would block users"
           if bad else "## 🟢 Migration crash test: no user requests blocked", "",
           f"Each migration ran on a copy of the database with {report['rows']:,} rows per table while simulated "
           f"users made {report['rps']} requests a second. A request waiting over {report['slow_ms']} ms counts as blocked.", ""]
    for m in migs:
        o = m["original"]
        best = m["attempts"][m["best"]] if m["best"] is not None else None
        out += [f"### {'🔴' if o['error'] or o['blocked'] else '🟢'} `{m['file']}`", ""]
        if o["error"]:
            out += [f"The migration failed: `{o['error'].splitlines()[0]}`", ""]
            continue
        out += ["| | Blocked user requests | Worst wait | Took |", "|---|---|---|---|", row("Your migration", o)]
        if best:
            out.append(row("✅ Suggested rewrite", best))
        out.append("")
        if w := worst_step(o):
            out += [f"**Cause:** `{' '.join(w['sql'].split())[:120].replace('`', chr(39))}` "
                    f"blocked {w['blocked']:,} requests.", ""]
        if best:
            out += ["✅ The rewrite was run under the same traffic and leaves **the same final schema and data**.", ""]
            if m["file"] in suggested:
                out += ["👉 **One click to apply:** open *Files changed* and press **Commit suggestion** on this file.", ""]
            out += [f"<details><summary><b>Suggested rewrite:</b> {html.escape(best['why'])}</summary>", "",
                    "```sql", best["sql"], "```", "", "</details>", ""]
        elif m["attempts"]:
            out += ["The AI couldn't find a safer version that leaves the same schema and data.", ""]
        if q := m.get("quiet"):
            out += ["🕒 **When it hurts least.** The same migration, measured at lower traffic:", "",
                    "| Traffic | Blocked user requests | Worst wait |", "|---|---|---|",
                    f"| {report['rps']} requests a second (tested above) | {o['blocked']:,} | {fmt_ms(o['worst_wait_ms'])} |"]
            for lv in reversed(q["levels"]):  # highest traffic first, after the tested row
                out.append(f"| {lv['rps']} requests a second"
                           + (f" (your quietest hour, {q['hour']:02d}:00 UTC)" if q["hour"] is not None else "")
                           + f" | {lv['blocked']:,} | {fmt_ms(lv['worst_wait_ms'])} |")
            out.append("")
            if q["hour"] is not None:
                out += [f"Run it at **{q['hour']:02d}:00 UTC**, your quietest hour.", ""]
    if link:
        out.append(f"📊 [Full report with timeline]({link})")
    return "\n".join(out)


def post(url, report):
    """Sends the report to the dashboard and returns its page URL."""
    req = urllib.request.Request(
        url.rstrip("/") + "/api/runs", data=json.dumps(report).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "migration-crash-test",
                 "Authorization": f"Bearer {os.environ.get('DASHBOARD_TOKEN', '')}"})
    with urllib.request.urlopen(req, timeout=60, context=SSL) as r:
        return json.load(r)["url"]


def github(method, path, body=None):
    req = urllib.request.Request(
        "https://api.github.com" + path, method=method, data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json",
                 "User-Agent": "migration-crash-test"})
    with urllib.request.urlopen(req, timeout=30, context=SSL) as r:
        return json.load(r)


def suggestion_body(m):
    o, best = m["original"], m["attempts"][m["best"]]
    return (f"**Safer version, tested under the same traffic:** {o['blocked']:,} → {best['blocked']:,} blocked "
            f"requests (worst wait {fmt_ms(o['worst_wait_ms'])} → {fmt_ms(best['worst_wait_ms'])}), "
            f"with the same final schema and data.\n\n```suggestion\n{best['sql'].rstrip()}\n```")


def suggest_fixes(report):
    """Posts each proven rewrite as a one-click suggested change on the migration
    file. Returns the files that have one."""
    repo, pr, sha = os.environ["GITHUB_REPOSITORY"], os.environ["PR_NUMBER"], os.environ["HEAD_SHA"]
    # ponytail: only the first 100 review comments are checked for duplicates
    existing = {(c["path"], c["body"]) for c in github("GET", f"/repos/{repo}/pulls/{pr}/comments?per_page=100")}
    done = set()
    for m in report["migrations"]:
        if m["best"] is None or "```" in m["attempts"][m["best"]]["sql"]:
            continue
        body, lines = suggestion_body(m), max(1, len(m["original"]["sql"].splitlines()))
        if (m["file"], body) not in existing:  # don't repeat it when the PR is pushed again
            github("POST", f"/repos/{repo}/pulls/{pr}/comments", {
                "body": body, "commit_id": sha, "path": m["file"], "side": "RIGHT", "line": lines,
                **({"start_line": 1, "start_side": "RIGHT"} if lines > 1 else {})})
        done.add(m["file"])
    return done


def hourly_rps(text):
    values = [float(x) for x in text.split(",")]
    if len(values) != 24 or min(values) < 0:
        raise argparse.ArgumentTypeError("needs 24 comma-separated numbers, one per hour from 00:00 UTC")
    return values


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("schema", help="SQL file that creates your tables")
    p.add_argument("migrations", nargs="+", help="migration files to test, in the order they run")
    p.add_argument("--dsn", default=os.environ.get("DATABASE_URL"), help="Postgres URL (default: $DATABASE_URL)")
    p.add_argument("--rows", type=int, default=1_000_000, help="fake rows per table (default 1,000,000)")
    p.add_argument("--slow-ms", type=int, default=200, help="a request slower than this counts as blocked")
    p.add_argument("--rps", type=int, default=200, help="user requests per second (default 200)")
    p.add_argument("--workers", type=int, default=8, help="database connections serving them")
    p.add_argument("--fix", action="store_true", help="let the AI agent rewrite the migration until it stops blocking")
    p.add_argument("--attempts", type=int, default=3)
    p.add_argument("--hourly-rps", type=hourly_rps, help="your traffic per hour, 24 comma-separated numbers of "
                   "requests a second starting at 00:00 UTC; picks the quietest hour for migrations that can't be fixed")
    p.add_argument("--json", help="write the full report to this file")
    p.add_argument("--markdown", help="write a pull-request comment to this file")
    p.add_argument("--dashboard", help="dashboard URL to send the report to (needs $DASHBOARD_TOKEN)")
    p.add_argument("--suggest", action="store_true", help="post rewrites as one-click GitHub suggestions "
                   "(needs $GH_TOKEN, $GITHUB_REPOSITORY, $PR_NUMBER, $HEAD_SHA)")
    a = p.parse_args()

    dsn = a.dsn or local_postgres()
    schema_sql = open(a.schema).read()
    kw = {"slow_ms": a.slow_ms, "rps": a.rps, "workers": a.workers}
    results, any_bad = [], False

    for path in a.migrations:
        migration = open(path).read()
        print(f"\n━━ {path}")
        t = time.monotonic()
        print(f"Building a copy of your database with {a.rows:,} rows per table...")
        targets = seed(dsn, schema_sql, a.rows)
        print(f"Ready in {time.monotonic() - t:.1f} s. Running the migration while users "
              f"read and write {a.rps} times a second...")

        original = crash_test(dsn, targets, a.rows, migration, **kw)
        bad = bool(original["error"] or original["blocked"])
        any_bad |= bad
        print(("🔴 " if bad else "🟢 ") + "Original migration " + describe(original))

        attempts, best = [], None
        if a.fix and original["blocked"] and not original["error"]:
            attempts = fix(dsn, targets, a.rows, schema_sql, migration, original, a.attempts, **kw)
            best = best_attempt(original, attempts)
            print(f"\n✅ Best rewrite (attempt {attempts.index(best) + 1}): {original['blocked']:,} → "
                  f"{best['blocked']:,} blocked requests." if best else
                  "\n⚠️ No rewrite beat the original. Keep the original and run it during quiet hours.")
        quiet = None
        if original["blocked"] and not original["error"] and not best:
            quiet = quiet_times(dsn, targets, a.rows, migration, original, a.hourly_rps, **kw)

        for r in [original, *attempts]:
            r.pop("schema"), r.pop("data")  # internal: only used to compare rewrites
        results.append({"file": path, "original": {**original, "sql": migration}, "attempts": attempts,
                        "best": attempts.index(best) if best else None, "quiet": quiet})
        schema_sql += ";\n" + migration  # the next migration runs on top of this one

    report = {"repo": os.environ.get("GITHUB_REPOSITORY"), "pr": os.environ.get("PR_NUMBER"),
              "rows": a.rows, "rps": a.rps, "slow_ms": a.slow_ms, "migrations": results}
    if a.json:
        with open(a.json, "w") as f:
            json.dump(report, f, indent=2)
    link = None
    if a.dashboard:
        try:
            link = post(a.dashboard, report)
            print(f"\n📊 {link}")
        except Exception as e:  # the test result matters more than the dashboard being up
            print(f"\nCouldn't send the report to the dashboard: {e}")
    suggested = set()
    if a.suggest:
        try:
            suggested = suggest_fixes(report)
        except Exception as e:  # the comment still carries the SQL
            print(f"\nCouldn't post the one-click suggestions: {e}")
    if a.markdown:
        with open(a.markdown, "w") as f:
            f.write(markdown(report, link, suggested))
    sys.exit(1 if any_bad else 0)


if __name__ == "__main__":
    main()
