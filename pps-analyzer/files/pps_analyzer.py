#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Continuous logger and web dashboard for a NetTimeLogic Universal PPS Analyzer.

Talks to the analyzer over USB-UART or Ethernet (UDP), stores each second's offsets in
SQLite, and serves charts of offset and stability (ADEV/MDEV/TDEV). See README.md.

The register map and ASCII protocol come from NetTimeLogic's UniversalPpsAnalyzer
(https://github.com/NetTimeLogic-OpenSource/UniversalPpsAnalyzer, LGPL), in particular
Tools/PpsAnalyzerPython.py (Copyright (c) 2020, NetTimeLogic GmbH; authors Martin Burri
and Sven Meier) and Library/UniversalPpsAnalyzer/PpsTab.
"""

import base64
import collections
import contextlib
import datetime
import hashlib
import json
import math
import os
import queue
import re
import select
import socket
import sqlite3
import sys
import termios
import threading
import time
import tty
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import numpy as np

CONFIG_PATH = os.environ.get("PPS_CONFIG", "/etc/pps-analyzer.json")
DB_PATH = os.environ.get("PPS_DB", os.path.join(os.environ.get("STATE_DIRECTORY", "."), "pps-analyzer.db"))
UDP_PORT = 0xBEEF   # analyzer listens and replies on this port
UDP_MIN = 18        # analyzer expects commands padded with NULs to this length
BAUDS = (1000000, 500000, 460800, 115200)  # what NetTimeLogic's GUI tries
POLL = 0.2          # seconds between interrupt flag polls
FLUSH = 10          # seconds between DB commits
LIVE_BACKLOG = 300  # seconds of rows a new live stream starts with
MAX_STREAMS = 8
CHANNELS = 9        # reference + 8 inputs
WINDOWS = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
POINTS = 600        # target buckets per history chart

# Timestamper (TSU) registers; TSU n is at 0x10000000 * (n + 1), TSU 0 is the reference input.
REG_CONTROL, REG_STATUS, REG_VERSION = 0x00, 0x04, 0x0C
REG_IRQ, REG_IRQ_MASK, REG_EVT_COUNT = 0x30, 0x34, 0x38
REG_NS, REG_S = 0x44, 0x48
COLS = [f"c{i}" for i in range(CHANNELS)]
SCHEMA = "CREATE TABLE IF NOT EXISTS samples (ts INTEGER PRIMARY KEY, " + \
    ", ".join(f"{c} INTEGER" for c in COLS) + ")"
INSERT = f"INSERT OR REPLACE INTO samples VALUES (?{', ?' * CHANNELS})"
# Per bucket and channel: count, sum, sum of squares, min, max.
AGG_COLS = ", ".join(f"COUNT({c}), SUM({c}), SUM({c}*1.0*{c}), MIN({c}), MAX({c})" for c in COLS)
AGG = "SELECT ts/?*? AS b, " + AGG_COLS + " FROM samples WHERE ts>=? GROUP BY b ORDER BY b"  # nosec B608
SELECT_ALL = "SELECT ts, " + ", ".join(COLS) + " FROM samples WHERE ts>=? ORDER BY ts"  # nosec B608

lock = threading.Lock()
live = {"connected": False, "link": "", "version": None, "error": None, "started": time.time(),
        "last": [None] * CHANNELS, "last_ts": [None] * CHANNELS, "missed": [0] * CHANNELS, "rows": 0}
cache = {}
live_rows = collections.deque(maxlen=LIVE_BACKLOG)
streams = set()  # one queue per open /api/stream
cache_lock = threading.Lock()
state = {"page": b"", "csp": "", "cfg": {}}


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    ref = cfg.get("reference") or {}
    inputs = (cfg.get("inputs") or [])[:CHANNELS - 1]
    chans = [{"name": ref.get("name") or "Reference", "delay": int(ref.get("delay", 0))}]
    for i in range(1, CHANNELS):
        c = (inputs[i - 1] if i <= len(inputs) else None) or {}
        chans.append({"name": c.get("name") or f"PPS {i}", "delay": int(c.get("delay", 0))})
    cfg["channels"] = chans
    return cfg


# ------------------------------------------------------------------ link ----

class LinkError(Exception):
    pass


def checksum(body):
    x = 0
    for ch in body:
        x ^= ord(ch)
    return f"{x:02X}"


def frame(code, fields):
    body = ",".join([code, *fields])
    return f"${body}*{checksum(body)}\r\n".encode()


def parse(line, code, addr):
    """Return a response's fields if it answers `code` for `addr`, else None."""
    m = re.fullmatch(r"\$([^*]*)\*([0-9A-Fa-f]{2})", line.strip("\x00\r\n "))
    if not m or m[2].upper() != checksum(m[1]):
        return None
    fields = m[1].split(",")
    if fields[0] == "ER":
        raise LinkError(f"analyzer error {fields[1:]} for {code} {addr or ''}")
    if fields[0] != code[0] + "R" or (addr and (len(fields) < 2 or int(fields[1], 16) != int(addr, 16))):
        return None
    if code == "RC" and len(fields) < 3:
        raise LinkError(f"short reply to RC {addr}")
    return fields[1:]


class Link:
    """One request, one response; subclasses move the bytes."""
    timeout = 0.3

    def cmd(self, code, *fields, tries=3):
        addr = fields[0] if fields else None
        for attempt in range(tries):
            try:
                return self.exchange(frame(code, fields), code, addr)
            except LinkError:
                if attempt == tries - 1:
                    raise
        return None

    def read(self, addr):
        return int(self.cmd("RC", f"0x{addr:08X}")[1], 16)

    def write(self, addr, val):
        self.cmd("WC", f"0x{addr:08X}", f"0x{val:08X}")

    def exchange(self, data, code, addr):
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


class UdpLink(Link):
    def __init__(self, host):
        self.addr = (socket.gethostbyname(host), UDP_PORT)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", UDP_PORT))
        self.name = f"udp {host}"

    def exchange(self, data, code, addr):
        self.sock.sendto(data.ljust(UDP_MIN, b"\0"), self.addr)
        deadline = time.monotonic() + self.timeout
        while (left := deadline - time.monotonic()) > 0:
            if not select.select([self.sock], [], [], left)[0]:
                break
            pkt, src = self.sock.recvfrom(1500)
            if src[0] == self.addr[0] and (fields := parse(pkt.decode("ascii", "replace"), code, addr)) is not None:
                return fields  # late replies to earlier requests don't match addr, so they're skipped
        raise LinkError(f"no reply to {code} {addr or ''}")

    def close(self):
        self.sock.close()


class SerialLink(Link):
    def __init__(self, dev, baud):
        self.fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(self.fd)
        self.dev, self.buf = dev, b""
        for b in [baud] + [x for x in BAUDS if x != baud]:
            self.set_baud(b)
            try:
                self.cmd("CC", tries=1)
                self.name = f"serial {dev} @ {b}"
                return
            except LinkError:
                continue
        os.close(self.fd)
        raise LinkError(f"no analyzer on {dev} at {', '.join(map(str, BAUDS))} baud")

    def set_baud(self, baud):
        attrs = termios.tcgetattr(self.fd)
        attrs[4] = attrs[5] = getattr(termios, f"B{baud}")
        attrs[2] = (attrs[2] | termios.CLOCAL | termios.CREAD) & ~termios.CRTSCTS
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)

    def exchange(self, data, code, addr):
        termios.tcflush(self.fd, termios.TCIFLUSH)
        self.buf = b""
        os.write(self.fd, data)
        deadline = time.monotonic() + self.timeout
        while (left := deadline - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], left)[0]:
                break
            self.buf += os.read(self.fd, 256)
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                if (fields := parse(line.decode("ascii", "replace"), code, addr)) is not None:
                    return fields
        raise LinkError(f"no reply to {code} {addr or ''}")

    def close(self):
        os.close(self.fd)


