#!/usr/bin/env python3
"""Devin weekly quota poller + dashboard server.

Usage:
  quota.py poll          fetch quota once, append to history.jsonl, print one-liner
  quota.py serve [port]  serve dashboard at http://localhost:8377 (default), auto-poll every REFRESH_SECS

Data source: GET https://api.devin.ai/{org}/billing/quota/usage (same call the
Devin webapp's settings/usage page makes). Auth token read from
~/.local/share/devin/credentials.toml.
"""
import json, os, re, sys, time, urllib.request, datetime, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# snapshots live outside the package so pip installs can't clobber data;
# override with DEVIN_QUOTA_HOME
DATA_DIR = Path(os.environ.get("DEVIN_QUOTA_HOME",
                              Path.home() / ".local/share/devin-quota"))
HISTORY = DATA_DIR / "history.jsonl"
CREDS = Path.home() / ".local/share/devin/credentials.toml"
API = "https://api.devin.ai"
POLL_ACTIVE = 60    # seconds between polls while quota is moving
POLL_IDLE = 300     # back off to 5min when idle (integer-% moves slowly)


def token():
    m = re.search(r'windsurf_api_key = "(.+)"', CREDS.read_text())
    return m.group(1)


def org_id():
    m = re.search(r'"org_id":\s*"([^"]+)"', (Path.home() / ".config/devin/config.json").read_text())
    return m.group(1)


def api_get(path):
    req = urllib.request.Request(API + path, headers={"Authorization": "Bearer " + token()})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def fetch_snapshot():
    org = org_id()
    out = {"ts": time.time()}
    try:
        q = api_get(f"/{org}/billing/quota/usage")
        out["quota"] = q
    except Exception as e:
        out["quota_error"] = str(e)
    try:
        out["stats"] = api_get(f"/{org}/billing/usage/stats")
    except Exception as e:
        out["stats_error"] = str(e)
    try:
        out["limits"] = api_get(f"/{org}/billing/usage/limits")
    except Exception:
        pass
    return out


def poll(verbose=True):
    snap = fetch_snapshot()
    q = snap.get("quota", {})
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with HISTORY.open("a") as f:
        f.write(json.dumps(snap) + "\n")
    if verbose:
        wk = q.get("weekly_percentage", "?")
        reset = q.get("weekly_reset_at", "?")
        print(f"{time.strftime('%H:%M:%S')}  weekly={wk}%  daily={q.get('daily_percentage','?')}%  reset={reset}")
    return snap


def load_history():
    if not HISTORY.exists():
        return []
    rows = []
    for line in HISTORY.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except Exception:
            pass
    return rows


def iso_to_ts(s):
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def predict(history):
    """Return prediction dict based on weekly_pct history within the current week window."""
    ok = [h for h in history if h.get("quota", {}).get("weekly_percentage") is not None]
    latest = ok[-1] if ok else {}
    q = latest.get("quota", {})
    pct = q.get("weekly_percentage")
    reset_ts = iso_to_ts(q.get("weekly_reset_at", ""))
    week_start = reset_ts - 7 * 86400 if reset_ts else None
    pts = [(h["ts"], h["quota"]["weekly_percentage"]) for h in history
           if h.get("quota", {}).get("weekly_percentage") is not None
           and (week_start is None or h["ts"] > week_start)]
    burn_pts = []
    burned = 0.0
    prev = None
    counter_reset_ts = None
    for t, v in pts:
        if prev is None:
            burned += v
        elif v > prev:
            burned += v - prev
        elif v < prev:
            counter_reset_ts = t
            burn_pts, burned = [], v
        burn_pts.append((t, burned))
        prev = v
    out = {"pct": pct, "reset_ts": reset_ts, "samples": len(pts),
           "burned_pct": burned, "counter_reset_ts": counter_reset_ts}
    # hot rate: measured slope over the collected sample window — the upper
    # bound "if you keep burning at the recently observed pace" forecast
    if len(burn_pts) >= 2:
        (ta, ba), (tb, bb) = burn_pts[0], burn_pts[-1]
        dh = (tb - ta) / 3600
        if dh >= 1.0 and bb > ba:
            hot = (bb - ba) / dh
            out["hot_rate_per_day"] = hot * 24
            out["window_hours"] = dh
            if hot > 0:
                out["hot_exhaust_ts"] = time.time() + (100 - pct) / hot * 3600
                if reset_ts:
                    out["hot_projected_pct_at_reset"] = pct + hot * (reset_ts - time.time()) / 3600
    # week-to-date average rate. A mid-week counter drop (e.g. plan upgrade
    # changes the quota denominator) starts a new epoch: earlier samples use a
    # different unit and are excluded, so rate = burned-since-reset / elapsed.
    epoch_start = max(week_start or 0, counter_reset_ts or 0)
    if week_start and pct is not None and time.time() > epoch_start:
        elapsed_h = (time.time() - epoch_start) / 3600
        if elapsed_h > 0.2:
            rate = burned / elapsed_h
            out["rate_per_hour"] = rate
            out["rate_per_day"] = rate * 24
            out["rate_source"] = "week_avg"
            out["pace_projection_pct"] = rate * 168
            if rate > 0:
                out["exhaust_ts"] = time.time() + (100 - pct) / rate * 3600
                if reset_ts:
                    out["projected_pct_at_reset"] = pct + rate * (reset_ts - time.time()) / 3600
    return out


SESSDB = Path.home() / ".local/share/devin/cli/sessions.db"
_tok_cache = {"at": 0.0, "data": {"rows": [], "billed": [], "titles": {}, "models": {}}}
_TOK_LOCK = threading.Lock()


