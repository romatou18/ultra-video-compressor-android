#!/usr/bin/env python3
"""
vidshrink wizard -- a Qt front end for vidshrink_core.

    1 Source   pick a folder
    2 Analyse  probe every video in it (nothing is changed)
    3 Select   tick what to recompress: by size, by codec, or by hand
    4 Format   HEVC / AV1 / WebM, encoder, quality
    5 Encode   start, pause, resume, stop -- close the app and continue next week
    6 Review   original vs new, side by side; keep original / smaller / both

Runs on Linux and Windows with PyQt6 (or PySide6) and ffmpeg. Batches are the
same job files the CLI (vidshrink.py) uses.
"""

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vidshrink_core as core

try:
    from PyQt6 import QtCore, QtGui, QtWidgets
    from PyQt6.QtCore import Qt
    Signal = QtCore.pyqtSignal
except ImportError:                       # pragma: no cover -- same API under PySide6
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import Qt
    Signal = QtCore.Signal

APP_TITLE = "vidshrink"
ROLE_SORT = Qt.ItemDataRole.UserRole + 1
STEPS = ["Batches", "1  Source", "2  Analyse", "3  Select", "4  Format", "5  Encode", "6  Review"]


def _checked(value):
    return getattr(value, "value", value) == 2


def qt_trash(path):
    """Recycle bin through Qt when send2trash is not installed."""
    res = QtCore.QFile.moveToTrash(path)
    ok = res[0] if isinstance(res, tuple) else bool(res)
    if not ok:
        raise OSError(f"could not move {path} to the recycle bin")


if core.send2trash is None and hasattr(QtCore.QFile, "moveToTrash"):
    core.send2trash = qt_trash


class Bridge(QtCore.QObject):
    """Carries callbacks from worker threads onto the GUI thread."""
    event = Signal(object)


def run_in_thread(fn, on_done=None, on_event=None):
    """Run fn(emit) in a daemon thread; on_done(result_or_exception) on the GUI thread."""
    bridge = Bridge()
    done_bridge = Bridge()
    if on_event:
        bridge.event.connect(on_event)
    if on_done:
        done_bridge.event.connect(on_done)

    def emit(value):
        try:
            bridge.event.emit(value)
        except RuntimeError:               # the app is shutting down
            pass

    def target():
        try:
            res = fn(emit)
        except Exception as e:             # noqa: BLE001 -- handed to the GUI
            res = e
        try:
            done_bridge.event.emit(res)
        except RuntimeError:               # window already gone: nobody to tell
            pass

    th = threading.Thread(target=target, daemon=True)
    th._bridges = (bridge, done_bridge)    # keep the QObjects alive with the thread
    th.start()
    return th


def label(text, bold=False, size=None, wrap=True, muted=False):
    w = QtWidgets.QLabel(text)
    w.setWordWrap(wrap)
    f = w.font()
    if bold:
        f.setBold(True)
    if size:
        f.setPointSizeF(f.pointSizeF() * size)
    w.setFont(f)
    if muted:
        pal = w.palette()
        c = pal.color(QtGui.QPalette.ColorRole.WindowText)
        c.setAlpha(165)
        pal.setColor(QtGui.QPalette.ColorRole.WindowText, c)
        w.setPalette(pal)
    return w


def num_item(text, sort_value, align_right=True):
    it = QtGui.QStandardItem(text)
    it.setData(sort_value, ROLE_SORT)
    it.setEditable(False)
    if align_right:
        it.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return it


def text_item(text, tooltip=None):
    it = QtGui.QStandardItem(text)
    it.setData(text.lower(), ROLE_SORT)
    it.setEditable(False)
    if tooltip:
        it.setToolTip(tooltip)
    return it


def make_table(model, stretch_col=0, multi=False, proxy=None):
    proxy = proxy or QtCore.QSortFilterProxyModel()
    proxy.setSourceModel(model)
    proxy.setSortRole(ROLE_SORT)
    proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
    view = QtWidgets.QTableView()
    view.setModel(proxy)
    view.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
    view.setSortingEnabled(True)
    view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    view.setWordWrap(False)
    view.setAlternatingRowColors(True)
    view.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
    view.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection if multi
                          else QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
    view.verticalHeader().setVisible(False)
    view.verticalHeader().setDefaultSectionSize(24)
    h = view.horizontalHeader()
    h.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
    h.setSectionResizeMode(stretch_col, QtWidgets.QHeaderView.ResizeMode.Stretch)
    return view, proxy


# ================================================================== pages

class Page(QtWidgets.QWidget):
    title, subtitle, step = "", "", 0
    next_text = "Next  ▸"

    def __init__(self, win):
        super().__init__()
        self.win = win

    def enter(self):
        pass

    def leave(self):
        """Called when navigating away from this page."""

    def can_next(self):
        return True

    def on_next(self):
        pass

    def back_target(self):
        return None


# ------------------------------------------------------------------ batches

class BatchesPage(Page):
    title = "Batches"
    subtitle = "Start a new batch, or continue one you paused. Batches survive closing the app."
    step = 0
    next_text = "New batch  ▸"

    def __init__(self, win):
        super().__init__(win)
        lay = QtWidgets.QVBoxLayout(self)
        self.model = QtGui.QStandardItemModel(0, 5)
        self.model.setHorizontalHeaderLabels(["Batch", "Folder", "Created", "Progress", "State"])
        self.view, self.proxy = make_table(self.model, stretch_col=1)
        self.view.doubleClicked.connect(lambda *_: self.open_selected())
        lay.addWidget(self.view, 1)
        row = QtWidgets.QHBoxLayout()
        self.b_open = QtWidgets.QPushButton("Continue / review")
        self.b_open.clicked.connect(self.open_selected)
        self.b_del = QtWidgets.QPushButton("Delete batch…")
        self.b_del.clicked.connect(self.delete_selected)
        row.addWidget(self.b_open)
        row.addWidget(self.b_del)
        row.addStretch(1)
        lay.addLayout(row)
        self.empty = label("No batches yet. Click “New batch” to pick a folder.", muted=True)
        lay.addWidget(self.empty)

    def enter(self):
        self.jobs = core.Job.list_all()
        self.model.removeRows(0, self.model.rowCount())
        for j in self.jobs:
            c = j.counts()
            running = j.lock_holder()
            state = j.state() + ("  (running elsewhere)" if running and running != os.getpid() else "")
            name = text_item(j.data["name"])
            name.setData(j.id, Qt.ItemDataRole.UserRole)
            src, out = j.totals()
            prog = f"{c['done'] + c['applied']}/{c['total']} encoded"
            if src:
                prog += f" · {core.human(src)} → {core.human(out)}"
            self.model.appendRow([
                name, text_item(j.data["source_root"], j.data["source_root"]),
                text_item(j.data["created"]),
                num_item(prog, (c["done"] + c["applied"]) / max(1, c["total"])),
                text_item(state)])
        self.view.sortByColumn(2, Qt.SortOrder.DescendingOrder)
        self.empty.setVisible(not self.jobs)
        if self.jobs:
            self.view.selectRow(0)

    def selected_job(self):
        idx = self.view.currentIndex()
        if not idx.isValid():
            return None
        jid = self.proxy.index(idx.row(), 0).data(Qt.ItemDataRole.UserRole)
        return next((j for j in self.jobs if j.id == jid), None)

    def open_selected(self):
        j = self.selected_job()
        if j:
            self.win.open_job(core.Job.load(j.path))

    def delete_selected(self):
        j = self.selected_job()
        if not j:
            return
        c = j.counts()
        msg = f"Delete batch “{j.data['name']}”?"
        if c["done"]:
            msg += (f"\n\n{c['done']} encoded file(s) have not been applied and will be "
                    "deleted. Your original videos are not touched.")
        if QtWidgets.QMessageBox.question(self, APP_TITLE, msg) != \
                QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            j.delete()
        except core.JobBusy as e:
            QtWidgets.QMessageBox.warning(self, APP_TITLE, str(e))
        self.enter()

    def on_next(self):
        self.win.new_batch()


# ------------------------------------------------------------------ source

UNITS = {"KB": 1 << 10, "MB": 1 << 20, "GB": 1 << 30}


class SizeEdit(QtWidgets.QWidget):
    """A size as number + KB/MB/GB."""
    changed = Signal()

    def __init__(self, value_bytes=0):
        super().__init__()
        h = QtWidgets.QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        self.val = QtWidgets.QDoubleSpinBox()
        self.val.setRange(0, 1_000_000)
        self.val.setDecimals(1)
        self.unit = QtWidgets.QComboBox()
        self.unit.addItems(list(UNITS))
        h.addWidget(self.val)
        h.addWidget(self.unit)
        self.set_bytes(value_bytes)
        self.val.valueChanged.connect(lambda *_: self.changed.emit())
        self.unit.currentIndexChanged.connect(lambda *_: self.changed.emit())

    def set_bytes(self, n):
        unit = "GB" if n >= 1 << 30 else "MB" if n >= 1 << 20 or n == 0 else "KB"
        self.unit.setCurrentText(unit)
        self.val.setValue(n / UNITS[unit])

    def bytes(self):
        return int(self.val.value() * UNITS[self.unit.currentText()])


