#!/usr/bin/env python3
"""
vidshrink wizard -- a Qt front end for vidshrink_core.

    1 Source   pick a folder -- on this computer, or on a phone over USB (adb)
    2 Analyse  probe every video in it (nothing is changed); a phone folder is
               first copied here, and the results go back to the phone on Apply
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
import phonesync as ps
import playback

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

def confirm_downscale(parent, rows):
    """Ask before ANY resolution is lost. rows: [(rel, (w, h) before, (w, h) after)].
    True only on an explicit Yes; No is the default button."""
    if not rows:
        return True
    lines = [f"• {rel}: {core.wh(a)} → {core.wh(b)}" for rel, a, b in rows[:12]]
    if len(rows) > 12:
        lines.append(f"… and {len(rows) - 12} more")
    text = (f"{len(rows)} video(s) will be DOWNSCALED to a lower resolution:\n\n"
            + "\n".join(lines)
            + "\n\nOnce an original is replaced, its lost resolution cannot be recovered. "
              "Downscale them?")
    B = QtWidgets.QMessageBox.StandardButton
    return QtWidgets.QMessageBox.question(parent, "Downscale videos?", text, B.Yes | B.No,
                                          B.No) == B.Yes


class PlaybackChoiceDialog(QtWidgets.QDialog):
    """One choice per held file: keep the original, downscale to fit, or H.265.
    Nothing is encoded in the batch's format for these files until chosen."""

    def __init__(self, parent, job, items, available=None):
        super().__init__(parent)
        self.setWindowTitle("Videos the phone's Gallery cannot play")
        self.resize(900, 420)
        self.job, self.items, self.available = job, items, available
        prof = core.playback_profile(job)
        codec = playback.NAMES.get(core.TARGETS[job.settings["target"]]["codec"], "")
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(label(
            f"These videos are too big for {prof['device']} to play as {codec} in Samsung "
            f"Gallery and Android's own player, which show a black screen (Google Photos and "
            f"Samsung's video player do play them). They are not encoded until you choose, "
            f"file by file. Double-click a row to watch the original."))
        self.table = QtWidgets.QTableWidget(len(items), 3)
        self.table.setHorizontalHeaderLabels(["File", "Picture", "Choice"])
        self.table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.cellDoubleClicked.connect(
            lambda r, c: core.open_in_player(job.src_path(self.items[r])))
        self.combos = []
        for r, it in enumerate(items):
            i = it["info"]
            sw, sh = core.shown_size(i)
            self.table.setItem(r, 0, QtWidgets.QTableWidgetItem(it["rel"]))
            pic = QtWidgets.QTableWidgetItem(f"{sw}×{sh}, {round(i.get('fps') or 0)} fps, "
                                             f"{core.human(it['size'])}")
            pic.setToolTip(it.get("flag") or "")
            self.table.setItem(r, 1, pic)
            cb = QtWidgets.QComboBox()
            cb.addItem("— decide later —", None)
            for key, text in core.choice_options(job, it, available).items():
                cb.addItem(text, key)
            k = cb.findData(it.get("choice"))
            cb.setCurrentIndex(max(0, k))
            self.table.setCellWidget(r, 2, cb)
            self.combos.append(cb)
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.table, 1)
        lay.addWidget(label("“Decide later” leaves a file waiting; the rest of the batch is "
                            "encoded meanwhile. You can choose later from the Encode page.",
                            muted=True))
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok
                                        | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def answers(self):
        return [(it, cb.currentData()) for it, cb in zip(self.items, self.combos)]

    @classmethod
    def ask(cls, parent, job, available=None):
        """Show it for the batch's held (or not yet encoded, chosen) files; apply the
        answers. A downscale is confirmed once more, with the sizes. Returns True
        if anything changed."""
        items = [it for it in job.items if not it["applied"] and (
            it["status"] == "needs_choice" or (it.get("choice") and it["status"] in
                                               ("pending", "skipped")))]
        if not items:
            return False
        dlg = cls(parent, job, items, available)
        if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return False
        answers = dlg.answers()
        down = []
        for it, ch in answers:
            if ch == "downscale" and it.get("choice") != "downscale":
                side = core.fit_side(it["info"], job.settings, core.playback_profile(job))
                down.append((it["rel"], core.shown_size(it["info"]),
                             core.scaled_size(it["info"], dict(job.settings, max_side=side))))
        if not confirm_downscale(parent, down):
            return False
        with job.lock:
            for it, ch in answers:
                if ch != it.get("choice") or (ch is None and it["status"] != "needs_choice"):
                    core.choose(job, it, ch, available)
        return True


