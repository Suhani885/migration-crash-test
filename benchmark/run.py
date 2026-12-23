"""Benchmark: crash-test every migration in benchmark/migrations and write RESULTS.md.

    python benchmark/run.py --rows 2000000          # detection only
    python benchmark/run.py --rows 2000000 --fix    # plus AI rewrites (needs GROQ_API_KEY)

Files starting with danger_ are known to lock tables; safe_ ones are controls that
should not be flagged.
"""
import argparse
import glob
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import crashtest as ct  # noqa: E402

KEEP = ("error", "blocked", "requests_during", "worst_wait_ms", "migration_seconds", "sql", "why")


def slim(r):
    return {k: r[k] for k in KEEP if k in r} if r else None


def label(name):
    return name.split("_", 2)[2].replace("_", " ").capitalize()


def cell(r):
    if r["error"]:
        return "failed: " + r["error"].splitlines()[0][:60]
    return f"{r['blocked']:,} of {r['requests_during']:,} ({ct.fmt_ms(r['worst_wait_ms'])})"


def write_results(results, rows, fixed_mode):
    danger = [r for r in results if r["expected"] == "danger"]
    safe = [r for r in results if r["expected"] == "safe"]
    flagged = lambda r: bool(r["original"]["error"] or r["original"]["blocked"])
    lines = ["# Benchmark", "",
             f"{len(results)} common migrations, each run on a fresh copy of the database with {rows:,} rows per table "
             f"while simulated users made 200 requests a second. A request waiting over 200 ms counts as blocked. "
             f"Run on {time.strftime('%d %B %Y')}; reproduce with `python benchmark/run.py --rows {rows}"
             f"{' --fix' if fixed_mode else ''}`.", "",
             f"- **Caught:** {sum(map(flagged, danger))} of {len(danger)} dangerous migrations.",
             f"- **False alarms:** {sum(map(flagged, safe))} of {len(safe)} safe migrations were flagged."]
    if fixed_mode:
        tried = [r for r in danger if r["original"]["blocked"] and not r["original"]["error"]]
        before = sum(r["original"]["blocked"] for r in tried)
        after = sum((r["best"] or r["original"])["blocked"] for r in tried)
        lines += [f"- **AI fixes:** made {sum(r['best'] is not None for r in tried)} of {len(tried)} flagged migrations "
                  f"safer, {sum(bool(r['best']) and r['best']['blocked'] == 0 for r in tried)} of them to zero blocked "
                  f"requests. Blocked requests fell from {before:,} to {after:,}"
                  + (f" ({100 - 100 * after / before:.0f}% fewer)." if before else "."),
                  "  Every fix was run under the same traffic and leaves the same final schema and data."]
    lines += ["", "| Migration | Expected | Your migration: blocked (worst wait) |"
              + (" AI rewrite: blocked (worst wait) |" if fixed_mode else ""),
              "|---|---|---|" + ("---|" if fixed_mode else "")]
    for r in results:
        row = f"| {label(r['name'])} | {'🔴 dangerous' if r['expected'] == 'danger' else '🟢 safe'} | {cell(r['original'])} |"
        if fixed_mode:
            row += f" {cell(r['best']) + ' ✅' if r['best'] else ('no safer version found' if r['attempts'] else '–')} |"
        lines.append(row)
    if fixed_mode:
        lines += ["", "## The AI's rewrites", ""]
        for r in results:
            if r["best"]:
                lines += [f"### {label(r['name'])}", "", r["best"]["why"], "", "```sql", r["best"]["sql"].strip(), "```", ""]
    with open(os.path.join(HERE, "RESULTS.md"), "w") as f:
        f.write("\n".join(lines) + "\n")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rows", type=int, default=2_000_000)
    p.add_argument("--fix", action="store_true")
    p.add_argument("--attempts", type=int, default=3)
    a = p.parse_args()

    dsn = os.environ.get("DATABASE_URL") or ct.local_postgres()
    schema = open(os.path.join(HERE, "schema.sql")).read()
    kw = {"slow_ms": 200, "rps": 200, "workers": 8}
    print(f"Building a copy with {a.rows:,} rows per table (every migration gets a fresh copy of it)...")
    targets = ct.seed(dsn, schema, a.rows)

    results = []
    for path in sorted(glob.glob(os.path.join(HERE, "migrations", "*.sql"))):
        name = os.path.basename(path)[:-4]
        migration = open(path).read()
        print(f"\n━━ {name}")
        o = ct.crash_test(dsn, targets, a.rows, migration, **kw)
        print(("🔴 " if o["error"] or o["blocked"] else "🟢 ") + ct.describe(o))
        attempts = []
        if a.fix and o["blocked"] and not o["error"]:
            attempts = ct.fix(dsn, targets, a.rows, schema, migration, o, a.attempts, **kw)
        results.append({"name": name, "expected": name.split("_")[0], "original": slim(o),
                        "best": slim(ct.best_attempt(o, attempts)), "attempts": len(attempts)})
        with open(os.path.join(HERE, "results.json"), "w") as f:  # saved as it goes
            json.dump(results, f, indent=2)
        write_results(results, a.rows, a.fix)
    print(f"\nWrote {os.path.join(HERE, 'RESULTS.md')}")


if __name__ == "__main__":
    main()
