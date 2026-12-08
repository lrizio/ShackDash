"""Reflector activity collector (tab P): which D-STAR, YSF, DMR, P25, NXDN and M17 reflectors are busy.

A Python port of the standalone Reflector Activity app (Node). It runs its own asyncio loop on a
background thread and keeps 24 h of history in SQLite. The polling intervals are deliberately slow:
these are volunteer-run servers, so don't shorten them.

  D-STAR  XLX reflectors (UDP status feed, port 10001) + DPlus REF web dashboards
  YSF     UDP "YSFS" user counts; optionally a listen-only join of the busiest ones
  DMR     TGIF's public last-heard websocket
  P25/NXDN/M17  reflectors' own public web dashboards

Every *new* last-heard entry counts as one transmission, stamped with our own clock (the servers
report times in unlabelled time zones)."""
from __future__ import annotations

import asyncio
import calendar
import gzip
import html as htmllib
import ipaddress
import json
import os
import random
import re
import socket
import sqlite3
import threading
import time
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Signal

from . import config
from . import net as _net                       # noqa: F401 - installs the IPv4-safe DNS lookup

DATA_DIR = os.path.join(config.APP_DIR, "activity")
KEEP_S = 24 * 3600
BUCKET_S, BUCKETS = 300, 12                     # the "last hour" bar graph

XLX_LIST_URL = "http://xlxapi.rlx.lu/api.php?do=GetReflectorList"
YSF_URL = "https://www.pistar.uk/downloads/YSF_Hosts.txt"          # data provided by DVRef
DPLUS_URL = "https://www.pistar.uk/downloads/DPlus_Hosts.txt"
WEB_LIST_URL = "https://www.pistar.uk/downloads/{}_Hosts.txt"      # data provided by DVRef
TGIF_URL = "wss://tgif.network/socket.io/?EIO=3&transport=websocket"

MODES = {"dstar": "D-STAR", "ysf": "YSF", "dmr": "DMR", "p25": "P25", "nxdn": "NXDN", "m17": "M17"}
WEB_MODES = ("p25", "nxdn", "m17")
# Never contacted: XLX020's operator asked not to be polled. Users can add more on the tab.
OPT_OUT = ("XLX020", "REF020", "XRF020", "DCS020")


# ---- helpers ------------------------------------------------------------------------------

def _get(url: str, timeout: float) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(3_000_000)
        if r.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
    return data.decode("utf-8", "replace")


def _host_url(host: str) -> str:
    return f"http://[{host}]/" if ":" in host else f"http://{host}/"


def _is_ipv4(s: str) -> bool:
    try:
        ipaddress.IPv4Address(s)
        return True
    except ValueError:
        return False


def _load_json(name: str):
    with open(os.path.join(DATA_DIR, name), encoding="utf-8") as f:
        return json.load(f)


def _save_text(name: str, text: str):
    try:
        with open(os.path.join(DATA_DIR, name), "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass


# ---- web dashboard parsing -------------------------------------------------------------------

_CALL_HEAD = re.compile(r"^(call\s*-?\s*sign(\s*/.*)?|call|source)$", re.I)
_TIME_HEAD = re.compile(r"(time|last\s*heard|date)", re.I)
_NOT_TIME = re.compile(r"(tx.?time|dur|uptime|connect|link)", re.I)
_NOT_ACTIVITY = re.compile(r"(reporting|last\s*seen|connected|linked since|uptime|protocol)", re.I)
_TRAFFIC_HEAD = re.compile(r"^(target|talk\s*group|dest(ination)?|dur(ation)?(\s*\(s\))?|tx.?time(\s*\(s\))?|"
                           r"last\s*heard)$", re.I)
_STAMP = re.compile(r"(\d{4}[-/.]\d\d[-/.]\d\d|\d\d[-/.]\d\d[-/.]\d{2,4}|\b\d{1,2}\s+[A-Z][a-z]{2}\b|"
                    r"\b[A-Z][a-z]{2}\s+\d{1,2}\b).{0,12}?\d{1,2}:\d\d(:\d\d)?", re.ASCII)
_CELL = re.compile(r"<(t[hd])\b[^>]*>([\s\S]*?)(?=</t[hd]>|<t[hd]\b|</tr>|\Z)", re.I)
LATE_S = 600        # a row may be listed a little after newer ones, never much later
BURST = 20          # more new rows than this in one poll is a page reloading history, not traffic


def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s).replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", re.sub(r"&#?\w+;", "", s)).strip()


def _strip(page: str) -> str:
    page = re.sub(r"<!--[\s\S]*?-->", "", page)
    page = re.sub(r"<(script|style|svg|form)\b[\s\S]*?</\1>", "", page, flags=re.I)
    return re.sub(r"<details\b[\s\S]*?<summary[^>]*>([\s\S]*?)</summary>[\s\S]*?</details>", r"\1", page, flags=re.I)


def stamp_s(t: str) -> int | None:
    """A page's own clock as a number, to compare rows of one page. None if the format is ambiguous."""
    m = re.search(r"(\d{4})[-/.](\d\d)[-/.](\d\d)\D+(\d{1,2}):(\d\d)(?::(\d\d))?", t)
    if m:
        y, mo, d = m[1], m[2], m[3]
    else:
        m = re.search(r"(\d\d)\.(\d\d)\.(\d{4})\D+(\d{1,2}):(\d\d)(?::(\d\d))?", t)    # dd.mm.yyyy (mrefd)
        if not m:
            return None
        d, mo, y = m[1], m[2], m[3]
    if not 1 <= int(mo) <= 12:
        return None
    return calendar.timegm((int(y), int(mo), int(d), int(m[4]), int(m[5]), int(m[6] or 0)))