class SourcePage(Page):
    title = "1 · Choose a folder"
    subtitle = ("Pick the folder and which files to examine. Nothing is changed until you approve "
                "it at the very end.")
    step = 1
    next_text = "Analyse  ▸"

    def __init__(self, win):
        super().__init__(win)
        st = win.settings
        lay = QtWidgets.QVBoxLayout(self)
        row = QtWidgets.QHBoxLayout()
        self.path = QtWidgets.QLineEdit()
        self.path.setPlaceholderText("Folder with videos…")
        self.path.textChanged.connect(lambda *_: self.win.update_nav())
        b = QtWidgets.QPushButton("Browse…")
        b.clicked.connect(self.browse)
        row.addWidget(self.path, 1)
        row.addWidget(b)
        lay.addLayout(row)
        self.recursive = QtWidgets.QCheckBox("Include subfolders")
        self.recursive.setChecked(st.value("recursive", True, bool))
        lay.addWidget(self.recursive)

        box = QtWidgets.QGroupBox("Which files to examine")
        bl = QtWidgets.QVBoxLayout(box)
        bl.addWidget(label("File types", bold=True))
        grid = QtWidgets.QGridLayout()
        saved = st.value("exts", None)
        saved = set(saved) if isinstance(saved, list) and saved else set(core.VIDEO_EXTS)
        self.ext_boxes = {}
        for k, e in enumerate(sorted(core.VIDEO_EXTS)):
            cb = QtWidgets.QCheckBox(e)
            cb.setChecked(e in saved)
            cb.toggled.connect(lambda *_: self.win.update_nav())
            grid.addWidget(cb, k // 10, k % 10)
            self.ext_boxes[e] = cb
        bl.addLayout(grid)
        brow = QtWidgets.QHBoxLayout()
        for txt, fn in (("All", lambda: self.set_exts(core.VIDEO_EXTS)),
                        ("None", lambda: self.set_exts(())),
                        ("Camera && phone only", lambda: self.set_exts(CAMERA_EXTS))):
            bb = QtWidgets.QPushButton(txt)
            bb.clicked.connect(fn)
            brow.addWidget(bb)
        brow.addStretch(1)
        bl.addLayout(brow)
        srow = QtWidgets.QHBoxLayout()
        srow.addWidget(QtWidgets.QLabel("Skip files smaller than"))
        self.min_size = SizeEdit(st.value("examine_min", 1 << 20, int))
        srow.addWidget(self.min_size)
        srow.addWidget(label("(0 = examine every size)", muted=True, wrap=False))
        srow.addStretch(1)
        bl.addLayout(srow)
        lay.addWidget(box)
        lay.addSpacing(8)
        lay.addWidget(label(
            "Always skipped: hidden files and folders (names starting with a dot), which includes "
            "vidshrink's own “.vidshrink” staging folders.\n"
            "Every examined file is opened with ffprobe and only counts if it holds a real video "
            "stream, whatever its extension (a “.mts” can be a TypeScript file, a “.mod” a Go "
            "module). The Analyse step lists what was left out, and why.", muted=True))
        lay.addStretch(1)

    def set_exts(self, exts):
        for e, cb in self.ext_boxes.items():
            cb.setChecked(e in exts)

    def exts(self):
        return [e for e, cb in self.ext_boxes.items() if cb.isChecked()]

    def enter(self):
        if not self.path.text():
            self.path.setText(self.win.settings.value("last_folder", "", str))

    def browse(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Folder with videos",
                                                       self.path.text() or os.path.expanduser("~"))
        if d:
            self.path.setText(d)

    def can_next(self):
        return os.path.isdir(self.path.text()) and bool(self.exts())

    def on_next(self):
        st = self.win.settings
        st.setValue("last_folder", self.path.text())
        st.setValue("recursive", self.recursive.isChecked())
        st.setValue("exts", self.exts())
        st.setValue("examine_min", self.min_size.bytes())
        self.win.source = os.path.abspath(self.path.text())
        self.win.criteria = {"recursive": self.recursive.isChecked(), "exts": self.exts(),
                             "min_size": self.min_size.bytes()}
        self.win.go(self.win.p_analyse)


CAMERA_EXTS = (".mp4", ".mov", ".avi", ".mts", ".m2ts", ".3gp", ".3g2", ".mpg", ".mpeg",
               ".mod", ".tod", ".m4v", ".dv", ".wmv", ".asf", ".vob")


# ------------------------------------------------------------------ analyse

class AnalysePage(Page):
    title = "2 · Analyse"
    subtitle = "Every examined file is opened and checked. Nothing is modified."
    step = 2

    def __init__(self, win):
        super().__init__(win)
        lay = QtWidgets.QVBoxLayout(self)
        self.status = label("")
        self.bar = QtWidgets.QProgressBar()
        self.cancel_btn = QtWidgets.QPushButton("Cancel")
        self.cancel_btn.clicked.connect(lambda: self.cancel and self.cancel.set())
        self.again_btn = QtWidgets.QPushButton("Analyse again")
        self.again_btn.clicked.connect(self.enter)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.bar, 1)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.again_btn)
        lay.addWidget(self.status)
        lay.addLayout(row)
        self.account = QtWidgets.QLabel("")
        self.account.setTextFormat(Qt.TextFormat.PlainText)
        self.account.setWordWrap(True)
        self.account.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.account.setStyleSheet("padding: 6px; border: 1px solid palette(mid); border-radius: 4px;")
        lay.addWidget(self.account)
        split = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.model = QtGui.QStandardItemModel(0, 4)
        self.model.setHorizontalHeaderLabels(["Codec", "What it is", "Files", "Size"])
        self.view, _ = make_table(self.model, stretch_col=1)
        split.addWidget(self.view)
        rej = QtWidgets.QWidget()
        rl = QtWidgets.QVBoxLayout(rej)
        rl.setContentsMargins(0, 0, 0, 0)
        self.rej_title = label("", bold=True)
        rl.addWidget(self.rej_title)
        self.rmodel = QtGui.QStandardItemModel(0, 3)
        self.rmodel.setHorizontalHeaderLabels(["File", "Why it is not listed", "Detail"])
        self.rview, _ = make_table(self.rmodel, stretch_col=0)
        rl.addWidget(self.rview, 1)
        split.addWidget(rej)
        lay.addWidget(split, 1)
        self.cancel = None
        self.busy = False
        self.gen = 0

    def enter(self):
        self.gen += 1
        gen = self.gen
        self.model.removeRows(0, self.model.rowCount())
        self.rmodel.removeRows(0, self.rmodel.rowCount())
        self.rej_title.setText("")
        self.account.setText("")
        self.win.infos = []
        self.cancel = threading.Event()
        self.busy = True
        self.cancel_btn.setEnabled(True)
        self.again_btn.setEnabled(False)
        self.bar.setRange(0, 0)
        c = self.win.criteria
        self.status.setText(f"Looking for files in {self.win.source}…")
        root, cancel = self.win.source, self.cancel
        rep = {}

        def work(emit):
            found = core.scan(root, recursive=c["recursive"], cancel=cancel, exts=c["exts"],
                              min_size=c["min_size"], report=rep,
                              progress=lambda d, t, rel: emit((d, t, rel)))
            return found, rep
        run_in_thread(work, lambda res: self.done(res, gen),
                      lambda ev: gen == self.gen and self.progress(ev))
        self.win.update_nav()

    def progress(self, ev):
        d, t, rel = ev
        self.bar.setRange(0, t)
        self.bar.setValue(d)
        self.status.setText(f"Examining {d} of {t}: {rel}")

    def done(self, res, gen):
        if gen != self.gen:                  # a scan the user already walked away from
            return
        self.busy = False
        self.cancel_btn.setEnabled(False)
        self.again_btn.setEnabled(True)
        self.bar.setRange(0, 1)
        self.bar.setValue(1)
        if isinstance(res, Exception):
            self.status.setText(f"Analysis failed: {res}")
            self.win.update_nav()
            return
        found, rep = res
        self.win.infos, self.win.scan_report = found, rep
        self.status.setText(("Cancelled — showing what was examined so far. " if rep["cancelled"]
                             else "Done. ") + f"{len(found)} video(s) found.")
        self.account.setText("\n".join(core.scan_summary(rep, len(found))))
        for codec, (n, b) in core.summarize(found).items():
            desc = core.CODEC_LABELS.get(codec, "")
            if codec in core.EFFICIENT_CODECS:
                desc += "  — already efficient"
            self.model.appendRow([text_item(codec), text_item(desc), num_item(str(n), n),
                                  num_item(core.human(b), b)])
        for rel, reason, detail in rep["rejected"]:
            self.rmodel.appendRow([text_item(rel, rel), text_item(core.REJECT_REASONS[reason]),
                                   text_item(detail, detail)])
        n = len(rep["rejected"])
        self.rej_title.setText(f"Examined but not listed: {n} file(s)" if n
                               else "Every examined file is a video.")
        self.win.update_nav()

    def can_next(self):
        return not self.busy and bool(self.win.infos)

    def on_next(self):
        self.win.go(self.win.p_select)

    def leave(self):
        if self.busy and self.cancel:
            self.cancel.set()

    def back_target(self):
        return self.win.p_source