def open_link(cfg):
    kind, _, target = cfg["connection"].partition(":")
    if kind == "udp":
        return UdpLink(target)
    if kind == "serial":
        return SerialLink(target, int(cfg.get("baud", BAUDS[0])))
    raise LinkError(f"connection must be udp:<ip> or serial:<device>, not {cfg['connection']!r}")


# ---------------------------------------------------------------- logger ----

def tsu(n, reg):
    return 0x10000000 * (n + 1) + reg


class Recorder:
    """Pairs each input's timestamp with the reference's for the same second, and writes rows."""

    def __init__(self, db, cfg):
        self.db, self.cfg = db, cfg
        self.pending, self.rows = {}, []
        self.delta = None  # unix time minus analyzer seconds
        self.last_commit = self.last_prune = time.monotonic()

    def add(self, ch, s, ns):
        if ns > 500_000_000:  # edge just before the second boundary
            s, ns = s + 1, ns - 1_000_000_000
        now = time.time()
        if self.delta is None or abs(now - (s + self.delta)) > 2.5:  # first sample, or the analyzer restarted
            self.delta = round(now - s)
        ts = s + self.delta
        self.pending.setdefault(ts, [None] * CHANNELS)[ch] = ns - self.cfg["channels"][ch]["delay"]
        with lock:
            live["last_ts"][ch] = ts

    def flush(self):
        """Finish seconds that can't get more samples, then commit now and then."""
        cutoff = time.time() - 1.5
        for ts in sorted(t for t in self.pending if t < cutoff):
            raw = self.pending.pop(ts)
            ref = raw[0]
            row = [ref] + [None if v is None or ref is None else v - ref for v in raw[1:]]
            self.rows.append((ts, *row))
            publish((ts, *row))
            with lock:
                for i, v in enumerate(row):
                    if v is not None:
                        live["last"][i] = v
        if self.rows and time.monotonic() - self.last_commit >= FLUSH:
            with self.db:
                self.db.executemany(INSERT, self.rows)
            with lock:
                live["rows"] += len(self.rows)
            self.rows.clear()
            self.last_commit = time.monotonic()
        days = int(self.cfg.get("retention_days", 0))
        if days and time.monotonic() - self.last_prune >= 3600:
            with self.db:
                self.db.execute("DELETE FROM samples WHERE ts < ?", (int(time.time()) - days * 86400,))
            self.last_prune = time.monotonic()


