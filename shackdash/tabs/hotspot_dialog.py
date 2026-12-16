"""The control window opened by clicking a SuperSpot card on MY SHACK:
frequency, mode and reflector / talkgroup."""
from __future__ import annotations

import threading
import webbrowser

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from .. import config, hotspotctl
from ..theme import px
from .base import note, panel

MODES = [(1, "D-STAR"), (2, "YSF"), (3, "DMR"), (4, "P25"), (5, "NXDN"), (6, "M17")]
LETTERS = [chr(c) for c in range(ord("A"), ord("Z") + 1)]
POLL_MS = 3000


class _Reply(QObject):
    done = Signal(object, str)

    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        self.done.connect(self.deliver, Qt.ConnectionType.QueuedConnection)

    def deliver(self, result, err):
        _pending.discard(self)
        self.callback(result, err)


_pending: set[_Reply] = set()


def run_now(fn, callback):
    """fn() on its own thread, callback(result, error) on the GUI thread. Not the data hub's pool:
    a button press must not wait behind a queue of slow internet downloads."""
    reply = _Reply(callback)
    _pending.add(reply)

    def work():
        try:
            result, err = fn(), ""
        except Exception as e:          # noqa: BLE001 - shown in the window
            result, err = None, f"{type(e).__name__}: {e}"[:300]
        try:
            reply.done.emit(result, err)
        except RuntimeError:            # the program closed meanwhile
            pass
    threading.Thread(target=work, daemon=True).start()


def _button(text, fn, checkable=False):
    b = QPushButton(text)
    b.setCheckable(checkable)
    b.setAutoDefault(False)                 # Enter in a text box must not press a random button
    b.clicked.connect(fn)
    return b


def _row(*widgets, fill=True):
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(px(6))
    for x in widgets:
        lay.addWidget(x)
    if fill:
        lay.addStretch(1)
    return w


def _edit(placeholder, width, enter=None):
    e = QLineEdit()
    e.setPlaceholderText(placeholder)
    e.setFixedWidth(px(width))
    if enter:
        e.returnPressed.connect(enter)
    return e


class LoginDialog(QDialog):
    def __init__(self, parent, name: str, user: str, has_default: bool):
        super().__init__(parent)
        self.setWindowTitle(f"Web login for {name}")
        self.user = QLineEdit(user)
        self.user.setPlaceholderText("user name")
        self.password = QLineEdit()
        self.password.setPlaceholderText("password")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.every = QCheckBox("Use this login for all my hotspots")
        self.every.setChecked(not has_default)
        lay = QVBoxLayout(self)
        lay.addWidget(note("The same user name and password you type on the hotspot's own web page. "
                           "They are saved in ShackDash's settings file on this PC, in plain text."))
        for w in (self.user, self.password, self.every):
            lay.addWidget(w)
        ok = QPushButton("SAVE")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        lay.addWidget(_row(ok, _button("CANCEL", self.reject)))
        self.resize(px(420), px(220))


def saved_login(ctx, hostname: str):
    saved = ctx.cfg.get("hotspot_logins") or {}
    e = saved.get(hostname.lower()) or saved.get("")
    return (e["user"], e["password"]) if e else None


def ask_login(parent, ctx, name: str, hostname: str) -> bool:
    """Asks for a hotspot's web login and saves it. False if the user cancelled."""
    saved = ctx.cfg.get("hotspot_logins") or {}
    old = saved_login(ctx, hostname)
    dlg = LoginDialog(parent, name, old[0] if old else "", "" in saved)
    if not dlg.exec() or not dlg.user.text().strip() or not dlg.password.text():
        return False
    saved = dict(saved)
    entry = {"user": dlg.user.text().strip(), "password": dlg.password.text()}
    if dlg.every.isChecked():
        saved[""] = entry
        saved.pop(hostname.lower(), None)
    else:
        saved[hostname.lower()] = entry
    ctx.cfg["hotspot_logins"] = saved
    config.save(ctx.cfg)
    return True


def problem(err: str) -> str:
    kind, _, text = err.partition(": ")
    return text if kind in ("CtlError", "LoginNeeded") else "No answer from the hotspot."


