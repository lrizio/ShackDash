"""The link bar under the Reflector Activity table: send a picked or typed reflector to one of my hotspots."""
from __future__ import annotations

import re
import time

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QLineEdit, QSizePolicy, QWidget

from .. import config, hotspotctl
from ..theme import px
from ..widgets import DeckButton
from .base import note
from .hotspot_dialog import LETTERS, ask_login, problem, run_now, saved_login

MODE_NO = {"dstar": 1, "ysf": 2, "dmr": 3, "p25": 4, "nxdn": 5, "m17": 6}
HINT = {"dstar": "REF030, XRF757, DCS001…", "ysf": "YSF number, or FCS00105", "dmr": "talkgroup number",
        "p25": "talkgroup number", "nxdn": "talkgroup number", "m17": "M17-432"}


def parse(mode: str, text: str, module: str):
    """What was typed -> (command, arguments). Raises ValueError with a message for the user."""
    s = text.strip().upper()
    if mode == "dstar":
        m = re.fullmatch(r"(REF|XRF|DCS|XLX) ?(\d{1,3})(?: ([A-Z]))?", s)
        if not m:
            raise ValueError("Type a reflector such as REF030 or XRF757.")
        return "dstar_link", {"name": m[1] + m[2].zfill(3), "module": m[3] or module}
    if mode == "ysf":
        m = re.fullmatch(r"FCS ?(\d{3}) ?(\d{2})", s)
        if m:
            return "ysf_link", {"proto": "fcs", "name": m[1], "room": m[2]}
        m = re.fullmatch(r"(?:YSF ?)?#?(\d{1,5})", s)
        if not m:
            raise ValueError("Type the YSF number, or an FCS room such as FCS00105.")
        return "ysf_link", {"proto": "ysf", "name": m[1].zfill(5), "room": ""}
    if mode == "m17":
        m = re.fullmatch(r"(?:M17-)?([A-Z0-9]{3})(?: ([A-Z]))?", s)
        if not m:
            raise ValueError("Type an M17 reflector such as M17-432.")
        return "dv_link", {"v": f"M17-{m[1]} {m[2] or module}"}
    m = re.fullmatch(r"(?:(?:TG|P25|NXDN) ?)?(\d{1,8})", s)
    if not m:
        raise ValueError("Type a talkgroup number.")
    return ("dmr_tg" if mode == "dmr" else "dv_link"), {"v": m[1]}


def _link(ip, host, login, mode: str, c: str, args: dict) -> str:
    """Runs on a worker thread. D-STAR, YSF and DMR links change the hotspot's mode by themselves."""
    if mode in ("p25", "nxdn", "m17"):
        if hotspotctl.state(ip, host, login)["mode"] != MODE_NO[mode]:
            hotspotctl.command(ip, host, login, "mode", {"v": MODE_NO[mode]})
            time.sleep(1.0)
    msg = hotspotctl.command(ip, host, login, c, args)
    if mode == "dmr":                                   # a talkgroup alone does not connect
        hotspotctl.command(ip, host, login, "dmr_net", {"v": "on"})
    return msg


def _unlink(ip, host, login) -> str:
    """Unlinks whatever mode the hotspot is in now."""
    mode = hotspotctl.state(ip, host, login)["mode"]
    if mode == 3:
        return hotspotctl.command(ip, host, login, "dmr_net", {"v": "off"})
    return hotspotctl.command(ip, host, login, {1: "dstar_unlink", 2: "ysf_unlink"}.get(mode, "dv_unlink"), {})


