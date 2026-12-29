"""legends_on_linux.gui — the launcher window (PySide6).

Every operation runs on a worker thread; the core reports back through the
log and progress sinks in util, which are bridged into Qt signals here.
"""
# SPDX-License-Identifier: MIT

import os
import re
import shutil
import subprocess
import sys
import threading
import traceback
import webbrowser
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont, QGuiApplication, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFileDialog, QFrame, QHeaderView, QHBoxLayout, QLabel, QMainWindow,
    QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSizePolicy,
    QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from . import auth, deps, launch, prefix, saves, store, util
from . import config as C
from .util import LolError, load_settings, save_settings

STYLE = """
QWidget { color: #e6edf5; font-size: 10.5pt; }
QMainWindow, QDialog, QWidget#root { background: #0d1520; }
QLabel, QWidget#row { background: transparent; }
QToolButton::menu-indicator { image: none; width: 0; }
QLabel#title { font-size: 20pt; font-weight: 700; }
QLabel#subtitle, QLabel#muted { color: #8ea3b8; }
QLabel#cardTitle { font-size: 12pt; font-weight: 600; }
QLabel#statusGood { color: #5fd38d; }
QLabel#statusBad { color: #f0b350; }
QFrame#card { background: #152232; border: 1px solid #22364b; border-radius: 10px; }
QFrame#sep { background: #22364b; max-height: 1px; min-height: 1px; border: none; }
QPushButton, QToolButton {
    background: #1d2f44; border: 1px solid #2c4560; border-radius: 6px;
    padding: 6px 14px; color: #e6edf5;
}
QPushButton:hover, QToolButton:hover { background: #24394f; }
QPushButton:disabled { color: #5e7286; border-color: #22364b; }
QPushButton#primary { background: #1f6fd1; border-color: #3a8af0; font-weight: 600; }
QPushButton#primary:hover { background: #2a7de0; }
QPushButton#play {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #3aa7ff, stop:1 #1c63c4);
    border: 1px solid #63bcff; border-radius: 10px;
    font-size: 16pt; font-weight: 800; padding: 10px 40px; min-width: 190px;
}
QPushButton#play:hover { background: #3fb0ff; }
QPushButton#play:disabled { background: #1d2f44; color: #5e7286; border-color: #22364b; }
QPushButton#stop { background: #8c2b2b; border-color: #c24b4b; font-size: 14pt;
    font-weight: 700; border-radius: 10px; padding: 10px 40px; min-width: 190px; }
QPushButton#link { background: transparent; border: none; color: #6fb6ff; padding: 2px; }
QPushButton#link:hover { text-decoration: underline; }
QProgressBar { background: #152232; border: 1px solid #22364b; border-radius: 5px;
    height: 10px; text-align: center; font-size: 8pt; }
QProgressBar::chunk { background: #2a8cf0; border-radius: 4px; }
QPlainTextEdit { background: #0a1018; border: 1px solid #22364b; border-radius: 6px;
    font-family: monospace; font-size: 9pt; color: #b8c7d6; }
QMenu { background: #152232; border: 1px solid #2c4560; }
QMenu::item { padding: 6px 22px; }
QMenu::item:selected { background: #24394f; }
QDialog { background: #0d1520; }
QTreeWidget#xboxSaveList {
    background: #101b29; alternate-background-color: #152232;
    border: 1px solid #2c4560;
    selection-background-color: #254567; selection-color: #ffffff;
}
QTreeWidget#xboxSaveList::item { padding: 5px 0; }
QTreeWidget#xboxSaveList QHeaderView { background: #1d2f44; }
QTreeWidget#xboxSaveList QHeaderView::section {
    background: #1d2f44; color: #d4e0ec; padding: 6px 8px;
    border: none; border-bottom: 1px solid #2c4560;
}
QTreeWidget#xboxSaveList::corner { background: #1d2f44; }
QTreeWidget#xboxSaveList QScrollBar:vertical { background: #101b29; width: 12px; }
QTreeWidget#xboxSaveList QScrollBar:horizontal { background: #101b29; height: 12px; }
QTreeWidget#xboxSaveList QScrollBar::handle {
    background: #38536f; min-height: 24px; min-width: 24px; border-radius: 4px;
}
QTreeWidget#xboxSaveList QScrollBar::add-line,
QTreeWidget#xboxSaveList QScrollBar::sub-line { width: 0; height: 0; }
QTreeWidget#xboxSaveList QScrollBar::add-page,
QTreeWidget#xboxSaveList QScrollBar::sub-page { background: transparent; }
QToolTip { background: #1d2f44; color: #e6edf5; border: 1px solid #2c4560; }
QLabel#code { font-size: 26pt; font-weight: 800; letter-spacing: 4px; color: #ffffff;
    background: #152232; border: 1px solid #2c4560; border-radius: 8px; padding: 10px 24px; }
"""


