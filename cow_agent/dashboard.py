"""Read-only loopback dashboard for local cow-agent journals."""

import argparse
import json
import os
import re
import shutil
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cow_agent.history import list_batches


BATCH_FIELDS = ("id", "source", "base", "state", "created", "updated", "count", "jobs")
USAGE_FIELDS = ("input_tokens", "output_tokens", "cost_usd")
TASK_FIELDS = ("number", "state", "attempt", "exit_code", "started", "finished", "provider",
               *USAGE_FIELDS)


def system_stats(root):
    try:
        # An empty installation may not have created its output directory yet.
        volume = root
        while not volume.exists() and volume != volume.parent:
            volume = volume.parent
        free = shutil.disk_usage(volume).free
    except OSError:
        free = None
    try:
        load = os.getloadavg()
    except OSError:
        load = None
    return {"disk_free_bytes": free, "load_average": load}


def snapshot(root):
    batches = []
    states = Counter()
    usage = Counter()
    reports = Counter()
    for record in list_batches(root):
        batch = {key: record.get(key) for key in BATCH_FIELDS}
        tasks = []
        for row in record["tasks"]:
            task = {key: row.get(key) for key in TASK_FIELDS}
            # A lost batch lease can leave the final task update unwritten.
            if batch["state"] == "interrupted" and task["state"] in ("starting", "running"):
                task["state"] = "interrupted"
            tasks.append(task)
            states[task["state"]] += 1
            for key in USAGE_FIELDS:
                if task[key] is not None:
                    usage[key] += task[key]
                    reports[key] += 1
        batches.append(dict(batch, tasks=tasks))
    return {
        "timestamp": time.time(), "system": system_stats(root), "batches": batches,
        "tasks": sum(states.values()), "states": states, "reports": reports,
        "usage": {key: usage.get(key) for key in USAGE_FIELDS},
    }


class Metrics:
    """Count each observed attempt once, even when journals disappear between scrapes."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seen = set()
        self.totals = Counter()

    def render(self, data):
        lines = []
        with self.lock:
            for batch in data["batches"]:
                for task in batch["tasks"]:
                    key = (batch["id"], task["number"], task["attempt"])
                    if not task["attempt"] or task["finished"] is None or key in self.seen:
                        continue
                    self.seen.add(key)
                    self.totals["finished_attempts"] += 1
                    for field in USAGE_FIELDS:
                        if task[field] is not None:
                            self.totals[field] += task[field]
            for field in ("finished_attempts", *USAGE_FIELDS):
                if field != "finished_attempts" and field not in self.totals:
                    continue
                name = f"cow_agent_{field}_total"
                lines.extend([f"# TYPE {name} counter", f"{name} {self.totals[field]}"])

        lines.append("# TYPE cow_agent_tasks gauge")
        for state, count in sorted(data["states"].items()):
            if re.fullmatch(r"[a-zA-Z0-9_-]+", state):
                lines.append(f'cow_agent_tasks{{state="{state}"}} {count}')
        system = data["system"]
        if system["disk_free_bytes"] is not None:
            lines.extend(["# TYPE cow_agent_disk_free_bytes gauge",
                          f'cow_agent_disk_free_bytes {system["disk_free_bytes"]}'])
        if system["load_average"] is not None:
            lines.append("# TYPE cow_agent_load_average gauge")
            for minutes, value in zip((1, 5, 15), system["load_average"]):
                lines.append(f'cow_agent_load_average{{minutes="{minutes}"}} {value}')
        return "\n".join(lines) + "\n"


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>cow-agent · Batches</title><link rel="stylesheet" href="/style.css">
<script defer src="/app.js"></script></head>
<body><header><h1>cow-agent</h1><span role="status" id="status">Loading…</span>
<a href="/api/status">JSON</a><a href="/metrics">Metrics</a></header>
<main><section aria-label="Overview" id="overview"></section>
<h2 id="title">Batches</h2><div id="batches"></div></main></body></html>"""