class BatchesPage(Page):
    title = "Batches"
    subtitle = "Start a new batch, or continue one you paused. Batches survive closing the app."
    step = 0
    next_text = "New batch  ▸"

    def __init__(self, win):
        super().__init__(win)
        lay = QtWidgets.QVBoxLayout(self)
        split = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        top = QtWidgets.QWidget()
        tl = QtWidgets.QVBoxLayout(top)
        tl.setContentsMargins(0, 0, 0, 0)
        self.model = QtGui.QStandardItemModel(0, 5)
        self.model.setHorizontalHeaderLabels(["Batch", "Folder", "Created", "Progress", "State"])
        self.view, self.proxy = make_table(self.model, stretch_col=1)
        self.view.doubleClicked.connect(lambda *_: self.open_selected())
        tl.addWidget(self.view, 1)
        row = QtWidgets.QHBoxLayout()
        self.b_open = QtWidgets.QPushButton("Continue / review")
        self.b_open.clicked.connect(self.open_selected)
        self.b_del = QtWidgets.QPushButton("Delete batch…")
        self.b_del.clicked.connect(self.delete_selected)
        row.addWidget(self.b_open)
        row.addWidget(self.b_del)
        row.addStretch(1)
        tl.addLayout(row)
        self.empty = label("No batches yet. Click “New batch” to pick a folder.", muted=True)
        tl.addWidget(self.empty)
        split.addWidget(top)

        # Local copies of phone folders: every one on this computer, including those
        # a closed or crashed session left behind (phonesync keeps a record of each).
        self.copies_box = QtWidgets.QGroupBox("Local copies of phone folders")
        cl = QtWidgets.QVBoxLayout(self.copies_box)
        self.copies_note = label("", muted=True)
        cl.addWidget(self.copies_note)
        self.cmodel = QtGui.QStandardItemModel(0, 5)
        self.cmodel.setHorizontalHeaderLabels(["Phone folder", "Local copy", "Size", "Used by",
                                               "State"])
        self.cview, self.cproxy = make_table(self.cmodel, stretch_col=1)
        self.cview.doubleClicked.connect(lambda *_: self.open_copy())
        self.cview.selectionModel().currentRowChanged.connect(lambda *_: self.copy_buttons())
        cl.addWidget(self.cview, 1)
        crow = QtWidgets.QHBoxLayout()
        self.b_copen = QtWidgets.QPushButton("Open folder")
        self.b_copen.clicked.connect(self.open_copy)
        self.b_csend = QtWidgets.QPushButton("Send to phone…")
        self.b_csend.setToolTip("Send results applied here that never reached the phone")
        self.b_csend.clicked.connect(self.send_copy)
        self.b_cdel = QtWidgets.QPushButton("Delete local copy…")
        self.b_cdel.setToolTip("Delete this copy from the computer; nothing on the phone changes")
        self.b_cdel.clicked.connect(self.delete_copy)
        for b in (self.b_copen, self.b_csend, self.b_cdel):
            crow.addWidget(b)
        crow.addStretch(1)
        cl.addLayout(crow)
        split.addWidget(self.copies_box)
        split.setSizes([430, 230])
        lay.addWidget(split, 1)
        self.copies_box.setVisible(False)
        self.jobs, self.copies, self._copies_token = [], [], 0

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
            ph = j.data.get("phone")
            where = (f"Phone {ph['model'] or ph['serial']}: {ph['remote_root']}" if ph
                     else j.data["source_root"])
            self.model.appendRow([
                name, text_item(where, j.data["source_root"]),
                text_item(j.data["created"]),
                num_item(prog, (c["done"] + c["applied"]) / max(1, c["total"])),
                text_item(state)])
        self.view.sortByColumn(2, Qt.SortOrder.DescendingOrder)
        self.empty.setVisible(not self.jobs)
        if self.jobs:
            self.view.selectRow(0)
        self.refresh_copies()

    # ---- local copies of phone folders
    def copy_base(self):
        return self.win.settings.value("phone_mirror", "", str) or default_phone_base()

    def refresh_copies(self):
        self._copies_token += 1
        token, base = self._copies_token, self.copy_base()

        def done(rows):
            if token != self._copies_token:
                return                      # a newer refresh is on its way
            if isinstance(rows, Exception):
                self.copies_box.setVisible(True)
                self.copies_note.setText(f"Could not list the local copies: {rows}")
                return
            self.fill_copies(rows)

        run_in_thread(lambda emit: ps.list_copies([base]), done)

    def users_of(self, path):
        path = os.path.abspath(path)
        return [j for j in self.jobs if os.path.abspath(j.data["source_root"]) == path]

    def fill_copies(self, rows):
        idx = self.cview.currentIndex()
        keep = self.cproxy.index(idx.row(), 0).data(Qt.ItemDataRole.UserRole) \
            if idx.isValid() else None
        self.copies = rows
        self.cmodel.removeRows(0, self.cmodel.rowCount())
        leftover = 0
        for r in rows:
            users = self.users_of(r["path"])
            if r["busy"]:
                state, warn = "copying to or from the phone now", False
            elif r["damaged"]:
                state, warn = "its record is unreadable — delete it", True
            elif r["pending"]:
                g = r["pending_gain"]
                state, warn = (f"{r['pending']} result(s) never reached the phone ("
                               + (f"{core.human(g)} to free there)" if g >= 0 else
                                  f"{core.human(-g)} more needed there)")), True
            elif not users:
                state, warn = "left over — no batch uses it", True
            else:
                state, warn = "in use", False
            leftover += warn
            where = f"{r['model'] or r['serial']}: {r['remote_root']}"
            name = text_item(where, where)
            name.setData(r["path"], Qt.ItemDataRole.UserRole)
            size = num_item(f"{core.human(r['bytes'])} · {r['videos']} video(s)", r["bytes"])
            names = ", ".join(j.data["name"] for j in users)
            st = text_item(state, state)
            if warn:
                st.setForeground(QtGui.QBrush(QtGui.QColor("#b9770e")))
                f = st.font()
                f.setBold(True)
                st.setFont(f)
            self.cmodel.appendRow([name, text_item(r["path"], r["path"]), size,
                                   text_item(names or "—", names or None), st])
        total = sum(r["bytes"] for r in rows)
        note = (f"{len(rows)} local cop{'y' if len(rows) == 1 else 'ies'} of phone folders, "
                f"{core.human(total)} on this computer.")
        if leftover:
            note += (f" {leftover} need{'s' if leftover == 1 else ''} attention: left behind by "
                     "a session that was closed or crashed, or holding results not sent. Delete "
                     "what you no longer need — nothing on the phone changes.")
        self.copies_note.setText(note)
        self.copies_box.setVisible(bool(rows))
        for k in range(self.cproxy.rowCount()):
            if self.cproxy.index(k, 0).data(Qt.ItemDataRole.UserRole) == keep:
                self.cview.selectRow(k)
                break
        else:
            if rows:
                self.cview.selectRow(0)
        self.copy_buttons()

    def selected_copy(self):
        idx = self.cview.currentIndex()
        if not idx.isValid():
            return None
        path = self.cproxy.index(idx.row(), 0).data(Qt.ItemDataRole.UserRole)
        return next((r for r in self.copies if r["path"] == path), None)

    def copy_buttons(self):
        r = self.selected_copy()
        self.b_copen.setEnabled(bool(r))
        self.b_csend.setEnabled(bool(r and r["pending"] and not r["busy"]))
        self.b_cdel.setEnabled(bool(r and not r["busy"]))

    def open_copy(self):
        r = self.selected_copy()
        if r and os.path.isdir(r["path"]):
            core.open_in_player(r["path"])

    def busy_users(self, users):
        """A using batch that is encoding, here or in another window."""
        return next((j for j in users if j.lock_holder()), None)

    def send_copy(self):
        r = self.selected_copy()
        if not r or not r["pending"]:
            return
        path = r["path"]
        users = self.users_of(path)
        prog = QtWidgets.QProgressDialog("Sending to the phone…", None, 0, max(1, r["pending"]), self)
        prog.setWindowModality(Qt.WindowModality.WindowModal)
        prog.setMinimumDuration(300)
        prog.setMinimumWidth(520)

        def work(emit):
            pres = ps.push(path, on_event=emit)
            # What reached the phone is identical there: its local copy can go, and
            # so can those of the batches' other applied files (kept originals).
            n, b = ps.drop_synced(path, pres["sent"])
            for j in users:
                n2, b2 = ReviewPage.drop_local(core.Job.load(j.path))
                n, b = n + n2, b + b2
            return pres, (n, b)

        def done(res):
            prog.close()
            rp = self.win.p_review
            if isinstance(res, Exception):
                QtWidgets.QMessageBox.warning(self, APP_TITLE, rp.phone_report(res))
            else:
                pres, (n_drop, b_drop) = res
                QtWidgets.QMessageBox.information(
                    self, APP_TITLE, rp.phone_report(pres)
                    + (f"\n\nLocal copies deleted: {n_drop} ({core.human(b_drop)})." if n_drop
                       else ""))
            self.enter()

        run_in_thread(work, done, lambda e: ReviewPage.progress_event(prog, e))

    def delete_copy(self):
        r = self.selected_copy()
        if not r or r["busy"]:
            return
        path = r["path"]
        users = self.users_of(path)
        busy = self.busy_users(users)
        if busy:
            QtWidgets.QMessageBox.information(
                self, APP_TITLE, f"Batch “{busy.data['name']}” is encoding from this copy; "
                                 "stop it first.")
            return
        msg = (f"Delete the local copy of {r['model'] or r['serial']}: {r['remote_root']}?\n\n"
               f"{path}\n{core.human(r['bytes'])}, {r['videos']} video(s).\n\n"
               "Nothing on the phone changes.")
        if r["pending"]:
            msg += (f"\n\n{r['pending']} result(s) applied here never reached the phone. "
                    "They are lost with the copy; the phone keeps its originals. "
                    "(“Send to phone” first to keep them.)")
        if users:
            n_done = sum(j.counts()["done"] for j in users)
            msg += ("\n\nThe batch" + ("es " if len(users) > 1 else " ")
                    + ", ".join(f"“{j.data['name']}”" for j in users)
                    + (" use" if len(users) > 1 else " uses") + " this copy and "
                    + ("are" if len(users) > 1 else "is") + " deleted with it.")
            if n_done:
                msg += f" {n_done} encoded result(s) not applied yet are lost."
        if QtWidgets.QMessageBox.question(self, APP_TITLE, msg) != \
                QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            for j in users:
                j.delete()
        except core.JobBusy as e:
            QtWidgets.QMessageBox.warning(self, APP_TITLE, str(e))
            self.enter()
            return
        if self.win.job and any(j.id == self.win.job.id for j in users):
            self.win.job = None
        with_wait_cursor(lambda: ps.remove_mirror(path, r.get("base")))
        if os.path.exists(path):
            QtWidgets.QMessageBox.warning(self, APP_TITLE, f"Some files could not be deleted:\n{path}")
        self.enter()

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
        if j.lock_holder():
            QtWidgets.QMessageBox.information(self, APP_TITLE,
                                              f"Batch “{j.data['name']}” is encoding; stop it first.")
            return
        c = j.counts()
        msg = f"Delete batch “{j.data['name']}”?"
        if c["done"]:
            msg += (f"\n\n{c['done']} encoded file(s) have not been applied and will be "
                    "deleted. Your original videos are not touched.")
        ph = j.data.get("phone")
        mirror = os.path.abspath(j.data["source_root"])
        drop_mirror = False
        if ph and os.path.isfile(os.path.join(mirror, ps.MANIFEST)):
            others = [o.data["name"] for o in self.jobs
                      if o.id != j.id and os.path.abspath(o.data["source_root"]) == mirror]
            if others:
                msg += (f"\n\nThe local copy of the phone folder is kept: batch "
                        f"“{others[0]}” uses it too.")
            else:
                drop_mirror = True
                n_left, b_left = ps.local_bytes(mirror)
                n_pend, _ = ps.pending(mirror)
                msg += (f"\n\nIts local copy of the phone folder is deleted too: {n_left} "
                        f"video(s), {core.human(b_left)}, in\n{mirror}\nNothing on the phone "
                        "changes.")
                if n_pend:
                    msg += (f"\n\n{n_pend} result(s) applied here never reached the phone. "
                            "They are lost with it; the phone keeps its originals.")
        if QtWidgets.QMessageBox.question(self, APP_TITLE, msg) != \
                QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            j.delete()
        except core.JobBusy as e:
            QtWidgets.QMessageBox.warning(self, APP_TITLE, str(e))
            drop_mirror = False
        if drop_mirror:
            with_wait_cursor(lambda: ps.remove_mirror(mirror, ph.get("base")))
        if self.win.job and self.win.job.id == j.id:
            self.win.job = None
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


