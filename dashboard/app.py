"""Dashboard for migration crash test reports.

POST /api/runs   (Authorization: Bearer $DASHBOARD_TOKEN) stores a report, returns {"url": ...}
GET  /           lists runs
GET  /runs/<id>  shows one run with charts
"""
import html
import json
import os
import secrets
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("DASHBOARD_TOKEN", "")
DB_PATH = os.path.join(os.environ.get("DATA_DIR", "."), "runs.db")
MAX_BODY = 5_000_000

with sqlite3.connect(DB_PATH) as db:
    db.execute("""CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP, report TEXT NOT NULL)""")

e = html.escape

STYLE = """
:root { --bg:#f7f7f5; --card:#fff; --ink:#1b1b1f; --muted:#6b6b76; --line:#e4e4e0;
  --bad:#d4380d; --bad-soft:#fff1eb; --good:#16803c; --good-soft:#eafaef; --code:#f1f1ee; }
@media (prefers-color-scheme: dark) { :root { --bg:#111114; --card:#1a1a1f; --ink:#ececf1; --muted:#9a9aa6;
  --line:#2c2c33; --bad:#ff7a45; --bad-soft:#2a1a14; --good:#4ade80; --good-soft:#12251a; --code:#22222a; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--ink); font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif; }
main { max-width:960px; margin:0 auto; padding:32px 16px 64px; }
h1,h2,h3 { line-height:1.2; text-wrap:balance; } p,li,td,summary { text-wrap:pretty; }
h1 { font-size:1.75rem; margin:0 0 4px; } h2 { font-size:1.25rem; margin:0; } h3 { font-size:1rem; margin:24px 0 8px; }
a { color:inherit; } .muted { color:var(--muted); } p.muted { text-wrap:balance; }
.card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:20px; margin-top:20px; }
.stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:12px; margin-top:16px; }
.stat { border-radius:10px; padding:14px 16px; }
.stat.bad { background:var(--bad-soft); } .stat.good { background:var(--good-soft); }
.stat b { display:block; font-size:1.9rem; line-height:1.1; font-variant-numeric:tabular-nums; }
.stat.bad b { color:var(--bad); } .stat.good b { color:var(--good); }
.pill { display:inline-block; font-size:.8rem; font-weight:600; padding:2px 10px; border-radius:99px; }
.pill.bad { background:var(--bad-soft); color:var(--bad); } .pill.good { background:var(--good-soft); color:var(--good); }
.chart { position:relative; height:260px; margin-top:16px; }
table { width:100%; border-collapse:collapse; font-size:.9rem; }
td,th { text-align:left; padding:8px 6px; border-top:1px solid var(--line); vertical-align:top; }
th { color:var(--muted); font-weight:500; border-top:0; }
td.n,th.n { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
code,pre { font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace; }
pre { background:var(--code); padding:14px; border-radius:10px; overflow-x:auto; white-space:pre-wrap; }
td code { word-break:break-word; }
summary { cursor:pointer; font-weight:600; }
.row { display:flex; justify-content:space-between; gap:12px; align-items:baseline; flex-wrap:wrap; }
"""


def page(title, body, script=""):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)}</title>
<style>{STYLE}</style></head><body><main>{body}</main>{script}</body></html>"""


def fmt_ms(ms):
    return f"{ms:,} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def best_of(m):
    return m["attempts"][m["best"]] if m.get("best") is not None else None


def is_bad(r):
    return bool(r["error"] or r["blocked"])


def steps_table(r):
    if not r["steps"]:
        return ""
    rows = "".join(f"<tr><td><code>{e(' '.join(s['sql'].split())[:240])}</code></td>"
                   f"<td class=n>{s['blocked']:,}</td><td class=n>{fmt_ms(s['ms'])}</td></tr>" for s in r["steps"])
    return f"<table><tr><th>Step</th><th class=n>Blocked</th><th class=n>Took</th></tr>{rows}</table>"


def run_page(run_id, created, report):
    charts, sections = [], []
    for i, m in enumerate(report["migrations"]):
        o, best = m["original"], best_of(m)
        if o["error"]:
            sections.append(f"""<section class=card><div class=row><h2><code>{e(m['file'])}</code></h2>