def publish(row):
    with lock:
        live_rows.append(row)
        for q in streams:
            with contextlib.suppress(queue.Full):  # a stalled browser just misses rows
                q.put_nowait(row)


def setup(link, chans):
    link.cmd("CC")
    v = link.read(tsu(0, REG_VERSION))
    with lock:
        live["version"] = f"{v >> 24}.{(v >> 16) & 0xFF}.{v & 0xFFFF}"
    counts = {}
    for n in range(len(chans)):
        link.write(tsu(n, REG_CONTROL), 1)
        link.write(tsu(n, REG_IRQ_MASK), 1)
        link.write(tsu(n, REG_IRQ), 1)  # clear any stale timestamp
        counts[n] = link.read(tsu(n, REG_EVT_COUNT))
    return counts


def poll_loop(link, rec, counts):
    nxt = time.monotonic()
    while True:
        for n, last in counts.items():
            if not link.read(tsu(n, REG_IRQ)) & 1:
                continue
            count = link.read(tsu(n, REG_EVT_COUNT))
            ns, s = link.read(tsu(n, REG_NS)), link.read(tsu(n, REG_S))
            link.write(tsu(n, REG_IRQ), 1)
            if (count - last) & 0xFFFFFFFF > 1:
                with lock:
                    live["missed"][n] += ((count - last) & 0xFFFFFFFF) - 1
            counts[n] = count
            rec.add(n, s, ns)
        rec.flush()
        nxt += POLL
        time.sleep(max(0.0, nxt - time.monotonic()))
        if nxt < time.monotonic() - 1:  # fell behind (e.g. link retries); don't try to catch up
            nxt = time.monotonic()


def logger(db):
    chans = state["cfg"]["channels"]
    rec = Recorder(db, state["cfg"])
    while True:
        link = None
        try:
            link = open_link(state["cfg"])
            counts = setup(link, chans)
            with lock:
                live.update(connected=True, link=link.name, error=None)
            log(f"connected: {link.name}, TSU version {live['version']}")
            poll_loop(link, rec, counts)
        except Exception as e:  # pylint: disable=broad-exception-caught
            with lock:
                live.update(connected=False, error=str(e))
            log(f"link: {e}")
        finally:
            if link:
                link.close()
        try:
            rec.flush()
        except sqlite3.Error as e:
            log(f"db: {e}")
        time.sleep(5)


# -------------------------------------------------------------- analysis ----

def cached(key, ttl, fn):
    """Single-flight cache, so slow queries run once however many clients ask."""
    with cache_lock:
        entry = cache.setdefault(key, {"t": 0, "v": None, "lock": threading.Lock()})
    with entry["lock"]:
        if time.time() - entry["t"] > ttl:
            entry["v"], entry["t"] = fn(), time.time()
        return entry["v"]


def reader():
    """Read-only connection for one request (sqlite3 connections aren't shared across threads)."""
    return contextlib.closing(sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10))