# ------------------------------------------------------------------ select

class FilterProxy(QtCore.QSortFilterProxyModel):
    def __init__(self, accept):
        super().__init__()
        self._accept = accept

    def filterAcceptsRow(self, row, parent):
        return self._accept(row)

    def refresh(self):
        self.invalidateFilter()


def _ext(i):
    return i.get("ext") or os.path.splitext(i["rel"])[1].lower()


class SelectPage(Page):
    title = "3 · Select videos"
    subtitle = ("The filters on the left decide which analysed videos are listed; every listed "
                "video is ticked for the batch unless you untick it.")
    step = 3
    COLS = ["", "File", "Size", "Length", "Codec", "Resolution", "FPS", "Bitrate", "Audio", "Notes"]

    def __init__(self, win):
        super().__init__(win)
        outer = QtWidgets.QHBoxLayout(self)
        side = QtWidgets.QVBoxLayout()
        side.addWidget(label("List videos that are…", bold=True))
        side.addWidget(QtWidgets.QLabel("At least"))
        self.min_size = SizeEdit(win.settings.value("list_min", 20 << 20, int))
        side.addWidget(self.min_size)
        side.addWidget(QtWidgets.QLabel("Video codec"))
        self.codecs = QtWidgets.QListWidget()
        side.addWidget(self.codecs, 2)
        side.addWidget(QtWidgets.QLabel("File type"))
        self.exts = QtWidgets.QListWidget()
        side.addWidget(self.exts, 1)
        side.addWidget(QtWidgets.QLabel("Name contains"))
        self.search = QtWidgets.QLineEdit()
        self.search.setClearButtonEnabled(True)
        side.addWidget(self.search)
        reset = QtWidgets.QPushButton("Reset filters")
        reset.clicked.connect(self.reset_filters)
        side.addWidget(reset)
        sidew = QtWidgets.QWidget()
        sidew.setLayout(side)
        sidew.setFixedWidth(230)
        outer.addWidget(sidew)

        right = QtWidgets.QVBoxLayout()
        self.criteria = label("")
        self.criteria.setStyleSheet("padding: 6px; border: 1px solid palette(mid); border-radius: 4px;")
        right.addWidget(self.criteria)
        self.model = QtGui.QStandardItemModel(0, len(self.COLS))
        self.model.setHorizontalHeaderLabels(self.COLS)
        self.proxy = FilterProxy(self.accept_row)
        self.view, _ = make_table(self.model, stretch_col=1, multi=True, proxy=self.proxy)
        right.addWidget(self.view, 1)
        bot = QtWidgets.QHBoxLayout()
        for text, fn in (("Tick all listed", lambda: self.tick(True, every=True)),
                         ("Untick all listed", lambda: self.tick(False, every=True)),
                         ("Tick selected rows", lambda: self.tick(True)),
                         ("Untick selected rows", lambda: self.tick(False))):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(fn)
            bot.addWidget(b)
        bot.addStretch(1)
        right.addLayout(bot)
        outer.addLayout(right, 1)

        self.min_size.changed.connect(self.refilter)
        self.codecs.itemChanged.connect(self.refilter)
        self.exts.itemChanged.connect(self.refilter)
        self.search.textChanged.connect(self.refilter)
        self.model.itemChanged.connect(self.item_changed)
        self._loaded_for = None
        self._mute = False
        self.unticked = set()
        self._codecs, self._exts = set(), set()

    # ---- filters
    def checked_data(self, lw):
        return {lw.item(k).data(Qt.ItemDataRole.UserRole) for k in range(lw.count())
                if _checked(lw.item(k).checkState())}

    def listed(self, i):
        name = self.search.text().strip().lower()
        return (i["size"] >= self.min_size.bytes() and i["vcodec"] in self._codecs
                and _ext(i) in self._exts and (not name or name in i["rel"].lower()))

    def accept_row(self, row):
        infos = self.win.infos
        return row < len(infos) and self.listed(infos[row])

    def refilter(self, *_):
        if self._mute:
            return
        self._codecs = self.checked_data(self.codecs)
        self._exts = self.checked_data(self.exts)
        self.win.settings.setValue("list_min", self.min_size.bytes())
        self.proxy.refresh()
        h = self.view.horizontalHeader()       # re-fit columns to the rows now listed
        h.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Interactive)
        h.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        h.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.refresh_summary()

    def fill_list(self, lw, counts, default_on):
        lw.clear()
        for key, (n, b) in counts.items():
            it = QtWidgets.QListWidgetItem(f"{key}  ({n} · {core.human(b)})")
            it.setData(Qt.ItemDataRole.UserRole, key)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if default_on(key) else Qt.CheckState.Unchecked)
            lw.addItem(it)

    def reset_filters(self):
        self._mute = True
        infos = self.win.infos
        self.fill_list(self.codecs, core.summarize(infos), lambda c: c not in core.EFFICIENT_CODECS)
        for k in range(self.codecs.count()):
            c = self.codecs.item(k).data(Qt.ItemDataRole.UserRole)
            self.codecs.item(k).setToolTip(core.CODEC_LABELS.get(c, c)
                                           + ("\nAlready efficient: unticked by default"
                                              if c in core.EFFICIENT_CODECS else ""))
        exts = {}
        for i in infos:
            n, b = exts.get(_ext(i), (0, 0))
            exts[_ext(i)] = (n + 1, b + i["size"])
        self.fill_list(self.exts, dict(sorted(exts.items(), key=lambda kv: -kv[1][1])),
                       lambda e: True)
        self.search.clear()
        self._mute = False
        self.refilter()

    # ---- table
    def enter(self):
        if self._loaded_for is self.win.infos:
            return
        self._loaded_for = self.win.infos
        self.unticked = set()
        self._mute = True
        self.model.removeRows(0, self.model.rowCount())
        for i in self.win.infos:
            chk = QtGui.QStandardItem()
            chk.setCheckable(True)
            chk.setEditable(False)
            chk.setCheckState(Qt.CheckState.Checked)
            chk.setData(1, ROLE_SORT)
            audio = ", ".join(f"{a['codec']} {a['channels']}ch" for a in i["audio"]) or "none"
            notes = [n for n, on in (("interlaced", i["interlaced"]), ("full range", i["full_range"]),
                                     ("already efficient", i["vcodec"] in core.EFFICIENT_CODECS)) if on]
            self.model.appendRow([
                chk, text_item(i["rel"], i["rel"]), num_item(core.human(i["size"]), i["size"]),
                num_item(core.hms(i["duration"]), i["duration"]),
                text_item(i["vcodec"], core.CODEC_LABELS.get(i["vcodec"])),
                num_item(f"{i['width']}×{i['height']}", i["width"] * i["height"]),
                num_item(f"{i['fps']:g}", i["fps"]),
                num_item(f"{i['bitrate'] / 1e6:.1f} Mb/s", i["bitrate"]),
                text_item(audio), text_item(", ".join(notes))])
        self._mute = False
        self.reset_filters()
        self.view.sortByColumn(2, Qt.SortOrder.DescendingOrder)

    def item_changed(self, it):
        if self._mute or it.column() != 0:
            return
        rel = self.win.infos[it.row()]["rel"]
        on = _checked(it.checkState())
        (self.unticked.discard if on else self.unticked.add)(rel)
        it.setData(1 if on else 0, ROLE_SORT)
        self.refresh_summary()

    def tick(self, on, every=False):
        if every:
            rows = [self.proxy.mapToSource(self.proxy.index(r, 0)).row()
                    for r in range(self.proxy.rowCount())]
        else:
            rows = [self.proxy.mapToSource(i).row() for i in self.view.selectionModel().selectedRows()]
        self._mute = True
        for r in rows:
            it = self.model.item(r, 0)
            it.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
            it.setData(1 if on else 0, ROLE_SORT)
            (self.unticked.discard if on else self.unticked.add)(self.win.infos[r]["rel"])
        self._mute = False
        self.refresh_summary()

    def chosen(self):
        return [i for i in self.win.infos if self.listed(i) and i["rel"] not in self.unticked]

    def refresh_summary(self):
        infos = self.win.infos
        listed = [i for i in infos if self.listed(i)]
        ch = self.chosen()
        codecs = sorted(self._codecs & {i["vcodec"] for i in infos})
        exts = sorted(self._exts & {_ext(i) for i in infos})
        all_codecs = len(codecs) == len({i["vcodec"] for i in infos})
        all_exts = len(exts) == len({_ext(i) for i in infos})
        parts = [f"at least {core.human(self.min_size.bytes())}" if self.min_size.bytes() else "any size",
                 "any codec" if all_codecs else "codec " + (", ".join(codecs) or "(none)"),
                 "any file type" if all_exts else "type " + (" ".join(exts) or "(none)")]
        if self.search.text().strip():
            parts.append(f"name contains “{self.search.text().strip()}”")
        self.criteria.setText(
            f"Listing {len(listed)} of {len(infos)} analysed videos: {' · '.join(parts)}.\n"
            f"In the batch: {len(ch)} ticked · {core.human(sum(i['size'] for i in ch))} · "
            f"{core.hms(sum(i['duration'] for i in ch))} of video"
            + (f"  ({len(listed) - len(ch)} listed but unticked)" if len(listed) > len(ch) else ""))
        self.win.update_nav()

    def can_next(self):
        return bool(self.chosen())

    def on_next(self):
        self.win.chosen = self.chosen()
        self.win.go(self.win.p_format)

    def back_target(self):
        return self.win.p_analyse