# ---------------------------------------------------------------- plumbing

class Bridge(QObject):
    """Carries the core's log and progress callbacks onto the GUI thread."""
    log = Signal(str, str)
    progress = Signal(str, object, object)
    device_code = Signal(str, str)


class Task(QThread):
    """Runs one core operation; ``failed`` carries a message, ``succeeded`` the result."""
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self._fn, self._args, self._kwargs = fn, args, kwargs

    def run(self):
        try:
            self.succeeded.emit(self._fn(*self._args, **self._kwargs))
        except LolError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:                            # noqa: BLE001
            util.warn(traceback.format_exc().rstrip())
            self.failed.emit(f"Unexpected error: {exc}")


def card(title, subtitle=None):
    frame = QFrame(objectName="card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 14, 18, 14)
    layout.setSpacing(10)
    head = QLabel(title, objectName="cardTitle")
    layout.addWidget(head)
    if subtitle:
        sub = QLabel(subtitle, objectName="muted")
        sub.setWordWrap(True)
        layout.addWidget(sub)
    return frame, layout


def separator():
    return QFrame(objectName="sep")


class Row(QWidget):
    """Label + description on the left, status and a button on the right."""

    def __init__(self, title, description, button_text, on_click):
        super().__init__(objectName="row")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 2, 0, 2)
        text = QVBoxLayout()
        text.setSpacing(1)
        self.title = QLabel(title)
        self.title.setStyleSheet("font-weight: 600;")
        self.description = QLabel(description, objectName="muted")
        self.description.setWordWrap(True)
        text.addWidget(self.title)
        text.addWidget(self.description)
        layout.addLayout(text, 1)
        self.status = QLabel()
        layout.addWidget(self.status)
        self.button = QPushButton(button_text)
        self.button.clicked.connect(on_click)
        layout.addWidget(self.button)

    def set_status(self, text, good):
        self.status.setText(text)
        self.status.setObjectName("statusGood" if good else "statusBad")
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)


class DeviceCodeDialog(QDialog):
    """Shows the Xbox Live sign-in code while the worker waits for it."""

    def __init__(self, parent, url, code, on_cancel):
        super().__init__(parent)
        self.setWindowTitle("Xbox Live sign-in")
        self.setModal(True)
        self._url, self._code, self._on_cancel = url, code, on_cancel
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 22, 26, 22)
        layout.setSpacing(14)
        intro = QLabel(f"Open <b>{url}</b> in a browser, sign in with the Microsoft "
                       "account you play as, and enter this code:")
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.RichText)
        layout.addWidget(intro)
        code_label = QLabel(code, objectName="code")
        code_label.setAlignment(Qt.AlignCenter)
        code_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(code_label)
        hint = QLabel("This window closes by itself once the sign-in is complete.",
                      objectName="muted")
        layout.addWidget(hint)
        buttons = QHBoxLayout()
        open_btn = QPushButton("Copy code and open browser", objectName="primary")
        open_btn.clicked.connect(self._open)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(open_btn)
        buttons.addStretch(1)
        buttons.addWidget(cancel_btn)
        layout.addLayout(buttons)

    def _open(self):
        QGuiApplication.clipboard().setText(self._code)
        QDesktopServices.openUrl(QUrl(self._url))

    def reject(self):
        self._on_cancel()
        super().reject()