def parse_activity(page: str) -> tuple[bool, list[dict]]:
    """(a readable activity table exists, its rows)."""
    out: dict[str, dict] = {}
    found = False
    for table in re.split(r"</table>", _strip(page), flags=re.I):
        cols = None
        for tr in re.split(r"<tr\b", table, flags=re.I)[1:]:
            text = [_clean(c[1]) for c in _CELL.findall(tr)]
            if not text:
                continue
            call = next((i for i, t in enumerate(text) if _CALL_HEAD.search(t)), -1)
            if call >= 0:                                           # header row
                when = next((i for i, t in enumerate(text) if _TIME_HEAD.search(t) and not _NOT_TIME.search(t)), -1)
                # A bare "Time | Callsign" table is usually the connected-repeater list, whose times
                # refresh on every keep-alive. Only accept tables with a column showing real traffic.
                ok = (when >= 0 and not any(_NOT_ACTIVITY.search(t) for t in text)
                      and any(_TRAFFIC_HEAD.search(t) for t in text))
                col = lambda pat: next((i for i, t in enumerate(text) if re.search(pat, t, re.I)), -1)
                cols = {"n": len(text), "call": call, "time": when, "module": col(r"^module$"),
                        "target": col(r"^(target|talk\s*group|dest(ination)?)$"), "mode": col(r"^mode$")} if ok else None
                found = found or ok
                continue
            if not cols or len(text) < cols["n"] - 1:
                continue
            at = lambda k: text[cols[k]] if 0 <= cols[k] < len(text) else ""
            m = _STAMP.search(at("time"))               # absolute stamps only: "2 min ago" would re-count forever
            station = re.split(r"[\s/,(-]+", at("call").upper())[0]
            if not m or not re.fullmatch(r"(?=.*\d)[A-Z0-9]{3,10}", station):
                continue
            out[f"{station}|{m[0]}"] = {"call": station, "time": m[0], "module": at("module")[:1].upper(),
                                        "target": at("target"), "mode": at("mode")}
    return found, list(out.values())


def take_new(ref: dict, rows: list[dict]) -> list[dict]:
    """Which of this poll's rows are new transmissions? Updates ref['seen'] and ref['newest']."""
    key = lambda r: f"{r['call']}|{r['time']}"
    seen = ref.get("seen")
    fresh = [r for r in rows if key(r) not in seen] if seen is not None else []    # first look is a baseline
    newest = ref.get("newest")
    # some pages only sometimes include their full log, so "not seen before" alone would count old rows
    fresh = [r for r in fresh if stamp_s(r["time"]) is None or newest is None or stamp_s(r["time"]) >= newest - LATE_S]
    if len(fresh) > BURST:
        fresh = []
    for r in rows:
        t = stamp_s(r["time"])
        if t is not None and (ref.get("newest") is None or t > ref["newest"]):
            ref["newest"] = t
    keys = dict(seen or {})
    keys.update((key(r), None) for r in rows)       # keep old keys: a row that returns isn't counted again
    ref["seen"] = dict.fromkeys(list(keys)[-max(600, len(rows) * 2):])
    return fresh


def _is_mode_dashboard(mode: str, page: str) -> bool:
    title = re.search(r"<title[^>]*>[\s\S]*?</title>", page, re.I)
    heads = re.findall(r"<h[1-3][^>]*>[\s\S]*?</h[1-3]>", page, re.I)[:4]
    head = _clean((title[0] if title else "") + " " + " ".join(heads))
    if re.search(r"xlx|urfd|\bURF\w{3}\b", head, re.I):      # multi-protocol pages mix every mode together
        return False
    if mode == "m17":
        return bool(re.search(r"mrefd|m17", head, re.I) or re.search(r"mrefd", page, re.I))
    if re.search(r"mrefd", page, re.I):
        return False
    return bool(re.search(r"p25|project\s*25" if mode == "p25" else r"nxdn", head, re.I))


def _rows_for(ref: dict, rows: list[dict]) -> list[dict]:
    """The rows that belong to one reflector: right mode, and (P25/NXDN) the right talkgroup."""
    def mine(r):
        if re.search(r"DMR|YSF|D-?STAR|P25|NXDN|M17", r["mode"], re.I) and ref["mode"].upper() not in r["mode"].upper():
            return False
        if ref["mode"] == "m17":
            return not ref["shared"]
        tg = re.search(r"(?:TG\s*)?\b(\d{1,7})\b", r["target"])
        if tg:
            return tg[1] == ref["id"]
        return not ref["shared"]            # no talkgroup shown: only safe if the host has one reflector
    return [r for r in rows if mine(r)]


def web_name(mode: str, ident: str) -> str:
    if mode == "m17":
        return ident if ident.startswith("M17-") else "M17-" + ident
    return f"{mode.upper()} {ident}"


_DPLUS_ROW = re.compile(
    r"<td[^>]*>\s*<span[^>]*>([^<]*)</span>\s*</td>\s*<td[^>]*>\s*<span[^>]*>[^<]*</span>\s*</td>\s*"
    r"<td[^>]*>\s*<span[^>]*>\s*([A-Z])\s*</span>\s*</td>\s*<td[^>]*>\s*<span[^>]*>\s*"
    r"(\d{4}/\d\d/\d\d \d\d:\d\d:\d\d)\s*</span>")