<span class="pill bad">Failed</span></div><pre>{e(o['error'])}</pre></section>""")
            continue
        stats = f"""<div class="stat {'bad' if o['blocked'] else 'good'}"><span class=muted>Your migration blocked</span>
<b>{o['blocked']:,}</b><span class=muted>of {o['requests_during']:,} requests · worst wait {fmt_ms(o['worst_wait_ms'])}</span></div>"""
        if best:
            stats += f"""<div class="stat good"><span class=muted>Suggested rewrite blocked</span>
<b>{best['blocked']:,}</b><span class=muted>of {best['requests_during']:,} requests · worst wait {fmt_ms(best['worst_wait_ms'])}</span></div>"""
        rewrite = ""
        if best:
            rewrite = f"""<h3>Suggested rewrite</h3><p>{e(best['why'])}</p>
<p class=muted>✓ Tested under the same traffic. It leaves the same final schema and the same data as your migration.</p><pre>{e(best['sql'])}</pre>
<details><summary>What each step of the rewrite did</summary>{steps_table(best)}</details>"""
        elif m["attempts"]:
            rewrite = "<p class=muted>The AI couldn't find a safer version that leaves the same schema and data.</p>"
        if q := m.get("quiet"):
            rows = [f"<tr><td>{report['rps']} requests a second (tested above)</td><td class=n>{o['blocked']:,}</td>"
                    f"<td class=n>{fmt_ms(o['worst_wait_ms'])}</td></tr>"]
            for lv in reversed(q["levels"]):  # highest traffic first, after the tested row
                when = f" (your quietest hour, {q['hour']:02d}:00 UTC)" if q.get("hour") is not None else ""
                rows.append(f"<tr><td>{lv['rps']} requests a second{when}</td><td class=n>{lv['blocked']:,}</td>"
                            f"<td class=n>{fmt_ms(lv['worst_wait_ms'])}</td></tr>")
            rewrite += f"""<h3>When it hurts least</h3><p class=muted>The same migration, measured at lower traffic.</p>
<table><tr><th>Traffic</th><th class=n>Blocked</th><th class=n>Worst wait</th></tr>{''.join(rows)}</table>"""
        sections.append(f"""<section class=card><div class=row><h2><code>{e(m['file'])}</code></h2>
<span class="pill {'bad' if is_bad(o) else 'good'}">{'Blocks users' if is_bad(o) else 'Safe'}</span></div>
<div class=stats>{stats}</div>
<div class=chart><canvas id=c{i} aria-label="Blocked requests over time"></canvas></div>
<h3>What each step of your migration did</h3>{steps_table(o)}
<details><summary>Your migration</summary><pre>{e(o['sql'])}</pre></details>{rewrite}</section>""")
        charts.append({"id": f"c{i}", "original": o["timeline"], "window": o["migration_window"],
                       "best": best["timeline"] if best else None})

    title = f"{report.get('repo') or 'Local run'}" + (f" · PR #{report['pr']}" if report.get("pr") else "")
    body = f"""<p><a href="/">← All runs</a></p><h1>{e(title)}</h1>