# ------------------------------------------------------------------ format

class FormatPage(Page):
    title = "4 · Output format"
    subtitle = "Choose what to convert to. Defaults favour small files that still look like the original."
    step = 4
    next_text = "Create batch  ▸"
    MAX_H = [("Keep original size", 0), ("4K (2160p)", 2160), ("1440p", 1440),
             ("1080p", 1080), ("720p", 720), ("480p", 480)]

    def __init__(self, win):
        super().__init__(win)
        outer = QtWidgets.QHBoxLayout(self)
        left = QtWidgets.QVBoxLayout()
        box = QtWidgets.QGroupBox("Format")
        bl = QtWidgets.QVBoxLayout(box)
        self.targets = QtWidgets.QButtonGroup(self)
        for k, (key, t) in enumerate(core.TARGETS.items()):
            rb = QtWidgets.QRadioButton(t["label"])
            rb.setProperty("key", key)
            if key == "hevc":
                rb.setChecked(True)
            self.targets.addButton(rb, k)
            bl.addWidget(rb)
            bl.addWidget(label("     " + t["blurb"], muted=True))
        left.addWidget(box)
        left.addStretch(1)
        outer.addLayout(left, 1)

        right = QtWidgets.QVBoxLayout()
        form_box = QtWidgets.QGroupBox("Encoding")
        form = QtWidgets.QFormLayout(form_box)
        self.backend = QtWidgets.QComboBox()
        form.addRow("Encoder", self.backend)
        qrow = QtWidgets.QHBoxLayout()
        self.quality = QtWidgets.QComboBox()
        for txt, key in (("High (bigger files)", "high"), ("Balanced", "balanced"),
                         ("Small (more compression)", "small"), ("Custom…", "custom")):
            self.quality.addItem(txt, key)
        self.quality.setCurrentIndex(1)
        self.qvalue = QtWidgets.QSpinBox()
        self.qvalue.setRange(0, 255)
        qrow.addWidget(self.quality, 1)
        qrow.addWidget(self.qvalue)
        form.addRow("Quality", qrow)
        self.speed = QtWidgets.QComboBox()
        for txt, key in (("Fast", "fast"), ("Balanced", "balanced"),
                         ("Thorough (slower, a little smaller)", "thorough")):
            self.speed.addItem(txt, key)
        self.speed.setCurrentIndex(1)
        form.addRow("Speed", self.speed)
        self.maxh = QtWidgets.QComboBox()
        for txt, v in self.MAX_H:
            self.maxh.addItem(txt, v)
        form.addRow("Resolution", self.maxh)
        self.audio = QtWidgets.QSpinBox()
        self.audio.setRange(32, 512)
        self.audio.setValue(160)
        self.audio.setSuffix(" kb/s")
        form.addRow("Audio (max, stereo)", self.audio)
        self.minsave = QtWidgets.QSpinBox()
        self.minsave.setRange(0, 90)
        self.minsave.setValue(20)
        self.minsave.setSuffix(" %")
        self.minsave.setToolTip("If a file shrinks less than this, it is re-encoded with "
                                "stronger compression (at most twice).")
        form.addRow("Retry if saving under", self.minsave)
        self.deint = QtWidgets.QCheckBox("Deinterlace camcorder/DVD footage automatically")
        self.deint.setChecked(True)
        form.addRow("", self.deint)
        self.vmaf = QtWidgets.QCheckBox("Measure quality (VMAF) for the review")
        self.vmaf.setChecked(True)
        form.addRow("", self.vmaf)
        self.parallel = QtWidgets.QComboBox()
        for txt, v in (("Automatic", 0), ("1 (one file at a time)", 1), ("2", 2)):
            self.parallel.addItem(txt, v)
        self.parallel.setToolTip(
            "Files encoded side by side. Below 1080p one software encode cannot keep every "
            "CPU core busy; two at once finish the batch 1.2-1.6x sooner. Automatic: "
            f"{', '.join(f'{core.BACKEND_LABELS.get(b, b)} {n}' for b, n in core.AUTO_PARALLEL.items())}.")
        form.addRow("Files at once", self.parallel)
        right.addWidget(form_box)
        self.name = QtWidgets.QLineEdit()
        self.name.setPlaceholderText("Batch name (optional)")
        right.addWidget(self.name)
        self.est = label("", muted=True)
        right.addWidget(self.est)
        right.addStretch(1)
        outer.addLayout(right, 1)

        self.targets.buttonToggled.connect(lambda *_: self.refresh_backends())
        self.backend.currentIndexChanged.connect(lambda *_: self.refresh_q())
        self.quality.currentIndexChanged.connect(lambda *_: self.refresh_q())

    def target_key(self):
        return self.targets.checkedButton().property("key")

    # ---- "change this batch" mode
    edit_job = None
    _want = None

    def start_edit(self, job):
        self.edit_job = job
        self.title = "4 · Output format — change this batch"
        self.subtitle = ("New settings apply to every file not encoded yet. Files already encoded "
                         "can keep their output or be encoded again; applied files are not touched.")
        self.next_text = "Save and resume  ▸"

    def leave(self):
        if self.edit_job is not None:
            self.edit_job = None
            for k in ("title", "subtitle", "next_text"):
                self.__dict__.pop(k, None)        # back to the class defaults

    @staticmethod
    def _select(combo, data):
        k = combo.findData(data)
        if k >= 0:
            combo.setCurrentIndex(k)

    def enter(self):
        self.vmaf.setEnabled(self.win.vmaf_ok)
        if not self.win.vmaf_ok:
            self.vmaf.setChecked(False)
            self.vmaf.setText("Measure quality (VMAF) — not available in this ffmpeg")
        job = self.edit_job
        if job is not None:
            st = job.settings
            self._want = st
            for b in self.targets.buttons():
                if b.property("key") == st["target"]:
                    b.setChecked(True)
            self._select(self.quality, st.get("quality") or "balanced")
            self._select(self.speed, st.get("speed") or "balanced")
            self._select(self.maxh, st.get("max_height") or 0)
            self.audio.setValue(int(st.get("audio_kbps") or 160))
            self.minsave.setValue(int(st.get("min_saving") or 0))
            self.deint.setChecked(bool(st.get("deinterlace", True)))
            if self.win.vmaf_ok:
                self.vmaf.setChecked(bool(st.get("measure_vmaf", True)))
            self._select(self.parallel, int(st.get("parallel") or 0))
            self.name.setText(job.data["name"])
            c = job.counts()
            todo = [it for it in job.items if it["status"] in ("pending", "failed", "running")
                    and not it["applied"]]
            self.est.setText(
                f"{len(todo)} file(s) still to encode ({core.human(sum(it['size'] for it in todo))}) "
                f"will use these settings. {c['done']} already encoded and waiting for review: "
                "you choose whether they keep their output when you save. "
                f"{c['applied']} already applied: not touched.")
        else:
            self._want = None
            ch = self.win.chosen
            self.est.setText(f"{len(ch)} file(s) · {core.human(sum(i['size'] for i in ch))} · "
                             f"{core.hms(sum(i['duration'] for i in ch))} of video. "
                             "Encoded files wait in a hidden “.vidshrink” folder inside the source "
                             "folder until you review them.")
        self.refresh_backends()
        if self._want and self._want.get("quality") == "custom" and self._want.get("quality_value"):
            self.qvalue.setValue(int(self._want["quality_value"]))

    def refresh_backends(self):
        codec = core.TARGETS[self.target_key()]["codec"]
        avail = self.win.backends.get(codec)
        self.backend.blockSignals(True)
        self.backend.clear()
        if avail is None:
            self.backend.addItem("Detecting encoders…", None)
        for b in avail or []:
            enc = core.ENCODERS[(codec, b)]
            hint = "smallest files, slower" if b == "cpu" else "much faster, larger files"
            self.backend.addItem(f"{core.BACKEND_LABELS[b]} ({enc}) — {hint}", b)
        if self._want and self._want["target"] == self.target_key():
            self._select(self.backend, self._want.get("backend"))
        self.backend.blockSignals(False)
        self.refresh_q()
        self.win.update_nav()

    def refresh_q(self):
        b = self.backend.currentData()
        custom = self.quality.currentData() == "custom"
        self.qvalue.setEnabled(custom)
        if b and not custom:
            s = {"target": self.target_key(), "backend": b, "quality": self.quality.currentData()}
            self.qvalue.setValue(core.quality_value(s))
            self.qvalue.setToolTip("The encoder's own quality number (lower = better)")

    def can_next(self):
        return self.backend.currentData() is not None

    def ask_redo(self, n):
        """True: re-encode the n finished files; False: keep them; None: cancel."""
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Icon.Question)
        box.setWindowTitle(APP_TITLE)
        box.setText(f"{n} file(s) were already encoded with the previous settings.")
        box.setInformativeText("Keep them as they are (each keeps the format it was encoded in), "
                               "or discard those outputs and encode them again with the new "
                               "settings?")
        keep = box.addButton("Keep them", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        redo = box.addButton("Encode them again", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        box.exec()
        return {keep: False, redo: True}.get(box.clickedButton())

    def on_next(self):
        s = {"target": self.target_key(), "backend": self.backend.currentData(),
             "quality": self.quality.currentData(),
             "quality_value": self.qvalue.value() if self.quality.currentData() == "custom" else None,
             "speed": self.speed.currentData(), "max_height": self.maxh.currentData(),
             "deinterlace": self.deint.isChecked(), "audio_kbps": self.audio.value(),
             "measure_vmaf": self.vmaf.isChecked(), "min_saving": self.minsave.value(),
             "parallel": self.parallel.currentData()}
        if self.edit_job is not None:
            return self.save_edit(s)
        try:
            job = core.Job.create(self.win.source, self.win.chosen, s,
                                  name=self.name.text().strip() or None)
        except OSError as e:
            QtWidgets.QMessageBox.critical(self, APP_TITLE, f"Could not create the batch:\n{e}")
            return
        self.win.open_job(job, start=True)

    def save_edit(self, s):
        job = self.edit_job
        old_name = job.data["name"]
        n_done = job.counts()["done"]
        redo = False
        if n_done:
            redo = self.ask_redo(n_done)
            if redo is None:
                return
        try:
            job.change_settings(s, redo_done=redo)
        except core.JobBusy as e:
            QtWidgets.QMessageBox.warning(self, APP_TITLE, str(e))
            return
        name = self.name.text().strip()
        if name and name != old_name:            # renamed by the user; else it follows the format
            job.data["name"] = name
            job.save()
        self.win.go(self.win.p_encode)
        self.win.p_encode.say("Format changed: " + core.TARGETS[s["target"]]["label"]
                              + (f"; {n_done} finished file(s) queued again" if redo and n_done
                                 else f"; {n_done} finished file(s) keep their output" if n_done
                                 else ""))
        if job.counts()["pending"]:
            self.win.p_encode.start()

    def back_target(self):
        return self.win.p_encode if self.edit_job is not None else self.win.p_select


# ------------------------------------------------------------------ encode

class EncodePage(Page):
    title = "5 · Encode"
    subtitle = ("Pause freezes the files in progress instantly. Stop (or closing the app) keeps "
                "every finished file; the ones in progress restart next time.")
    step = 5
    next_text = "Review  ▸"
    COLS = ["File", "Status", "Original", "New", "Saved", "VMAF", "Time"]

    def __init__(self, win):
        super().__init__(win)
        lay = QtWidgets.QVBoxLayout(self)
        self.info = label("", bold=True)
        lay.addWidget(self.info)
        self.banner = label("")
        self.banner.setStyleSheet("background: #fff3cd; color: #664d03; padding: 6px; border-radius: 4px;")
        self.banner.hide()
        lay.addWidget(self.banner)
        grid = QtWidgets.QGridLayout()
        self.overall = QtWidgets.QProgressBar()
        self.overall_lbl = label("")
        grid.addWidget(QtWidgets.QLabel("Batch"), 0, 0)
        grid.addWidget(self.overall, 0, 1)
        grid.addWidget(self.overall_lbl, 1, 1)
        # One row per worker: with two files encoding at once, each gets its own bar.
        self.slots = []
        for k in range(core.MAX_PARALLEL):
            name, bar, lbl = QtWidgets.QLabel("Current"), QtWidgets.QProgressBar(), label("", wrap=False)
            bar.setRange(0, 1000)
            grid.addWidget(name, 2 + 2 * k, 0)
            grid.addWidget(bar, 2 + 2 * k, 1)
            grid.addWidget(lbl, 3 + 2 * k, 1)
            self.slots.append((name, bar, lbl))
        self.current, self.current_lbl = self.slots[0][1], self.slots[0][2]
        self._show_slots(1)
        self._flight = {}             # slot -> rel
        self._of = self._finished = 0
        self._eta = None
        lay.addLayout(grid)
        row = QtWidgets.QHBoxLayout()
        st = self.style()
        self.b_start = QtWidgets.QPushButton(st.standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MediaPlay), "Start")
        self.b_pause = QtWidgets.QPushButton(st.standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MediaPause), "Pause")
        self.b_stop = QtWidgets.QPushButton(st.standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MediaStop), "Stop")
        self.b_retry = QtWidgets.QPushButton("Retry failed")
        for b in (self.b_start, self.b_pause, self.b_stop, self.b_retry):
            b.setMinimumWidth(110)
            row.addWidget(b)
        row.addStretch(1)
        self.b_change = QtWidgets.QPushButton("Change format…")
        self.b_change.setToolTip("Pick another output format or quality for the rest of this "
                                 "batch (stops encoding first if it is running)")
        self.b_change.clicked.connect(self.change_format)
        row.addWidget(self.b_change)
        self._change_after_stop = False
        lay.addLayout(row)
        self.b_start.clicked.connect(self.start)
        self.b_pause.clicked.connect(self.toggle_pause)
        self.b_stop.clicked.connect(self.stop)
        self.b_retry.clicked.connect(self.retry_failed)
        self.model = QtGui.QStandardItemModel(0, len(self.COLS))
        self.model.setHorizontalHeaderLabels(self.COLS)
        self.view, self.proxy = make_table(self.model, stretch_col=0)
        lay.addWidget(self.view, 1)
        self.log = QtWidgets.QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        self.log.setMaximumHeight(110)
        lay.addWidget(self.log)
        self.rows = {}

    # ---- table
    def fill(self):
        job = self.win.job
        self.model.removeRows(0, self.model.rowCount())
        self.rows = {}
        for it in job.items:
            row = [text_item(it["rel"], it["rel"])] + [num_item("", 0) for _ in self.COLS[1:]]
            row[1].setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.model.appendRow(row)
            self.rows[it["rel"]] = self.model.rowCount() - 1
            self.update_row(it)

    def update_row(self, it, status=None):
        r = self.rows.get(it["rel"])
        if r is None:
            return
        st = status or ("applied: " + it["applied"] if it["applied"] else it["status"])
        if it["status"] == "failed" and not status:
            st = "failed: " + (it.get("error") or "")
        cells = [st, core.human(it["size"])]
        sort = [st, it["size"]]
        if it.get("out_size"):
            pct = (1 - it["out_size"] / it["size"]) * 100
            cells += [core.human(it["out_size"]), f"{pct:.0f}%",
                      f"{it['vmaf']:.1f}" if it.get("vmaf") is not None else "",
                      core.hms(it.get("secs"))]
            sort += [it["out_size"], pct, it.get("vmaf") or 0, it.get("secs") or 0]
        else:
            cells += ["", "", "", ""]
            sort += [0, 0, 0, 0]
        for c, (txt, sv) in enumerate(zip(cells, sort), start=1):
            item = self.model.item(r, c)
            item.setText(txt)
            item.setData(sv, ROLE_SORT)
            if c == 1:
                item.setToolTip(txt)

    # ---- page
    def enter(self):
        job = self.win.job
        s = job.settings
        t = core.TARGETS[s["target"]]
        changes = len(job.data.get("history") or [])
        kept = sum(1 for it in job.items if it.get("target") and it["target"] != s["target"])
        self.info.setText(f"{job.data['name']} — {t['label']} with "
                          f"{core.ENCODERS[(t['codec'], s['backend'])]}, quality "
                          f"{core.quality_value(s)} ({s['quality']}), speed {s['speed']}"
                          + (f"\nFormat changed {changes}× in this batch"
                             + (f"; {kept} finished file(s) keep an earlier format" if kept else "")
                             if changes else ""))
        self.fill()
        self.refresh_controls()

    def running(self):
        return self.win.run_thread is not None and self.win.run_thread.is_alive()

    def _show_slots(self, n):
        for k, (name, bar, lbl) in enumerate(self.slots):
            for w in (name, bar, lbl):
                w.setVisible(k < n)
            name.setText("Current" if n == 1 else f"File {k + 1}")
            if k >= n:
                bar.setValue(0)
                lbl.setText("")

    def _batch_line(self):
        eta = f" · about {core.hms(self._eta)} left" if self._eta else ""
        busy = f" · {len(self._flight)} in progress" if self._flight else ""
        self.overall_lbl.setText(f"{self._finished} of {self._of} finished{busy}{eta}")

    def refresh_controls(self):
        job = self.win.job
        c = job.counts()
        busy_pid = job.lock_holder() if not self.running() else None
        elsewhere = busy_pid is not None and busy_pid != os.getpid()
        self.banner.setVisible(elsewhere)
        if elsewhere:
            self.banner.setText(f"This batch is being encoded by another vidshrink process "
                                f"(pid {busy_pid}). Stop it there to continue here.")
        run = self.running()
        paused = run and self.win.runner.paused
        self.b_start.setEnabled(not run and not elsewhere and c["pending"] > 0)
        self.b_start.setText("Resume batch" if (c["done"] or c["failed"] or c["applied"])
                             and c["pending"] else "Start")
        self.b_pause.setEnabled(run)
        self.b_pause.setText("Resume" if paused else "Pause")
        self.b_pause.setIcon(self.style().standardIcon(
            QtWidgets.QStyle.StandardPixmap.SP_MediaPlay if paused
            else QtWidgets.QStyle.StandardPixmap.SP_MediaPause))
        self.b_stop.setEnabled(run)
        self.b_retry.setEnabled(not run and not elsewhere and c["failed"] > 0)
        left = c["pending"] + c["failed"] + c["done"]
        self.b_change.setEnabled(not elsewhere and left > 0 and not self._change_after_stop)
        self.b_change.setText("Stop and change format…" if run else "Change format…")
        done = c["done"] + c["applied"]
        if not run:
            self.overall.setRange(0, max(1, c["total"]))
            self.overall.setValue(done + c["failed"])
            src, out = job.totals()
            saved = f" · {core.human(src)} → {core.human(out)}" if src else ""
            self.overall_lbl.setText(f"{done} of {c['total']} encoded, {c['failed']} failed, "
                                     f"{c['pending']} to go{saved}")
            if not c["pending"]:
                self._show_slots(1)
                self.current.setValue(0)
                self.current_lbl.setText("All files processed. Continue to Review."
                                         if c["done"] else "")
        self.win.update_nav()

    def start(self):
        job = self.win.job
        self.win.runner = core.Runner(job)
        bridge = Bridge()
        bridge.event.connect(self.on_event)
        self.win.runner.on_event = bridge.event.emit
        self._bridge = bridge

        def work(emit):
            self.win.runner.run()
        self.win.run_thread = run_in_thread(work, self.finished)
        self.say("Started.")
        self.refresh_controls()

    def finished(self, res):
        if isinstance(res, core.JobBusy):
            QtWidgets.QMessageBox.warning(self, APP_TITLE, str(res))
        elif isinstance(res, Exception):
            QtWidgets.QMessageBox.critical(self, APP_TITLE, f"Encoding stopped: {res}")
        self.win.run_thread = None
        if self._change_after_stop:
            self._change_after_stop = False
            self.win.change_format(self.win.job)
            return
        self.refresh_controls()
        if self.win.page() is self.win.p_review:
            self.win.p_review.enter()

    def toggle_pause(self):
        r = self.win.runner
        if not r:
            return
        r.resume() if r.paused else r.pause()
        self.refresh_controls()

    def change_format(self):
        if self.running():
            ans = QtWidgets.QMessageBox.question(
                self, APP_TITLE, "Stop encoding to change the format?\n\nEvery finished file is "
                "kept; the files in progress start over with the new settings.")
            if ans != QtWidgets.QMessageBox.StandardButton.Yes:
                return
            self._change_after_stop = True
            self.refresh_controls()
            self.stop()
        else:
            self.win.change_format(self.win.job)

    def stop(self):
        if self.win.runner:
            self.say("Stopping… the files in progress will restart next time.")
            self.win.runner.stop()

    def retry_failed(self):
        for it in self.win.job.items:
            if it["status"] == "failed" and not it["applied"]:
                it.update(status="pending", error=None)
                self.update_row(it)
        self.win.job.save()
        self.start()

    def say(self, text):
        self.log.appendPlainText(time.strftime("%H:%M:%S  ") + text)

    def on_event(self, e):
        t = e["type"]
        job = self.win.job
        it = next((x for x in job.items if x["rel"] == e.get("rel")), None)
        slot = e.get("slot") or 0
        name, bar, lbl = self.slots[min(slot, len(self.slots) - 1)]
        if t == "start":
            self.overall.setRange(0, 1000)
            self._show_slots(max(1, e.get("workers") or 1))
            self._flight, self._of, self._finished, self._eta = {}, e["todo"], 0, None
            self._batch_line()
            self.say(f"{e['todo']} file(s) to encode"
                     + (f", {e['workers']} at a time." if (e.get("workers") or 1) > 1 else "."))
        elif t == "item_start":
            bar.setValue(0)
            lbl.setText(f"{e['rel']}")
            self._flight[slot] = e["rel"]
            self._batch_line()
            if it:
                self.update_row(it, "encoding…")
            self.say(f"[{e['n']}/{e['of']}] {e['rel']}")
        elif t == "progress":
            bar.setValue(int(e["fraction"] * 1000))
            self.overall.setValue(int(e["overall"] * 1000))
            self._eta = e.get("eta")
            self._batch_line()
            lbl.setText(f"{e['rel']} — {e['fraction'] * 100:.0f}% · "
                        f"{e.get('fps') or '?'} fps · {e['speed']:.2f}× real time")
        elif t == "retry":
            self.say(f"   {e['rel']}: q{e['q']} only got it to {core.human(e['out_size'])} of "
                     f"{core.human(e['size'])} — retrying with q{e['next_q']}")
        elif t == "measuring":
            bar.setValue(1000)
            lbl.setText(f"{e['rel']} — measuring quality (VMAF)…")
            if it:
                self.update_row(it, "measuring…")
        elif t in ("item_done", "item_failed"):
            if it:
                self.update_row(it)
            self._flight.pop(slot, None)
            self._finished += 1
            self._batch_line()
            if t == "item_done":
                pct = (1 - e["out_size"] / e["size"]) * 100
                q = f", VMAF {e['vmaf']}" if e.get("vmaf") is not None else ""
                lbl.setText(f"{e['rel']} — done, {pct:.0f}% smaller")
                self.say(f"   {e['rel']}: {core.human(e['size'])} → {core.human(e['out_size'])} "
                         f"({pct:.0f}% smaller{q})")
            else:
                lbl.setText(f"{e['rel']} — failed")
                self.say(f"   {e['rel']}: FAILED: {e['error']}")
        elif t in ("paused", "resumed"):
            self.say("Paused." if t == "paused" else "Resumed.")
            self.refresh_controls()
        elif t in ("stopped", "finished"):
            self.say("Stopped. Resume any time." if t == "stopped" else "Batch finished.")
            self._flight, self._eta = {}, None
            for x in job.items:
                self.update_row(x)
        self.win.update_nav()

    def can_next(self):
        c = self.win.job.counts() if self.win.job else {}
        return bool(c.get("done") or c.get("applied"))

    def on_next(self):
        self.win.go(self.win.p_review)

    def back_target(self):
        return self.win.p_batches