USB2_RATE = 33e6   # bytes/s measured pulling from a Galaxy A34; USB 3 phones go faster


def default_phone_base():
    videos = QtCore.QStandardPaths.writableLocation(
        QtCore.QStandardPaths.StandardLocation.MoviesLocation) or os.path.expanduser("~")
    return os.path.join(videos, "vidshrink-phone")


class PhoneFolderDialog(QtWidgets.QDialog):
    """Folder tree of the phone, read over adb one level at a time."""

    def __init__(self, parent, phone, current):
        super().__init__(parent)
        self.setWindowTitle(f"Folder on {phone.model or phone.serial}")
        self.resize(520, 560)
        self.phone = phone
        lay = QtWidgets.QVBoxLayout(self)
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.itemExpanded.connect(self.expand)
        self.tree.currentItemChanged.connect(
            lambda it, *_: self.where.setText(it.data(0, Qt.ItemDataRole.UserRole) if it else ""))
        self.tree.itemDoubleClicked.connect(lambda *_: self.accept())
        lay.addWidget(self.tree, 1)
        self.where = label("", muted=True)
        lay.addWidget(self.where)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok
                                        | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        with_wait_cursor(lambda: self.populate(current))

    def add(self, parent, text, path):
        it = QtWidgets.QTreeWidgetItem([text])
        it.setData(0, Qt.ItemDataRole.UserRole, path)
        it.addChild(QtWidgets.QTreeWidgetItem(["…"]))      # placeholder: has an arrow
        (parent.addChild if parent else self.tree.addTopLevelItem)(it)
        return it

    def expand(self, it):
        if it.childCount() == 1 and it.child(0).data(0, Qt.ItemDataRole.UserRole) is None:
            path = it.data(0, Qt.ItemDataRole.UserRole)
            names = with_wait_cursor(lambda: self.phone.list_dirs(path))
            it.takeChildren()
            for n in names:
                self.add(it, n, f"{path}/{n}")

    def populate(self, current):
        current = ps.normalize_remote(current or "/sdcard/DCIM/Camera")
        for text, path in self.phone.storages():
            it = self.add(None, text, path)
            if current == path or current.startswith(path + "/"):
                # Open the tree down to the current folder.
                for part in current[len(path):].strip("/").split("/"):
                    it.setExpanded(True)
                    nxt = next((it.child(k) for k in range(it.childCount())
                                if it.child(k).text(0) == part), None)
                    if not nxt:
                        break
                    it = nxt
                self.tree.setCurrentItem(it)

    def selected(self):
        it = self.tree.currentItem()
        return it.data(0, Qt.ItemDataRole.UserRole) if it else None


def with_wait_cursor(fn):
    QtWidgets.QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        return fn()
    finally:
        QtWidgets.QApplication.restoreOverrideCursor()