<p class=muted>{e(created)} UTC · {report['rows']:,} rows per table · {report['rps']} user requests a second ·
a request waiting over {report['slow_ms']} ms counts as blocked</p>{''.join(sections)}"""
    data = json.dumps(charts).replace("</", "<\\/")
    script = f"""<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<script>
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
for (const c of {data}) {{
  const ds = [{{label: 'Your migration', data: c.original.map(([t,,b]) => ({{x:t, y:b}})),
               borderColor: css('--bad'), backgroundColor: css('--bad'), stepped: true, pointRadius: 0, borderWidth: 2}}];
  if (c.best) ds.push({{label: 'Suggested rewrite', data: c.best.map(([t,,b]) => ({{x:t, y:b}})),
               borderColor: css('--good'), backgroundColor: css('--good'), stepped: true, pointRadius: 0, borderWidth: 2}});
  new Chart(document.getElementById(c.id), {{type: 'line', data: {{datasets: ds}},
    options: {{maintainAspectRatio: false, animation: false, interaction: {{mode: 'index', intersect: false}},
      scales: {{x: {{type: 'linear', title: {{display: true, text: 'Seconds', color: css('--muted')}},
                     ticks: {{color: css('--muted')}}, grid: {{color: css('--line')}}}},
                y: {{beginAtZero: true, title: {{display: true, text: 'Blocked requests per ¼ s', color: css('--muted')}},
                     ticks: {{color: css('--muted'), precision: 0}}, grid: {{color: css('--line')}}}}}},
      plugins: {{legend: {{labels: {{color: css('--ink')}}}}}}}}}});
}}
</script>"""
    return page(title, body, script)


def list_page(rows):
    items = []
    for run_id, created, raw in rows:
        r = json.loads(raw)
        migs = r["migrations"]
        bad = sum(is_bad(m["original"]) for m in migs)
        fixed = sum(best_of(m) is not None for m in migs)
        title = (r.get("repo") or "Local run") + (f" · PR #{r['pr']}" if r.get("pr") else "")
        pill = (f'<span class="pill bad">{bad} of {len(migs)} block users</span>' if bad
                else '<span class="pill good">Safe</span>')
        items.append(f"""<tr><td><a href="/runs/{e(run_id)}">{e(title)}</a><br>
<span class=muted>{e(', '.join(m['file'] for m in migs))}</span></td><td>{pill}
{f'<br><span class=muted>{fixed} fixed by AI</span>' if fixed else ''}</td><td class="n muted">{e(created)}</td></tr>""")
    table = (f"<div class=card><table><tr><th>Run</th><th>Result</th><th class=n>When (UTC)</th></tr>{''.join(items)}</table></div>"
             if items else "<div class=card><p class=muted>No runs yet. Add the GitHub Action to a repo and open a pull request with a migration.</p></div>")
    return page("Migration Crash Test", f"""<h1>Migration Crash Test</h1>
<p class=muted>Every migration, run on a production-sized copy under live traffic before it reaches production.</p>{table}""")


class Handler(BaseHTTPRequestHandler):
    def send(self, status, body, ctype="text/html; charset=utf-8"):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        with sqlite3.connect(DB_PATH) as db:
            if self.path == "/":
                rows = db.execute("SELECT id, created, report FROM runs ORDER BY created DESC LIMIT 100").fetchall()
                return self.send(200, list_page(rows))
            if self.path.startswith("/runs/"):
                row = db.execute("SELECT id, created, report FROM runs WHERE id = ?", (self.path[6:],)).fetchone()
                if row:
                    return self.send(200, run_page(row[0], row[1], json.loads(row[2])))
        if self.path == "/healthz":
            return self.send(200, "ok", "text/plain")
        self.send(404, page("Not found", "<h1>Not found</h1><p><a href='/'>All runs</a></p>"))

    def do_POST(self):
        if self.path != "/api/runs":
            return self.send(404, "{}", "application/json")
        auth = self.headers.get("Authorization", "")
        if not TOKEN or not secrets.compare_digest(auth, f"Bearer {TOKEN}"):
            return self.send(401, '{"error": "bad token"}', "application/json")
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_BODY:
            return self.send(413, '{"error": "report too large"}', "application/json")
        try:
            report = json.loads(self.rfile.read(length))
            assert isinstance(report.get("migrations"), list)
        except (ValueError, AssertionError):
            return self.send(400, '{"error": "not a crash test report"}', "application/json")
        run_id = secrets.token_urlsafe(6)
        with sqlite3.connect(DB_PATH) as db:
            db.execute("INSERT INTO runs (id, report) VALUES (?, ?)", (run_id, json.dumps(report)))
        proto = self.headers.get("X-Forwarded-Proto", "http")
        base = os.environ.get("PUBLIC_URL") or f"{proto}://{self.headers.get('Host')}"
        self.send(201, json.dumps({"url": f"{base.rstrip('/')}/runs/{run_id}"}), "application/json")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"Dashboard on http://localhost:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