def parse_dplus(page: str) -> tuple[list[tuple], int | None]:
    i = re.search(r"Last Heard", page, re.I)
    rows = [(c.replace("&nbsp;", " ").strip(), m, t) for c, m, t in _DPLUS_ROW.findall(page[i.start():] if i else "")]
    n = re.search(r"(\d+)\s+remote users?\s*-\s*(\d+)\s+gateways?", page, re.I)
    return rows, int(n[1]) + int(n[2]) if n else None


# ---- the engine (everything below runs on the collector thread) --------------------------------

class _Udp(asyncio.DatagramProtocol):
    def __init__(self, on_packet):
        self.on_packet = on_packet

    def datagram_received(self, data, addr):
        try:
            self.on_packet(data, addr)
        except Exception:           # noqa: BLE001 - a bad packet must not stop the socket
            traceback.print_exc()

    def error_received(self, exc):
        pass                        # e.g. "port unreachable" from a reflector that is down


class _Engine:
    def __init__(self, call: str, listen_on: bool, skip: tuple):
        self.call = re.sub(r"[^A-Z0-9]", "", call.upper())[:10]
        self.listen_on = listen_on and bool(self.call)
        self.opt_out = set(OPT_OUT) | {s.upper().strip() for s in skip if s.strip()}
        self.opt_out_ips: set[str] = set()
        self.started = time.time()
        self.refs: dict[str, dict] = {}                 # XLX
        self.by_ip: dict[str, dict] = {}
        self.dplus: dict[str, dict] = {}
        self.ysf: dict[str, dict] = {}
        self.ysf_by_addr: dict[tuple, dict] = {}
        self.ysf_buf: list[tuple] = []
        self.listen: dict[str, dict] = {}
        self.web = {m: {"listed": 0, "refs": {}} for m in WEB_MODES}
        self.tg_names: dict[int, str] = {}
        self.tgif_up = False
        self.standalone = False                          # the separate Reflector Activity app is also running
        self.db: sqlite3.Connection | None = None
        self.udp = self.ysf_udp = self.listen_udp = None
        self.pool = ThreadPoolExecutor(max_workers=24, thread_name_prefix="reflect")
        self.tasks: set = set()

    # ---- database -----------------------------------------------------------------
    def _open_db(self):
        path = os.path.join(DATA_DIR, "activity.db")

        def attempt():
            d = sqlite3.connect(path, isolation_level=None, timeout=5)
            try:
                d.execute("PRAGMA journal_mode=WAL")
                if d.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("integrity check failed")
            except sqlite3.Error:
                d.close()
                raise
            return d
        try:
            self.db = attempt()
        except sqlite3.Error:
            traceback.print_exc()
            for ext in ("", "-wal", "-shm"):
                try:
                    os.replace(path + ext, path + ".corrupt" + ext)
                except OSError:
                    pass
            self.db = attempt()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (ts REAL, ref TEXT, module TEXT, call TEXT, mode TEXT, dur REAL);
            CREATE INDEX IF NOT EXISTS events_mode_ts ON events(mode, ts);
            CREATE TABLE IF NOT EXISTS ysf_samples (ts REAL, ref TEXT, users INTEGER);
            CREATE INDEX IF NOT EXISTS ysf_ts ON ysf_samples(ts);
            CREATE TABLE IF NOT EXISTS tg_names (tg INTEGER PRIMARY KEY, name TEXT);
        """)
        self.tg_names = dict(self.db.execute("SELECT tg, name FROM tg_names"))

    def _event(self, ref, module, call, mode, dur=0.0, ts=None):
        try:
            self.db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)",
                            (ts or time.time(), ref, module, call, mode, dur))
        except sqlite3.Error:
            traceback.print_exc()

    def _prune(self):
        cut = time.time() - KEEP_S
        self.db.execute("DELETE FROM events WHERE ts < ?", (cut,))
        self.db.execute("DELETE FROM ysf_samples WHERE ts < ?", (cut,))

    # ---- plumbing -----------------------------------------------------------------
    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def _every(self, seconds, fn, first=None):
        async def run():
            await asyncio.sleep(seconds if first is None else first)
            while True:
                try:
                    r = fn()
                    if asyncio.iscoroutine(r):
                        await r
                except asyncio.CancelledError:
                    raise
                except Exception:       # noqa: BLE001 - try again next round
                    traceback.print_exc()
                await asyncio.sleep(seconds)
        self._spawn(run())

    async def _fetch(self, url, timeout):
        return await asyncio.get_running_loop().run_in_executor(self.pool, _get, url, timeout)

    @staticmethod
    async def _each(items, size, fn):
        it = iter(items)

        async def worker():
            for x in it:
                await fn(x)
        await asyncio.gather(*(worker() for _ in range(size)))

    async def run(self, stop: asyncio.Event):
        os.makedirs(DATA_DIR, exist_ok=True)
        self._open_db()
        loop = asyncio.get_running_loop()
        endpoint = lambda cb: loop.create_datagram_endpoint(lambda: _Udp(cb), local_addr=("0.0.0.0", 0),
                                                            family=socket.AF_INET)
        self.udp, _ = await endpoint(self._on_xlx)
        self.ysf_udp, _ = await endpoint(self._on_ysf)
        self.listen_udp, _ = await endpoint(self._on_listen)
        self._spawn(self._start_dstar())
        self._spawn(self._start_ysf())
        self._spawn(self._start_web())
        self._spawn(self._tgif())
        self._every(3600, self._prune, first=5)
        self._every(60, self._check_standalone, first=1)
        try:
            await stop.wait()
        finally:
            for L in self.listen.values():
                self._tag(b"YSFU", L)                   # unlink politely
            await asyncio.sleep(0.2)
            for t in list(self.tasks):
                t.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
            for tr in (self.udp, self.ysf_udp, self.listen_udp):
                tr.close()
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.db.close()

    async def _check_standalone(self):
        try:
            text = await self._fetch("http://127.0.0.1:8787/api/modes", 1.5)
            self.standalone = '"dstar"' in text
        except OSError:
            self.standalone = False

    # ---- D-STAR: XLX over UDP --------------------------------------------------------
    async def _start_dstar(self):
        await self._load_xlx()
        self._every(30, self._poll_xlx, first=0)
        self._every(6 * 3600, self._load_xlx)
        await self._start_dplus()

    async def _load_xlx(self):
        try:
            xml = await self._fetch(XLX_LIST_URL, 20)
        except OSError as e:
            print("[reflectors] XLX list failed:", e)
            return
        for block in xml.split("<reflector>")[1:]:
            tag = lambda t: (m[1].strip() if (m := re.search(f"<{t}>([\\s\\S]*?)</{t}>", block)) else "")
            name, ip = tag("name"), tag("lastip")
            if not re.fullmatch(r"XLX\d+", name) or not _is_ipv4(ip):
                continue
            if any(p + name[3:] in self.opt_out for p in ("XLX", "XRF", "DCS", "REF")):
                self.opt_out_ips.add(ip)
                continue
            r = self.refs.setdefault(name, {"name": name, "reply": 0.0, "sent": 0, "seen": None, "nodes": 0,
                                            "next": 0.0, "tx": 0.0})
            r.update(ip=ip, country=htmllib.unescape(tag("country")), dashboard=tag("dashboardurl"),
                     comment=htmllib.unescape(tag("comment")))
            self.by_ip[ip] = r

    async def _poll_xlx(self):
        self.xlx_cycle = getattr(self, "xlx_cycle", 0) + 1
        now = time.time()
        due = [r for r in self.refs.values()
               if (r["reply"] or r["sent"] < 5 or self.xlx_cycle % 20 == 0) and now >= r["next"]]
        for i, r in enumerate(due):
            r["sent"] += 1
            self.udp.sendto(b"hello", (r["ip"], 10001))
            # every minute while there is traffic, every 5 minutes when idle, spread a little
            r["next"] = now + (60 if now - r["tx"] < 900 else 300) - 5 + random.random() * 3
            if i % 50 == 49:
                await asyncio.sleep(0.15)

    def _on_xlx(self, data, addr):
        r = self.by_ip.get(addr[0])
        if not r:
            return
        try:
            j = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(j, dict):
            return
        r["reply"] = time.time()
        if isinstance(j.get("nodes"), list):
            r["nodes"] = len(j["nodes"])
        if isinstance(j.get("stations"), list):
            cur, fresh = set(), []
            for s in j["stations"]:
                key = "|".join(str(s.get(k)) for k in ("callsign", "node", "module", "time"))
                cur.add(key)
                if r["seen"] is not None and key not in r["seen"]:
                    fresh.append(s)
            r["seen"] = cur                             # the first snapshot is only a baseline
            if fresh:
                r["tx"] = time.time()
            for s in fresh:
                self._event(r["name"], str(s.get("module") or "").strip() or "?", str(s.get("callsign") or "?").strip(), "dstar")

    # ---- D-STAR: DPlus (REF) web dashboards -------------------------------------------
    def _apply_dplus(self, found):
        for f in found:
            if f["name"] not in self.opt_out and f["ip"] not in self.opt_out_ips:
                self.dplus.setdefault(f["name"], {"seen": None, "nodes": None, "ok": 0.0}).update(f)

    async def _start_dplus(self):
        age = float("inf")
        try:
            c = _load_json("dplus_dashboards.json")
            self._apply_dplus(c["found"])
            age = time.time() - c["ts"]
        except (OSError, ValueError, KeyError):
            pass
        if age > 7 * 86400:
            self._spawn(self._discover_dplus())
        self._every(60, self._poll_dplus, first=5)
        self._every(7 * 86400, self._discover_dplus)

    async def _discover_dplus(self):
        try:
            text = await self._fetch(DPLUS_URL, 30)
        except OSError as e:
            print("[reflectors] DPlus list failed:", e)
            return
        skip = set(self.by_ip) | self.opt_out_ips       # XLX hosts already covered, plus opted-out hosts
        cands = []
        for line in text.splitlines():
            p = line.split()
            if len(p) >= 2 and re.fullmatch(r"REF\d{3}", p[0]) and _is_ipv4(p[1]) \
                    and p[1] not in skip and p[0] not in self.opt_out:
                cands.append((p[0], p[1]))
        found = []

        async def look(c):
            try:
                page = await self._fetch(_host_url(c[1]), 6)
            except Exception:           # noqa: BLE001 - no web server: not a dashboard host
                return
            if re.search(r"DPLUS Dashboard|DREFD", page) and parse_dplus(page)[0]:
                v = re.search(r"DREFD version ([\d.]+)", page)
                found.append({"name": c[0], "ip": c[1], "version": v[1] if v else ""})
        await self._each(cands, 20, look)
        if len(found) >= 10:                            # otherwise keep the old list
            _save_text("dplus_dashboards.json", json.dumps({"ts": time.time(), "found": found}))
            self._apply_dplus(found)

    async def _poll_dplus(self):
        async def poll(d):
            try:
                rows, nodes = parse_dplus(await self._fetch(_host_url(d["ip"]), 8))
            except Exception:           # noqa: BLE001 - unreachable this round
                return
            d["ok"] = time.time()
            if nodes is not None:
                d["nodes"] = nodes
            if not rows:                # empty or odd page: keep the snapshot so nothing is re-counted
                return
            cur = {"|".join(r) for r in rows}
            if d["seen"] is not None:
                for call, module, when in rows:
                    if f"{call}|{module}|{when}" not in d["seen"]:
                        self._event(d["name"], module, call or "?", "dstar")
            d["seen"] = cur
        await self._each(list(self.dplus.values()), 10, poll)

    # ---- YSF: user counts ---------------------------------------------------------------
    async def _start_ysf(self):
        await self._load_ysf()
        self._every(60, self._poll_ysf, first=0)
        self._every(5, self._flush_ysf)
        self._every(24 * 3600, self._load_ysf)
        if self.listen_on:
            self._every(15 * 60, self._select_listeners, first=90)   # after a couple of status polls
            self._every(5, self._poll_listeners)
            self._every(1, self._sweep_streams)

    async def _load_ysf(self):
        try:
            text = await self._fetch(YSF_URL, 30)
            if not re.search(r"^\d+;", text, re.M):
                raise ValueError("unexpected content")
            _save_text("YSFHosts.txt", text)
        except (OSError, ValueError) as e:
            print("[reflectors] YSF list failed, using the cached copy:", e)
            try:
                with open(os.path.join(DATA_DIR, "YSFHosts.txt"), encoding="utf-8") as f:
                    text = f.read()
            except OSError:
                return
        rows = []
        for line in text.splitlines():
            p = line.split(";")
            if line.startswith("#") or len(p) < 5 or not p[0] or not p[3] or not p[4].strip().isdigit():
                continue
            rows.append({"id": p[0], "name": (p[1] or p[0]).strip(), "desc": p[2].strip(), "host": p[3].strip(),
                         "port": int(p[4])})
        ips: dict[str, str] = {}
        loop = asyncio.get_running_loop()

        async def resolve(host):
            if _is_ipv4(host):
                ips[host] = host
                return
            try:
                info = await loop.run_in_executor(self.pool, socket.getaddrinfo, host, None, socket.AF_INET)
                ips[host] = info[0][4][0]
            except (OSError, UnicodeError):
                pass
        await self._each({r["host"] for r in rows}, 16, resolve)
        self.ysf_by_addr.clear()
        for row in rows:
            old = self.ysf.get(row["id"])
            ip = ips.get(row["host"]) or (old or {}).get("ip")
            if not ip:
                continue
            r = old or {"users": 0, "reply": 0.0, "sent": 0, "next": 0.0}
            r.update(row, ip=ip)
            self.ysf[row["id"]] = r
            self.ysf_by_addr[(ip, row["port"])] = r

    async def _poll_ysf(self):
        self.ysf_cycle = getattr(self, "ysf_cycle", 0) + 1
        now = time.time()
        due = [r for r in self.ysf.values()
               if (r["reply"] or r["sent"] < 5 or self.ysf_cycle % 20 == 0) and now >= r["next"]]
        for i, r in enumerate(due):
            r["sent"] += 1
            try:
                self.ysf_udp.sendto(b"YSFS", (r["ip"], r["port"]))
            except (OSError, OverflowError):
                pass
            r["next"] = now + (60 if r["users"] > 0 or r["id"] in self.listen else 300) - 5
            if i % 50 == 49:
                await asyncio.sleep(0.15)

    def _on_ysf(self, b, addr):
        r = self.ysf_by_addr.get(addr[:2])
        if not r or len(b) < 14 or b[:4] != b"YSFS":
            return
        m = re.match(rb"\s*(\d+)", b[-3:])              # the reply ends with a 3-digit user count
        if m:
            r["users"], r["reply"] = int(m[1]), time.time()
            self.ysf_buf.append((r["reply"], r["id"], r["users"]))

    def _flush_ysf(self):
        if self.ysf_buf:
            rows, self.ysf_buf = self.ysf_buf, []
            self.db.execute("BEGIN")
            self.db.executemany("INSERT INTO ysf_samples VALUES (?,?,?)", rows)
            self.db.execute("COMMIT")

    # ---- YSF listener: join the busiest reflectors (listen only) -------------------------------
    # "YSFP"+callsign(10) is a keep-alive poll, "YSFU"+callsign unlinks, "YSFD" frames carry voice:
    # gateway call at 4, talker at 14, byte 34 bit 0 = end of transmission. Only polls are ever sent.
    def _tag(self, tag: bytes, L: dict):
        self.listen_udp.sendto(tag + self.call.ljust(10).encode("latin-1"), (L["ref"]["ip"], L["ref"]["port"]))

    def _select_listeners(self):
        rows = self.db.execute("SELECT ref, AVG(users) a FROM ysf_samples WHERE ts >= ? GROUP BY ref "
                               "ORDER BY a DESC LIMIT 100", (time.time() - 1800,)).fetchall()
        want = [ref for ref, avg in rows if avg >= 1 and ref in self.ysf][:50]
        for ident in [i for i in self.listen if i not in want]:
            self._tag(b"YSFU", self.listen.pop(ident))
        for ident in want:
            self.listen.setdefault(ident, {"ref": self.ysf[ident], "reply": 0.0, "streams": {}})

    def _poll_listeners(self):
        now = time.time()
        for L in self.listen.values():
            if L["reply"] and now - L["reply"] > 30:
                L["reply"] = 0.0
            self._tag(b"YSFP", L)

    def _finish_stream(self, L, key):
        s = L["streams"].pop(key, None)
        if s and s["last"] - s["start"] + 0.09 >= 0.3:          # ignore stray single frames
            self._event(L["ref"]["id"], "", s["src"], "ysf", s["last"] - s["start"] + 0.09, s["start"])

    def _sweep_streams(self):
        now = time.time()
        for L in self.listen.values():
            for key in [k for k, s in L["streams"].items() if now - s["last"] > 2]:
                self._finish_stream(L, key)

    def _on_listen(self, b, addr):
        ref = self.ysf_by_addr.get(addr[:2])
        L = ref and self.listen.get(ref["id"])
        if not L or len(b) < 4:
            return
        now = time.time()
        if b[:4] == b"YSFP":
            L["reply"] = now
            return
        if b[:4] != b"YSFD" or len(b) < 35:
            return
        L["reply"] = now
        clean = lambda x: re.sub(r"[^\x21-\x7e]", "", b[x:x + 10].decode("latin-1")) or "?"
        src = clean(14)
        key = clean(4) + "|" + src
        s = L["streams"].get(key)
        if s and now - s["last"] > 3:
            self._finish_stream(L, key)
            s = None
        if not s:
            s = L["streams"][key] = {"start": now, "last": now, "src": src}
        s["last"] = now
        if b[34] & 1:
            self._finish_stream(L, key)

    # ---- P25 / NXDN / M17 web dashboards (plain page requests, nothing joins) ----------------------
    def _apply_web(self, mode, listed, found):
        s = self.web[mode]
        refs = {}
        for f in found:
            if web_name(mode, f["id"]).upper() in self.opt_out:
                continue
            r = s["refs"].get(f["id"], {"seen": None, "newest": None, "ok": 0.0})
            r.update(f, mode=mode)
            refs[f["id"]] = r
        s["refs"], s["listed"] = refs, listed

    async def _start_web(self):
        age = float("inf")
        try:
            c = _load_json("web_dashboards.json")
            for m in WEB_MODES:
                self._apply_web(m, c["modes"][m]["listed"], c["modes"][m]["found"])
            age = time.time() - c["ts"]
        except (OSError, ValueError, KeyError):
            pass
        if age > 7 * 86400:
            self._spawn(self._discover_web())
        self._every(60, self._poll_web, first=3)
        self._every(7 * 86400, self._discover_web)

    async def _discover_web(self):
        cache = {}
        for mode in WEB_MODES:
            try:
                text = await self._fetch(WEB_LIST_URL.format(mode.upper()), 30)
            except OSError as e:
                print(f"[reflectors] {mode} list failed:", e)
                continue
            rows = [p[:3] for p in (ln.split() for ln in text.splitlines() if not ln.startswith("#"))
                    if len(p) >= 3 and p[2].isdigit() and int(p[2])]
            if len(rows) < 20:
                continue
            by_host: dict[str, list] = {}
            for ident, host, _port in rows:
                by_host.setdefault(host, []).append(ident)
            found = []

            async def look(item, mode=mode, found=found):
                host, ids = item
                try:
                    page = await self._fetch(_host_url(host), 8)
                except Exception:           # noqa: BLE001 - no web page
                    return
                if _is_mode_dashboard(mode, page) and parse_activity(page)[0]:
                    found.extend({"id": i, "host": host, "shared": len(ids) > 1} for i in ids)
            await self._each(by_host.items(), 20, look)
            if found:
                cache[mode] = {"listed": len(rows), "found": found}
                self._apply_web(mode, len(rows), found)
        if len(cache) == len(WEB_MODES):
            _save_text("web_dashboards.json", json.dumps({"ts": time.time(), "modes": cache}))

    async def _poll_web(self):
        groups: dict[tuple, list] = {}
        for m in WEB_MODES:
            for r in self.web[m]["refs"].values():
                groups.setdefault((m, r["host"]), []).append(r)

        async def poll(group):
            try:
                found, rows = parse_activity(await self._fetch(_host_url(group[0]["host"]), 10))
            except Exception:               # noqa: BLE001 - unreachable this round
                return
            if not found:
                return
            for ref in group:
                ref["ok"] = time.time()
                for row in take_new(ref, _rows_for(ref, rows)):
                    self._event(web_name(ref["mode"], ref["id"]), row["module"], row["call"], ref["mode"])
        await self._each(groups.values(), 10, poll)

    # ---- DMR: TGIF live last-heard (anonymous, the feed their public web page uses) -----------------
    async def _tgif(self):
        from websockets.asyncio.client import connect
        seen: dict = {}
        while True:
            try:
                async with connect(TGIF_URL, user_agent_header=config.USER_AGENT, max_size=2 ** 22,
                                   ping_interval=None) as ws:
                    pinger = None
                    try:
                        while True:
                            msg = await asyncio.wait_for(ws.recv(), 180)        # quiet feed: reconnect
                            if not isinstance(msg, str):
                                continue
                            if msg.startswith("0"):                            # socket.io 2 / engine.io 3
                                every = json.loads(msg[1:]).get("pingInterval", 25000) / 1000

                                async def ping(every=every):
                                    while True:
                                        await asyncio.sleep(every)
                                        await ws.send("2")
                                pinger = self._spawn(ping())
                            elif msg == "40":
                                await ws.send('42["handshake",""]')
                                self.tgif_up = True
                            elif msg.startswith("42"):
                                ev = json.loads(msg[2:])
                                if ev and ev[0] == "lastheard" and len(ev) > 1:
                                    self._on_tgif(ev[1], seen)
                    finally:
                        self.tgif_up = False
                        if pinger:
                            pinger.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:          # noqa: BLE001 - network trouble: try again
                print("[reflectors] TGIF:", type(e).__name__, e)
            await asyncio.sleep(15)

    def _on_tgif(self, d, seen: dict):
        if not isinstance(d, dict) or not str(d.get("talkgroup") or "").isdigit():
            return
        now, tg = time.time(), int(d["talkgroup"])
        sid = d.get("streamid") or f"{tg}|{d.get('timestamp')}|{d.get('radio_id')}"
        if sid in seen:
            return
        seen[sid] = now
        if len(seen) > 2000:
            for k in [k for k, t in seen.items() if now - t > 900]:
                del seen[k]
        call = str(d.get("callsign") or "").strip() or (f"ID{d['radio_id']}" if d.get("radio_id") else "?")
        self._event(f"TG{tg}", "", call, "dmr")
        name = str(d.get("talkgroup_name") or "").strip()
        if name and self.tg_names.get(tg) != name:
            self.tg_names[tg] = name
            self.db.execute("INSERT OR REPLACE INTO tg_names VALUES (?,?)", (tg, name))

    # ---- ranking ------------------------------------------------------------------------------------
    def _events(self, mode: str, window: int) -> dict:
        now = time.time()
        since = now - window * 60
        acc: dict[str, dict] = {}
        for ts, ref, module, call, dur in self.db.execute(
                "SELECT ts, ref, module, call, dur FROM events WHERE mode = ? AND ts >= ?",
                (mode, now - BUCKETS * BUCKET_S)):
            a = acc.setdefault(ref, {"tx": 0, "calls": set(), "mods": {}, "spark": [0] * BUCKETS, "last": 0.0,
                                     "talk": 0.0})
            i = BUCKETS - 1 - int((now - ts) // BUCKET_S)
            if 0 <= i < BUCKETS:
                a["spark"][i] += 1
            a["last"] = max(a["last"], ts)
            if ts >= since:
                a["tx"] += 1
                a["calls"].add(call)
                a["talk"] += dur or 0
                if module.strip() and module != "?":
                    m = a["mods"].setdefault(module, [0, set()])
                    m[0] += 1
                    m[1].add(call)
        return acc

    def _item(self, key, name, info, a, window, dashboard="", nodes=None) -> dict:
        now = time.time()
        tx = a["tx"] if a else 0
        mods = sorted(a["mods"].items(), key=lambda kv: -kv[1][0]) if a else []
        last = a["last"] if a else 0
        detail = [f"{tx} transmissions in {window} min"]
        if mods:
            detail.append(" · ".join(f"module {m}: {v[0]} tx, {len(v[1])} stn" for m, v in mods))
        return {"key": key, "name": name, "info": info, "dashboard": dashboard, "nodes": nodes,
                "per30": round(tx * 30 / window, 1), "stations": len(a["calls"]) if a else 0, "active": tx > 0,
                "last": now - last if last else None, "module": mods[0][0] if mods else "",
                "spark": a["spark"] if a else [0] * BUCKETS, "detail": " · ".join(detail), "alias": ""}

    def rank(self, mode: str, window: int) -> dict:
        if mode == "ysf":
            items, columns, summary = self._rank_ysf(window)
        else:
            acc = self._events(mode, window)
            items = []
            columns = [("per30", "TX/30M"), ("stations", "STATIONS")]
            if mode == "dstar":
                columns.append(("nodes", "LINKED"))
                for r in self.refs.values():
                    if r["reply"]:
                        it = self._item(r["name"], r["name"], " — ".join(x for x in (r["country"], r["comment"]) if x),
                                        acc.get(r["name"]), window, r["dashboard"], r["nodes"])
                        it["alias"] = f"XRF{r['name'][3:]} DCS{r['name'][3:]}"      # same server, other protocols
                        items.append(it)
                dp = [d for d in self.dplus.values() if d["ok"]]
                for d in dp:
                    items.append(self._item(d["name"], d["name"], f"DPlus reflector (DREFD {d['version'] or '?'})",
                                            acc.get(d["name"]), window, _host_url(d["ip"]), d["nodes"]))
                summary = f"Watching {len(items) - len(dp)} of {len(self.refs)} XLX reflectors + {len(dp)} DPlus (REF)"
            elif mode == "dmr":
                for ref, a in acc.items():
                    tg = int(ref[2:])
                    items.append(self._item(ref, ref, self.tg_names.get(tg, ""), a, window,
                                            f"https://tgif.network/tgprofile.php?id={tg}"))
                summary = (f"{len(items)} TGIF talkgroups heard in the last hour · TGIF only, not all of DMR"
                           + ("" if self.tgif_up else " · connecting to TGIF…"))
            else:
                for r in self.web[mode]["refs"].values():
                    if r["ok"]:
                        name = web_name(mode, r["id"])
                        items.append(self._item(name, name, r["host"], acc.get(name), window, _host_url(r["host"])))
                summary = (f"Watching {len(items)} of {self.web[mode]['listed'] or '…'} listed reflectors · "
                           "only those with a readable public web dashboard")
        return {"mode": mode, "window": window, "items": items, "columns": columns, "summary": summary,
                "collected": int((time.time() - self.started) // 60), "standalone": self.standalone}

    def _rank_ysf(self, window: int):
        now = time.time()
        since = now - window * 60
        acc: dict[str, dict] = {}
        for ts, ref, users in self.db.execute("SELECT ts, ref, users FROM ysf_samples WHERE ts >= ?",
                                              (now - BUCKETS * BUCKET_S,)):
            a = acc.setdefault(ref, {"sum": 0, "n": 0, "peak": 0, "bs": [0] * BUCKETS, "bn": [0] * BUCKETS})
            i = BUCKETS - 1 - int((now - ts) // BUCKET_S)
            if 0 <= i < BUCKETS:
                a["bs"][i] += users
                a["bn"][i] += 1
            if ts >= since:
                a["sum"] += users
                a["n"] += 1
                a["peak"] = max(a["peak"], users)
        heard = self._events("ysf", window)
        items = []
        for r in self.ysf.values():
            if not r["reply"]:
                continue
            a, h = acc.get(r["id"]), heard.get(r["id"])
            watched = bool(self.listen.get(r["id"], {}).get("reply"))
            avg = round(a["sum"] / a["n"], 1) if a and a["n"] else r["users"]
            peak = a["peak"] if a and a["n"] else r["users"]
            tx = h["tx"] if h else 0
            items.append({
                "key": r["id"], "name": r["name"], "info": f"#{r['id']} — {r['desc']}", "dashboard": "", "alias": "",
                "now": r["users"], "avg": avg, "peak": peak, "active": avg > 0, "module": "",
                "last": now - h["last"] if h else None,
                "per30": round(tx * 30 / window, 1) if watched else None,
                "stations": (len(h["calls"]) if h else 0) if watched else None,
                "spark": [s / n if n else 0 for s, n in zip(a["bs"], a["bn"])] if a else [0] * BUCKETS,
                "detail": f"{r['users']} users now · avg {avg}, peak {peak} over {window} min · {r['host']}:{r['port']}"
                          + (f" · listening: {tx} transmissions, {round((h['talk'] if h else 0) / 60, 1)} min of talk"
                             if watched else " · not listened to")})
        if self.listen_on:
            columns = [("per30", "TX/30M"), ("stations", "STATIONS"), ("avg", "AVG USERS")]
            n = sum(1 for x in self.listen.values() if x["reply"])
            tail = f"listening to the {n} busiest for real Tx counts" if self.listen else \
                "the listener joins the busiest after about 90 s"
        else:
            columns = [("avg", "AVG USERS"), ("peak", "PEAK"), ("now", "NOW")]
            tail = "ranked by connected users (turn on YSF LISTEN for talk activity)"
        return items, columns, f"{len(items)} of {len(self.ysf)} YSF reflectors responding · {tail}"


# ---- the Qt-facing controller --------------------------------------------------------------------

class Collector(QObject):
    """Starts and stops the engine thread; ranking results arrive on the ranked signal."""
    ranked = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._engine: _Engine | None = None
        self._settings: tuple | None = None
        self.error = ""

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def apply(self, on: bool, call: str = "", listen: bool = False, skip: tuple = ()):
        """Make the collector match these settings (restarts only when they changed)."""
        want = (call, listen, tuple(skip)) if on else None
        if want == self._settings and (not on or self.running):
            return
        self.stop()
        self._settings = want
        if not on:
            return
        self.error = ""
        # a selector loop: Windows' default loop stops reading a UDP socket after "port unreachable"
        self._loop = asyncio.SelectorEventLoop()
        self._stop = asyncio.Event()
        self._engine = _Engine(call, listen, tuple(skip))
        self._thread = threading.Thread(target=self._run, args=(self._loop, self._engine, self._stop),
                                        name="reflectors", daemon=True)
        self._thread.start()

    def _run(self, loop, engine, stop):
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(engine.run(stop))
        except Exception as e:          # noqa: BLE001 - shown on the tab
            traceback.print_exc()
            self.error = f"{type(e).__name__}: {e}"
        finally:
            loop.close()

    def stop(self):
        if self.running:
            try:
                self._loop.call_soon_threadsafe(self._stop.set)
            except RuntimeError:
                pass
            self._thread.join(4)
        self._thread = None
        self._settings = None

    def request(self, mode: str, window: int):
        if not self.running:
            return
        engine = self._engine

        def work():
            if engine.db is None:
                return
            try:
                self.ranked.emit(engine.rank(mode, window))
            except (sqlite3.Error, RuntimeError):
                traceback.print_exc()
        try:
            self._loop.call_soon_threadsafe(work)
        except RuntimeError:
            pass
