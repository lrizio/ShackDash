"""Talking to a SuperSpot hotspot's own web interface (no Qt in here).

The hotspot's web login is only ever sent after /m5status.php has shown that the
address still belongs to the same SuperSpot (addresses move with DHCP)."""
from __future__ import annotations

import base64
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor


class CtlError(ValueError):
    """A problem to show to the user as it is."""


class LoginNeeded(CtlError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):          # a redirect could carry the login elsewhere
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _fetch(ip: str, path: str, login=None, data=None, timeout: float = 6) -> tuple[int, bytes]:
    req = urllib.request.Request(f"http://{ip}{path}", data=data)
    if login:
        token = base64.b64encode(f"{login[0]}:{login[1]}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read(400_000)
    except urllib.error.HTTPError as e:
        return e.code, e.read(10_000)
    except OSError:
        raise
    except Exception as e:                        # broken HTTP from a half-booted box
        raise OSError(str(e)) from e


def _json(body: bytes):
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None


def is_superspot(m5) -> bool:
    return isinstance(m5, dict) and str(m5.get("fw", "")).startswith("SuperSpot")


def _verify(ip: str, hostname: str):
    status, body = _fetch(ip, "/m5status.php")
    m5 = _json(body) if status == 200 else None
    if not is_superspot(m5):
        raise CtlError("That address is not a SuperSpot any more. Press POLL NOW and try again.")
    if str(m5.get("hostname", "")).lower() != hostname.lower():
        raise CtlError("A different hotspot now has that address. Close this window and press POLL NOW.")


def _call(ip: str, hostname: str, login, path: str, data=None, timeout: float = 8):
    _verify(ip, hostname)
    status, body = _fetch(ip, path, login, data, timeout)
    if status == 401:
        raise LoginNeeded("The hotspot refused the login." if login else "This hotspot needs its web login.")
    res = _json(body)
    if res is None:
        raise CtlError(f"The hotspot answered HTTP {status}.")
    return res


def state(ip: str, hostname: str, login) -> dict:
    return _call(ip, hostname, login, "/api/state")


def command(ip: str, hostname: str, login, c: str, args: dict) -> str:
    form = urllib.parse.urlencode({"c": c, **{k: str(v) for k, v in args.items()}}).encode()
    res = _call(ip, hostname, login, "/api/cmd", form, timeout=12)
    if not res.get("ok"):
        raise CtlError(str(res.get("msg") or "The hotspot did not accept that."))
    return str(res.get("msg") or "Done")


def search(ip: str, hostname: str, login, kind: str, query: str) -> list:
    return _call(ip, hostname, login, "/api/hosts?" + urllib.parse.urlencode({"type": kind, "q": query}))


def find_superspots() -> list[dict]:
    """Every SuperSpot on this PC's /24: [{"ip", "hostname", "name"}]."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))               # sends nothing, only picks the LAN interface
        prefix = s.getsockname()[0].rsplit(".", 1)[0]
    finally:
        s.close()

    def probe(n):
        ip = f"{prefix}.{n}"
        try:
            status, body = _fetch(ip, "/m5status.php", timeout=4)
        except OSError:
            return None
        m5 = _json(body) if status == 200 else None
        if not is_superspot(m5):
            return None
        hostname = str(m5.get("hostname") or "")
        return {"ip": ip, "hostname": hostname, "name": str(m5.get("name") or hostname or ip)}

    with ThreadPoolExecutor(max_workers=64) as ex:
        return [r for r in ex.map(probe, range(1, 255)) if r]
