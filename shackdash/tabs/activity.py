"""P · REFLECTOR ACTIVITY: which reflectors have people on them right now."""
from __future__ import annotations

import re
import time

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QHeaderView, QLineEdit, QVBoxLayout

from .. import config
from ..instruments import fill_table, make_table
from ..reflectors import MODES
from ..theme import px
from ..widgets import DeckButton
from .activity_link import LinkBar
from .base import Tab, key_row, note, panel, stretch

REFRESH_S = 10
WINDOWS = ["15 MIN", "30 MIN", "60 MIN"]
BARS = "▁▂▃▄▅▆▇█"


def apply_collector(ctx, hidden: bool):
    """Start, stop or restart the collector to match the settings."""
    cfg = ctx.cfg
    on = bool(cfg.get("activity_on")) and not hidden
    ctx.activity.apply(on, ctx.call, bool(cfg.get("activity_listen")) and bool(ctx.call),
                       tuple(cfg.get("activity_skip") or ()))


def _spark(values) -> str:
    top = max(1, max(values))
    return "".join(BARS[min(7, int(v / top * 7.99))] if v else "·" for v in values)


def _ago(s) -> str:
    if s is None:
        return "—"
    return "just now" if s < 60 else f"{int(s / 60)} min ago"


class ActivityTab(Tab):
    title = "P · ACTIVITY"
    footer = ("XLX list (xlxapi.rlx.lu) · Pi-Star host files (data from DVRef) · reflectors' own public dashboards · "
              "TGIF last-heard · estimates only · double-click a row to open its dashboard")

    def build(self):
        t = self.t
        cfg = self.ctx.cfg
        self.mode = cfg.get("activity_mode", "dstar") if cfg.get("activity_mode") in MODES else "dstar"
        self.window_min = cfg.get("activity_window", 30)
        self.sort = ""
        self.data: dict | None = None
        self.rows: list[dict] = []
        self._asked = 0.0

        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        top = QHBoxLayout()
        top.setSpacing(px(18))
        labels = {label: key for key, label in MODES.items()}
        top.addLayout(key_row(t, list(labels), lambda n: self._pick("mode", labels[n]), MODES[self.mode]), 6)
        top.addLayout(key_row(t, WINDOWS, lambda n: self._pick("window", int(n.split()[0])),
                              f"{self.window_min} MIN"), 3)
        self.collect_btn = DeckButton(t, "COLLECT", role="green", led=True)
        self.listen_btn = DeckButton(t, "YSF LISTEN", role="amber", led=True)
        for b, fn in ((self.collect_btn, self._toggle_collect), (self.listen_btn, self._toggle_listen)):
            b.setMinimumHeight(px(30))
            b.setMaximumHeight(px(34))
            b.clicked.connect(fn)
            top.addWidget(b, 2)

        filt = QHBoxLayout()
        filt.setSpacing(px(10))
        self.search = QLineEdit()
        self.search.setPlaceholderText("filter by name, country or description")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _s: self._draw())
        self.idle = QCheckBox("show idle")
        self.idle.toggled.connect(lambda _c: self._draw())
        self.skip = QLineEdit(" ".join(cfg.get("activity_skip") or []))
        self.skip.setPlaceholderText("never contact, e.g. XLX123 REF045 (press Enter)")
        self.skip.editingFinished.connect(self._set_skip)
        filt.addWidget(self.search, 5)
        filt.addWidget(self.idle)
        filt.addWidget(self.skip, 3)

        self.table = make_table(["#", "REFLECTOR", "DETAILS", "", "", "", "LAST HEARD", "LAST HOUR"],
                                {0: 40, 1: 190, 3: 90, 4: 90, 5: 90, 6: 100, 7: 120}, stretch_col=2)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeader().sectionClicked.connect(self._sort_by)
        self.table.itemSelectionChanged.connect(self._show_detail)
        self.table.itemSelectionChanged.connect(self._pick_row)
        self.table.doubleClicked.connect(self._open)
        self.status = note("")
        self.detail = note("")
        self.linkbar = LinkBar(self)
        v.addWidget(panel(t, "BUSIEST REFLECTORS",
                          [top, filt, self.status, stretch(self.table, 1), self.detail, self.linkbar],
                          dot=t.main))
        self.ctx.activity.ranked.connect(self._ranked)
        self._buttons()
        self._draw()

    # ---- controls ------------------------------------------------------------------------
    def _save(self, **values):
        self.ctx.cfg.update(values)
        config.save(self.ctx.cfg)

    def _apply(self):
        apply_collector(self.ctx, hidden=False)
        self.data = None
        self._asked = 0.0
        self._buttons()
        self._draw()

    def _buttons(self):
        on = bool(self.ctx.cfg.get("activity_on"))
        listen = bool(self.ctx.cfg.get("activity_listen"))
        self.collect_btn.set_state(text="COLLECTING" if on else "START", active=on)
        self.listen_btn.set_state(active=listen and bool(self.ctx.call), available=bool(self.ctx.call))
        self.listen_btn.setToolTip(
            f"Joins the busiest YSF reflectors listen-only as {self.ctx.call or '(set your callsign in SETUP)'} "
            "to count real transmissions. It never transmits.")

    def _toggle_collect(self):
        self._save(activity_on=not self.ctx.cfg.get("activity_on"))
        self._apply()

    def _toggle_listen(self):
        if not self.ctx.call:
            return
        self._save(activity_listen=not self.ctx.cfg.get("activity_listen"))
        self._apply()

    def _set_skip(self):
        skip = [s for s in re.split(r"[\s,;]+", self.skip.text().upper()) if s]
        if skip != (self.ctx.cfg.get("activity_skip") or []):
            self._save(activity_skip=skip)
            self._apply()

    def _pick(self, what, value):
        if what == "mode":
            self.mode, self.sort = value, ""
            self._save(activity_mode=value)
            self.linkbar.set_mode(value)
        else:
            self.window_min = value
            self._save(activity_window=value)
        self.data = None
        self._draw()
        self._request()

    def _sort_by(self, col):
        cols = self.data["columns"] if self.data else []
        if 3 <= col < 3 + len(cols):
            self.sort = cols[col - 3][0]
            self._draw()

    # ---- data ----------------------------------------------------------------------------
    def _request(self):
        self._asked = time.time()
        self.ctx.activity.request(self.mode, self.window_min)

    def tick(self):
        self.linkbar.refresh_spots()
        if time.time() - self._asked >= (REFRESH_S if self.data else 1):
            self._request()
        if not self.ctx.activity.running and self.ctx.activity.error:
            self.status.setText(f"Collector stopped: {self.ctx.activity.error}")

    def qth_changed(self):          # the callsign may have changed in SETUP
        self._buttons()

    def _ranked(self, d):
        if d["mode"] == self.mode and d["window"] == self.window_min and self.ctx.activity.running:
            self.data = d
            self._draw()

    def _mine(self, it) -> str:
        for name in [it["name"], *it["alias"].split()]:
            hs = self.ctx.shack_links.get(name.upper())
            if hs:
                return hs
        return ""

    def _draw(self):
        d = self.data
        if not self.ctx.cfg.get("activity_on"):
            self.status.setText("Press START to begin. ShackDash then polls public reflectors and dashboards while it "
                                "is running; averages take about 30 minutes to fill in.")
        elif d is None:
            self.status.setText("Collecting… first results in a few seconds.")
        if d is None or not self.ctx.cfg.get("activity_on"):
            self.rows = []
            fill_table(self.table, [])
            self.detail.setText("")
            return
        cols = d["columns"]
        keys = [k for k, _label in cols]
        first = self.sort if self.sort in keys else keys[0]
        order = [first] + [k for k in keys if k != first]
        q = self.search.text().strip().lower()
        items = [i for i in d["items"] if (self.idle.isChecked() or i["active"])
                 and (not q or q in f"{i['name']} {i['alias']} {i['info']}".lower())]
        items.sort(key=lambda i: tuple(-(i.get(k) or 0) for k in order) + (i["name"],))
        labels = [(label + " ▼" if k == first else label) for k, label in cols] + [""] * (3 - len(cols))
        self.table.setHorizontalHeaderLabels(["#", "REFLECTOR", "DETAILS", *labels, "LAST HEARD", "LAST HOUR"])
        for c in range(3):
            self.table.setColumnHidden(3 + c, c >= len(cols))
        keep = self._selected_key()
        rows, colors = [], []
        for n, i in enumerate(items, 1):
            mine = self._mine(i)
            name = i["name"] + (f" · mod {i['module']}" if i["module"] else "")
            vals = ["—" if i.get(k) is None else i[k] for k in keys] + [""] * (3 - len(keys))
            rows.append((n, name, i["info"], *vals, _ago(i["last"]), _spark(i["spark"])))
            colors.append(self.t.main if mine else self.t.amber if i["last"] is not None and i["last"] < 300 else None)
        self.rows = items
        self.table.blockSignals(True)
        fill_table(self.table, rows, colors, right={0, 3, 4, 5})
        self.table.clearSelection()
        for n, i in enumerate(items):
            if i["key"] == keep:
                self.table.selectRow(n)
                break
        self.table.blockSignals(False)
        warm = "" if d["collected"] >= d["window"] else \
            f" · only {d['collected']} min collected so far, averages still filling in"
        other = " · WARNING: the separate Reflector Activity app is also running; close it to avoid polling twice" \
            if d["standalone"] else ""
        self.status.setText(f"{d['summary']} · {len(items)} shown · amber = heard in the last 5 min, "
                            f"green = my hotspot is linked{warm}{other}")
        self._show_detail()

    def _selected_key(self):
        sel = self.table.selectionModel().selectedRows()
        return self.rows[sel[0].row()]["key"] if sel and sel[0].row() < len(self.rows) else None

    def _show_detail(self):
        key = self._selected_key()
        it = next((i for i in self.rows if i["key"] == key), None)
        if not it:
            self.detail.setText("")
            return
        extra = [f"also {it['alias'].replace(' ', ' / ')}"] if it["alias"] else []
        if self._mine(it):
            extra.append(f"linked: {self._mine(it)}")
        self.detail.setText(" · ".join([it["name"], it["detail"], *extra]))

    def _pick_row(self):
        key = self._selected_key()
        it = next((i for i in self.rows if i["key"] == key), None)
        if it:
            self.linkbar.pick(it)

    def _open(self, idx):
        if 0 <= idx.row() < len(self.rows) and self.rows[idx.row()]["dashboard"]:
            url = QUrl(self.rows[idx.row()]["dashboard"])
            if url.scheme() in ("http", "https"):
                QDesktopServices.openUrl(url)
