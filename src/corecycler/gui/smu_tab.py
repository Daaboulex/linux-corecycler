"""Curve-Tuner tab: reads and writes each core's Curve Optimizer value and the Curve Shaper through ryzen_smu."""

from __future__ import annotations

from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QHideEvent, QShowEvent
from PySide6.QtWidgets import (
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from corecycler.config.paths import user_home
from corecycler.gui.style import SHEET, wear
from corecycler.gui.widgets import copyable, data_table
from corecycler.gui.widgets.value_field import ValueField
from corecycler.smu.commands import CPUGeneration, SMUCommandSet, detect_generation, get_commands
from corecycler.smu.cpus import known_text
from corecycler.smu.driver import SHAPER_BAND_NAMES, SHAPER_MARGINS, RyzenSMU, core_map_blocked
from corecycler.smu.writer_lock import WriterBusy, co_writer
from corecycler.tuner.live_hw import shaper_read
from corecycler.tuner.wording import shaper_words

if TYPE_CHECKING:
    from corecycler.engine.topology import CPUTopology


READ_EVERY_MS = 5000  # equivalent-mutant: a period chosen for the eye, no check can tell 5 s from 5.001 s
SET_CHANGED = "Set changed"
WRITE_SHAPER = "Write Shaper"
SET_CHANGED_TELLS = "Writes each core whose Value to set differs from Now on the CPU"
CHANGED = "QSpinBox:enabled { color: $COLOR_ACTIVE; font-weight: bold; }"
SHAPER_POINTS = ("-5 C", "50 C", "90 C")
NO_SHAPER = ((0, 0, 0),) * len(SHAPER_BAND_NAMES)
UNREADABLE = "unreadable"


def generation_text(generation: CPUGeneration) -> str:
    family, *rest = generation.name.split("_")
    named = family.replace("ZEN", "Zen ") if family.startswith("ZEN") else family.capitalize()
    return " ".join([named, *(word.capitalize() for word in rest)])


class SMUTab(QWidget):
    def __init__(self, topology: CPUTopology | None = None) -> None:
        super().__init__()
        self._topology = topology
        self._smu: RyzenSMU | None = None
        self._smu_reader: RyzenSMU | None = None
        self._commands: SMUCommandSet | None = None
        self._tuner_active = False
        self._remembered: list[int] = []
        self._reader = QTimer(self)
        self._reader.timeout.connect(self._read_now)
        self._setup_ui()

        if topology:
            self.set_topology(topology)

    @property
    def smu(self) -> RyzenSMU | None:
        return self._smu

    @property
    def smu_reader(self) -> RyzenSMU | None:
        return self._smu_reader

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._read_now()
        self._reader.start(READ_EVERY_MS)

    def hideEvent(self, event: QHideEvent) -> None:
        self._reader.stop()
        super().hideEvent(event)

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)

        self._profile_banner = QLabel("")
        wear(
            self._profile_banner,
            "background: $BG_SELECTED; color: $COLOR_ON_SELECTED; "
            "padding: 8px; border-radius: 4px; font: 11px monospace;",
        )
        self._profile_banner.setWordWrap(True)
        self._profile_banner.setVisible(False)
        layout.addWidget(self._profile_banner)

        status_group = QGroupBox("Driver")
        status_layout = QHBoxLayout(status_group)

        self._status_label = copyable("Looking for the ryzen_smu driver")
        self._status_label.setFont(QFont("monospace", 10))
        status_layout.addWidget(self._status_label)

        self._gen_label = QLabel("")
        self._gen_label.setFont(QFont("monospace", 9))
        status_layout.addWidget(self._gen_label)

        self._range_label = QLabel("")
        self._range_label.setFont(QFont("monospace", 9))
        status_layout.addWidget(self._range_label)

        layout.addWidget(status_group)

        co_group = QGroupBox("Curve Optimizer per core")
        co_layout = QVBoxLayout(co_group)

        self._table = data_table("Curve Optimizer per core", ["Core", "CCD", "Now on the CPU", "Value to set"])
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.sectionResized.connect(self._fit_the_table_to_its_columns)
        self._table.setAlternatingRowColors(True)
        self._table.verticalHeader().setVisible(False)
        co_layout.addWidget(self._table)

        bulk_layout = QHBoxLayout()

        self._fill_btn = QPushButton("Fill from CPU")
        self._fill_btn.setToolTip("Puts the values now on the CPU into Value to set and the Curve Shaper grid")
        self._fill_btn.clicked.connect(self._fill_from_cpu)
        bulk_layout.addWidget(self._fill_btn)

        self._set_changed_btn = QPushButton(SET_CHANGED)
        self._set_changed_btn.clicked.connect(self._apply_changed)
        bulk_layout.addWidget(self._set_changed_btn)

        self._reset_btn = QPushButton("Set all to 0")
        self._reset_btn.clicked.connect(self._reset_all_co)
        bulk_layout.addWidget(self._reset_btn)
        bulk_layout.addStretch()

        co_layout.addLayout(bulk_layout)

        safety_layout = QHBoxLayout()

        self._backup_btn = QPushButton("Remember current values")
        self._backup_btn.setToolTip("Keeps every core's value now on the CPU, until the app closes")
        self._backup_btn.clicked.connect(self._backup_co)
        safety_layout.addWidget(self._backup_btn)

        self._restore_btn = QPushButton("Put remembered values back")
        self._restore_btn.setToolTip("Writes the values kept by Remember current values")
        self._restore_btn.clicked.connect(self._restore_co)
        self._restore_btn.setEnabled(False)
        safety_layout.addWidget(self._restore_btn)
        safety_layout.addStretch()

        co_layout.addLayout(safety_layout)

        profile_layout = QHBoxLayout()

        save_co_btn = QPushButton("Save values to file")
        save_co_btn.setToolTip("Saves the Value to set column to a JSON file")
        save_co_btn.clicked.connect(self._save_co_profile)
        profile_layout.addWidget(save_co_btn)

        load_co_btn = QPushButton("Load values from file")
        load_co_btn.setToolTip("Fills the Value to set column from a JSON file; nothing is written")
        load_co_btn.clicked.connect(self._load_co_profile)
        profile_layout.addWidget(load_co_btn)
        profile_layout.addStretch()

        co_layout.addLayout(profile_layout)

        warn = QLabel("Values set here last until the next reboot; the BIOS keeps its own.")
        warn.setWordWrap(True)
        wear(warn, "color: $COLOR_ORANGE; padding: 8px;")
        co_layout.addWidget(warn)

        layout.addWidget(co_group, 1)  # equivalent-mutant(change constant): the only stretching item, any factor fills

        self._shaper_group = QGroupBox("Curve Shaper")
        shaper_layout = QHBoxLayout(self._shaper_group)
        grid = QGridLayout()
        for column, point in enumerate(SHAPER_POINTS, start=1):
            grid.addWidget(QLabel(point), 0, column, Qt.AlignmentFlag.AlignCenter)
        low, high = SHAPER_MARGINS
        self._shaper_spins: list[list[ValueField]] = []
        for row, band in enumerate(SHAPER_BAND_NAMES, start=1):  # equivalent-mutant: an empty grid row takes no height
            grid.addWidget(QLabel(band), row, 0)
            spins = []
            for column, point in enumerate(SHAPER_POINTS, start=1):
                spin = ValueField(f"Curve Shaper {band} at {point}", low, high)
                spin.changed.connect(self._mark_changed)
                grid.addWidget(spin, row, column)
                spins.append(spin)
            self._shaper_spins.append(spins)
        shaper_layout.addLayout(grid)
        side = QVBoxLayout()
        shaper_layout.addLayout(side, 1)  # equivalent-mutant(change constant): it alone stretches, any factor fills
        self._shaper_label = QLabel("Not read yet")
        self._shaper_label.setWordWrap(True)
        self._shaper_label.setToolTip(
            "Each band's margins at -5 C, 50 C and 90 C as the CPU runs them now; "
            "a Shaper written here differs from the BIOS until the next reboot"
        )
        side.addWidget(self._shaper_label)
        shaper_buttons = QHBoxLayout()
        self._shaper_write_btn = QPushButton(WRITE_SHAPER)  # equivalent-mutant(revert hunk): it is the same text
        self._shaper_write_btn.clicked.connect(self._write_shaper)
        shaper_buttons.addWidget(self._shaper_write_btn)
        self._shaper_zero_btn = QPushButton("Shaper to 0")
        self._shaper_zero_btn.clicked.connect(self._zero_shaper)
        shaper_buttons.addWidget(self._shaper_zero_btn)
        shaper_buttons.addStretch()
        side.addLayout(shaper_buttons)
        side.addStretch()
        layout.addWidget(self._shaper_group)

        self._spinboxes: dict[int, ValueField] = {}
        self._now: dict[int, int | None] = {}
        self._shaper_now: tuple[tuple[int, int, int], ...] | None = None
        self._unwritten: set[str] = set()
        self._proven_shaper: tuple[tuple[int, int, int], ...] | None = None
        self._filled: tuple[str, str, str] | None = None

    def set_topology(self, topology: CPUTopology) -> None:
        self._topology = topology

        gen = detect_generation(topology.family, topology.model, topology.model_name)
        self._commands = get_commands(gen)
        self._gen_label.setToolTip("" if self._commands is None else known_text(gen))

        smu_available = self._commands is not None and RyzenSMU.is_available()
        has_co = self._commands is not None and self._commands.has_co

        if smu_available and has_co:
            self._smu = RyzenSMU(self._commands, writes=True)
            self._smu.set_topology(topology)
            map_err = core_map_blocked(self._smu)
            if map_err is not None:
                self._status_label.setText("ryzen_smu driver connected, per-core values unavailable")
                wear(self._status_label, "color: $COLOR_ORANGE;")
                self._status_label.setToolTip(map_err)
                self._gen_label.setText(f"CPU generation {generation_text(gen)}")
                self._range_label.setText(f"Writes are off: {map_err}")
                self._range_label.setWordWrap(True)
            else:
                self._status_label.setText("ryzen_smu driver connected")
                wear(self._status_label, "color: $COLOR_PASS;")
                self._gen_label.setText(f"CPU generation {generation_text(gen)}")
                co_min, co_max = self._commands.co_range
                self._range_label.setText(f"Allowed values {co_min} to {co_max}")
        elif smu_available and not has_co:
            self._smu = RyzenSMU(self._commands, writes=self._commands.set_curve_shaper_cmd is not None)
            self._smu.set_topology(topology)
            self._status_label.setText("ryzen_smu driver connected")
            wear(self._status_label, "color: $COLOR_ORANGE;")
            self._gen_label.setText(f"CPU generation {generation_text(gen)}")
            self._range_label.setText("This CPU generation has no Curve Optimizer")
        elif self._commands:
            self._status_label.setText("ryzen_smu driver not loaded")
            wear(self._status_label, "color: $COLOR_FAIL;")
            self._gen_label.setText(f"CPU generation {generation_text(gen)}")
        else:
            self._status_label.setText(f"This CPU generation is not supported ({generation_text(gen)})")
            wear(self._status_label, "color: $COLOR_ORANGE;")

        if self._smu is not None:
            self._smu_reader = RyzenSMU(self._commands)
            self._smu_reader.set_topology(topology)
        self._backup_btn.setEnabled(smu_available and has_co and core_map_blocked(self._smu) is None)
        self._populate_table()

    def _fit_the_table_to_its_columns(self, resized: int, _was: int, now: int) -> None:
        table = self._table
        others = sum(table.columnWidth(column) for column in range(table.columnCount()) if column != resized)
        table.setFixedWidth(others + now + 2 * table.frameWidth() + table.verticalScrollBar().sizeHint().width())

    def _populate_table(self) -> None:
        if not self._topology:
            return

        cores = sorted(self._topology.cores.values(), key=lambda c: c.core_id)
        self._table.setRowCount(len(cores))
        self._spinboxes.clear()
        self._now.clear()

        co_min = self._commands.co_range[0] if self._commands else -30
        co_max = self._commands.co_range[1] if self._commands else 30
        before: QWidget = self._table

        for row, core in enumerate(cores):
            self._table.setItem(row, 0, _item(str(core.core_id)))
            self._table.setItem(row, 1, _item(str(core.ccd) if core.ccd is not None else "-"))
            self._table.setItem(row, 2, _item("--"))

            spin = ValueField(f"Core {core.core_id} value to set", co_min, co_max)
            spin.changed.connect(self._mark_changed)
            self._spinboxes[core.core_id] = spin
            self._table.setCellWidget(row, 3, spin)
            QWidget.setTabOrder(before, spin)
            before = spin

        self._refresh_writes()
        if self._smu:
            self._fill_from_cpu()

    def _confirm_write(self, what: str, detail: str) -> bool:
        reply = QMessageBox.warning(
            self,
            f"Write {what}",
            f"{detail}\n\n"
            "They last until the next reboot and the BIOS settings do not change. "
            "A value that is too negative can crash the machine until it reboots.\n\n"
            "Write them?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _read_now(self) -> tuple[dict[int, int], tuple[tuple[int, int, int], ...] | None]:
        if not self._smu or not self._topology:
            return {}, None

        max_retries = 2
        offsets = {}
        rows = self._core_row_map() if core_map_blocked(self._smu) is None else {}
        for core_id, row in rows.items():
            val = self._smu.get_co_offset(core_id)
            if val is None:
                for _ in range(max_retries):
                    val = self._smu.get_co_offset(core_id)
                    if val is not None:
                        break
            text = str(val) if val is not None else UNREADABLE
            self._table.setItem(row, 2, _item(text))
            if val is not None:
                offsets[core_id] = val
            self._now[core_id] = val
            if val is not None and self._spinboxes[core_id].held() is None:
                self._spinboxes[core_id].hold(val)
        return offsets, self._read_shaper()

    def _mark_changed(self) -> None:
        """A value the CPU was not read to run stands out until it is. A value typed or loaded for an unreadable core
        counts, since Set changed sends it too and names it when the driver refuses it; a field that holds none is not
        sent and does not stand out, and without any read there is nothing to differ from."""
        for core_id, now in self._now.items():
            _stand_out(self._spinboxes[core_id], self._spinboxes[core_id].held() not in (None, now))
        for row, spins in enumerate(self._shaper_spins):
            for column, spin in enumerate(spins):
                now = None if self._shaper_now is None else self._shaper_now[row][column]
                _stand_out(spin, now is not None and spin.held() not in (None, now))

    def _fill_from_cpu(self) -> None:
        """Put what the CPU runs into the fields, 0 if unreadable. The CO fields stay when no core could be read."""
        offsets, bands = self._read_now()
        if offsets:
            self._nothing_unwritten()
            self._fill_co(offsets)
        if WRITE_SHAPER not in self._unwritten:
            self._fill_shaper(bands)

    def _fill_co(self, offsets: dict[int, int | None]) -> None:
        """The field of a core that gave no reading holds no value: it takes the first one the core reads, unless one
        was typed or loaded into it before."""
        for core_id, spin in self._spinboxes.items():
            spin.hold(offsets.get(core_id))

    def _read_shaper(self) -> tuple[tuple[int, int, int], ...] | None:
        bands, said = shaper_read(self._smu)
        self._shaper_label.setText(said)
        self._shaper_now = bands
        if bands is not None:
            for field, margin in zip(self._shaper_fields(), chain.from_iterable(bands), strict=True):
                if field.held() is None:
                    field.hold(margin)
        self._mark_changed()
        return bands

    def _fill_shaper(self, bands: tuple[tuple[int, int, int], ...] | None) -> None:
        fields = self._shaper_fields()
        margins = [None] * len(fields) if bands is None else chain.from_iterable(bands)
        for field, margin in zip(fields, margins, strict=True):  # equivalent-mutant: each margin has its field
            field.hold(margin)

    def _shaper_fields(self) -> list[ValueField]:
        return list(chain.from_iterable(self._shaper_spins))

    def _write_shaper(self) -> None:
        """A field that holds no value takes the Curve Shaper's reading of this moment."""
        if self._smu and not self._tuner_active:
            self._read_shaper()
            if any(field.held() is None for field in self._shaper_fields()):
                unread = "The Curve Shaper gave no reading, and a field nobody typed has no value to write."
                QMessageBox.warning(self, "Not written", unread)
                return
        self._shaper_write(tuple(tuple(spin.value() for spin in spins) for spins in self._shaper_spins), typed=True)

    def _zero_shaper(self) -> None:
        self._shaper_write(NO_SHAPER, typed=False)

    def _shaper_write(self, bands: tuple[tuple[int, int, int], ...], typed: bool) -> None:
        if not self._smu:
            QMessageBox.warning(self, "No driver", "The ryzen_smu driver is not available.")
            return
        if self._refused_while_tuning():
            return
        if not self._confirm_write(
            "the Curve Shaper", f"The Curve Shaper becomes: {shaper_words(SHAPER_BAND_NAMES, bands)}."
        ):
            return
        self._write(lambda: self._set_shaper(bands, typed))

    def _set_shaper(self, bands: tuple[tuple[int, int, int], ...], typed: bool) -> None:
        """Write a typed table, which the driver reads the Curve Shaper before, or send every band back to 0, and
        read it back. A typed one that was refused stays in its fields."""
        problem = self._smu.set_curve_shaper(bands) if typed else self._smu.put_back_curve_shaper(bands)
        now = self._read_shaper()
        if problem is not None:
            QMessageBox.warning(self, "Write failed", f"The Curve Shaper was not set: {problem}.")
        if problem is None or not typed:
            self._fill_shaper(self._proven_shaper or now or bands)
        self._ask_for_proven_shaper()

    def _refresh_writes(self) -> None:
        can_write = (
            not self._tuner_active
            and self._smu is not None
            and self._commands is not None
            and self._commands.has_co
            and core_map_blocked(self._smu) is None
        )
        self._set_changed_btn.setEnabled(can_write)
        self._reset_btn.setEnabled(can_write)
        self._restore_btn.setEnabled(can_write and self._smu.has_backup())
        for spin in self._spinboxes.values():
            spin.setEnabled(not self._tuner_active)
        self._set_changed_btn.setToolTip("Off while the Auto-Tuner runs" if self._tuner_active else SET_CHANGED_TELLS)
        can_shape = (
            not self._tuner_active
            and self._smu is not None
            and self._commands is not None
            and self._commands.set_curve_shaper_cmd is not None
        )
        if self._filled is not None:
            self._tell_filled(*self._filled)
        self._shaper_write_btn.setEnabled(can_shape)
        self._shaper_zero_btn.setEnabled(can_shape)
        for spins in self._shaper_spins:
            for spin in spins:
                spin.setEnabled(can_shape)

    def _refused_while_tuning(self) -> bool:
        if self._tuner_active:
            QMessageBox.warning(
                self, "Tuner running", "The Auto-Tuner is writing these values now. Writes wait until it stops."
            )
        return self._tuner_active

    def _write(self, action) -> None:
        try:
            with co_writer():
                action()
        except WriterBusy as busy:
            QMessageBox.warning(self, "Tuner running", f"{busy}: writes wait until the Auto-Tuner stops.")

    def _apply_changed(self) -> None:
        if not self._smu:
            QMessageBox.warning(self, "No driver", "The ryzen_smu driver is not available.")
            return
        if self._refused_while_tuning():
            return

        now, _bands = self._read_now()
        changed = {
            core_id: spin.value()
            for core_id, spin in sorted(self._spinboxes.items())
            if spin.held() not in (None, now.get(core_id))
        }
        if not changed:
            self._written(SET_CHANGED)
            unread = any(spin.held() is None for spin in self._spinboxes.values())
            which = "Every core that reads" if unread else "Every core"
            QMessageBox.information(self, "Nothing to set", f"{which} is already at its Value to set.")
            return
        summary = ", ".join(f"C{core} {now.get(core, UNREADABLE)} to {value}" for core, value in changed.items())
        if not self._confirm_write("Curve Optimizer values", f"These cores change: {summary}"):
            return

        self._write(lambda: self._set_changed(changed))

    def _set_changed(self, changed: dict[int, int]) -> None:
        failed = [core_id for core_id, value in changed.items() if not self._smu.set_co_offset(core_id, value)]
        self._read_now()
        if failed:
            QMessageBox.warning(self, "Write failed", f"These cores could not be set: {failed}.")
        else:
            self._written(SET_CHANGED)

    def _written(self, button: str) -> None:
        """The banner goes once each button it names has written what was filled in."""
        self._unwritten.discard(button)
        if not self._unwritten:
            self._nothing_unwritten()

    def _nothing_unwritten(self) -> None:
        self._unwritten, self._proven_shaper = set(), None
        self._profile_banner.setVisible(False)

    def _ask_for_proven_shaper(self) -> None:
        """A loaded session's values hold only with its Curve Shaper, so its table is still to be written unless the CPU
        runs it."""
        if self._proven_shaper is None:
            return
        if self._proven_shaper == self._shaper_now:
            self._written(WRITE_SHAPER)
            return
        self._tell_filled(
            "Values and Curve Shaper of a tuning session are filled in.",
            f"Write both: {SET_CHANGED} and {WRITE_SHAPER}.",
        )
        self._unwritten.add(WRITE_SHAPER)

    def _tell_filled(self, filled: str, press: str, note: str = "") -> None:
        """Say in the banner what was filled in and what to press for it, or that nothing can be written now."""
        self._filled = filled, press, note
        said = (filled, press if self._set_changed_btn.isEnabled() else "They cannot be written now.", note)
        self._profile_banner.setText(" ".join(filter(None, said)))

    def _reset_all_co(self) -> None:
        if not self._smu:
            return
        if self._refused_while_tuning():
            return

        if not self._confirm_write("Curve Optimizer values", "Every core gets 0."):
            return

        self._write(self._set_zero)

    def _set_zero(self) -> None:
        failed = []
        if not self._smu.reset_all_co():
            failed = [core_id for core_id in self._spinboxes if not self._smu.put_back_co_offset(core_id, 0)]
        self._fill_from_cpu()
        if failed:
            QMessageBox.warning(self, "Write failed", f"These cores could not be set to 0: {failed}.")

    def _backup_co(self) -> None:
        if not self._smu or not self._topology:
            return

        num_cores = len(self._topology.cores)
        backup = self._smu.backup_co_offsets(num_cores)
        self._remembered = sorted(backup)
        self._refresh_writes()
        unread = sorted(set(self._topology.cores) - set(backup))
        missed = f"Cores {unread} could not be read and are not kept. " if unread else ""
        QMessageBox.information(
            self,
            "Values remembered",
            f"The values of cores {self._remembered} are kept until the app closes. {missed}"
            "Put remembered values back writes them again.",
        )

    def _restore_co(self) -> None:
        if not self._smu or not self._smu.has_backup():
            QMessageBox.warning(self, "Nothing remembered", "Press Remember current values first.")
            return
        if self._refused_while_tuning():
            return

        if not self._confirm_write("Curve Optimizer values", "Every core gets its remembered value back."):
            return
        self._write(self._set_backup)

    def _set_backup(self) -> None:
        ok, failed = self._smu.restore_co_offsets()
        if ok:
            self._fill_from_cpu()
            again = f"Cores {self._remembered} have their remembered values again."
            QMessageBox.information(self, "Values put back", again)
        else:
            QMessageBox.warning(self, "Write failed", f"These cores could not be put back: {failed}.")
            self._fill_from_cpu()

    def set_tuner_running(self, running: bool) -> None:
        self._tuner_active = running
        self._refresh_writes()
        if not running and self._smu is not None:
            self._fill_from_cpu()

    def read_core(self, core_id: int) -> None:
        row = self._core_row_map().get(core_id)
        if row is None or self._smu is None or core_map_blocked(self._smu) is not None:
            return
        value = self._smu.get_co_offset(core_id)
        self._table.setItem(row, 2, _item(UNREADABLE if value is None else str(value)))

    def _save_co_profile(self) -> None:
        from corecycler.config.settings import save_co_profile

        held = {core: spin.held() for core, spin in self._spinboxes.items()}
        left = sorted(core for core, value in held.items() if value is None)
        offsets = {core: value for core, value in held.items() if value is not None}
        if not offsets:
            nothing = "No core gave a reading and no value was typed, so there is nothing to save."
            QMessageBox.warning(self, "Not saved", nothing)
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save values to file",
            str(user_home() / "co-profile.json"),
            "JSON (*.json)",
        )
        if not path:
            return

        named = f"Core {left[0]}" if len(left) == 1 else f"Cores {', '.join(str(core) for core in left)}"
        out = f" {named} gave no reading and {'is' if len(left) == 1 else 'are'} left out." if left else ""
        cpu_model = ""
        if self._topology:
            cpu_model = self._topology.model_name

        try:
            save_co_profile(offsets, Path(path), cpu_model=cpu_model, source="manual")
            QMessageBox.information(self, "Saved", f"The values are saved in {path}.{out}")
        except Exception as e:
            QMessageBox.warning(self, "Not saved", f"The values could not be saved: {e}")

    def _load_co_profile(self) -> None:
        from corecycler.config.settings import load_co_profile

        path, _ = QFileDialog.getOpenFileName(
            self,
            "Load values from file",
            str(user_home()),
            "JSON (*.json)",
        )
        if not path:
            return

        try:
            profile = load_co_profile(Path(path))
        except Exception as e:
            QMessageBox.warning(self, "Not loaded", f"The file could not be read: {e}")
            return

        if not profile:
            QMessageBox.warning(self, "Empty", "The file holds no values.")
            return

        self.set_co_profile(profile, Path(path).name)

    def set_co_profile(self, profile: dict[int, int], source: str = "a tuning session") -> None:
        """Fill in these values. Every other core shows what the CPU runs, read now, so Set changed writes these
        alone."""
        self._read_now()
        self._fill_co(self._now)
        if self._unwritten:
            self._fill_shaper(self._shaper_now)
        altered: list[str] = []
        for core_id, offset in profile.items():
            spin = self._spinboxes.get(core_id)
            if spin is None:
                altered.append(f"core {core_id}: this CPU has no such core")
                continue
            spin.hold(offset)
            if spin.value() != offset:
                altered.append(f"core {core_id}: {offset} is outside the allowed values, {spin.value()} is set")
        self._mark_changed()
        self._tell_filled(f"Values from {source} are in Value to set.", f"Press {SET_CHANGED} to write them.")
        self._profile_banner.setVisible(True)
        self._unwritten, self._proven_shaper = {SET_CHANGED}, None
        if altered:
            QMessageBox.warning(
                self,
                "Some values changed",
                "Some values could not be taken as they were:\n" + "\n".join(altered),
            )

    def set_shaper_profile(self, bands: tuple[tuple[int, int, int], ...]) -> None:
        """Fill in the Curve Shaper a session proved its CO with, once that CO is filled in."""
        if self._commands is None or self._commands.set_curve_shaper_cmd is None:
            if any(any(margins) for margins in bands):
                filled, press, _ = self._filled
                self._tell_filled(
                    filled,
                    press,
                    "They were proven with a Curve Shaper that cannot be written here: "
                    f"{shaper_words(SHAPER_BAND_NAMES, bands)}.",
                )
            return
        self._proven_shaper = bands
        self._fill_shaper(bands)
        self._ask_for_proven_shaper()

    def _core_row_map(self) -> dict[int, int]:
        if not self._topology:
            return {}
        cores = sorted(self._topology.cores.keys())
        return {cid: row for row, cid in enumerate(cores)}


def _stand_out(field: QSpinBox, changed: bool) -> None:
    sheet = CHANGED if changed else ""
    if field.property(SHEET) != sheet:
        wear(field, sheet)


def _item(text: str) -> QTableWidgetItem:
    item = QTableWidgetItem(text)
    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
    return item