class LinkBar(QWidget):
    def __init__(self, tab):
        super().__init__()
        self.tab, self.ctx, self.t = tab, tab.ctx, tab.t
        self.mode = tab.mode
        self._spots: list | None = None
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(px(10))
        self.spot = QComboBox()
        self.spot.setMinimumWidth(px(210))
        self.spot.activated.connect(self._remember)
        self.ref = QLineEdit()
        self.ref.setFixedWidth(px(230))
        self.ref.returnPressed.connect(self.link)
        self.mod_label = QLabel("module")
        self.mod = QComboBox()
        self.mod.addItems(LETTERS)
        self.link_btn = DeckButton(self.t, "LINK", role="green")
        self.unlink_btn = DeckButton(self.t, "UNLINK", role="amber")
        for b, fn in ((self.link_btn, self.link), (self.unlink_btn, self.unlink)):
            b.setMinimumSize(px(90), px(30))
            b.setMaximumHeight(px(34))
            b.clicked.connect(fn)
        self.msg = note("")
        for w in (QLabel("LINK"), self.spot, QLabel("to"), self.ref, self.mod_label, self.mod,
                  self.link_btn, self.unlink_btn):
            lay.addWidget(w)
        lay.addWidget(self.msg, 1)
        self.set_mode(self.mode)
        self.refresh_spots()

    # ---- the hotspot list comes from MY SHACK -------------------------------------------------
    def refresh_spots(self):
        spots = list(self.ctx.superspots)
        if spots == self._spots or self.spot.view().isVisible():
            return
        self._spots = spots
        want = self.ctx.cfg.get("activity_hotspot", "")
        self.spot.clear()
        for title, name, host, ip in spots:
            self.spot.addItem(title, (name, host, ip))
            if host.lower() == want:
                self.spot.setCurrentIndex(self.spot.count() - 1)
        if not spots:
            self.spot.addItem("no SuperSpot on MY SHACK yet", None)
        self.link_btn.setEnabled(bool(spots))
        self.unlink_btn.setEnabled(bool(spots))

    def _remember(self, _i):
        d = self.spot.currentData()
        if d:
            self.ctx.cfg["activity_hotspot"] = d[1].lower()
            config.save(self.ctx.cfg)

    # ---- what to link to -------------------------------------------------------------------------
    def set_mode(self, mode: str):
        self.mode = mode
        self.ref.clear()
        self.ref.setPlaceholderText(HINT[mode])
        has_module = mode in ("dstar", "m17")
        self.mod_label.setVisible(has_module)
        self.mod.setVisible(has_module)
        self.mod.setCurrentText("A" if mode == "m17" else "C")
        self.say("")

    def pick(self, item: dict):
        """A row of the table was chosen."""
        if self.mode == "ysf":
            text = str(item["key"])
        elif self.mode == "dstar":
            text = item["name"]
        elif self.mode == "m17":
            text = item["name"]
        else:
            text = re.sub(r"^(TG|P25|NXDN) ?", "", item["name"])
        self.ref.setText(text)
        if self.mode in ("dstar", "m17"):
            module = str(item.get("module") or "").upper()
            self.mod.setCurrentText(module if module in LETTERS else "A" if self.mode == "m17" else "C")

    # ---- actions ---------------------------------------------------------------------------------
    def say(self, text: str, bad: bool = False):
        self.msg.setStyleSheet(f"color:{self.t.red if bad else self.t.main};")
        self.msg.setText(text)

    def link(self):
        mode = self.mode
        try:
            c, args = parse(mode, self.ref.text(), self.mod.currentText())
        except ValueError as e:
            return self.say(str(e), True)
        self._send(lambda ip, host, login: _link(ip, host, login, mode, c, args))

    def unlink(self):
        self._send(_unlink)

    def _send(self, fn, retry: bool = True):
        d = self.spot.currentData()
        if not d:
            return
        name, host, ip = d
        login = saved_login(self.ctx, host)
        self.say(f"sending to {name}…")
        self.link_btn.setEnabled(False)
        self.unlink_btn.setEnabled(False)

        def done(msg, err):
            self.link_btn.setEnabled(True)
            self.unlink_btn.setEnabled(True)
            if err.startswith("LoginNeeded") and retry and ask_login(self, self.ctx, name, host):
                return self._send(fn, retry=False)
            if err:
                return self.say(f"{name}: {problem(err)}", True)
            self.say(f"{name}: {msg}")
            if self.ctx.poll_shack:
                QTimer.singleShot(2500, self.ctx.poll_shack)
        run_now(lambda: fn(ip, host, login), done)