# ---------------------------------------------------------------- main window

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Minecraft Legends — LegendsOnLinux")
        self.setMinimumSize(780, 560)
        self.task = None
        self.game = None
        self.code_dialog = None
        self.xbox_cancel = None
        self.cancel_action = None
        self._close_when_finished = False

        self.bridge = Bridge()
        self.bridge.log.connect(self._append_log)
        self.bridge.progress.connect(self._on_progress)
        self.bridge.device_code.connect(self._show_device_code)
        util.set_log_sink(self.bridge.log.emit)
        util.set_progress_sink(self.bridge.progress.emit)

        root = QWidget(objectName="root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(22, 18, 22, 16)
        outer.setSpacing(14)

        # header
        header = QHBoxLayout()
        self.logo = QLabel()
        self.logo.setFixedSize(72, 72)
        header.addWidget(self.logo)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        titles.addWidget(QLabel("Minecraft Legends", objectName="title"))
        self.subtitle = QLabel(objectName="subtitle")
        titles.addWidget(self.subtitle)
        header.addLayout(titles, 1)
        self.menu_button = QToolButton(text="⋮")
        self.menu_button.setStyleSheet("font-size: 14pt; padding: 2px 12px;")
        self.menu_button.setPopupMode(QToolButton.InstantPopup)
        self.menu_button.setMenu(self._build_menu())
        header.addWidget(self.menu_button, 0, Qt.AlignTop)
        outer.addLayout(header)

        # accounts
        accounts, layout = card("Microsoft account",
                                "Sign in twice with the account that owns the game: once for "
                                "the Store, once for Xbox Live.")
        self.store_row = Row("Microsoft Store", "Proves you own the game, downloads and "
                             "decrypts it.", "Sign in", self._store_clicked)
        self.xbox_row = Row("Xbox Live", "The account the game plays as.", "Sign in",
                            self._xbox_clicked)
        layout.addWidget(self.store_row)
        layout.addWidget(separator())
        layout.addWidget(self.xbox_row)
        outer.addWidget(accounts)

        # game
        game, layout = card("Game")
        self.game_row = Row("Install location", "", "Install", self._install_clicked)
        change = QPushButton("Change…")
        change.clicked.connect(self._change_folder)
        self.game_row.layout().insertWidget(2, change)
        layout.addWidget(self.game_row)
        layout.addWidget(separator())
        self.saves_row = Row("Xbox cloud saves", "Import your Xbox saves and keep a local backup.",
                             "Import from Xbox…", self._import_xbox_clicked)
        layout.addWidget(self.saves_row)
        outer.addWidget(game)

        # log
        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(5000)
        self.log.setVisible(False)
        self.log.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        outer.addWidget(self.log, 1)
        if not self.log.isVisible():
            outer.addStretch(1)

        # bottom bar
        bottom = QHBoxLayout()
        status_box = QVBoxLayout()
        status_box.setSpacing(4)
        self.status = QLabel("Ready", objectName="muted")
        self.status.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        status_line = QHBoxLayout()
        status_line.addWidget(self.status, 1)
        self.cancel_button = QPushButton("Cancel", objectName="link")
        self.cancel_button.setVisible(False)
        self.cancel_button.clicked.connect(self._cancel)
        status_line.addWidget(self.cancel_button)
        self.log_button = QPushButton("Show log", objectName="link")
        self.log_button.clicked.connect(self._toggle_log)
        status_line.addWidget(self.log_button)
        status_box.addLayout(status_line)
        status_box.addWidget(self.progress)
        bottom.addLayout(status_box, 1)
        self.play_button = QPushButton("PLAY", objectName="play")
        self.play_button.clicked.connect(self._play_clicked)
        bottom.addWidget(self.play_button)
        outer.addLayout(bottom)

        self.poll = QTimer(self, interval=2000)
        self.poll.timeout.connect(self._poll_game)
        self.refresh()

    # ------------------------------------------------------------ menu

    def _build_menu(self):
        menu = QMenu(self)
        menu.addAction("Open game folder", lambda: self._open_path(launch.game_dir()))
        menu.addAction("Open saves folder", lambda: self._open_path(prefix.saves_dir()))
        menu.addAction("Open logs folder", lambda: self._open_path(C.LOGS))
        menu.addAction("Open data folder", lambda: self._open_path(C.DATA))
        menu.addSeparator()
        self.debug_action = menu.addAction("Debug logging when playing")
        self.debug_action.setCheckable(True)
        self.debug_action.setChecked(bool(load_settings().get("debug")))
        self.debug_action.toggled.connect(self._set_debug)
        menu.addAction("Repair: set up engine and prefix again", self._setup_clicked)
        menu.addSeparator()
        menu.addAction("Sign out of the Microsoft Store", lambda: self._run(
            "Signing out of the Store …", store.logout, after=self.refresh))
        menu.addAction("Sign out of Xbox Live", lambda: self._run(
            "Signing out of Xbox Live …", auth.logout, after=self.refresh))
        menu.addSeparator()
        menu.addAction("Project page", lambda: webbrowser.open(
            "https://github.com/mdx0111/LegendsOnLinux"))
        menu.addAction("About", self._about)
        return menu

    def _open_path(self, path):
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _set_debug(self, enabled):
        settings = load_settings()
        settings["debug"] = enabled
        save_settings(settings)

    def _about(self):
        QMessageBox.about(self, "About LegendsOnLinux", (
            f"<b>{C.PRETTY} {C.VERSION}</b><br>Minecraft Legends (Windows edition) on Linux."
            "<br><br>Built on WineGDK, BedrockOnLinux, xodus-cli and umu-launcher. "
            "Not affiliated with Microsoft or Mojang; you need to own the game."))

    # ------------------------------------------------------------ state

    def refresh(self):
        directory = launch.game_dir()
        installed = store.installed(directory)
        version = game_version(directory) if installed else None
        self.subtitle.setText(f"{C.PRETTY} {C.VERSION}"
                              + (f"  ·  game {version}" if version else ""))
        # The header shows the game's own logo from the user's install; the
        # launcher's icon stands in until the game is there.
        logo = directory / "icons" / "MCSquare71x71Logo.scale-400.png"
        pixmap = QPixmap(str(logo)) if logo.is_file() else app_icon().pixmap(72, 72)
        if not pixmap.isNull():
            self.logo.setPixmap(pixmap.scaled(72, 72, Qt.KeepAspectRatio,
                                              Qt.SmoothTransformation))

        linked = store.signed_in()
        self.store_row.set_status("Linked" if linked else "Not linked", linked)
        self.store_row.button.setText("Sign out" if linked else "Sign in")
        xbox = auth.signed_in()
        tag = auth.gamertag() if xbox else None
        self.xbox_row.set_status(tag or ("Linked" if xbox else "Not linked"), xbox)
        self.xbox_row.button.setText("Sign out" if xbox else "Sign in")

        self.game_row.description.setText(str(directory))
        blocked = launch.sandbox_blocks(directory)
        self.game_row.set_status("Installed" if installed else
                                 ("Not visible to the Flatpak" if blocked else "Not installed"),
                                 installed)
        self.game_row.status.setToolTip(f"Run:  {blocked}" if blocked else "")
        self.game_row.button.setText("Update" if installed else "Install")
        self._update_buttons()

    def _busy(self):
        return self.task is not None

    def _update_buttons(self):
        busy = self._busy()
        playing = self.game is not None
        for button in (self.store_row.button, self.xbox_row.button, self.game_row.button):
            button.setEnabled(not busy and not playing)
        prefix_ready = saves.prefix_ready()
        self.saves_row.button.setEnabled(not busy and not playing and auth.signed_in() and prefix_ready)
        self.saves_row.button.setToolTip("" if prefix_ready else "Set up LegendsOnLinux before importing saves.")
        if playing:
            self.play_button.setText("STOP")
            self.play_button.setObjectName("stop")
            self.play_button.setEnabled(not busy)
        else:
            self.play_button.setText("PLAY")
            self.play_button.setObjectName("play")
            ready = (store.installed(launch.game_dir()) and store.signed_in()
                     and auth.signed_in())
            self.play_button.setEnabled(not busy and ready)
            self.play_button.setToolTip("" if ready else
                                        "Sign in to both services and install the game first.")
        self.play_button.style().unpolish(self.play_button)
        self.play_button.style().polish(self.play_button)

    # ------------------------------------------------------------ running work

    def _run(self, status, fn, *args, after=None, cancel=None, on_error=None, **kwargs):
        if self._busy():
            return
        self.status.setText(status)
        self.progress.setVisible(False)
        self.cancel_action = cancel
        self.cancel_button.setVisible(cancel is not None)
        self.task = Task(fn, *args, **kwargs)

        def finished_ok(result):
            if self._finish():
                return
            self.status.setText("Ready")
            if after:
                after(result) if _accepts_arg(after) else after()

        def finished_error(message):
            if self._finish():
                return
            self.status.setText("Failed — see the log for details")
            self._append_log("warn", message)
            if on_error:
                on_error()
            QMessageBox.warning(self, "LegendsOnLinux", message)
            self.refresh()

        self.task.succeeded.connect(finished_ok)
        self.task.failed.connect(finished_error)
        self.task.start()
        self._update_buttons()

    def _finish(self):
        if self.task:
            self.task.wait()
        self.task = None
        self.cancel_action = None
        self.cancel_button.setVisible(False)
        self.progress.setVisible(False)
        if self.code_dialog:
            self.code_dialog.accept()
            self.code_dialog = None
        self._update_buttons()
        if self._close_when_finished:
            self.close()
            QApplication.instance().quit()
        return self._close_when_finished

    def _cancel(self):
        if self.cancel_action:
            self.status.setText("Cancelling …")
            self.cancel_action()

    def _append_log(self, level, message):
        prefix_mark = {"ok": "✓", "warn": "!", "info": "·"}.get(level, "·")
        for line in message.splitlines() or [""]:
            self.log.appendPlainText(f"{prefix_mark} {line}")
        if level in ("ok", "warn") or not message.startswith("xodus:"):
            short = message.splitlines()[0] if message else ""
            if self._busy() and short:
                self.status.setText(short[:160])

    def _on_progress(self, label, done, total):
        self.progress.setVisible(True)
        if total:
            self.progress.setRange(0, 1000)
            self.progress.setValue(int(done * 1000 / total))
            self.progress.setFormat(f"{label}: {human(done)} / {human(total)}  (%p%)")
        else:
            self.progress.setRange(0, 0)

    def _toggle_log(self):
        visible = not self.log.isVisible()
        self.log.setVisible(visible)
        self.log_button.setText("Hide log" if visible else "Show log")

    # ------------------------------------------------------------ accounts

    def _import_xbox_clicked(self):
        if self._busy():
            return
        if launch.running():
            QMessageBox.warning(self, "Import Xbox saves", "Close Minecraft Legends first.")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Choose Xbox saves")
        dialog.resize(700, 330)
        layout = QVBoxLayout(dialog)
        message = QLabel("Connecting to Xbox cloud saves …")
        message.setWordWrap(True)
        layout.addWidget(message)
        progress_bar = QProgressBar()
        progress_bar.setRange(0, 0)
        layout.addWidget(progress_bar)

        tree = QTreeWidget()
        tree.setObjectName("xboxSaveList")
        tree.setAlternatingRowColors(True)
        tree.setRootIsDecorated(False)
        tree.setHeaderLabels(("Save", "Campaign ID", "Last saved (UTC)", "Containers"))
        header = tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        tree.hide()
        layout.addWidget(tree)
        loading_space = QWidget()
        layout.addWidget(loading_space, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        import_button = buttons.button(QDialogButtonBox.Ok)
        import_button.setText("Import selected")
        import_button.setEnabled(False)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        cancel = threading.Event()
        rows = []
        choices = []
        temporary = None
        dismissed = False

        def update_selection():
            import_button.setEnabled(any(row.checkState(0) == Qt.Checked for row in rows))

        tree.itemChanged.connect(update_selection)

        def loading_message(_level, line):
            if not dismissed and temporary is None:
                message.setText(line.splitlines()[0] if line else "")

        def loading_progress(label, done, total):
            if not dismissed and temporary is None and total:
                progress_bar.setRange(0, 1000)
                progress_bar.setValue(int(1000 * done / total))
                progress_bar.setFormat(f"{label}  ·  {human(done)} / {human(total)}  (%p%)")

        def ready(preview):
            nonlocal temporary
            if preview is None:
                if not dismissed:
                    dialog.reject()
                return
            downloaded, saves_found = preview
            if dismissed:
                downloaded.cleanup()
                return
            temporary = downloaded
            choices.extend(saves_found)
            for choice in choices:
                stamp = choice.modified[:19].replace("T", " ")
                row = QTreeWidgetItem(tree, (choice.name, choice.world_id or "", stamp,
                                             str(len(choice.containers))))
                row.setCheckState(0, Qt.Unchecked)
                tooltip = choice.name
                if choice.conflicts:
                    row.setFlags(row.flags() & ~Qt.ItemIsUserCheckable)
                    row.setText(0, f"{choice.name} (already on this PC)")
                    tooltip += "\nAlready on this PC"
                row.setToolTip(0, tooltip)
                rows.append(row)
            self.bridge.log.disconnect(loading_message)
            self.bridge.progress.disconnect(loading_progress)
            message.setText("Select campaigns to add. Saves already on this PC are unavailable "
                            "to select. Your previous saves will be backed up.")
            progress_bar.hide()
            loading_space.hide()
            tree.show()

        def reject_if_open():
            if not dismissed:
                dialog.reject()

        self.bridge.log.connect(loading_message, Qt.QueuedConnection)
        self.bridge.progress.connect(loading_progress, Qt.QueuedConnection)
        self._run("Downloading Xbox saves …", saves.prepare_xbox_import,
                  cancel, after=ready, cancel=cancel.set, on_error=reject_if_open)
        accepted = dialog.exec() == QDialog.Accepted
        dismissed = True
        if temporary is None:
            cancel.set()
            self.bridge.log.disconnect(loading_message)
            self.bridge.progress.disconnect(loading_progress)
        if not accepted or temporary is None:
            if temporary is not None:
                temporary.cleanup()
            dialog.deleteLater()
            return

        selected = [choice for choice, row in zip(choices, rows) if row.checkState(0) == Qt.Checked]
        dialog.deleteLater()

        def imported(result):
            count, backup = result
            message = f"Imported {count} Xbox save containers. Open Campaign to play."
            if backup is not None:
                message += f"\n\nPrevious saves backup:\n{backup}"
            self._append_log("ok", message)
            QMessageBox.information(self, "Xbox saves imported", message)

        self._run("Importing Xbox saves …", saves.import_xbox_selection, temporary, selected,
                  after=imported)

    def _store_clicked(self):
        if store.signed_in():
            if QMessageBox.question(self, "Sign out", "Sign out of the Microsoft Store? "
                                    "You need to sign in again to play.") == QMessageBox.Yes:
                self._run("Signing out of the Store …", store.logout, after=self.refresh)
            return
        self._run("Finish the sign-in in the Microsoft window that opened …",
                  store.login, after=self.refresh, cancel=store.cancel)

    def _xbox_clicked(self):
        if auth.signed_in():
            if QMessageBox.question(self, "Sign out",
                                    "Sign out of Xbox Live?") == QMessageBox.Yes:
                self._run("Signing out of Xbox Live …", auth.logout, after=self.refresh)
            return
        self.xbox_cancel = threading.Event()

        def sign_in(cancel):
            auth.login(on_code=self.bridge.device_code.emit, cancel=cancel)
            auth.preauth(force=True)

        self._run("Waiting for the Xbox Live sign-in …", sign_in, self.xbox_cancel,
                  after=self.refresh, cancel=self.xbox_cancel.set)

    def _show_device_code(self, url, code):
        self.code_dialog = DeviceCodeDialog(self, url, code, self.xbox_cancel.set)
        self.code_dialog.show()

    # ------------------------------------------------------------ game

    def _install_clicked(self):
        if not store.signed_in():
            QMessageBox.information(self, "Sign in first",
                                    "Sign in to the Microsoft Store to download the game.")
            return
        directory = launch.game_dir()
        free = shutil.disk_usage(_existing_parent(directory)).free
        if not store.installed(directory) and free < 14 << 30:
            QMessageBox.warning(self, "Not enough space",
                                f"The game needs about 13 GB; {human(free)} is free in "
                                f"{_existing_parent(directory)}.")
            return
        self._run("Preparing the download …", store.install, directory,
                  after=self.refresh, cancel=store.cancel)

    def _change_folder(self):
        # In the Flatpak, the desktop's dialog answers through the document
        # portal with /run/user/.../doc paths that Wine and the Steam Runtime
        # container cannot use; Qt's own dialog returns the real path.
        options = QFileDialog.ShowDirsOnly
        if C.FLATPAK:
            options |= QFileDialog.DontUseNativeDialog
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose the game folder (an existing download, or where to install)",
            str(launch.game_dir().parent), options)
        if not chosen:
            return
        directory = Path(chosen)
        settings = load_settings()
        settings["game_dir"] = str(directory)
        save_settings(settings)
        if store.installed(directory):
            util.ok(f"Using the game in {directory}")
        else:
            util.info(f"The game will be installed in {directory}")
        self.refresh()

    def _setup_clicked(self):
        self._run("Setting up the engine and Wine prefix …", setup, after=self.refresh)

    # ------------------------------------------------------------ play

    def _play_clicked(self):
        if self.game is not None:
            self._run("Stopping the game …", launch.stop, self.game, after=self._game_ended)
            return
        debug = bool(load_settings().get("debug"))

        def started(proc):
            self.game = proc
            self.status.setText("Minecraft Legends is running")
            self.poll.start()
            self._update_buttons()

        self._run("Starting Minecraft Legends …", start_game, debug, after=started)

    def _poll_game(self):
        if self.game is None:
            return
        if self.game.poll() is not None and not launch.running():
            self._game_ended()

    def _game_ended(self, *_):
        self.poll.stop()
        code = self.game.returncode if self.game else None
        self.game = None
        self.status.setText("The game has closed" + (f" (exit code {code})" if code else ""))
        self.refresh()

    def closeEvent(self, event):
        if self.game is not None:
            if QMessageBox.question(self, "Quit", "The game is still running. Close the "
                                    "launcher anyway? (The game keeps running.)") != QMessageBox.Yes:
                event.ignore()
                return
        if self.task is not None and self.task.isRunning():
            if self.cancel_action:
                self.cancel_action()
            elif QMessageBox.question(
                self, "Close launcher",
                "Finish the current operation in the background and close the launcher when it completes?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes:
                event.ignore()
                return
            self._close_when_finished = True
            self.hide()
            event.ignore()
            return
        util.set_log_sink(None)
        util.set_progress_sink(None)
        super().closeEvent(event)


# ---------------------------------------------------------------- core glue

def setup():
    """Download what is missing and create the Wine prefix.

    If the published engine patch cannot be downloaded and no local build
    exists, build one when the tools for it are there.
    """
    try:
        deps.ensure_all()
    except LolError:
        if deps.pinned_xgameruntime().is_file() or deps.local_xgameruntime():
            raise
        build_xgameruntime()
        deps.ensure_all()
    prefix.ensure_prefix()
    util.ok("Engine and Wine prefix are ready")


def start_game(debug):
    if not deps.xgameruntime_installed() or not (C.PFX / ".lol-ready").is_file():
        setup()
    return launch.start(debug=debug)


def build_xgameruntime():
    script = deps.PROJECT / "scripts" / "build-xgameruntime.sh"
    missing = [t for t in ("git", "gcc", "make", "flex", "bison", "x86_64-w64-mingw32-gcc")
               if shutil.which(t) is None]
    if missing or not script.is_file():
        raise LolError("The engine patch has to be built once, which needs: "
                       + ", ".join(missing or ["the project's scripts/ folder"])
                       + ".\nOn Fedora: sudo dnf install git gcc make flex bison mingw64-gcc")
    util.info("Building the Legends engine patch (about a minute) …")
    proc = subprocess.Popen([str(script)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace")
    for line in proc.stdout:
        util.info(line.rstrip())
    if proc.wait() != 0:
        raise LolError("Building the engine patch failed; see the log.")


def app_icon():
    icon = QIcon()
    for size in (16, 32, 48, 64, 128, 256, 512):
        path = C.ASSETS / "icons" / "hicolor" / f"{size}x{size}" / "apps" / f"{C.APP_ID}.png"
        if path.is_file():
            icon.addFile(str(path))
    return icon if not icon.isNull() else QIcon.fromTheme(C.APP_ID)


def game_version(directory: Path):
    try:
        text = (directory / "appxmanifest.xml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r'<Identity[^>]*\bVersion="([\d.]+)"', text)
    return match.group(1).rsplit(".", 1)[0] if match else None


def human(size):
    size = float(size or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024


def _existing_parent(path: Path):
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def _accepts_arg(fn):
    import inspect
    try:
        return len(inspect.signature(fn).parameters) > 0
    except (TypeError, ValueError):
        return False


def main():
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName(C.PRETTY)
    # Wayland compositors match the window to its .desktop file (and icon) by this.
    app.setDesktopFileName(C.APP_ID)
    icon = app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    app.setStyleSheet(STYLE)
    window = MainWindow()
    window.show()
    return app.exec()