def summarize(rows, i, span):
    """One channel's [ts, mean, min, max] points and its stats over the whole range."""
    pts, n, s, ss = [], 0, 0, 0.0
    for r in rows:
        c, sm, sq, mn, mx = r[1 + i * 5: 6 + i * 5]
        if c:
            pts.append([r[0], sm / c, mn, mx])
            n, s, ss = n + c, s + sm, ss + sq
    if not n:
        return None, None
    mean = s / n
    sd = math.sqrt(max(0.0, ss / n - mean * mean) * n / (n - 1)) if n > 1 else 0.0
    return pts, {"n": n, "mean": mean, "sd": sd, "min": min(p[2] for p in pts), "max": max(p[3] for p in pts),
                 "coverage": n / span}


def api_history(span):
    now = int(time.time())
    step = max(1, span // POINTS)
    with reader() as db:
        rows = db.execute(AGG, (step, step, now - span)).fetchall()
    out = {"step": step, "since": now - span, "now": now, "series": {}, "stats": {}}
    for i in range(CHANNELS):
        pts, stats = summarize(rows, i, span)
        if pts:
            out["series"][i], out["stats"][i] = pts, stats
    return out


def load_phase(since):
    """Offsets since `since` as one row per second (NaN where missing), in seconds."""
    now = int(time.time())
    x = np.full((now - since + 1, CHANNELS), np.nan)
    with reader() as db:
        cur = db.execute(SELECT_ALL, (since,))
        while chunk := cur.fetchmany(50000):
            a = np.array(chunk, dtype=float)  # NULL becomes NaN
            idx = a[:, 0].astype(int) - since
            ok = (idx >= 0) & (idx < len(x))
            x[idx[ok]] = a[ok, 1:] * 1e-9
    return x


def taus(n):
    """1-2-5 sequence of averaging factors, up to a fifth of the data."""
    out, dec = [], 1
    while dec <= n // 5:
        out += [m for m in (dec, 2 * dec, 5 * dec) if m <= n // 5]
        dec *= 10
    return out


def stability(x):
    """Overlapping ADEV and MDEV (and TDEV) of 1 s phase data; NaN gaps drop only the terms they touch."""
    valid = np.count_nonzero(~np.isnan(x))
    out = {"adev": [], "mdev": [], "tdev": []}
    for m in taus(valid):
        d = x[2 * m:] - 2 * x[m:-m] + x[:-2 * m]
        ok = ~np.isnan(d)
        n = int(np.count_nonzero(ok))
        if n == 0:
            continue
        out["adev"].append([m, float(math.sqrt(np.sum(d[ok] ** 2) / (2 * m * m * n))), n])
        # Sums of m consecutive second differences; only windows without gaps count.
        c = np.concatenate(([0.0], np.cumsum(np.where(ok, d, 0.0))))
        k = np.concatenate(([0], np.cumsum(ok)))
        s, full = c[m:] - c[:-m], (k[m:] - k[:-m]) == m
        nw = int(np.count_nonzero(full))
        if nw:
            mdev = math.sqrt(np.sum(s[full] ** 2) / (2 * m ** 4 * nw))
            out["mdev"].append([m, mdev, nw])
            out["tdev"].append([m, m / math.sqrt(3) * mdev, nw])
    return out


def api_stability(span):
    x = load_phase(int(time.time()) - span)
    return {"span": span, "now": time.time(),
            "channels": {i: stability(x[:, i]) for i in range(CHANNELS) if np.any(~np.isnan(x[:, i]))}}


def api_status():
    cfg = state["cfg"]
    with lock:
        s = json.loads(json.dumps(live))
    now = time.time()
    s["channels"] = [{"i": i, "name": c["name"], "delay": c["delay"],
                      "last": s["last"][i], "active": s["last_ts"][i] is not None and now - s["last_ts"][i] < 3,
                      "missed": s["missed"][i]} for i, c in enumerate(cfg["channels"])]
    for k in ("last", "last_ts", "missed"):
        del s[k]
    try:
        s["db_bytes"] = os.path.getsize(DB_PATH)
    except OSError:
        s["db_bytes"] = None
    s["now"] = now
    s["retention_days"] = int(cfg.get("retention_days", 0))
    return s


def csv_rows(span):
    """CSV in the format of NetTimeLogic's GUI logs (UTC timestamps), for Clock Stability Lab and the like."""
    chans = state["cfg"]["channels"]
    yield ("sep=;\nTimestamp;" + ";".join(c["name"].replace(";", ",") for c in chans) + "\n").encode()
    with reader() as db:
        cur = db.execute(SELECT_ALL, (int(time.time()) - span,))
        while chunk := cur.fetchmany(10000):
            yield "".join(
                datetime.datetime.fromtimestamp(r[0], datetime.timezone.utc).strftime("%d-%m-%Y %H:%M:%S") + ";" +
                ";".join("-" if v is None else str(v) for v in r[1:]) + "\n" for r in chunk).encode()


# ------------------------------------------------------------------ http ----

def to_json(obj):
    return json.dumps(obj, allow_nan=False, separators=(",", ":")).encode()


class Handler(BaseHTTPRequestHandler):
    server_version = "pps-analyzer"
    timeout = 60

    def headers_for(self, code, ctype, length=None, cache_control="no-store", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", state["csp"])
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def send(self, code, body, ctype, cache_control="no-store"):
        self.headers_for(code, ctype, len(body), cache_control)
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):  # pylint: disable=invalid-name
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        span = WINDOWS.get(q.get("range", "24h"))
        try:
            if url.path == "/":
                self.send(200, state["page"], "text/html; charset=utf-8")
            elif url.path == "/api/status":
                self.send(200, to_json(api_status()), "application/json")
            elif url.path == "/api/history" and span:
                self.send(200, cached(f"h{span}", max(5, span // 3600), lambda: to_json(api_history(span))),
                          "application/json")
            elif url.path == "/api/stability" and span:
                self.send(200, cached(f"s{span}", max(30, span // 1440), lambda: to_json(api_stability(span))),
                          "application/json")
            elif url.path == "/api/stream":
                self.stream()
            elif url.path == "/api/csv" and span:
                name = time.strftime("pps-analyzer-%Y%m%d-%H%M", time.gmtime()) + f"-{q.get('range', '24h')}.csv"
                self.close_connection = True
                self.headers_for(200, "text/csv; charset=utf-8",
                                 extra={"Content-Disposition": f'attachment; filename="{name}"'})
                if self.command != "HEAD":
                    for chunk in csv_rows(span):
                        self.wfile.write(chunk)
            else:
                self.send(404, b"Not found\n", "text/plain; charset=utf-8")
        except OSError:  # client went away
            pass
        except Exception as e:  # pylint: disable=broad-exception-caught
            log(f"http: {e!r}")
            with contextlib.suppress(OSError):
                self.send(500, b"Internal error\n", "text/plain; charset=utf-8")

    do_HEAD = do_GET

    def stream(self):
        """Server-sent events: the recent backlog, then each second's row as it's finished."""
        q = queue.Queue(maxsize=600)
        with lock:
            if len(streams) >= MAX_STREAMS:
                self.send(503, b"Too many live streams\n", "text/plain; charset=utf-8")
                return
            streams.add(q)
            backlog = list(live_rows)
        try:
            self.close_connection = True
            self.headers_for(200, "text/event-stream")
            if self.command == "HEAD":
                return
            self.wfile.write(b"event: backlog\ndata: " + to_json(backlog) + b"\n\n")
            while True:
                try:
                    self.wfile.write(b"data: " + to_json(q.get(timeout=15)) + b"\n\n")
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")  # keeps proxies and the browser from timing out
        finally:
            with lock:
                streams.discard(q)

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        pass


def csp_hash(page, tag):
    body = re.search(rf"<{tag}>(.*?)</{tag}>", page, re.S)[1]
    return "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"


def main():
    state["cfg"] = cfg = load_config()
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "index.html"), encoding="utf-8") as f:
        page = f.read()
    state["csp"] = (f"default-src 'none'; script-src {csp_hash(page, 'script')}; style-src {csp_hash(page, 'style')}; "
                    "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    state["page"] = page.encode()
    db = sqlite3.connect(DB_PATH, check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(SCHEMA)
    live["rows"] = db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
    live_rows.extend(db.execute(SELECT_ALL, (int(time.time()) - LIVE_BACKLOG,)).fetchall())
    threading.Thread(target=logger, args=(db,), daemon=True).start()
    server = ThreadingHTTPServer((cfg.get("bind", ""), int(cfg.get("port", 80))), Handler)
    server.daemon_threads = True
    log(f"pps-analyzer on {cfg.get('bind') or '*'}:{cfg.get('port', 80)}, db {DB_PATH}, link {cfg['connection']}")
    server.serve_forever()


if __name__ == "__main__":
    main()