def _tok_scan():
    """Rebuild the token cache — the expensive 1.2GB db scan. Runs in a
    daemon thread so /api/state never waits on it."""
    import sqlite3
    try:
        db = sqlite3.connect(f"file:{SESSDB}?mode=ro", uri=True)
        rows = db.execute(
            "SELECT session_id, created_at, "
            "json_extract(metadata,'$.num_tokens_preceding'), "
            "json_extract(chat_message,'$.metadata.generation_model') "
            "FROM message_nodes WHERE created_at>? "
            "AND json_extract(metadata,'$.num_tokens_preceding') IS NOT NULL "
            "ORDER BY created_at", (time.time() - 8 * 86400,)).fetchall()
        meta = {r[0]: (r[1], r[2])
                for r in db.execute("SELECT id,title,model FROM sessions")}
        db.close()
        # Quota burn estimate: input tokens × rough relative model price,
        # attributed by each call's generation_model (sessions switch models
        # mid-flight, so the session-level model is wrong). SWE-2 is free on
        # Desktop/CLI through 2026-11-30 (SWE-1.x still bills, discounted).
        # Output tokens aren't recorded locally → attribution estimate.
        def w(model):
            model = model or ""
            for k, f in (("claude-opus", 5.0), ("claude-sonnet", 3.0),
                         ("claude-haiku", 1.0), ("gpt", 1.5),
                         ("gemini", 1.5), ("kimi", 0.8)):
                if model.startswith(k):
                    return f
            return 2.0
        rows = [[r[0], r[1], r[2], r[3] or (meta.get(r[0]) or (None, ""))[1]]
                for r in rows]
        billed = [[r[0], r[1], r[2] * w(r[3])] for r in rows
                  if not r[3].startswith("swe-2")]
        _tok_cache.update(at=time.time(), data={
            "rows": rows, "billed": billed,
            "titles": {k: v[0] for k, v in meta.items()},
            "models": {k: v[1] for k, v in meta.items()}})
    except Exception:
        pass
    finally:
        _TOK_LOCK.release()


def load_tokens():
    """Per-message input-token sizes from the local Devin CLI db (read-only).
    Always returns the last snapshot instantly; a stale cache triggers a
    background rescan rather than blocking the request."""
    if time.time() - _tok_cache["at"] > 120 and _TOK_LOCK.acquire(blocking=False):
        threading.Thread(target=_tok_scan, daemon=True).start()
    return _tok_cache["data"]


_POLL_LOCK = threading.Lock()
_LAST_REQ = 0.0  # last /api/state request time — "someone is watching"


def _poll_bg():
    try:
        poll(verbose=False)
    finally:
        _POLL_LOCK.release()


def _last_ok_ts(hist):
    return max((h["ts"] for h in hist
                if h.get("quota", {}).get("weekly_percentage") is not None), default=0)


def _scheduler():
    # keeps history.jsonl growing even when nobody has the page open:
    # 60s cadence while a dashboard tab fetched recently, else 5min
    while True:
        time.sleep(30)
        try:
            interval = POLL_ACTIVE if time.time() - _LAST_REQ < 600 else POLL_IDLE
            if time.time() - _last_ok_ts(load_history()) > interval \
                    and _POLL_LOCK.acquire(blocking=False):
                threading.Thread(target=_poll_bg, daemon=True).start()
        except Exception:
            pass


def state(force=False):
    hist = load_history()
    # failed polls (e.g. network not up yet after reboot) have quota=None —
    # skip them for "latest"/staleness so the page never renders a NaN state
    ok = [h for h in hist if h.get("quota", {}).get("weekly_percentage") is not None]
    global _LAST_REQ
    _LAST_REQ = time.time()
    # adaptive: poll fast while % changed within the last hour, slow when flat
    pcts = [h["quota"]["weekly_percentage"] for h in ok
            if h["ts"] > time.time() - 3600]
    interval = POLL_ACTIVE if len(set(pcts)) > 1 else POLL_IDLE
    stale = not ok or (time.time() - ok[-1]["ts"]) > interval
    if (force or stale) and _POLL_LOCK.acquire(blocking=False):
        # poll in background so the HTTP response is instant; next fetch picks it up
        threading.Thread(target=_poll_bg, daemon=True).start()
    # slim wire format: history rows carry only ts + weekly pct (raw snapshots
    # stay in history.jsonl on disk); keeps /api/state small enough for mobile
    slim = [{"ts": h["ts"], "p": h["quota"]["weekly_percentage"]} for h in ok]
    return {"latest": ok[-1] if ok else {}, "history": slim,
            "prediction": predict(hist), "tokens": load_tokens()}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        try:
            if self.path.startswith("/api/state"):
                force = "refresh=1" in self.path
                body = json.dumps(state(force=force)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            elif self.path == "/" or self.path.startswith("/index"):
                body = (ROOT / "dashboard.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass  # client (e.g. Safari refresh) aborted mid-write


def serve(port=8377):
    poll(verbose=True)  # seed
    threading.Thread(target=_scheduler, daemon=True).start()
    load_tokens()  # warm the token cache in the background
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"dashboard: http://localhost:{port}  (adaptive poll {POLL_ACTIVE}s active / {POLL_IDLE}s idle)")
    srv.serve_forever()


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "poll":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 1
        for _ in range(n):
            poll()
            if _ < n - 1:
                time.sleep(POLL_ACTIVE)
    elif len(sys.argv) > 1 and sys.argv[1] == "serve":
        serve(int(sys.argv[2]) if len(sys.argv) > 2 else 8377)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