class PhonePanel(QtWidgets.QWidget):
    """Source page, phone mode: which phone, which folder on it, where the local
    copy goes. The copy itself happens on the Analyse page."""

    def __init__(self, page):
        super().__init__()
        self.page = page
        st = page.win.settings
        g = QtWidgets.QGridLayout(self)
        g.setContentsMargins(0, 0, 0, 0)
        g.setColumnStretch(1, 1)
        g.addWidget(QtWidgets.QLabel("Phone"), 0, 0)
        r = QtWidgets.QHBoxLayout()
        self.device = QtWidgets.QComboBox()
        self.device.currentIndexChanged.connect(self.device_changed)
        b = QtWidgets.QPushButton("Refresh")
        b.clicked.connect(self.refresh)
        r.addWidget(self.device, 1)
        r.addWidget(b)
        g.addLayout(r, 0, 1)
        self.dev_note = label("", muted=True)
        self.dev_note.hide()
        g.addWidget(self.dev_note, 1, 1)
        g.addWidget(QtWidgets.QLabel("Folder on the phone"), 2, 0)
        r = QtWidgets.QHBoxLayout()
        self.folder = QtWidgets.QComboBox()
        self.folder.setEditable(True)
        self.folder.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
        self.folder.setEditText(st.value("phone_folder", "/sdcard/DCIM/Camera", str))
        self.folder.editTextChanged.connect(self.folder_changed)
        self.b_browse = QtWidgets.QPushButton("Browse…")
        self.b_browse.clicked.connect(self.browse)
        r.addWidget(self.folder, 1)
        r.addWidget(self.b_browse)
        g.addLayout(r, 2, 1)
        self.info = label("", muted=True)
        g.addWidget(self.info, 3, 1)
        g.addWidget(QtWidgets.QLabel("Local copy in"), 4, 0)
        r = QtWidgets.QHBoxLayout()
        self.base = QtWidgets.QLineEdit(st.value("phone_mirror", "", str) or default_phone_base())
        self.base.textChanged.connect(self.folder_changed)
        b = QtWidgets.QPushButton("Browse…")
        b.clicked.connect(self.browse_base)
        r.addWidget(self.base, 1)
        r.addWidget(b)
        g.addLayout(r, 4, 1)
        self.mirror_note = label("", muted=True)
        g.addWidget(self.mirror_note, 5, 1)
        self.phones, self.listed, self.gen = [], False, 0
        self.timer = QtCore.QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.count_videos)

    # ---- device
    def set_note(self, text):
        self.dev_note.setText(text)
        self.dev_note.setVisible(bool(text))

    def refresh(self):
        self.set_note("Looking for phones…")

        def done(res):
            self.listed = True
            if isinstance(res, Exception):
                self.phones = []
                self.set_note(str(res))
            else:
                self.phones = res
            keep = self.device.currentData()
            self.device.blockSignals(True)
            self.device.clear()
            for serial, state, model in self.phones:
                if state == "device":
                    self.device.addItem(f"{model or 'Android phone'}  ({serial})", serial)
            k = self.device.findData(keep)
            self.device.setCurrentIndex(max(k, 0))
            self.device.blockSignals(False)
            if not isinstance(res, Exception):
                waiting = [s for s, st, _ in self.phones if st == "unauthorized"]
                if waiting:
                    self.set_note("A phone is waiting for permission: unlock it and tap "
                                          "“Allow” on the USB debugging prompt, then Refresh.")
                elif not self.device.count():
                    self.set_note(
                        "No phone found. Connect it with a USB cable and turn on USB debugging: "
                        "Settings → About phone → Software information → tap “Build number” "
                        "7 times; then Settings → Developer options → USB debugging. Accept the "
                        "prompt on the phone, then Refresh.")
                else:
                    self.set_note("")
            self.device_changed()
        run_in_thread(lambda emit: ps.devices(), done)

    def phone(self):
        serial = self.device.currentData()
        if not serial:
            return None
        model = next((m for s, _, m in self.phones if s == serial), "")
        return ps.Phone(serial, model)

    def device_changed(self, *_):
        phone = self.phone()
        self.b_browse.setEnabled(phone is not None)
        if phone:
            def done(res):
                if isinstance(res, Exception) or self.phone() is None \
                        or self.phone().serial != phone.serial:
                    return
                text = self.folder.currentText()
                self.folder.blockSignals(True)
                self.folder.clear()
                self.folder.addItems(res)
                self.folder.setEditText(text)
                self.folder.blockSignals(False)
            run_in_thread(lambda emit: phone.common_folders(), done)
        self.folder_changed()

    # ---- folder
    def remote(self):
        t = self.folder.currentText().strip()
        return ps.normalize_remote(t) if t else ""

    def mirror(self):
        phone = self.phone()
        return ps.mirror_path(self.base.text().strip(), phone, self.remote()) if phone else ""

    def ready(self):
        return self.phone() is not None and bool(self.remote()) and bool(self.base.text().strip())

    def selection(self):
        phone = self.phone()
        return {"serial": phone.serial, "model": phone.model, "remote_root": self.remote(),
                "mirror": self.mirror(), "base": os.path.abspath(self.base.text().strip())}

    def folder_changed(self, *_):
        m = self.mirror()
        self.mirror_note.setText(f"Copied to {m}" if m else "")
        self.schedule_count()
        if self.page.win.page() is not None:
            self.page.win.update_nav()

    def schedule_count(self):
        if self.isVisible() or self.page.phone_mode():
            self.info.setText("Counting videos…" if self.phone() and self.remote() else "")
            self.timer.start()

    def count_videos(self):
        phone, root = self.phone(), self.remote()
        if not phone or not root:
            self.info.setText("")
            return
        self.gen += 1
        gen, recursive, mirror = self.gen, self.page.recursive.isChecked(), self.mirror()

        def work(emit):
            if not phone.is_dir(root):
                return None
            found = phone.list_videos(root, recursive)
            man = ps.load_manifest(mirror) if os.path.isdir(mirror) else None
            have = man["files"] if man and man["remote_root"] == root else {}
            new, sent = [], 0
            for rel, (size, mtime) in found.items():
                m = have.get(rel)
                if not m or (m["size"], m["mtime"]) != (size, mtime):
                    new.append(size)
                elif m.get("local") is False:
                    sent += 1                 # recompressed and sent back already
            return len(found), sum(s for s, _ in found.values()), len(new), sum(new), sent

        def done(res):
            if gen != self.gen:
                return
            if isinstance(res, Exception):
                self.info.setText(f"Could not read the phone: {res}")
            elif res is None:
                self.info.setText("This folder does not exist on the phone.")
            else:
                n, total, n_new, new, sent = res
                txt = f"{n} video(s), {core.human(total)}"
                if sent:
                    txt += f" · {sent} already done by an earlier batch (not copied again)"
                if n - n_new - sent > 0:
                    txt += f" · {n - n_new - sent} already copied"
                if n_new:
                    mins = new / USB2_RATE / 60
                    txt += (f" · {n_new} to copy ({core.human(new)}, about "
                            f"{max(1, round(mins))} min over USB 2)")
                self.info.setText(txt + ".  The size limit and file types below also apply.")
        run_in_thread(work, done)

    def browse(self):
        phone = self.phone()
        if not phone:
            return
        dlg = PhoneFolderDialog(self, phone, self.remote())
        if dlg.exec() and dlg.selected():
            self.folder.setEditText(dlg.selected())

    def browse_base(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Where to keep the local copy",
                                                       self.base.text() or os.path.expanduser("~"))
        if d:
            self.base.setText(d)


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
        mrow = QtWidgets.QHBoxLayout()
        self.m_local = QtWidgets.QRadioButton("Folder on this computer")
        self.m_phone = QtWidgets.QRadioButton("Phone over USB (adb)")
        self.m_phone.setToolTip("Android phone with USB debugging on. Its videos are copied here, "
                                "encoded, and the results sent back when you apply.")
        mrow.addWidget(self.m_local)
        mrow.addWidget(self.m_phone)
        mrow.addStretch(1)
        lay.addLayout(mrow)
        self.local_box = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(self.local_box)
        row.setContentsMargins(0, 0, 0, 0)
        self.path = QtWidgets.QLineEdit()
        self.path.setPlaceholderText("Folder with videos…")
        self.path.textChanged.connect(lambda *_: self.win.update_nav())
        b = QtWidgets.QPushButton("Browse…")
        b.clicked.connect(self.browse)
        row.addWidget(self.path, 1)
        row.addWidget(b)
        lay.addWidget(self.local_box)
        self.phone_box = PhonePanel(self)
        lay.addWidget(self.phone_box)
        self.recursive = QtWidgets.QCheckBox("Include subfolders")
        self.recursive.setChecked(st.value("recursive", True, bool))
        self.recursive.toggled.connect(lambda *_: self.phone_box.schedule_count())
        lay.addWidget(self.recursive)
        (self.m_phone if st.value("source_mode", "local", str) == "phone"
         else self.m_local).setChecked(True)
        self.m_phone.toggled.connect(self.mode_changed)
        self.local_box.setVisible(not self.phone_mode())     # adb is asked on enter()
        self.phone_box.setVisible(self.phone_mode())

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

    def phone_mode(self):
        return self.m_phone.isChecked()

    def mode_changed(self, *_):
        self.local_box.setVisible(not self.phone_mode())
        self.phone_box.setVisible(self.phone_mode())
        if self.phone_mode() and not self.phone_box.listed:
            self.phone_box.refresh()
        self.win.update_nav()

    def enter(self):
        if not self.path.text():
            self.path.setText(self.win.settings.value("last_folder", "", str))
        if self.phone_mode():
            self.phone_box.refresh()

    def browse(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Folder with videos",
                                                       self.path.text() or os.path.expanduser("~"))
        if d:
            self.path.setText(d)

    def can_next(self):
        if not self.exts():
            return False
        return self.phone_box.ready() if self.phone_mode() else os.path.isdir(self.path.text())

    def on_next(self):
        st = self.win.settings
        st.setValue("source_mode", "phone" if self.phone_mode() else "local")
        st.setValue("recursive", self.recursive.isChecked())
        st.setValue("exts", self.exts())
        st.setValue("examine_min", self.min_size.bytes())
        if self.phone_mode():
            self.win.phone = self.phone_box.selection()
            self.win.source = self.win.phone["mirror"]
            st.setValue("phone_folder", self.win.phone["remote_root"])
            st.setValue("phone_mirror", self.phone_box.base.text())
        else:
            st.setValue("last_folder", self.path.text())
            self.win.phone = None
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
        root, cancel, ph = self.win.source, self.cancel, self.win.phone
        self.status.setText(f"Reading {ph['remote_root']} on the phone…" if ph
                            else f"Looking for files in {root}…")
        rep = {}

        def work(emit):
            pulled = None
            if ph:
                # Copy first (resumable: what is already here is not copied again),
                # then analyse the copy exactly like a local folder.
                pulled = ps.pull(ps.Phone(ph["serial"], ph["model"]), ph["remote_root"], root,
                                 exts=c["exts"], min_size=c["min_size"], recursive=c["recursive"],
                                 cancel=cancel, on_event=lambda e: emit(("phone", e)),
                                 base=ph.get("base"))
                if pulled["cancelled"]:
                    return None, None, pulled
            found = core.scan(root, recursive=c["recursive"], cancel=cancel, exts=c["exts"],
                              min_size=c["min_size"], report=rep,
                              progress=lambda d, t, rel: emit((d, t, rel)))
            return found, rep, pulled
        run_in_thread(work, lambda res: self.done(res, gen),
                      lambda ev: gen == self.gen and self.progress(ev))
        self.win.update_nav()

    def progress(self, ev):
        if ev[0] == "phone":
            e = ev[1]
            if e["type"] == "pull":
                mb = 1 << 20                     # QProgressBar is int32: count in MB
                self.bar.setRange(0, max(1, e["total"] // mb))
                self.bar.setValue(e["done"] // mb)
                eta = int(e["eta"])
                self.status.setText(
                    f"Copying from the phone {e['n']} of {e['of']}: {e['rel']}\n"
                    f"{core.human(e['done'])} of {core.human(e['total'])} · "
                    f"{core.human(e['rate'])}/s · {eta // 60}:{eta % 60:02d} left")
            return
        d, t, rel = ev
        self.bar.setRange(0, t)
        self.bar.setValue(d)
        self.status.setText(f"Examining {d} of {t}: {rel}")

    @staticmethod
    def pull_summary(p):
        txt = f"From the phone: {p['found']} video(s) there"
        if p["pulled"]:
            txt += f", {p['pulled']} copied now ({core.human(p['bytes'])})"
        if p["skipped"]:
            txt += f", {p['skipped']} already copied before"
        if p.get("done_before"):
            txt += f", {p['done_before']} done by an earlier batch (skipped)"
        if p["removed"]:
            txt += f", {p['removed']} local cop(ies) removed (deleted on the phone)"
        lines = [txt + "."]
        for rel in p["conflicts"]:
            lines.append(f"  Not copied: {rel} — changed on the phone and here since the last copy")
        for rel, why in p["errors"]:
            lines.append(f"  Could not copy {rel}: {why}")
        return lines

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
        found, rep, pulled = res
        if found is None:                       # cancelled while copying from the phone
            self.status.setText(f"Cancelled while copying: {pulled['pulled']} file(s) copied "
                                "are kept. “Analyse again” continues where it stopped.")
            self.account.setText("\n".join(self.pull_summary(pulled)))
            self.win.update_nav()
            return
        self.win.infos, self.win.scan_report = found, rep
        self.status.setText(("Cancelled — showing what was examined so far. " if rep["cancelled"]
                             else "Done. ") + f"{len(found)} video(s) found.")
        self.account.setText("\n".join((self.pull_summary(pulled) if pulled else [])
                                       + core.scan_summary(rep, len(found))))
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
        self.maxh.setToolTip("Downscale videos whose SHORT side is above this: 1080p means "
                             "1920×1080 landscape, 1080×1920 portrait. You are asked to "
                             "confirm, with the list of files, before anything is downscaled.")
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
        self.minsave.setToolTip(
            "If a file shrinks less than this, it is re-encoded with stronger compression "
            "(at most twice). The stronger encode is kept only if its quality stays at the "
            "VMAF on the right or more; otherwise the first, sharper one stays, even though "
            "it saves less.\n\n"
            "Needs “Measure quality (VMAF)”: with it off, nothing could check the picture, "
            "so files are never re-encoded.")
        self.vfloor = QtWidgets.QSpinBox()
        self.vfloor.setRange(50, 100)
        self.vfloor.setValue(core.DEFAULT_SETTINGS["retry_vmaf_floor"])
        self.vfloor.setPrefix("VMAF ≥ ")
        self.vfloor.setToolTip(
            "A stronger re-encode is kept only at this VMAF or more (default "
            f"{core.DEFAULT_SETTINGS['retry_vmaf_floor']}, the floor recompress.py uses). "
            "Below it, the first, sharper encode stays and its notes say what the stronger "
            "one would have saved and scored.\n\n"
            "Lower it (85, say) for noisy footage such as camcorder AVCHD or low light: VMAF "
            "counts the noise an encoder smooths away as damage, so those clips can score "
            "under 90 at any setting, and every retry would be turned down.")
        self.retry_row = QtWidgets.QWidget()
        rr = QtWidgets.QHBoxLayout(self.retry_row)
        rr.setContentsMargins(0, 0, 0, 0)
        rr.addWidget(self.minsave)
        rr.addWidget(QtWidgets.QLabel("kept only at"))
        rr.addWidget(self.vfloor)
        rr.addStretch(1)
        form.addRow("Retry if saving under", self.retry_row)
        self.deint = QtWidgets.QCheckBox("Deinterlace camcorder/DVD footage automatically")
        self.deint.setChecked(True)
        form.addRow("", self.deint)
        self.vmaf = QtWidgets.QCheckBox("Measure quality (VMAF) for the review")
        self.vmaf.setChecked(True)
        self.vmaf.toggled.connect(self.retry_row.setEnabled)  # retries need VMAF to judge them
        form.addRow("", self.vmaf)
        self.parallel = QtWidgets.QComboBox()
        for txt, v in (("Automatic", 0), ("1 (one file at a time)", 1), ("2", 2)):
            self.parallel.addItem(txt, v)
        self.parallel.setToolTip(
            "Files encoded side by side. Below 1080p one software encode cannot keep every "
            "CPU core busy; two at once finish the batch 1.2-1.6x sooner. Automatic: "
            f"{', '.join(f'{core.BACKEND_LABELS.get(b, b)} {n}' for b, n in core.AUTO_PARALLEL.items())}.")
        form.addRow("Files at once", self.parallel)
        n_cpu, auto = core.cpulimit.total(), core.cpulimit.default()
        self.threads = QtWidgets.QSpinBox()
        self.threads.setRange(0, n_cpu)
        self.threads.setSpecialValueText(f"Automatic ({auto} of {n_cpu})")
        self.threads.setSuffix(f" of {n_cpu}")
        self.threads.setValue(min(n_cpu, win.settings.value("cpu_threads", 0, int)))
        self.threads.setToolTip(
            "Logical CPUs the encoding may use in total, shared by the files encoded at once "
            "(encoder, decoding and the VMAF measurement), at low priority. Automatic leaves "
            "two free so the computer stays responsive. Fewer also means less memory: "
            "encoders allocate buffers per thread.")
        form.addRow("CPU threads", self.threads)
        self.playcheck = QtWidgets.QCheckBox("Hold back videos the phone's Gallery could not play")
        self.playcheck.setChecked(win.settings.value("check_playback", True, bool))
        self.playcheck.setToolTip(
            "Videos whose result would be above what the phone's decoders declare are not "
            "encoded until you choose, file by file: keep the original, downscale to fit, or "
            "H.265. Such a file plays in Google Photos and Samsung's video player, but Samsung "
            "Gallery and Android's own player show a black screen. Phone batches use that "
            "phone's own limits; others use Android's software AV1 decoder's (up to 1080p at "
            "30 fps), what every phone without AV1 hardware has.")
        form.addRow("", self.playcheck)
        right.addWidget(form_box)
        self.name = QtWidgets.QLineEdit()
        self.name.setPlaceholderText("Batch name (optional)")
        right.addWidget(self.name)
        self.est = label("", muted=True)
        right.addWidget(self.est)
        self.scale_warn = label("")
        self.scale_warn.setStyleSheet("color: #c0392b; font-weight: bold;")
        self.scale_warn.setVisible(False)
        right.addWidget(self.scale_warn)
        self.play_warn = label("")
        self.play_warn.setStyleSheet("color: #b9770e;")
        self.play_warn.setVisible(False)
        right.addWidget(self.play_warn)
        right.addStretch(1)
        outer.addLayout(right, 1)
        self.profile, self._profile_for = None, None

        self.targets.buttonToggled.connect(lambda *_: self.refresh_backends())
        self.targets.buttonToggled.connect(lambda *_: self.refresh_playback())
        self.maxh.currentIndexChanged.connect(lambda *_: self.refresh_playback())
        self.playcheck.toggled.connect(lambda *_: self.refresh_playback())
        self.backend.currentIndexChanged.connect(lambda *_: self.refresh_q())
        self.quality.currentIndexChanged.connect(lambda *_: self.refresh_q())

    def target_key(self):
        return self.targets.checkedButton().property("key")

    # ---- "change this batch" mode
    edit_job = None
    _want = None
    # True until the page is shown for a new batch: then Resolution and the retry
    # floor go back to their defaults, once. Set again by new_batch(), after a
    # batch is created and after a format edit (which loads that batch's values).
    fresh = True

    def start_edit(self, job):
        self.edit_job = job
        self.fresh = True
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
            self.vfloor.setValue(int(round(float(st.get("retry_vmaf_floor",
                                                        core.DEFAULT_SETTINGS["retry_vmaf_floor"])))))
            self.deint.setChecked(bool(st.get("deinterlace", True)))
            if self.win.vmaf_ok:
                self.vmaf.setChecked(bool(st.get("measure_vmaf", True)))
            self._select(self.parallel, int(st.get("parallel") or 0))
            self.threads.setValue(int(st.get("cpu_threads") or 0))
            self.playcheck.setChecked(bool(st.get("check_playback", True)))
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
            # Every new batch starts at full resolution, and with the default retry
            # floor: a downscale, or a lowered quality guard, picked for the last
            # batch must never carry over unseen. (Back and forth within the same
            # new batch keeps what you just picked.)
            if self.fresh:
                self.fresh = False
                self._select(self.maxh, 0)
                self.vfloor.setValue(core.DEFAULT_SETTINGS["retry_vmaf_floor"])
            ch = self.win.chosen
            self.est.setText(f"{len(ch)} file(s) · {core.human(sum(i['size'] for i in ch))} · "
                             f"{core.hms(sum(i['duration'] for i in ch))} of video. "
                             "Encoded files wait in a hidden “.vidshrink” folder inside the source "
                             "folder until you review them.")
        self.refresh_backends()
        if self._want and self._want.get("quality") == "custom" and self._want.get("quality_value"):
            self.qvalue.setValue(int(self._want["quality_value"]))
        self.load_profile()

    # ---- will the phone play the results?
    def load_profile(self):
        """The decoders to check against: the batch's; for a new phone batch, that
        phone's own (asked over adb, once per phone); else Android's generic."""
        job, ph = self.edit_job, self.win.phone
        if job is not None:
            self.profile = core.playback_profile(job)
        elif ph:
            key = ph["serial"]
            if self._profile_for != key:
                self.profile, self._profile_for = playback.GENERIC, key
                phone = ps.Phone(ph["serial"], ph["model"])

                def done(prof):
                    if self._profile_for == key and isinstance(prof, dict):
                        self.profile = prof
                        self.refresh_playback()
                run_in_thread(lambda emit: phone.playback_profile(), done)
        else:
            self.profile, self._profile_for = playback.GENERIC, None
        self.refresh_playback()

    def todo_infos(self):
        """[(rel, info)] this page's settings will apply to."""
        if self.edit_job is not None:
            return [(it["rel"], it["info"]) for it in self.edit_job.items
                    if it["status"] in ("pending", "failed", "running", "needs_choice",
                                        "skipped") and not it["applied"]]
        return [(i["rel"], i) for i in self.win.chosen]

    def downscales(self, s=None):
        s = s or {"max_height": self.maxh.currentData()}
        return [(rel, *d) for rel, i in self.todo_infos() if (d := core.planned_downscale(i, s))]

    def refresh_scale(self):
        rows = self.downscales()
        if rows:
            rel, a, b = rows[0]
            self.scale_warn.setText(
                f"↓ {len(rows)} of these videos will be DOWNSCALED — {rel}: {core.wh(a)} → "
                f"{core.wh(b)}, for example. You will be asked to confirm.")
        self.scale_warn.setVisible(bool(rows))

    def refresh_playback(self):
        self.refresh_scale()
        if not self.playcheck.isChecked() or self.profile is None:
            self.play_warn.setVisible(False)
            return
        s = {"target": self.target_key(), "max_height": self.maxh.currentData(),
             "check_playback": True}
        infos = [i for _, i in self.todo_infos()]
        hits = [(i, w) for i in infos if (w := core.source_warning(i, s, self.profile))]
        if hits:
            ex_i, ex_w = hits[0]
            codec = playback.NAMES.get(core.TARGETS[s["target"]]["codec"], "")
            self.play_warn.setText(
                f"⚠ {len(hits)} of these videos are too big for {self.profile['device']} to "
                f"play as {codec} in Samsung Gallery and Android's own player (black screen) — "
                f"{ex_w.split(' is above')[0]} ({ex_i['rel']}), for example. They will not be "
                f"encoded as {codec}: right after you create the batch you choose, file by "
                "file, to keep the original, downscale to fit, or use H.265.")
        self.play_warn.setVisible(bool(hits))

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
             "retry_vmaf_floor": self.vfloor.value(),
             "parallel": self.parallel.currentData(), "cpu_threads": self.threads.value(),
             "check_playback": self.playcheck.isChecked()}
        self.win.settings.setValue("cpu_threads", self.threads.value())
        self.win.settings.setValue("check_playback", self.playcheck.isChecked())
        if self.edit_job is not None:
            return self.save_edit(s)
        down = self.downscales(s)
        if not confirm_downscale(self, down):
            return
        try:
            job = core.Job.create(self.win.source, self.win.chosen, s,
                                  name=self.name.text().strip() or None)
            if down:
                job.data["downscale_ok"] = True      # agreed to, file by file, just now
                job.save()
            if self.win.phone:                  # Apply sends the results back to it
                job.data["phone"] = dict(self.win.phone)
                if self.profile is not playback.GENERIC:   # its own decoders, read over adb
                    job.data["playback"] = self.profile
                job.save()
        except OSError as e:
            QtWidgets.QMessageBox.critical(self, APP_TITLE, f"Could not create the batch:\n{e}")
            return
        self.fresh = True                       # the next batch starts from the defaults again
        if core.hold_unplayable(job):
            PlaybackChoiceDialog.ask(self, job, self.win.backends.get("hevc"))
            self.win.p_encode.asked_choice.add(job.id)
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
        todo = self.todo_infos() + ([(it["rel"], it["info"]) for it in job.items
                                     if it["status"] == "done" and not it["applied"]]
                                    if redo else [])
        down = [(rel, *d) for rel, i in todo if (d := core.planned_downscale(i, s))]
        if not confirm_downscale(self, down):
            return
        try:
            job.change_settings(s, redo_done=redo)
        except core.JobBusy as e:
            QtWidgets.QMessageBox.warning(self, APP_TITLE, str(e))
            return
        if down:
            job.data["downscale_ok"] = True
            job.save()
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
        self.vmaf_live = QtWidgets.QCheckBox("Measure quality (VMAF)")
        self.vmaf_live.setToolTip(
            "Score each new file against its original, for the Review page. Can be switched "
            "while the batch runs: it applies from the next file that finishes encoding. "
            "Off makes a batch faster and lighter (VMAF is CPU- and memory-heavy); files "
            "encoded meanwhile show no score.")
        self.vmaf_live.toggled.connect(self.set_vmaf)
        row.addWidget(self.vmaf_live)
        row.addSpacing(12)
        self.b_choose = QtWidgets.QPushButton("Choose for held files…")
        self.b_choose.setToolTip("Files the phone's Gallery could not play in this format wait "
                                 "for your choice: keep the original, downscale, or H.265")
        self.b_choose.setStyleSheet("color: #b9770e; font-weight: bold;")
        self.b_choose.clicked.connect(self.choose_held)
        row.addWidget(self.b_choose)
        self.asked_choice = set()           # batches whose dialog was shown this session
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
        elif it["status"] == "needs_choice" and not status:
            st = "needs your choice: " + (it.get("flag") or "")
        elif it["status"] == "skipped" and not status:
            st = "kept as original (your choice)"
        elif it.get("choice") in ("hevc", "downscale") and it["status"] == "pending" and not status:
            st = "pending — " + ("H.265" if it["choice"] == "hevc" else "downscale") + " (your choice)"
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
    def set_vmaf(self, on):
        job = self.win.job
        if job is None:
            return
        # The runner reads this setting when each file reaches its VMAF step.
        with job.lock:
            job.settings["measure_vmaf"] = bool(on)
            job.save()
        self.say("Quality measurement (VMAF) " + ("on" if on else "off")
                 + " from the next file that finishes encoding.")

    def enter(self):
        job = self.win.job
        s = job.settings
        self.vmaf_live.blockSignals(True)
        self.vmaf_live.setEnabled(self.win.vmaf_ok)
        self.vmaf_live.setChecked(bool(s.get("measure_vmaf", True)) and self.win.vmaf_ok)
        self.vmaf_live.blockSignals(False)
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
        n_choice = c["needs_choice"] + sum(1 for it in job.items if it.get("choice")
                                           and it["status"] in ("pending", "skipped"))
        self.b_choose.setVisible(n_choice > 0)
        self.b_choose.setEnabled(not elsewhere)
        self.b_choose.setText(f"Choose for {c['needs_choice']} held file(s)…" if c["needs_choice"]
                              else "Change choices for held files…")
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
                                     f"{c['pending']} to go{saved}"
                                     + (f" · {c['needs_choice']} waiting for your choice"
                                        if c["needs_choice"] else "")
                                     + (f" · {c['skipped']} kept as original" if c["skipped"]
                                        else ""))
            if not c["pending"]:
                self._show_slots(1)
                self.current.setValue(0)
                self.current_lbl.setText("All files processed. Continue to Review."
                                         if c["done"] else "")
        self.win.update_nav()

    def choose_held(self):
        if self.running():
            QtWidgets.QMessageBox.information(self, APP_TITLE, "Pause is not enough: stop the "
                                              "batch first, then choose.")
            return
        if PlaybackChoiceDialog.ask(self, self.win.job, self.win.backends.get("hevc")):
            self.enter()
            if self.win.job.counts()["pending"]:
                self.start()

    def start(self):
        job = self.win.job
        if job.id not in self.asked_choice and not job.busy_elsewhere():
            # Old batches, CLI ones: hold what the phone could not play, and ask once.
            core.hold_unplayable(job)
            self.asked_choice.add(job.id)
            if job.counts()["needs_choice"]:
                PlaybackChoiceDialog.ask(self, job, self.win.backends.get("hevc"))
                self.enter()
                if not job.counts()["pending"]:
                    self.refresh_controls()
                    return
        down = core.pending_downscales(job)
        if down:
            if not confirm_downscale(self, [(it["rel"], a, b) for it, a, b in down]):
                self.say("Not started: the downscale was not confirmed. Use “Change format…” "
                         "to keep the original resolution.")
                return
            job.data["downscale_ok"] = True
            job.save()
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
                     + (f", {e['workers']} at a time" if (e.get("workers") or 1) > 1 else "")
                     + (f", on {e['threads']} of {core.cpulimit.total()} CPU threads at low "
                        "priority." if e.get("threads") else "."))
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
        elif t == "item_held":
            if it:
                self.update_row(it)
            if "slot" in e:                       # held when its turn came, mid-run
                self._flight.pop(slot, None)
                self._finished += 1
                self._batch_line()
                lbl.setText(f"{e['rel']} — waiting for your choice")
            self.say(f"   ⏸ {e['rel']}: not encoded — {e['why']}. Waiting for your choice "
                     "(“Choose for held files…”).")
            self.refresh_controls()
        elif t == "retry":
            self.say(f"   {e['rel']}: q{e['q']} only got it to {core.human(e['out_size'])} of "
                     f"{core.human(e['size'])} — retrying with q{e['next_q']}, kept only if "
                     f"VMAF stays at {e['floor']:g} or more")
        elif t == "retry_rejected":
            got = "VMAF unmeasured" if e["vmaf"] is None else f"VMAF {e['vmaf']:g}"
            self.say(f"   {e['rel']}: q{e['next_q']} scored {got}, under {e['floor']:g} — "
                     f"keeping the sharper q{e['q']}")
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
                if e.get("warning"):
                    self.say(f"   ⚠ {e['rel']}: may not play in some phone apps — {e['warning']}")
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

        self.phone_note = label("", muted=True)
        lay.addWidget(self.phone_note)
        apply_row = QtWidgets.QHBoxLayout()
        self.mode_label = QtWidgets.QLabel("Replaced originals go to")
        apply_row.addWidget(self.mode_label)
        self.mode = QtWidgets.QComboBox()
        if core.send2trash:
            self.mode.addItem("the Recycle Bin", "trash")
        self.mode.addItem("permanent deletion", "delete")
        apply_row.addWidget(self.mode)
        apply_row.addStretch(1)
        self.b_push = QtWidgets.QPushButton("Send to phone…")
        self.b_push.setToolTip("Send results already applied here, which have not reached the "
                               "phone yet (it was unplugged, or full)")
        self.b_push.clicked.connect(lambda: self.send_to_phone())
        apply_row.addWidget(self.b_push)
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
        job = self.win.job
        if job.data.get("phone") and not (self.win.p_encode.running() or job.busy_elsewhere()):
            # Finish a cleanup a crash or a closed window interrupted: applied files
            # that are on the phone already need no local copy.
            try:
                self.drop_local(job)
            except OSError:
                pass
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
        warn = core.playback_warning(self.win.job, it)
        down = core.output_downscale(it)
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
            (f"{it['info']['vcodec']} → {o.get('vcodec', '')}" + (" ↓" if down else "")
             + (" ⚠" if warn else ""), it["info"]["vcodec"]),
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
            if c == 5:
                item.setData(QtGui.QBrush(QtGui.QColor("#c0392b" if down else "#b9770e"))
                             if warn or down else None, Qt.ItemDataRole.ForegroundRole)
                tips = ([f"DOWNSCALED from {core.wh(down[0])} to {core.wh(down[1])}"]
                        if down else [])
                if warn:
                    tips.append(f"May not play in some phone apps: {warn}.\n"
                                + playback.CONSEQUENCE)
                if tips:
                    item.setToolTip("\n".join(tips))

    def refresh_summary(self):
        job = self.win.job
        c = job.counts()
        src, out = job.totals()
        _, freed = core.plan(job)
        txt = f"{c['done']} to review, {c['applied']} applied, {c['failed']} failed"
        if src:
            txt += f" · {core.human(src)} → {core.human(out)} ({(1 - out / src) * 100:.0f}% smaller)"
        txt += f" · {c['undecided']} undecided · decisions so far free {core.human(freed)}"
        if c["needs_choice"] or c["skipped"]:
            txt += ("\n" + (f"{c['needs_choice']} file(s) wait for your choice on the Encode "
                             "page (too big for the phone's Gallery in this format). "
                             if c["needs_choice"] else "")
                    + (f"{c['skipped']} kept as original by your choice." if c["skipped"] else ""))
        n_down = sum(1 for it in job.items if it["status"] == "done" and not it["applied"]
                     and core.output_downscale(it))
        if n_down:
            txt += (f"\n↓ {n_down} result(s) are DOWNSCALED: lower resolution than their "
                    "original. See the Codec column.")
        n_warn = sum(1 for it in job.items if it["status"] == "done" and not it["applied"]
                     and core.playback_warning(job, it))
        if n_warn:
            txt += (f"\n⚠ {n_warn} result(s) may not play in some phone apps (Samsung Gallery "
                    "shows a black screen); the files are fine. See the Codec column.")
        encoding = self.win.p_encode.running() or job.busy_elsewhere()
        if encoding:
            txt += "\nStill encoding — you can decide now; Apply unlocks when the batch stops."
        self.summary.setText(txt)
        self.b_apply.setEnabled(bool(core.plan(job)[0]) and not encoding)
        ph = job.data.get("phone")
        self.b_push.setVisible(bool(ph))
        self.phone_note.setVisible(bool(ph))
        self.mode_label.setText("Local copies of replaced originals go to" if ph
                                else "Replaced originals go to")
        if ph:
            n, gain = ps.pending(job.data["source_root"])
            note = (f"Phone batch — {ph['model'] or ph['serial']}, {ph['remote_root']}. "
                    "Apply replaces the originals on the phone too: there they are deleted "
                    "(Android has no recycle bin over USB), and their local copies go where "
                    "you choose below. Once a file is safely on the phone, its working copy "
                    "on this computer is deleted.")
            if n:
                note += (f"\n{n} result(s) applied here have not reached the phone yet "
                         f"({core.human(gain)} to free there): use “Send to phone”.")
            self.phone_note.setText(note)
            self.b_push.setEnabled(bool(n) and not encoding)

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
        warn = core.playback_warning(job, it)
        if warn:
            notes.insert(0, f"⚠ May not play in some phone apps: {warn}. {playback.CONSEQUENCE}")
        down = core.output_downscale(it)
        if down and not any(n.startswith("DOWNSCALED") for n in notes):
            notes.insert(0, f"DOWNSCALED from {core.wh(down[0])} to {core.wh(down[1])}")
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
        ph = job.data.get("phone")
        where = "moved to the Recycle Bin" if mode == "trash" else "PERMANENTLY DELETED"
        n_warn = sum(1 for it, a in actions if a in ("keep_new", "keep_both")
                     and core.playback_warning(job, it))
        warn = (f"\n\n⚠ {n_warn} of the new versions may not play in some phone apps: "
                "Samsung Gallery shows such files as a black screen, Google Photos and Samsung's "
                "video player play them. The files are fine." if n_warn else "")
        lost = [(it, d) for it, a in actions if a == "keep_new" and (d := core.output_downscale(it))]
        if lost:
            warn += (f"\n\n↓ {len(lost)} original(s) will be replaced by a DOWNSCALED version — "
                     + ", ".join(f"{it['rel']} {core.wh(d[0])} → {core.wh(d[1])}"
                                 for it, d in lost[:5])
                     + (" …" if len(lost) > 5 else "")
                     + ". That resolution is lost for good.")
        if ph:
            msg = (f"{tally.get('keep_new', 0)} video(s) on the phone will be replaced by the new "
                   f"version: the originals are DELETED from the phone, and their local copies "
                   f"{where}.\n"
                   f"{tally.get('keep_original', 0)} file(s) keep the original (new version "
                   "discarded).\n"
                   f"{tally.get('keep_both', 0)} file(s) keep both (the new version is added to "
                   "the phone beside the original).\n\n"
                   f"Space freed on the phone: about {core.human(freed)}" + warn + "\n\n"
                   "Keep the phone connected until it finishes. Proceed?")
        else:
            msg = (f"{tally.get('keep_new', 0)} original(s) will be replaced by the new version "
                   f"(originals {where}).\n"
                   f"{tally.get('keep_original', 0)} file(s) keep the original (new version "
                   "discarded).\n"
                   f"{tally.get('keep_both', 0)} file(s) keep both.\n\n"
                   f"Space freed: {core.human(freed)}" + warn + "\n\nProceed?")
        if QtWidgets.QMessageBox.question(self, "Apply decisions", msg) != \
                QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.b_apply.setEnabled(False)
        prog = self.progress_dialog("Applying decisions…", len(actions))

        def work(emit):
            res = core.apply_decisions(job, mode, on_event=emit)
            pres, dropped = None, (0, 0)
            if ph:
                try:
                    pres = ps.push(job.data["source_root"], on_event=emit)
                except ps.PhoneError as e:      # the local part stands; Send to phone later
                    pres = e
                dropped = self.drop_local(job)
            return res, pres, dropped

        def done(res):
            prog.close()
            if isinstance(res, Exception):
                QtWidgets.QMessageBox.critical(self, APP_TITLE, f"Apply failed: {res}")
                self.enter()
                return
            (n, errors, freed_now), pres, dropped = res
            text = (f"Applied {n} decision(s)" + (" on this computer." if ph else
                                                   f". Freed {core.human(freed_now)}."))
            if errors:
                text += "\n\nProblems:\n" + "\n".join(f"• {r}: {e}" for r, e in errors[:15])
            if ph:
                text += "\n\n" + self.phone_report(pres) + "\n\n" + self.local_report(job, dropped)
            QtWidgets.QMessageBox.information(self, APP_TITLE, text)
            self.enter()

        run_in_thread(work, done, lambda e: self.progress_event(prog, e))

    def progress_dialog(self, text, n):
        prog = QtWidgets.QProgressDialog(text, None, 0, max(1, n), self)
        prog.setWindowModality(Qt.WindowModality.WindowModal)
        prog.setMinimumDuration(300)
        prog.setMinimumWidth(520)
        return prog

    @staticmethod
    def progress_event(prog, e):
        if e.get("type") == "push":
            prog.setMaximum(e["of"])
            prog.setValue(e["n"] - 1)
            prog.setLabelText(f"Sending to the phone {e['n']} of {e['of']}:\n{e['rel']}")
        else:
            prog.setValue(e["n"])
            prog.setLabelText(e["rel"])

    @staticmethod
    def phone_report(pres):
        if isinstance(pres, Exception):
            return f"Nothing was sent to the phone: {pres}\nUse “Send to phone” once it is back."
        if not pres["of"]:
            return "Nothing to change on the phone."
        text = (f"Phone: {pres['done']} of {pres['of']} file(s) updated, "
                + (f"{core.human(pres['freed'])} freed there." if pres["freed"] >= 0 else
                   f"{core.human(-pres['freed'])} more used there (versions kept beside "
                   "their original)."))
        if pres["stopped"]:
            text += f"\nStopped: {pres['stopped']}."
        if pres["errors"]:
            text += "\nNot done (the phone file was left as it was):\n" + "\n".join(
                f"• {r}: {e}" for r, e in pres["errors"][:15])
        if pres["stopped"] or pres["errors"]:
            text += "\nWhat was not sent stays queued: use “Send to phone” to retry."
        return text

    @staticmethod
    def drop_local(job):
        """Delete the local copies of this batch's applied files that are now
        identical to the phone's: the new version once it is on the phone, and the
        untouched copy of a kept original. One that did not reach the phone (cable,
        full phone) differs from the phone's file and stays, for Send to phone."""
        root = job.data["source_root"]
        rels = set()
        for it in job.items:
            if it["status"] == "skipped":          # kept as original: same as the phone's
                rels.add(it["rel"].replace(os.sep, "/"))
                continue
            if not it.get("applied"):
                continue
            rels.add(it["rel"].replace(os.sep, "/"))
            fin = it.get("final")
            if fin and os.path.abspath(fin).startswith(os.path.abspath(root) + os.sep):
                rels.add(os.path.relpath(fin, root).replace(os.sep, "/"))
        return ps.drop_synced(root, sorted(rels))

    def local_report(self, job, dropped):
        n_drop, b_drop = dropped
        n_left, b_left = ps.local_bytes(job.data["source_root"])
        text = (f"Local copies deleted: {n_drop} ({core.human(b_drop)})." if n_drop
                else "No local copy deleted.")
        if self.mode.currentData() == "trash":
            text += " The originals replaced on the phone are in the Recycle Bin."
        if n_left:
            text += (f"\nStill on this computer: {n_left} video(s), {core.human(b_left)} — not in "
                     "this batch, not decided yet, or not sent. Deleting the batch removes them.")
        return text

    def send_to_phone(self):
        job = self.win.job
        root = job.data["source_root"]
        n, gain = ps.pending(root)
        if not n:
            return
        self.b_push.setEnabled(False)
        prog = self.progress_dialog("Sending to the phone…", n)

        def work(emit):
            pres = ps.push(root, on_event=emit)
            return pres, self.drop_local(job)

        def done(res):
            prog.close()
            if isinstance(res, Exception):
                QtWidgets.QMessageBox.warning(self, APP_TITLE, self.phone_report(res))
            else:
                pres, dropped = res
                QtWidgets.QMessageBox.information(
                    self, APP_TITLE, self.phone_report(pres) + "\n\n" + self.local_report(job, dropped))
            self.enter()

        run_in_thread(work, done, lambda e: self.progress_event(prog, e))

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
        self.phone = None                 # {serial, model, remote_root, mirror} in phone mode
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
        self.p_format.fresh = True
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