STYLE = """
* { box-sizing:border-box }
body { margin:0 auto; max-width:1240px; padding:0 clamp(16px,4vw,52px) 40px;
       background:#f6f7f9; color:#172b36; font:14px/1.55 system-ui; font-variant-numeric:tabular-nums }
header, summary { display:flex; align-items:center; flex-wrap:wrap; gap:8px 18px }
header { padding:24px 0 }
h1 { margin:0 auto 0 0; letter-spacing:-.04em; font-size:24px }
h2 { margin:32px 0 12px; font-size:18px }
a { color:#096557; text-underline-offset:3px }
span, small, th { color:#526471 }
small { display:block; font-size:13px; overflow-wrap:anywhere }
#overview { display:grid; grid-template-columns:repeat(auto-fit,minmax(175px,1fr)); gap:1px;
            background:#dce2e6; border:1px solid #dce2e6; border-radius:10px; overflow:hidden }
#overview div { padding:16px; background:white }
#overview strong { display:block; font-size:21px; letter-spacing:-.025em }
details { margin:10px 0; border:1px solid #dce2e6; border-radius:10px; background:white }
summary { padding:16px; cursor:pointer; overflow-wrap:anywhere }
summary::before { content:"▸" }
details[open] summary::before { content:"▾" }
summary div { flex:1 1 220px; min-width:0 }
summary:hover, tbody tr:hover { background:#f1f6f7 }
.table { overflow:auto }
table { width:100%; border-collapse:collapse; white-space:nowrap; text-align:right }
td, th { padding:9px 14px; border-top:1px solid #e8ecee }
th { font-weight:500; background:#fafbfc }
:is(th,td):nth-child(-n+2) { text-align:left }
[data-state=running] { color:#135cb6 }
[data-state=completed], [data-state=succeeded] { color:#096557 }
[data-state=interrupted], [data-state=failed], #status.stale { color:#ae361a }
"""