# ------------------------------------------------------------------ review

class ReviewPage(Page):
    title = "6 · Review"
    subtitle = ("Compare each original with its new version, then decide. Nothing changes on disk "
                "until you click “Apply decisions”.")
    step = 6
    next_text = "Done"
    COLS = ["File", "Original", "New", "Saved", "VMAF", "Codec", "Decision"]

    def __init__(self, win):
        super().__init__(win)
        lay = QtWidgets.QVBoxLayout(self)
        self.summary = label("", bold=True)
        lay.addWidget(self.summary)
        split = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        top = QtWidgets.QWidget()
        tl = QtWidgets.QVBoxLayout(top)
        tl.setContentsMargins(0, 0, 0, 0)
        self.model = QtGui.QStandardItemModel(0, len(self.COLS))
        self.model.setHorizontalHeaderLabels(self.COLS)
        self.view, self.proxy = make_table(self.model, stretch_col=0, multi=True)
        tl.addWidget(self.view, 1)
        dec = QtWidgets.QHBoxLayout()
        dec.addWidget(QtWidgets.QLabel("Selected rows:"))
        for txt, key, sc in (("Keep original", "keep_original", "O"),
                             ("Keep smaller", "keep_smaller", "S"),
                             ("Keep both", "keep_both", "B"),
                             ("Undecided", None, "U")):
            b = QtWidgets.QPushButton(f"{txt}  ({sc})")
            b.clicked.connect(lambda _=False, k=key: self.decide(k))
            QtGui.QShortcut(QtGui.QKeySequence(sc), self.view,
                            activated=lambda k=key: self.decide(k))
            dec.addWidget(b)
        dec.addStretch(1)
        b = QtWidgets.QPushButton("All undecided → Keep smaller")
        b.clicked.connect(self.all_smaller)
        dec.addWidget(b)
        tl.addLayout(dec)
        split.addWidget(top)

        # side-by-side preview
        bottom = QtWidgets.QWidget()
        bl = QtWidgets.QVBoxLayout(bottom)
        bl.setContentsMargins(0, 0, 0, 0)
        pics = QtWidgets.QHBoxLayout()
        self.pic_a, self.cap_a, self.pic_b, self.cap_b = (None,) * 4
        cols = []
        for side in ("Original", "New"):
            col = QtWidgets.QVBoxLayout()
            cap = label(side, bold=True, wrap=False)
            pic = QtWidgets.QLabel()
            pic.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pic.setMinimumSize(200, 120)
            pic.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Ignored)
            pic.setStyleSheet("background: #202020; color: #aaa;")
            play = QtWidgets.QPushButton(f"Play {side.lower()}")
            col.addWidget(cap)
            col.addWidget(pic, 1)
            col.addWidget(play)
            pics.addLayout(col, 1)
            cols.append((cap, pic, play))
        (self.cap_a, self.pic_a, pa), (self.cap_b, self.pic_b, pb) = cols
        pa.clicked.connect(lambda: self.play(False))
        pb.clicked.connect(lambda: self.play(True))
        bl.addLayout(pics, 1)
        srow = QtWidgets.QHBoxLayout()
        srow.addWidget(QtWidgets.QLabel("Position"))
        self.pos = QtWidgets.QSlider(Qt.Orientation.Horizontal)
        self.pos.setRange(0, 100)
        self.pos.setValue(50)
        self.pos.sliderReleased.connect(self.load_previews)
        self.pos.valueChanged.connect(lambda v: self.pos_lbl.setText(self.pos_text(v)))
        self.pos_lbl = QtWidgets.QLabel("")
        self.zoom = QtWidgets.QComboBox()
        for txt, z in (("Fit", 0), ("100 % (centre)", 1), ("200 % (centre)", 2), ("400 % (centre)", 4)):
            self.zoom.addItem(txt, z)
        self.zoom.setToolTip("Zoom into the centre of the frame to compare fine detail and "
                             "compression artefacts pixel for pixel")
        self.zoom.currentIndexChanged.connect(lambda *_: self.load_previews())
        srow.addWidget(self.pos, 1)
        srow.addWidget(self.pos_lbl)
        srow.addSpacing(12)
        srow.addWidget(QtWidgets.QLabel("Zoom"))
        srow.addWidget(self.zoom)
        bl.addLayout(srow)
        self.notes = label("", muted=True)
        bl.addWidget(self.notes)
        split.addWidget(bottom)
        split.setSizes([330, 380])
        lay.addWidget(split, 1)

        apply_row = QtWidgets.QHBoxLayout()
        apply_row.addWidget(QtWidgets.QLabel("Replaced originals go to"))
        self.mode = QtWidgets.QComboBox()
        if core.send2trash:
            self.mode.addItem("the Recycle Bin", "trash")
        self.mode.addItem("permanent deletion", "delete")
        apply_row.addWidget(self.mode)
        apply_row.addStretch(1)
        self.b_apply = QtWidgets.QPushButton("Apply decisions…")
        self.b_apply.setStyleSheet("font-weight: bold; padding: 6px 18px;")
        self.b_apply.clicked.connect(self.apply)
        apply_row.addWidget(self.b_apply)
        lay.addLayout(apply_row)
        self.view.selectionModel().currentRowChanged.connect(lambda *_: self.load_previews())
        self._preview_token = 0
        self.rows = {}

    def items(self):
        return [it for it in self.win.job.items if it["status"] in ("done", "failed") or it["applied"]]

    def enter(self):
        self.model.removeRows(0, self.model.rowCount())
        self.rows = {}
        for it in self.items():
            row = [text_item(it["rel"], it["rel"])] + [num_item("", 0) for _ in self.COLS[1:]]
            row[0].setData(it["rel"], Qt.ItemDataRole.UserRole)
            self.model.appendRow(row)
            self.rows[it["rel"]] = self.model.rowCount() - 1
            self.update_row(it)
        self.refresh_summary()
        if self.model.rowCount():
            self.view.selectRow(0)

    def update_row(self, it):
        r = self.rows[it["rel"]]
        o = it.get("out_info") or {}
        pct = (1 - it["out_size"] / it["size"]) * 100 if it.get("out_size") else None
        if it["applied"]:
            decision = "✔ " + it["applied"]
        elif it["status"] == "failed":
            decision = "failed: " + (it.get("error") or "")
        else:
            decision = core.DECISION_LABELS[it.get("decision")]
            if it.get("decision") == "keep_smaller":
                decision += " → " + ("new" if core.resolve(it) == "keep_new" else "original")
        vals = [
            (core.human(it["size"]), it["size"]),
            (core.human(it["out_size"]) if it.get("out_size") else "", it.get("out_size") or 0),
            (f"{pct:.0f}%" if pct is not None else "", pct if pct is not None else -999),
            (f"{it['vmaf']:.1f}" if it.get("vmaf") is not None else "", it.get("vmaf") or 0),
            (f"{it['info']['vcodec']} → {o.get('vcodec', '')}", it["info"]["vcodec"]),
            (decision, decision),
        ]
        for c, (txt, sv) in enumerate(vals, start=1):
            item = self.model.item(r, c)
            item.setText(txt)
            item.setData(sv, ROLE_SORT)
            item.setToolTip(txt)
            if c == 3 and pct is not None and pct < 0:
                item.setForeground(QtGui.QBrush(QtGui.QColor("#c0392b")))
            if c == 4 and it.get("vmaf") is not None:
                v = it["vmaf"]
                item.setForeground(QtGui.QBrush(QtGui.QColor(
                    "#1e8449" if v >= 90 else "#b9770e" if v >= 80 else "#c0392b")))

    def refresh_summary(self):
        job = self.win.job
        c = job.counts()
        src, out = job.totals()
        _, freed = core.plan(job)
        txt = f"{c['done']} to review, {c['applied']} applied, {c['failed']} failed"
        if src:
            txt += f" · {core.human(src)} → {core.human(out)} ({(1 - out / src) * 100:.0f}% smaller)"
        txt += f" · {c['undecided']} undecided · decisions so far free {core.human(freed)}"
        encoding = self.win.p_encode.running() or job.busy_elsewhere()
        if encoding:
            txt += "\nStill encoding — you can decide now; Apply unlocks when the batch stops."
        self.summary.setText(txt)
        self.b_apply.setEnabled(bool(core.plan(job)[0]) and not encoding)

    def selected_items(self):
        rels = {self.proxy.mapToSource(i).row() for i in self.view.selectionModel().selectedRows()}
        by_row = {r: rel for rel, r in self.rows.items()}
        return [it for it in self.win.job.items if it["rel"] in {by_row[r] for r in rels}]

    def current_item(self):
        idx = self.view.currentIndex()
        if not idx.isValid():
            return None
        rel = self.model.item(self.proxy.mapToSource(idx).row(), 0).data(Qt.ItemDataRole.UserRole)
        return next((it for it in self.win.job.items if it["rel"] == rel), None)

    def decide(self, key):
        changed = False
        for it in self.selected_items():
            if it["status"] == "done" and not it["applied"]:
                it["decision"] = key
                self.update_row(it)
                changed = True
        if changed:
            self.win.job.save()
            self.refresh_summary()

    def all_smaller(self):
        for it in self.win.job.items:
            if it["status"] == "done" and not it["applied"] and not it["decision"]:
                it["decision"] = "keep_smaller"
                self.update_row(it)
        self.win.job.save()
        self.refresh_summary()

    def pos_text(self, v):
        it = self.current_item()
        dur = it["info"]["duration"] if it else 0
        return core.hms(dur * v / 100)

    def load_previews(self):
        it = self.current_item()
        self.pos_lbl.setText(self.pos_text(self.pos.value()))
        if not it:
            return
        job = self.win.job
        i, o = it["info"], it.get("out_info") or {}
        self.cap_a.setText(f"Original — {i['vcodec']} {i['width']}×{i['height']} · "
                           f"{core.human(it['size'])} · {i['bitrate'] / 1e6:.1f} Mb/s")
        if o:
            self.cap_b.setText(f"New — {o.get('vcodec')} {o.get('width')}×{o.get('height')} · "
                               f"{core.human(it['out_size'])} · {o.get('bitrate', 0) / 1e6:.1f} Mb/s"
                               + (f" · VMAF {it['vmaf']:.1f}" if it.get("vmaf") is not None else ""))
        else:
            self.cap_b.setText("New — (none)")
        notes = list(it.get("notes") or [])
        if it.get("error"):
            notes.append(it["error"])
        self.notes.setText("\n".join(notes))
        src = job.src_path(it)
        new = job.staged_path(it) if not it["applied"] else it.get("final")
        at = i["duration"] * self.pos.value() / 100
        self._preview_token += 1
        token = self._preview_token
        zoom = self.zoom.currentData()
        # Fit: render at label size. Zoom: render both at the original's full width so
        # the crop compares the same pixels even if the new file was downscaled.
        w = max(320, self.pic_a.width()) if not zoom else max(2, i["width"] // 2 * 2)
        for pic in (self.pic_a, self.pic_b):
            pic.setText("loading…")          # also clears the previous picture
        # Players deinterlace on the fly, so show the original the way it is watched.
        deint = bool(i.get("interlaced"))

        def work(emit):
            a = core.frame_png(src, at, w, deinterlace=deint) if os.path.exists(src) else None
            b = core.frame_png(new, at, w) if new and os.path.exists(new) else None
            return token, zoom, a, b

        run_in_thread(work, self.show_previews)

    def show_previews(self, res):
        if isinstance(res, Exception) or res[0] != self._preview_token:
            return
        _, zoom, a, b = res
        for pic, data in ((self.pic_a, a), (self.pic_b, b)):
            if not data:
                pic.setText("(no frame)")
                continue
            pm = QtGui.QPixmap()
            pm.loadFromData(data)
            size = pic.size()
            if zoom:
                cw = min(pm.width(), max(1, size.width() // zoom))
                ch = min(pm.height(), max(1, size.height() // zoom))
                pm = pm.copy((pm.width() - cw) // 2, (pm.height() - ch) // 2, cw, ch)
                pm = pm.scaled(cw * zoom, ch * zoom, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.FastTransformation)
            else:
                pm = pm.scaled(size, Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
            pic.setPixmap(pm)

    def play(self, new):
        it = self.current_item()
        if not it:
            return
        job = self.win.job
        path = (job.staged_path(it) if not it["applied"] else it.get("final")) if new \
            else job.src_path(it)
        if path and os.path.exists(path):
            core.open_in_player(path)

    def apply(self):
        job = self.win.job
        actions, freed = core.plan(job)
        tally = {}
        for _, a in actions:
            tally[a] = tally.get(a, 0) + 1
        mode = self.mode.currentData()
        where = "moved to the Recycle Bin" if mode == "trash" else "PERMANENTLY DELETED"
        msg = (f"{tally.get('keep_new', 0)} original(s) will be replaced by the new version "
               f"(originals {where}).\n"
               f"{tally.get('keep_original', 0)} file(s) keep the original (new version discarded).\n"
               f"{tally.get('keep_both', 0)} file(s) keep both.\n\n"
               f"Space freed: {core.human(freed)}\n\nProceed?")
        if QtWidgets.QMessageBox.question(self, "Apply decisions", msg) != \
                QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.b_apply.setEnabled(False)
        prog = QtWidgets.QProgressDialog("Applying decisions…", None, 0, len(actions), self)
        prog.setWindowModality(Qt.WindowModality.WindowModal)
        prog.setMinimumDuration(300)

        def work(emit):
            return core.apply_decisions(job, mode, on_event=emit)

        def ev(e):
            prog.setValue(e["n"])
            prog.setLabelText(f"{e['rel']}")

        def done(res):
            prog.close()
            if isinstance(res, Exception):
                QtWidgets.QMessageBox.critical(self, APP_TITLE, f"Apply failed: {res}")
            else:
                n, errors, freed_now = res
                text = f"Applied {n} decision(s). Freed {core.human(freed_now)}."
                if errors:
                    text += "\n\nProblems:\n" + "\n".join(f"• {r}: {e}" for r, e in errors[:15])
                QtWidgets.QMessageBox.information(self, APP_TITLE, text)
            self.enter()

        run_in_thread(work, done, ev)

    def on_next(self):
        self.win.go(self.win.p_batches)

    def back_target(self):
        return self.win.p_encode


# ================================================================== window

class Window(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_TITLE} — recompress old videos")
        self.settings = QtCore.QSettings("vidshrink", "vidshrink")
        if not self.restoreGeometry(self.settings.value("geometry", QtCore.QByteArray())):
            self.resize(1320, 820)
        self.source, self.infos, self.chosen = "", [], []
        self.criteria = {"recursive": True, "exts": list(core.VIDEO_EXTS), "min_size": 0}
        self.scan_report = {}
        self.job, self.runner, self.run_thread = None, None, None
        self.backends, self.vmaf_ok = {}, False

        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        h = QtWidgets.QHBoxLayout(central)
        self.steps = QtWidgets.QListWidget()
        self.steps.setFixedWidth(170)
        self.steps.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.steps.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        for s in STEPS:
            it = QtWidgets.QListWidgetItem(s)
            it.setSizeHint(QtCore.QSize(160, 38))
            self.steps.addItem(it)
        h.addWidget(self.steps)
        right = QtWidgets.QVBoxLayout()
        self.h_title = label("", bold=True, size=1.5, wrap=False)
        self.h_sub = label("", muted=True)
        right.addWidget(self.h_title)
        right.addWidget(self.h_sub)
        self.stack = QtWidgets.QStackedWidget()
        right.addWidget(self.stack, 1)
        nav = QtWidgets.QHBoxLayout()
        self.b_home = QtWidgets.QPushButton("Batches")
        self.b_home.clicked.connect(lambda: self.go(self.p_batches))
        self.b_back = QtWidgets.QPushButton("◂  Back")
        self.b_back.clicked.connect(self.back)
        self.b_next = QtWidgets.QPushButton()
        self.b_next.setDefault(True)
        self.b_next.clicked.connect(lambda: self.page().on_next())
        nav.addWidget(self.b_home)
        nav.addStretch(1)
        nav.addWidget(self.b_back)
        nav.addWidget(self.b_next)
        right.addLayout(nav)
        h.addLayout(right, 1)

        self.p_batches = BatchesPage(self)
        self.p_source = SourcePage(self)
        self.p_analyse = AnalysePage(self)
        self.p_select = SelectPage(self)
        self.p_format = FormatPage(self)
        self.p_encode = EncodePage(self)
        self.p_review = ReviewPage(self)
        for p in (self.p_batches, self.p_source, self.p_analyse, self.p_select,
                  self.p_format, self.p_encode, self.p_review):
            self.stack.addWidget(p)
        self.go(self.p_batches)
        QtCore.QTimer.singleShot(0, self.startup_checks)

    # ---- navigation
    def page(self):
        return self.stack.currentWidget()

    def go(self, page):
        if self.page() is not None and self.page() is not page:
            self.page().leave()
        self.stack.setCurrentWidget(page)
        self.h_title.setText(page.title)
        self.h_sub.setText(page.subtitle)
        for k in range(self.steps.count()):
            it = self.steps.item(k)
            f = it.font()
            f.setBold(k == page.step)
            it.setFont(f)
            base = STEPS[k]
            it.setText(("▸ " if k == page.step else "   ") + base)
            it.setForeground(QtGui.QBrush(self.palette().color(
                QtGui.QPalette.ColorRole.Text if k <= page.step or k == 0
                else QtGui.QPalette.ColorRole.Mid)))
        page.enter()
        self.update_nav()

    def back(self):
        tgt = self.page().back_target()
        if tgt:
            self.go(tgt)

    def update_nav(self):
        p = self.page()
        self.b_next.setText(p.next_text)
        self.b_next.setEnabled(p.can_next())
        self.b_back.setVisible(p.back_target() is not None)
        self.b_home.setVisible(p is not self.p_batches)

    def change_format(self, job):
        if self.run_thread and self.run_thread.is_alive():
            return
        self.job = job
        self.p_format.start_edit(job)
        self.go(self.p_format)

    def new_batch(self):
        self.job = None
        self.p_source.path.setText("")
        self.go(self.p_source)

    def open_job(self, job, start=False):
        if self.run_thread and self.run_thread.is_alive() and self.job and self.job.id != job.id:
            QtWidgets.QMessageBox.information(self, APP_TITLE,
                                              "Another batch is encoding; stop it first.")
            return
        if not (self.job and self.job.id == job.id):
            self.job = job
        c = self.job.counts()
        if start:
            self.go(self.p_encode)
            self.p_encode.start()
        elif c["pending"] or c["failed"] or not (c["done"] or c["applied"]):
            self.go(self.p_encode)
        else:
            self.go(self.p_review)

    # ---- startup
    def startup_checks(self):
        d = self.settings.value("ffmpeg_dir", "", str)
        if d:
            core.set_ffmpeg_dir(d)
        problem = core.ffmpeg_problem()
        while problem:
            box = QtWidgets.QMessageBox(self)
            box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
            box.setWindowTitle(APP_TITLE)
            box.setText("ffmpeg is needed but was not found.")
            box.setInformativeText(problem + "\n\nWindows: install it with "
                                   "“winget install Gyan.FFmpeg”, or download it and point "
                                   "vidshrink at the folder containing ffmpeg.exe.\n"
                                   "Linux: install the ffmpeg package.")
            locate = box.addButton("Locate ffmpeg folder…", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
            box.addButton("Quit", QtWidgets.QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is not locate:
                self.close()
                return
            d = QtWidgets.QFileDialog.getExistingDirectory(self, "Folder containing ffmpeg")
            if d:
                core.set_ffmpeg_dir(d)
                self.settings.setValue("ffmpeg_dir", d)
            problem = core.ffmpeg_problem()

        def work(emit):
            ok = core.vmaf_available()
            emit(("vmaf", ok))
            for codec in ("hevc", "av1", "vp9"):
                emit((codec, core.available_backends(codec)))
            return None

        def ev(e):
            k, v = e
            if k == "vmaf":
                self.vmaf_ok = v
            else:
                self.backends[k] = v
            if self.page() is self.p_format:
                self.p_format.refresh_backends()

        run_in_thread(work, None, ev)

    def closeEvent(self, ev):
        if self.run_thread and self.run_thread.is_alive():
            ans = QtWidgets.QMessageBox.question(
                self, APP_TITLE, "A batch is encoding. Stop it and quit?\n\nEvery finished file "
                "is kept; the file in progress restarts when you resume.")
            if ans != QtWidgets.QMessageBox.StandardButton.Yes:
                ev.ignore()
                return
            self.runner.stop()
            t0 = time.time()
            while self.run_thread.is_alive() and time.time() - t0 < 15:
                QtWidgets.QApplication.processEvents()
                self.run_thread.join(0.05)
        self.settings.setValue("geometry", self.saveGeometry())
        ev.accept()


def main():
    QtCore.QCoreApplication.setApplicationName(APP_TITLE)
    app = QtWidgets.QApplication(sys.argv)
    app.setStyle("Fusion")
    w = Window()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