class HotspotDialog(QDialog):
    def __init__(self, tab, name: str, hostname: str, ip: str):
        super().__init__(tab)
        self.tab, self.name, self.hostname, self.ip = tab, name, hostname, ip
        self.t = t = tab.t
        self.ctx = tab.ctx
        self.state: dict | None = None
        self._loading = False
        self._refused = None                # a login the box rejected is not sent again
        self._shown_mode = None
        self._filled_freq = ""
        self._lists: dict[int, list] = {}
        self.setWindowTitle(f"{name} - hotspot control")
        self.resize(px(640), px(780))

        outer = QVBoxLayout(self)
        self.head = QLabel(f"<b style='color:{t.sub}'>{name}</b> · {ip}")
        self.head.setTextFormat(Qt.TextFormat.RichText)
        outer.addWidget(self.head)
        self.msg = QLabel("reading the hotspot…")
        self.msg.setWordWrap(True)
        outer.addWidget(self.msg)

        body = QWidget()
        col = QVBoxLayout(body)
        col.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        self.body = body
        body.setEnabled(False)

        # frequency
        self.freq = _edit("434.500", 140, self.set_freq)
        self.presets = QWidget()
        self.presets_lay = QHBoxLayout(self.presets)
        self.presets_lay.setContentsMargins(0, 0, 0, 0)
        col.addWidget(panel(t, "FREQUENCY (MHz)", [_row(self.freq, _button("SET", self.set_freq)), self.presets],
                            dot=t.amber))
        # mode
        self.mode_btn = {n: _button(label, lambda _=False, n=n: self.set_mode(n), True) for n, label in MODES}
        col.addWidget(panel(t, "MODE", _row(*self.mode_btn.values()), dot=t.sub))

        # reflector / talkgroup
        self.now = QLabel("")
        self.now.setWordWrap(True)
        self.link_note = note("")
        self.d_proto = QComboBox()
        self.d_proto.addItems(["REF", "XRF", "DCS", "XLX"])
        self.d_num = _edit("030", 80, self.link)
        self.d_mod = QComboBox()
        self.d_mod.addItems(LETTERS)
        self.d_mod.setCurrentText("C")
        self.f_dstar = _row(self.d_proto, self.d_num, QLabel("module"), self.d_mod)
        self.y_proto = QComboBox()
        self.y_proto.addItems(["YSF", "FCS"])
        self.y_num = _edit("number", 110, self.link)
        self.y_room = _edit("FCS room", 100, self.link)
        self.f_ysf = _row(self.y_proto, self.y_num, self.y_room)
        self.tg = _edit("talkgroup", 130, self.set_tg)
        self.f_dmr = _row(self.tg, _button("SET TALKGROUP", self.set_tg))
        self.dv_sel = _edit("talkgroup number", 220, self.link)
        self.f_dv = _row(self.dv_sel)
        self.link_btn = _button("LINK", self.link)
        self.unlink_btn = _button("UNLINK", self.unlink)
        self.common = QComboBox()
        self.recent = QComboBox()
        for cb in (self.common, self.recent):
            cb.setMinimumWidth(px(230))
            cb.activated.connect(lambda i, cb=cb: self.pick_from(cb, i))
        self.query = _edit("search the reflector list, then Enter", 320, self.do_search)
        self.results = QListWidget()
        self.results.setFixedHeight(px(150))
        self.results.itemClicked.connect(self.pick_result)
        self.results.hide()
        self.search_row = _row(self.query, _button("SEARCH", self.do_search))
        col.addWidget(panel(t, "REFLECTOR / TALKGROUP", [
            self.now, self.link_note, self.f_dstar, self.f_ysf, self.f_dmr, self.f_dv,
            _row(self.link_btn, self.unlink_btn), _row(self.common, self.recent), self.search_row, self.results],
            dot=t.main))
        col.addStretch(1)

        outer.addWidget(_row(_button("LOGIN", self.ask_login),
                             _button("OPEN ITS WEB PAGE", lambda: webbrowser.open(f"http://{self.ip}/")),
                             _button("CLOSE", self.close)))
        for f in (self.f_dstar, self.f_ysf, self.f_dmr, self.f_dv):
            f.hide()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.finished.connect(self.timer.stop)
        self.timer.start(POLL_MS)
        self.refresh()

    # ---- login -----------------------------------------------------------------------------------
    def _key(self) -> str:
        return self.hostname.lower()

    def login(self):
        return saved_login(self.ctx, self.hostname)

    def ask_login(self):
        if ask_login(self, self.ctx, self.name, self.hostname):
            self._refused = None
            self.say("Login saved.")
            self.refresh()

    # ---- talking to the hotspot ------------------------------------------------------------------
    def say(self, text: str, bad: bool = False):
        self.msg.setStyleSheet(f"color:{self.t.red if bad else self.t.main};")
        self.msg.setText(text)

    def refresh(self):
        login = self.login()
        if self._loading or (login and login == self._refused):
            return
        self._loading = True
        ip, host = self.ip, self.hostname

        def done(st, err):
            self._loading = False
            if err:
                if err.startswith("LoginNeeded"):
                    self._refused = login
                    self.state = None
                    self.body.setEnabled(False)
                    self.say(problem(err) + " Press LOGIN below.", True)
                else:
                    self.say(problem(err), True)
                return
            first = self.state is None
            self.state = st
            self.body.setEnabled(True)
            if first:
                self.msg.setText("")
            try:
                self.show_state()
            except (KeyError, TypeError, ValueError, AttributeError):
                self.say("This hotspot's firmware sent something unexpected.", True)
        run_now(lambda: hotspotctl.state(ip, host, login), done)

    def send(self, c: str, _new_freq: bool = False, **args):
        if not self.state:
            return
        login, ip, host = self.login(), self.ip, self.hostname
        self.say("sending…")

        def done(msg, err):
            if err:
                self.say(problem(err), True)
            else:
                self.say(msg)
                if _new_freq:
                    self._filled_freq = self.freq.text()      # show what the box reports next
            QTimer.singleShot(700, self.refresh)
            QTimer.singleShot(2500, self.tab.poll)
        run_now(lambda: hotspotctl.command(ip, host, login, c, args), done)

    # ---- showing ---------------------------------------------------------------------------------
    def _fill(self, cb: QComboBox, title: str, items: list):
        if self._lists.get(id(cb)) == [title, items] or cb.view().isVisible():
            return
        self._lists[id(cb)] = [title, items]
        cb.clear()
        cb.addItem(title, None)
        for code, label in items:
            cb.addItem(label, code)
        cb.setVisible(bool(items))

    def show_state(self):
        t, s = self.t, self.state
        mode, modem = s["mode"], s["modem"]
        self.head.setText(f"<b style='color:{t.sub}'>{self.name}</b> · {self.ip} · SuperSpot {s.get('fw', '')}")
        mhz = f"{modem['freq_hz'] / 1e6:.4f}"
        if self.freq.text() == self._filled_freq and not self.freq.hasFocus():   # never overwrite typing
            self.freq.setText(mhz)
            self._filled_freq = mhz
        presets = [(p["name"], p["hz"]) for p in s.get("presets") or []]
        if self._lists.get(0) != [presets, mhz]:
            self._lists[0] = [presets, mhz]
            while self.presets_lay.count():
                w = self.presets_lay.takeAt(0).widget()
                if w:
                    w.deleteLater()
            for i, (pname, hz) in enumerate(presets):
                b = _button(f"{pname} {hz / 1e6:.4f}",
                            lambda _=False, i=i: self.send("preset_apply", True, v=i), True)
                b.setChecked(hz == modem["freq_hz"])
                self.presets_lay.addWidget(b)
            self.presets_lay.addStretch(1)
        for n, b in self.mode_btn.items():
            b.setChecked(n == mode)
        if mode != self._shown_mode:
            self._shown_mode = mode
            self.f_dstar.setVisible(mode == 1)
            self.f_ysf.setVisible(mode == 2)
            self.f_dmr.setVisible(mode == 3)
            self.f_dv.setVisible(mode >= 4)
            self.search_row.setVisible(mode != 3)
            self.results.hide()
            self.query.clear()
            self.dv_sel.clear()
            self.dv_sel.setPlaceholderText("e.g. M17-432 A" if mode == 6 else "talkgroup number")
            self.link_btn.setText("CONNECT" if mode == 3 else "LINK")
            self.unlink_btn.setText("DISCONNECT" if mode == 3 else "UNLINK")
            if mode == 1:                                                     # start from the selected reflector
                target = str((s.get("dstar") or {}).get("target", ""))
                if len(target) == 8 and target[:3] in ("REF", "XRF", "DCS", "XLX") and target[3:6].isdigit():
                    self.d_proto.setCurrentText(target[:3])
                    self.d_num.setText(target[3:6])
                    self.d_mod.setCurrentText(target[7])
        note_text, recent = "", []
        if mode == 1:
            d = s["dstar"]
            linked, target = d["linked"], d["target"]
            note_text, recent = d.get("msg", ""), [(x, x) for x in d.get("recent", [])]
        elif mode == 2:
            y = s["ysf"]
            linked, target = y["linked"], y.get("room") or y.get("target", "")
            note_text, recent = y.get("msg", ""), [(x["code"], x["label"]) for x in y.get("recent", [])]
        elif mode == 3:
            r = s["dmr"]
            linked = r["connected"]
            target = (f"TG {r['tg']}" if r.get("tg") else "default talkgroups") + f" · {r.get('net', '')}"
            note_text, recent = r.get("msg", ""), [(str(x), f"TG {x}") for x in r.get("recent", [])]
        else:
            v = s.get("dv") or {}
            linked, target = v.get("linked", False), v.get("target", "")
            note_text, recent = v.get("msg", ""), [(x["code"], x["label"]) for x in v.get("recent", [])]
        if mode == 6 and modem.get("m17_ok") is False:
            note_text = "The modem firmware is too old for M17."
        word = ("Connected" if mode == 3 else "Linked to") if linked else ("Disconnected" if mode == 3 else "Not linked")
        self.now.setText(f"<b style='color:{t.main if linked else t.amber}'>{word}</b> {target or ''}")
        self.link_note.setText(note_text or "")
        self.link_note.setVisible(bool(note_text))
        kind = "talkgroups" if mode in (3, 4, 5) else "reflectors"
        self._fill(self.common, f"common {kind}…", [(x["code"], x["label"]) for x in s.get("common") or []])
        self._fill(self.recent, "recent…", recent)

    # ---- actions ---------------------------------------------------------------------------------
    def set_freq(self):
        text = self.freq.text().strip().replace(",", ".")
        try:
            ok = 100 <= float(text) < 1000
        except ValueError:
            ok = False
        if not ok:
            return self.say("Type a frequency in MHz, for example 434.500", True)
        self.send("freq", True, v=text)

    def set_mode(self, n: int):
        if self.state and n != self.state["mode"]:
            self.send("mode", v=n)
        if self.state:
            for k, b in self.mode_btn.items():
                b.setChecked(k == self.state["mode"])

    def set_tg(self):
        v = self.tg.text().strip()
        if v.isdigit():
            self.send("dmr_tg", v=v)
        else:
            self.say("Type a talkgroup number.", True)

    def link(self):
        if not self.state:
            return
        mode = self.state["mode"]
        if mode == 1:
            n = self.d_num.text().strip()
            if not (n.isdigit() and len(n) <= 3):
                return self.say("Type the reflector number, for example 030", True)
            self.send("dstar_link", name=self.d_proto.currentText() + n.zfill(3), module=self.d_mod.currentText())
        elif mode == 2:
            self.send("ysf_link", proto=self.y_proto.currentText().lower(), name=self.y_num.text().strip(),
                      room=self.y_room.text().strip())
        elif mode == 3:
            self.send("dmr_net", v="on")
        else:
            self.send("dv_link", v=self.dv_sel.text().strip())

    def unlink(self):
        if not self.state:
            return
        mode = self.state["mode"]
        if mode == 3:
            self.send("dmr_net", v="off")
        else:
            self.send({1: "dstar_unlink", 2: "ysf_unlink"}.get(mode, "dv_unlink"))

    def pick_from(self, cb: QComboBox, index: int):
        code = cb.itemData(index)
        cb.setCurrentIndex(0)
        if not code or not self.state:
            return
        mode = self.state["mode"]
        if mode == 1:                                   # "REF030 C"
            self.send("dstar_link", name=code[:6], module=code[7:8])
        elif mode == 2:                                 # "Y12345" or "F00105"
            fcs, n = code[0] == "F", code[1:]
            self.send("ysf_link", proto="fcs" if fcs else "ysf", name=n[:3] if fcs else n, room=n[3:] if fcs else "")
        elif mode == 3:
            self.send("dmr_tg", v=code)
        else:
            self.send("dv_link", v=code)

    def do_search(self):
        if not self.state or not self.query.text().strip():
            return
        mode, q = self.state["mode"], self.query.text().strip()
        kind = (self.d_proto.currentText().replace("XLX", "DCS").lower() if mode == 1 else
                {2: "ysf", 4: "p25", 5: "nxdn", 6: "m17"}.get(mode))
        if not kind:
            return
        login, ip, host = self.login(), self.ip, self.hostname

        def done(found, err):
            if err:
                return self.say(problem(err), True)
            if not self.state or self.state["mode"] != mode:
                return
            self.results.clear()
            for x in found if isinstance(found, list) else []:
                value = str(x.get("n") if mode == 1 else x.get("id"))
                item = QListWidgetItem(value if mode == 1 else f"{value}  {x.get('n', '')}")
                item.setData(Qt.ItemDataRole.UserRole, value)
                self.results.addItem(item)
            if not self.results.count():
                self.results.addItem("no match")
            self.results.show()
        run_now(lambda: hotspotctl.search(ip, host, login, kind, q), done)

    def pick_result(self, item: QListWidgetItem):
        value = item.data(Qt.ItemDataRole.UserRole)
        if not value or not self.state:
            return
        mode = self.state["mode"]
        if mode == 1:
            self.d_proto.setCurrentText(value[:3])
            self.d_num.setText(value[3:])
        elif mode == 2:
            self.y_proto.setCurrentText("YSF")
            self.y_num.setText(value)
        else:
            self.dv_sel.setText(value + " A" if mode == 6 else value)
        self.results.hide()
        self.say("Choose the module, then press LINK." if mode == 1 else "Press LINK.")