SCRIPT = """
const byId = id => document.getElementById(id);
const number = value => value == null ? '—' : value.toLocaleString();
const cost = value => value == null ? '—' :
    value.toLocaleString('en-US', {style:'currency', currency:'USD', maximumFractionDigits:6});
function node(tag, text) {
    const item = document.createElement(tag);
    if (text != null) item.textContent = text;
    return item;
}
function state(value) {
    const item = node('b', value);
    item.dataset.state = value;
    return item;
}
function stat(label, value, note) {
    const item = node('div');
    item.append(node('span', label), node('strong', value), node('small', note));
    return item;
}
function overview({tasks, states, system, reports, usage}) {
    const coverage = key => number(reports[key] || 0) + ' of ' + number(tasks) + ' tasks reported';
    const disk = system.disk_free_bytes;
    byId('overview').replaceChildren(
        stat('Tasks', number(tasks), Object.entries(states).map(([s,n]) => n+' '+s).join(' · ')),
        stat('Input tokens', number(usage.input_tokens), coverage('input_tokens')),
        stat('Output tokens', number(usage.output_tokens), coverage('output_tokens')),
        stat('Reported cost', cost(usage.cost_usd), coverage('cost_usd')),
        stat('Free disk', disk == null ? '—' : (disk / 2**30).toFixed(1)+' GiB',
             '1m load  ' + number(system.load_average?.[0]))
    );
}
function taskTable(tasks, now) {
    const table = node('table');
    const head = node('thead');
    const header = node('tr');
    const body = node('tbody');
    table.append(head, body);
    head.append(header);
    for (const label of ['Task','State','Attempt','Elapsed','Exit','Provider','Input','Output','USD'])
        header.append(node('th', label));
    for (const task of tasks) {
        const row = node('tr');
        const status = node('td');
        status.append(state(task.state));
        row.append(node('td', task.number), status);
        const end = task.finished ?? (task.state === 'running' ? now : null);
        const elapsed = task.started == null || end == null ? '—' :
            number(Math.max(0, Math.floor(end - task.started))) + 's';
        for (const value of [task.attempt, elapsed, task.exit_code, task.provider,
                             number(task.input_tokens), number(task.output_tokens), cost(task.cost_usd)])
            row.append(node('td', value ?? '—'));
        body.append(row);
    }
    return table;
}
function render(data) {
    overview(data);
    const list = byId('batches');
    byId('title').textContent = 'Batches (' + data.batches.length + ')';
    const previous = new Map(Array.from(list.children, el => [el.dataset.id, el]));
    if (!data.batches.length) list.textContent = 'No batch history in this output directory.';
    else if (!previous.size) list.replaceChildren();
    data.batches.forEach((batch, index) => {
        let panel = previous.get(batch.id);
        if (!panel) {
            panel = node('details');
            panel.dataset.id = batch.id;
            panel.open = !previous.size && index === 0;
            panel.append(node('summary'), node('div'));
            panel.lastChild.className = 'table';
        }
        if (list.children[index] !== panel) list.insertBefore(panel, list.children[index] || null);
        previous.delete(batch.id);
        const title = node('div');
        title.append(node('strong', batch.id), node('small', batch.source+' · '+batch.base.slice(0,10)));
        const done = batch.tasks.filter(t => t.finished != null).length;
        panel.firstChild.replaceChildren(title, state(batch.state),
            node('span', done+' / '+batch.count+' finished · '+batch.jobs+' slots'),
            node('small', batch.updated == null ? '—' : new Date(batch.updated*1000).toLocaleString()));
        const update = () => {
            if (panel.open) panel.lastChild.replaceChildren(taskTable(batch.tasks, data.timestamp));
            else panel.lastChild.replaceChildren();
        };
        panel.ontoggle = update;
        update();
    });
    for (const panel of previous.values()) panel.remove();
}
async function refresh() {
    const status = byId('status');
    try {
        const response = await fetch('/api/status', {mode:'same-origin'});
        if (!response.ok) throw Error();
        const data = await response.json();
        render(data);
        status.textContent = 'Updated ' + new Date(data.timestamp*1000).toLocaleTimeString();
        status.className = '';
    } catch {
        status.textContent = 'Refresh failed · retrying in 5s';
        status.className = 'stale';
    }
    setTimeout(refresh, 5000);
}
refresh();
"""


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *args):
        pass

    def trusted(self):
        port = self.server.server_port
        host = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"
        origin = "http://" + host
        return (self.headers.get_all("Host") == [host]
                and self.headers.get_all("Origin") in (None, [origin])
                and self.headers.get_all("Sec-Fetch-Site") in (None, ["none"], ["same-origin"])
                and all(ref.startswith(origin + "/") for ref in self.headers.get_all("Referer", [])))

    def respond(self, content, mime="text/plain", status=200):
        body = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                         "style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.trusted():
            self.respond("Forbidden", status=403)
        elif self.path == "/":
            self.respond(PAGE, "text/html")
        elif self.path == "/style.css":
            self.respond(STYLE, "text/css")
        elif self.path == "/app.js":
            self.respond(SCRIPT, "text/javascript")
        elif self.path == "/api/status":
            self.respond(json.dumps(snapshot(self.server.root), allow_nan=False), "application/json")
        elif self.path == "/metrics":
            self.respond(self.server.metrics.render(snapshot(self.server.root)), "text/plain; version=0.0.4")
        else:
            self.respond("Not found", status=404)


class Dashboard(ThreadingHTTPServer):
    def __init__(self, root, port):
        self.root = root
        self.metrics = Metrics()
        super().__init__(("127.0.0.1", port), Handler)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cow-agent dashboard", description=__doc__)
    parser.add_argument("--output", type=Path, default=Path.home() / ".local/state/cow-agent",
                        help="parent of batch directories (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8765,
                        help="loopback port, 0 selects an available port (default: %(default)s)")
    parser.add_argument("--once", action="store_true", help="print one JSON snapshot and exit")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    root = args.output.expanduser().resolve()
    if args.once:
        print(json.dumps(snapshot(root), allow_nan=False))
        return 0
    with Dashboard(root, args.port) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
