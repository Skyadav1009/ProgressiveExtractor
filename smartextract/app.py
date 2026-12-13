"""Native Qt interface. Disk work runs on a worker thread."""

import sys
from pathlib import Path
from threading import Thread

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, QSettings, Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton, QTabWidget,
    QTableView, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .archive import Interrupted
from .engine import Control, analyze, delete_consumed, list_jobs, new_job, run
from .formatting import byte_size, duration


class Signals(QObject):
    progress = Signal(object)
    job = Signal(object)
    finished = Signal(str, object)


class PlanTable(QAbstractTableModel):
    headers = ("Entry", "Output allocation", "Estimated reclaim", "Free before entry")

    def __init__(self, steps=(), parent=None):
        super().__init__(parent)
        self.steps = steps

    def update(self, steps):
        self.beginResetModel()
        self.steps = steps
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.steps)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section] if orientation == Qt.Orientation.Horizontal else str(section + 1)
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        step = self.steps[index.row()]
        return (step.name, byte_size(step.output_bytes), byte_size(step.reclaim_bytes),
                byte_size(step.free_before))[index.column()]


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.settings = QSettings("FlowDrop", "SmartExtract")
        self.setWindowTitle("FlowDrop SmartExtract")
        self.resize(950, 740)
        self.setMinimumSize(640, 580)
        self.setAcceptDrops(True)
        self.plan = None
        self.control = None
        self.busy = False
        self.closing = False
        self.current_job = None
        self.jobs = []
        self.on_success = None
        self.signals = Signals(self)
        self.signals.progress.connect(self.show_progress)
        self.signals.job.connect(self.set_job)
        self.signals.finished.connect(self.finished)

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(22, 16, 22, 16)
        layout.setSpacing(12)
        heading = QHBoxLayout()
        title = QLabel("FlowDrop SmartExtract")
        title.setObjectName("title")
        heading.addWidget(title, 1)
        self.theme = QPushButton()
        self.theme.clicked.connect(self.toggle_theme)
        heading.addWidget(self.theme)
        layout.addLayout(heading)
        self.tabs = QTabWidget()
        self.tabs.addTab(self.extraction_tab(), "Extract")
        self.tabs.addTab(self.recovery_tab(), "Recovery")
        self.tabs.currentChanged.connect(lambda _: self.refresh_jobs())
        layout.addWidget(self.tabs, 1)
        self.status = QLabel("Select a ZIP or RAR archive, or drop it here to estimate storage requirements.")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.status)
        self.setCentralWidget(central)
        self.apply_theme(self.settings.value("theme", "dark"))
        self.sync_controls()

    def extraction_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        form = QFormLayout()
        self.archive = QLineEdit()
        self.destination = QLineEdit()
        self.archive.setPlaceholderText("Path to a local ZIP or RAR archive")
        self.destination.setPlaceholderText("Path to an existing output folder")
        self.archive.textChanged.connect(self.archive_changed)
        self.destination.textChanged.connect(self.invalidate)
        self.archive_browse = QPushButton("Browse…")
        self.destination_browse = QPushButton("Browse…")
        self.archive_browse.clicked.connect(self.choose_archive)
        self.destination_browse.clicked.connect(self.choose_destination)
        for label, path, button in (("Archive", self.archive, self.archive_browse),
                                    ("Output folder", self.destination, self.destination_browse)):
            row = QHBoxLayout()
            row.addWidget(path, 1)
            row.addWidget(button)
            form.addRow(label, row)
        layout.addLayout(form)
        self.progressive = QCheckBox("Progressive extraction (ZIP only, permanently consumes verified entries)")
        self.progressive.toggled.connect(self.invalidate)
        layout.addWidget(self.progressive)

        summary = QGroupBox("Dry-run storage estimate")
        summary_layout = QFormLayout(summary)
        self.stats = {}
        for label in ("Archive", "Contents", "Free disk space", "Traditional peak", "Planned peak", "Estimated savings"):
            value = QLabel("—")
            self.stats[label] = value
            summary_layout.addRow(label, value)
        layout.addWidget(summary)

        self.plan_table = QTableView()
        self.plan_model = PlanTable(parent=self.plan_table)
        self.plan_table.setModel(self.plan_model)
        self.plan_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = self.plan_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.plan_table, 1)
        buttons = QHBoxLayout()
        self.inspect_button = QPushButton("Inspect archive")
        self.start_button = QPushButton("Start extraction")
        self.start_button.setObjectName("primary")
        self.pause_button = QPushButton("Pause")
        self.stop_button = QPushButton("Cancel")
        for button in (self.inspect_button, self.start_button, self.pause_button, self.stop_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        self.inspect_button.clicked.connect(self.inspect)
        self.start_button.clicked.connect(self.start)
        self.pause_button.clicked.connect(self.pause)
        self.stop_button.clicked.connect(self.cancel)
        layout.addLayout(buttons)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.details = QLabel("Verified files and actual reclaimed space will appear here.")
        self.details.setWordWrap(True)
        layout.addWidget(self.bar)
        layout.addWidget(self.details)
        return tab

    def recovery_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.recovery = QTableWidget(0, 4)
        self.recovery.setHorizontalHeaderLabels(("Archive", "Output folder", "Mode", "Status"))
        self.recovery.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.recovery.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.recovery.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.recovery.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.recovery.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.recovery.itemSelectionChanged.connect(self.sync_controls)
        layout.addWidget(self.recovery, 1)
        buttons = QHBoxLayout()
        self.resume_button = QPushButton("Resume selected job")
        self.delete_button = QPushButton("Delete consumed ZIP…")
        self.refresh_button = QPushButton("Refresh jobs")
        self.resume_button.clicked.connect(self.resume_selected)
        self.delete_button.clicked.connect(self.delete_selected)
        self.refresh_button.clicked.connect(self.refresh_jobs)
        for button in (self.resume_button, self.delete_button, self.refresh_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        return tab

    def choose_archive(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose archive", self.archive.text(), "Archives (*.zip *.zip64 *.rar)")
        if path:
            self.archive.setText(path)

    def choose_destination(self):
        path = QFileDialog.getExistingDirectory(self, "Choose output folder", self.destination.text())
        if path:
            self.destination.setText(path)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if (not self.busy and len(urls) == 1 and urls[0].isLocalFile()
                and Path(urls[0].toLocalFile()).suffix.lower() in (".zip", ".zip64", ".rar")):
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if not self.busy and len(urls) == 1 and urls[0].isLocalFile():
            self.tabs.setCurrentIndex(0)
            self.archive.setText(urls[0].toLocalFile())
            event.acceptProposedAction()

    def invalidate(self):
        self.plan = None
        if not hasattr(self, "plan_table"):
            return
        self.plan_model.update(())
        for value in self.stats.values():
            value.setText("—")
        self.sync_controls()

    def is_rar_path(self):
        return Path(self.archive.text().strip()).suffix.lower() == ".rar"

    def archive_changed(self):
        if self.is_rar_path():
            self.progressive.setChecked(False)
        self.invalidate()

    def sync_controls(self):
        for widget in (self.archive, self.destination, self.archive_browse, self.destination_browse):
            widget.setEnabled(not self.busy)
        self.progressive.setEnabled(not self.busy and not self.is_rar_path())
        self.progressive.setToolTip("RAR archives use safe extraction." if self.is_rar_path() else "ZIP archives only.")
        self.inspect_button.setEnabled(not self.busy and bool(self.archive.text().strip() and self.destination.text().strip()))
        self.start_button.setEnabled(not self.busy and bool(self.plan and self.plan.fits))
        self.pause_button.setEnabled(self.busy and self.control is not None)
        self.stop_button.setEnabled(self.busy and self.control is not None)
        self.refresh_button.setEnabled(not self.busy)
        _, selected = self.selected_job()
        self.resume_button.setEnabled(not self.busy and bool(selected) and selected.get("status") not in
                                      ("complete", "deleted", "delete_pending"))
        self.delete_button.setEnabled(not self.busy and bool(selected.get("progressive")) and
                                      selected.get("status") in ("complete", "delete_pending"))

    def selected_job(self):
        row = self.recovery.currentRow()
        return self.jobs[row] if 0 <= row < len(self.jobs) else (None, {})

    def refresh_jobs(self):
        if self.busy:
            return
        self.jobs = sorted(list_jobs(), key=lambda pair: pair[1].get("created", 0), reverse=True)
        self.recovery.blockSignals(True)
        self.recovery.setRowCount(len(self.jobs))
        for row, (_, job) in enumerate(self.jobs):
            mode = "Progressive" if job.get("progressive") else "Safe"
            status = job.get("status", "unknown")
            status = "Interrupted" if status == "running" else status.replace("_", " ").capitalize()
            for column, value in enumerate((job.get("archive", ""), job.get("destination", ""), mode, status)):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.recovery.setItem(row, column, item)
        self.recovery.blockSignals(False)
        self.sync_controls()

    def perform(self, action, callback, message, control=None):
        self.busy, self.control, self.on_success = True, control, callback
        self.status.setText(message)
        self.pause_button.setText("Pause")
        self.sync_controls()

        def work():
            try:
                result = action()
            except Interrupted as error:
                self.signals.finished.emit("stopped", str(error))
            except Exception as error:
                self.signals.finished.emit("error", str(error))
            else:
                self.signals.finished.emit("success", result)

        Thread(target=work, name="smart-extract-worker").start()

    def finished(self, outcome, value):
        self.busy, self.control = False, None
        if outcome == "success":
            self.on_success(value)
        else:
            self.status.setText(value)
            if outcome == "error" and not self.closing:
                dialog = QMessageBox(QMessageBox.Icon.Critical, "SmartExtract", "", parent=self)
                dialog.setTextFormat(Qt.TextFormat.PlainText)
                dialog.setText(value)
                dialog.exec()
        self.on_success = None
        self.refresh_jobs()
        if self.closing:
            self.close()

    def inspect(self):
        source, destination, progressive = self.archive.text(), self.destination.text(), self.progressive.isChecked()
        self.perform(lambda: analyze(source, destination, progressive=progressive), self.show_plan, "Inspecting archive metadata…")

    def show_plan(self, plan):
        self.plan = plan
        self.plan_model.update(plan.steps)
        values = (
            f"{byte_size(plan.archive_allocated_bytes)} allocated · {byte_size(plan.archive_bytes)} logical",
            f"{plan.file_count:,} files · {byte_size(plan.compressed_bytes)} compressed · {byte_size(plan.extracted_bytes)} extracted",
            byte_size(plan.free_bytes), byte_size(plan.traditional_peak), byte_size(plan.peak),
            f"{byte_size(plan.traditional_required_bytes - plan.required_bytes)} at peak · "
            f"{byte_size(plan.estimated_reclaimed_bytes)} reclaimable",
        )
        for label, value in zip(self.stats.values(), values):
            label.setText(value)
        self.status.setText(f"Estimated additional space needed: {byte_size(plan.required_bytes)}. "
                            + ("This plan fits." if plan.fits else "This plan exceeds current free space."))

    def confirm_progressive(self, path):
        return QMessageBox.warning(self, "Consume the source ZIP?",
            "SmartExtract will permanently zero compressed data after each output is verified.\n\n"
            f"Source archive:\n{path}\n\nKeep the extracted outputs and recovery journal if work is interrupted.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def start(self):
        source, destination, progressive = self.archive.text(), self.destination.text(), self.progressive.isChecked()
        reviewed_metadata = self.plan.metadata_sha256
        if progressive and not self.confirm_progressive(source):
            return
        control = Control()
        self.bar.setValue(0)

        def extract():
            path, _ = new_job(source, destination, progressive=progressive, confirmed=progressive,
                              reviewed_metadata=reviewed_metadata)
            self.signals.job.emit(path)
            return run(path, control=control, progress=self.signals.progress.emit, confirmed=progressive)

        self.perform(extract, self.completed, "Opening extraction job…", control)

    def resume_selected(self):
        path, job = self.selected_job()
        progressive = job.get("progressive", False)
        if not path or (progressive and not self.confirm_progressive(job["archive"])):
            return
        self.tabs.setCurrentIndex(0)
        control = Control()
        self.set_job(path)
        self.perform(lambda: run(path, control=control, progress=self.signals.progress.emit, confirmed=progressive),
                     self.completed, "Checking recovery journal…", control)

    def delete_selected(self):
        path, job = self.selected_job()
        if not path or QMessageBox.warning(self, "Delete the consumed ZIP?",
                f"Permanently delete this archive after checking the saved files?\n\n{job['archive']}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.perform(lambda: delete_consumed(path, confirmed=True),
                     lambda _: self.status.setText("Consumed archive removed."), "Verifying saved files before removal…")

    def set_job(self, path):
        self.current_job = path

    def show_progress(self, state):
        ratio = (state.written / state.expected) if state.expected else (state.completed / max(1, state.total))
        if state.state == "Complete":
            ratio = 1
        self.bar.setValue(int(min(1, ratio) * 1000))
        self.bar.setFormat(f"{ratio:.1%}")
        eta = (state.expected - state.written) / state.speed if state.speed > 0 else None
        self.details.setText(f"{state.completed:,}/{state.total:,} entries verified   ·   Reclaimed {byte_size(state.reclaimed)}"
                             f"   ·   {byte_size(state.speed)}/s   ·   ETA {duration(eta)}")
        self.status.setText(f"{state.state}  {state.name}".strip())

    def completed(self, _):
        self.invalidate()
        self.status.setText(f"Extraction complete. Job saved in Recovery.\n{self.current_job}")

    def pause(self):
        if self.control:
            paused = not self.control.paused
            self.control.pause(paused)
            self.pause_button.setText("Continue" if paused else "Pause")
            self.status.setText("Paused at the next safe boundary." if paused else "Continuing…")

    def cancel(self):
        if self.control:
            self.control.cancel()
            self.status.setText("Stopping at the next safe boundary…")

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
            if self.control and QMessageBox.question(self, "Stop and close?", "The job can be resumed from Recovery.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
                self.closing = True
                self.cancel()
        else:
            event.accept()

    def toggle_theme(self):
        self.apply_theme("light" if self.settings.value("theme", "dark") == "dark" else "dark")

    def apply_theme(self, theme):
        dark = theme == "dark"
        palette = QPalette()
        for role, color in {
            QPalette.ColorRole.Window: "#111622" if dark else "#f4f6fa",
            QPalette.ColorRole.Base: "#182030" if dark else "#ffffff",
            QPalette.ColorRole.AlternateBase: "#1d2638" if dark else "#eef1f8",
            QPalette.ColorRole.Button: "#232c41" if dark else "#e6ebf5",
            QPalette.ColorRole.WindowText: "#edf1fa" if dark else "#172033",
            QPalette.ColorRole.Text: "#edf1fa" if dark else "#172033",
            QPalette.ColorRole.ButtonText: "#edf1fa" if dark else "#172033",
            QPalette.ColorRole.Highlight: "#6752d6",
            QPalette.ColorRole.HighlightedText: "#ffffff",
        }.items():
            palette.setColor(role, QColor(color))
        QApplication.instance().setPalette(palette)
        self.setStyleSheet("QLabel#title { font-size: 24px; font-weight: 700; } "
                           "QPushButton { padding: 6px 11px; } QLineEdit { padding: 5px; } "
                           "QPushButton#primary:enabled { background: #6752d6; color: white; } "
                           "QGroupBox { font-weight: 600; }")
        self.theme.setText("Light theme" if dark else "Dark theme")
        self.settings.setValue("theme", theme)


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setApplicationName("FlowDrop SmartExtract")
    window = Window()
    window.show()
    return app.exec()
