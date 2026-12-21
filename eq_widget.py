"""EQ templates widget (radios + combos + meter + buttons).

Encapsulates the full EQ presets feature: 3 slot selectors, the
interactive 5-band bargraph, builtin/user template management
(create/update/delete), and the Reset / Advanced… / Save / Create-preset
buttons.

The widget owns its own state (`_slot_bands`, `_slot_bw_edits`,
`_slot_modified`, `_slot_pending`, `_user_templates`, `_device_templates`).
The main window shares its `threading.RLock` and `Device` handle with this
widget.

Public surface used by the main window:
- ``reload_under_lock(active_eq_preset)`` — re-read all slots from the device
  and refresh the UI. Caller must hold ``self._device_lock``.
- ``push_pending_to_device()`` — push the visible bands of every pending
  slot to the device (auto-saving user presets, leaving builtins untouched).
  Caller must hold ``self._device_lock``.
- ``follow_active_eq(active_eq_preset)`` — check the slot the headset buttons
  made active.
- ``apply_live_under_lock() -> bool`` — live mode: play the visible state on
  the headset without saving it (Sync saves); True when it made another slot
  active. Caller must hold the device lock.
- ``restore_saved_under_lock()`` — put back on the headset what was last saved,
  dropping what live mode played. Caller must hold the device lock.
- ``selected_slot`` property — slot index (1..3) of the currently checked radio.
- ``has_pending() -> bool`` — True if any slot has unsynced changes.
- ``has_live_changes() -> bool`` — True if the visible state differs from
  what the headset plays, so ``apply_live_under_lock()`` has something to write.
- Signal ``dirty_changed(bool)`` — emitted when the global dirty state changes
  (used by the main window to update its sync button style).
"""
from __future__ import annotations

import threading
from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QGraphicsOpacityEffect,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QMessageBox,
    QPushButton,
    QRadioButton,
)

import astroeq
import themes
from advanced_eq import AdvancedEqDialog
from device_handle import DeviceHandle
from eq_meter import _EqMeter
from i18n import t
from templates import _EQ_TEMPLATES, _load_user_templates, _save_user_templates

# set_eq_preset_name sends [slot, len, name, NUL] after a 3-byte header in a
# 64-byte report: longer names make the device write fail.
MAX_NAME_BYTES = 58


def _values(preset: dict) -> list[tuple[int, int]]:
    """A preset's (frequency, gain) per band, as the meter shows them."""
    return [(preset["bands"][b][0], preset["gain"][b - 1]) for b in range(1, 6)]


def _bandwidths(preset: dict) -> dict[int, int]:
    """A preset's bandwidths of bands 2-4 (bands 1 and 5 are shelves)."""
    return {b: preset["bands"][b][1] for b in astroeq.BANDWIDTH_BANDS}


def _written_state(name: str, bands: list[tuple[int, int]], bandwidths: dict[int, int]) -> dict:
    """A slot as written to the device: its name, gains and `_device_bands`."""
    return {
        "name": name,
        "gain": [g for (_freq, g) in bands],
        "bands": _device_bands(bands, bandwidths),
    }


def _device_bands(bands: list[tuple[int, int]], bandwidths: dict[int, int]) -> dict:
    """The visible bands as written to the device: their frequencies and the
    slot's bandwidths (`_slot_bandwidths`), 0 for the shelves. The meter edits
    the gains only."""
    return {b: (bands[b - 1][0], bandwidths.get(b, 0)) for b in range(1, 6)}


class EqTemplatesWidget(QGroupBox):
    """Self-contained 5-band EQ + 3-slot preset editor."""

    dirty_changed = pyqtSignal(bool)

    # Combo data of the "<name> (on the base)" entry, shown while a slot holds
    # a preset that matches no template (e.g. one set up in Command Center).
    ON_DEVICE = "\x00on-device"

    def __init__(self, device: DeviceHandle, lock: threading.RLock, parent=None):
        super().__init__(t("grp_eq_templates"), parent)
        self.device = device
        self._device_lock = lock
        self._loading = False

        self._user_templates: dict[str, dict] = _load_user_templates()
        # User presets created or redefined since the last Sync, with their
        # previous definition (None: new): Refresh puts those back.
        self._library_backup: dict[str, dict | None] = {}
        self._device_templates: dict[int, str | None] = {1: None, 2: None, 3: None}
        self._slot_bands: dict[int, list[tuple[int, int]]] = {1: [], 2: [], 3: []}
        # Bandwidths of bands 2-4 set in the advanced settings; any other
        # bandwidth comes from the slot's reference, as before.
        self._slot_bw_edits: dict[int, dict[int, int]] = {1: {}, 2: {}, 3: {}}
        self._slot_modified: dict[int, set[int]] = {1: set(), 2: set(), 3: set()}
        self._slot_pending: dict[int, set[int]] = {1: set(), 2: set(), 3: set()}
        self._slot_device: dict[int, dict | None] = {1: None, 2: None, 3: None}
        # What each slot plays on the headset in live mode, as written (see
        # _written_state): its saved values until an edit is played.
        self._slot_live: dict[int, dict | None] = {1: None, 2: None, 3: None}
        self._selected_slot = 1
        # Active EQ slot last known to be saved on the device (so we can detect
        # when the user picks a different radio and emit dirty accordingly)...
        self._device_active_eq: int | None = None
        # ...and the one the headset plays, which live mode changes at once.
        self._live_active_eq: int | None = None
        self._last_dirty = False

        self.template_combos: dict[int, QComboBox] = {}
        self.template_radios: dict[int, QRadioButton] = {}
        self.template_delete_btns: dict[int, QPushButton] = {}

        self._build_ui()

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        layout = QGridLayout(self)
        self.template_radio_group = QButtonGroup(self)
        self.template_radio_group.setExclusive(True)
        for row, slot in enumerate((1, 2, 3)):
            radio = QRadioButton(t("lbl_eq_slot", n=slot))
            radio.toggled.connect(lambda checked, s=slot: self._on_slot_radio(s, checked))
            self.template_radio_group.addButton(radio, slot)
            layout.addWidget(radio, row, 0)
            combo_row = QHBoxLayout()
            combo_row.setContentsMargins(0, 0, 0, 0)
            combo = QComboBox()
            for name in sorted(self._all_templates(), key=str.casefold):
                combo.addItem(self._template_icon(name), name, name)
            combo.currentIndexChanged.connect(
                lambda _i, s=slot: self._on_template_combo_changed(s)
            )
            combo_row.addWidget(combo, 1)
            trash = QPushButton()
            icon = themes.lucide("trash-2")
            if not icon.isNull():
                trash.setIcon(icon)
            else:
                trash.setText("✕")
            trash.setFlat(True)
            trash.setMaximumWidth(28)
            trash.setToolTip(t("btn_delete_eq"))
            trash.clicked.connect(lambda _, s=slot: self._on_delete_template_for_slot(s))
            effect = QGraphicsOpacityEffect(trash)
            effect.setOpacity(0.0)
            trash.setGraphicsEffect(effect)
            trash.setEnabled(False)
            combo_row.addWidget(trash)
            layout.addLayout(combo_row, row, 1)
            self.template_combos[slot] = combo
            self.template_radios[slot] = radio
            self.template_delete_btns[slot] = trash
        layout.setColumnStretch(0, 0)
        layout.setColumnStretch(1, 1)
        self.meter = _EqMeter()
        self.meter.bandModified.connect(self._on_band_modified)
        layout.addWidget(self.meter, len(self.template_combos), 0, 1, 2)
        btn_row = QHBoxLayout()
        self.btn_reset_eq = QPushButton(t("btn_reset_eq"))
        self.btn_reset_eq.clicked.connect(self._on_reset_templates)
        self.btn_reset_eq.setEnabled(False)
        btn_row.addWidget(self.btn_reset_eq)
        self.btn_advanced_eq = QPushButton(t("btn_advanced_eq"))
        self.btn_advanced_eq.setToolTip(t("tip_advanced_eq"))
        self.btn_advanced_eq.clicked.connect(self._on_advanced)
        self.btn_advanced_eq.setEnabled(False)
        btn_row.addWidget(self.btn_advanced_eq)
        btn_row.addStretch(1)
        self.btn_save_eq = QPushButton(t("btn_save_eq"))
        self.btn_save_eq.clicked.connect(self._on_update_template)
        self.btn_save_eq.setEnabled(False)
        self.btn_apply_eq = QPushButton(t("btn_apply"))
        self.btn_apply_eq.clicked.connect(self._on_create_template)
        self.btn_apply_eq.setEnabled(False)
        btn_row.addWidget(self.btn_save_eq)
        btn_row.addWidget(self.btn_apply_eq)
        layout.addLayout(btn_row, len(self.template_combos) + 1, 0, 1, 2)

    # ---------------------------------------------------------- properties

    @property
    def selected_slot(self) -> int:
        return self._selected_slot

    def has_pending(self) -> bool:
        if any(self._slot_pending.values()):
            return True
        return (self._device_active_eq is not None
                and self._selected_slot != self._device_active_eq)

    # ----------------------------------------------------- public reload/push

    def reload_under_lock(self, active_eq_preset: int | None) -> None:
        """Re-read all 3 slots from the device and refresh the UI.

        Caller must hold ``self._device_lock``.
        """
        self._loading = True
        try:
            played = {}
            for slot in self.template_combos:
                data, played[slot] = self._read_slot(slot)
                self._slot_device[slot] = data
                self._slot_bands[slot] = [] if data is None else _values(data)
                self._slot_bw_edits[slot] = {}
                self._slot_pending[slot].clear()
                self._slot_live[slot] = self._saved_state(slot)
            self._rematch()
            for slot, live in played.items():
                self._show_played(slot, live)
            self._device_active_eq = active_eq_preset
            self._live_active_eq = active_eq_preset
            if active_eq_preset is not None and active_eq_preset in self.template_radios:
                self.template_radios[active_eq_preset].setChecked(True)
                self._selected_slot = active_eq_preset
            self._refresh_meter()
            self._update_apply_enabled()
        finally:
            self._loading = False
        self._emit_dirty_if_changed()

    def _show_played(self, slot: int, live: dict | None) -> None:
        """The headset plays other values than the saved ones (live mode, left
        unsaved before a restart or a reload): show those, unsaved, so Sync
        saves them and Refresh drops them."""
        if live is None or self._slot_device[slot] is None:
            return
        state = _written_state(live["name"], _values(live), _bandwidths(live))
        if state == self._saved_state(slot):
            return
        if live["name"] != self._slot_device[slot]["name"]:
            combo = self.template_combos[slot]
            idx = combo.findData(live["name"])
            if idx < 0:
                # Played under a name the library doesn't hold: no entry shows
                # it, and its values under the saved name would rename the slot
                # on the next live write. Taken as saved, as before.
                return
            was_blocked = combo.blockSignals(True)
            combo.setCurrentIndex(idx)
            combo.blockSignals(was_blocked)
        self._slot_live[slot] = state
        self._slot_bands[slot] = _values(live)
        self._slot_bw_edits[slot] = _bandwidths(live)
        self._slot_pending[slot] = {1, 2, 3, 4, 5}
        self._update_modified(slot)

    def follow_active_eq(self, active_eq_preset: int | None) -> None:
        """The headset buttons made another EQ slot active: check its radio.

        Compared with the slot the headset plays: in live mode a radio the
        user picks is played at once, so only the buttons make them differ.
        Left alone while the active slot was never read. Edited bands stay
        pending: they belong to their slot, not to the radio."""
        if (active_eq_preset is None or self._live_active_eq is None
                or active_eq_preset == self._live_active_eq
                or active_eq_preset not in self.template_radios):
            return
        self._loading = True
        try:
            # A change made on the headset is not one for Sync to save, unless
            # the user had picked another radio that is still unsaved.
            if self._selected_slot == self._device_active_eq:
                self._device_active_eq = active_eq_preset
            self._live_active_eq = active_eq_preset
            self.template_radios[active_eq_preset].setChecked(True)
            self._selected_slot = active_eq_preset
            self._refresh_meter()
            self._update_apply_enabled()
        finally:
            self._loading = False
        self._emit_dirty_if_changed()

    def has_live_changes(self) -> bool:
        """The visible state differs from what the headset plays: a slot, or
        the radio picked. Cheap: no USB, so it can run on every poll."""
        if (self._live_active_eq is not None
                and self._selected_slot != self._live_active_eq):
            return True
        return any(
            (state := self._shown_state(slot)) is not None and state != self._slot_live[slot]
            for slot in self.template_combos
        )

    def live_state(self) -> tuple:
        """What live mode plays: the radio picked and each slot as shown."""
        return self._selected_slot, [self._shown_state(slot) for slot in self.template_combos]

    def apply_live_under_lock(self) -> bool:
        """Live mode, like Command Center: play on the headset each slot as it
        is shown, and the radio picked, without saving them (Sync saves).
        Only what differs from what the headset plays is written. True when
        another slot was made active: the base takes a moment to apply it.

        Caller must hold ``self._device_lock``."""
        for slot in self.template_combos:
            state = self._shown_state(slot)
            if state is not None and state != self._slot_live[slot]:
                self._write_slot(slot, state)
                self._slot_live[slot] = state
        return self._play_active(self._selected_slot)

    def restore_saved_under_lock(self) -> None:
        """Put back on the headset what was last saved, dropping what live
        mode played, as power-cycling it would.

        Caller must hold ``self._device_lock``."""
        for slot in self.template_combos:
            saved = self._saved_state(slot)
            if saved is not None and saved != self._slot_live[slot]:
                self._write_slot(slot, saved)
                self._slot_live[slot] = saved
        self._play_active(self._device_active_eq)
        self._restore_library()

    def _restore_library(self) -> None:
        """Put back the presets created or redefined since the last Sync: the
        base goes back to its saved values, and a preset redefined after them
        would show them as edits nothing can sync."""
        if not self._library_backup:
            return
        for name, previous in self._library_backup.items():
            if previous is None:
                self._user_templates.pop(name, None)
            else:
                self._user_templates[name] = previous
        self._library_backup.clear()
        _save_user_templates(self._user_templates)

    def library_saved(self) -> None:
        """Sync saved the base: the presets created or redefined since are kept."""
        self._library_backup.clear()

    def _play_active(self, slot: int | None) -> bool:
        """Make the headset play this slot, if it isn't already. True when it
        was written."""
        if (slot is None or self._live_active_eq is None
                or slot == self._live_active_eq):
            return False
        self.device.set_active_eq_preset(slot)
        self._live_active_eq = slot
        return True

    def _saved_state(self, slot: int) -> dict | None:
        """The slot's last read or saved values, as written to the device."""
        device = self._slot_device.get(slot)
        if device is None:
            return None
        return _written_state(device["name"], _values(device), _bandwidths(device))

    def _shown_state(self, slot: int) -> dict | None:
        """The slot as it is shown, as written to the device: its saved values
        while nothing is pending."""
        if not self._slot_pending[slot]:
            return self._saved_state(slot)
        bands = self._slot_bands[slot]
        if not bands:
            return None
        name, _ref = self._resolve(slot)
        return _written_state(name, bands, self._slot_bandwidths(slot))

    def _write_slot(self, slot: int, state: dict) -> None:
        """Caller must hold ``self._device_lock``."""
        self.device.set_eq_preset_name(slot, state["name"])
        self.device.set_eq_preset_gain(slot, state["gain"])
        for b, (freq, bw) in state["bands"].items():
            self.device.set_eq_preset_freq_and_bw(slot, b, freq, bw)

    def push_pending_to_device(self) -> None:
        """Push the visible state of every pending slot to the device, plus
        the active-EQ-slot selection if the user picked another radio.

        For slots whose currently selected combo is a user preset, the user
        preset is overwritten locally with the visible bands — what you sync
        becomes the new definition of that user preset. Modified builtins
        are pushed as-is (the slot's name on the device stays as the builtin
        name, the bands are the edited ones); the builtin itself is never
        overwritten.

        Caller must hold ``self._device_lock``."""
        redefined: dict[str, int] = {}  # user preset -> the slot that redefined it
        try:
            for slot in self.template_combos:
                if not self._slot_pending[slot]:
                    continue
                bands = self._slot_bands[slot]
                if not bands:
                    continue
                name, _ref = self._resolve(slot)
                state = _written_state(name, bands, self._slot_bandwidths(slot))
                gain, device_bands = state["gain"], state["bands"]
                self._write_slot(slot, state)
                self._slot_live[slot] = state
                # Only once the device took it: a failed write keeps the preset
                # and its orange marks as they were. Only a slot showing the user
                # preset redefines it, not the base's own values that happen to
                # carry its name.
                if self.template_combos[slot].currentData() in self._user_templates:
                    self._user_templates[name] = {
                        "gain": list(gain),
                        "bands": dict(device_bands),
                    }
                    redefined[name] = slot
                self._slot_device[slot] = {"name": name, "gain": gain, "bands": device_bands}
                self._slot_pending[slot].clear()
            if (self._device_active_eq is not None
                    and self._selected_slot != self._device_active_eq):
                self.device.set_active_eq_preset(self._selected_slot)
                self._device_active_eq = self._selected_slot
                self._live_active_eq = self._selected_slot
        finally:
            # Presets the device already took are saved even when a later
            # slot fails, so memory and disk never disagree; the slots already
            # written are matched against what they now hold, other slots
            # showing a redefined preset take its new values, as Save does,
            # and the meter and buttons follow.
            if redefined:
                _save_user_templates(self._user_templates)
            self._rematch()
            for name, slot in redefined.items():
                self._show_new_values(name, skip=slot)
            self._refresh_meter()
            self._update_apply_enabled()
            self._emit_dirty_if_changed()

    # ------------------------------------------------------ handlers

    def _on_band_modified(self, band: int, gain: int) -> None:
        if self._loading:
            return
        slot = self._selected_slot
        bands = self._slot_bands[slot]
        if not bands:
            return
        freq, _old = bands[band - 1]
        bands[band - 1] = (freq, gain)
        if not self._slot_pending[slot]:
            # A Sync would write the reference's bandwidths: keep those the
            # slot shows, the base's own included, as the advanced settings do.
            self._slot_bw_edits[slot] = self._slot_bandwidths(slot)
        self._slot_pending[slot].add(band)
        self._update_modified(slot)
        self._refresh_meter()
        self._update_apply_enabled()
        self._emit_dirty_if_changed()

    def _on_slot_radio(self, slot: int, checked: bool) -> None:
        if not checked:
            return
        self._selected_slot = slot
        self._refresh_meter()
        self._update_apply_enabled()
        if self._loading:
            return
        # Picking a different radio than the device's current active preset
        # makes us dirty (will be cleared by push_pending_to_device).
        self._emit_dirty_if_changed()

    def _on_template_combo_changed(self, slot: int) -> None:
        desired = self.template_combos[slot].currentData()
        ref = self._reference(slot)
        if ref is not None:
            self._slot_bands[slot] = _values(ref)
            self._slot_bw_edits[slot] = {}
        # The base's own values, or the template it already holds: nothing to push.
        if desired in (self.ON_DEVICE, self._device_templates.get(slot)) or desired is None:
            self._slot_pending[slot].clear()
        else:
            self._slot_pending[slot] = {1, 2, 3, 4, 5}
        self._update_modified(slot)
        if slot == self._selected_slot:
            self._refresh_meter()
        self._update_apply_enabled()
        if self._loading:
            return
        self._emit_dirty_if_changed()

    def _on_advanced(self) -> None:
        slot = self._selected_slot
        shown = self._band_settings(slot)
        if not shown:
            return
        dialog = AdvancedEqDialog(slot, shown, self)
        accepted = dialog.exec()
        values = dialog.values()
        dialog.deleteLater()  # a child of this widget: it would stay until the app quits
        # A reload while the dialog was open (the base reconnecting) replaced
        # what it showed: its values would land on a state the user never saw.
        if accepted and self._band_settings(slot) == shown:
            self._apply_band_settings(slot, values)

    def _band_settings(self, slot: int) -> list[tuple[int, int]]:
        """(frequency, raw bandwidth) of each band, as the advanced settings show them."""
        bw = self._slot_bandwidths(slot)
        return [(freq, bw.get(b, 0)) for b, (freq, _gain) in enumerate(self._slot_bands[slot], start=1)]

    def _slot_bandwidths(self, slot: int) -> dict[int, int]:
        """The bandwidths of bands 2-4 the slot holds now: what the base holds
        while nothing is queued, else the reference's, then those set in the
        advanced settings. The advanced settings show these."""
        ref = self._reference(slot) or _EQ_TEMPLATES["MEDIA"]
        bw = _bandwidths(ref)
        device = self._slot_device.get(slot)
        if not self._slot_pending[slot] and device is not None:
            bw.update(_bandwidths(device))
        bw.update(self._slot_bw_edits[slot])
        return bw

    def _apply_band_settings(self, slot: int, values: dict[int, tuple[int, int]]) -> None:
        """Advanced settings: (frequency, raw bandwidth) of each band, 0 for the
        shelves' bandwidth. Changed bands become pending, like a gain moved on
        the meter."""
        bands = self._slot_bands[slot]
        if not bands:
            return
        current = self._slot_bandwidths(slot)
        changed = {
            b for b, (freq, bw) in values.items()
            if freq != bands[b - 1][0] or (b in current and bw != current[b])
        }
        if not changed:
            return
        for b in changed:
            bands[b - 1] = (values[b][0], bands[b - 1][1])
        # Every bandwidth shown is kept, so a Sync writes what the dialog
        # showed, not the reference's for the bands left as they were.
        self._slot_bw_edits[slot] = {b: values[b][1] for b in astroeq.BANDWIDTH_BANDS}
        self._slot_pending[slot] |= changed
        self._update_modified(slot)
        if slot == self._selected_slot:
            self._refresh_meter()
        self._update_apply_enabled()
        self._emit_dirty_if_changed()

    def _on_reset_templates(self) -> None:
        if self._reference(self._selected_slot) is not None:
            self._on_template_combo_changed(self._selected_slot)

    def _on_delete_template_for_slot(self, slot: int) -> None:
        name = self.template_combos[slot].currentData()
        if name not in self._user_templates:
            return
        resp = QMessageBox.question(
            self, t("dlg_delete_preset_title"),
            t("dlg_delete_preset_msg", name=name),
        )
        if resp != QMessageBox.StandardButton.Yes:
            return
        removed = self._user_templates.pop(name)
        try:
            _save_user_templates(self._user_templates)
        except OSError as e:
            self._user_templates[name] = removed
            QMessageBox.warning(self, t("err_title"), t("err_template_save", error=e))
            return
        affected_slots = [
            s for s, c in self.template_combos.items() if c.currentData() == name
        ]
        # Those slots show what the base holds again, not the first template:
        # a Sync would otherwise rename the device's slot.
        for s in affected_slots:
            self._slot_pending[s].clear()
            device = self._slot_device.get(s)
            self._slot_bands[s] = _values(device) if device else []
            self._slot_bw_edits[s] = {}
        self._rematch()
        self._refresh_meter()
        self._update_apply_enabled()
        self._emit_dirty_if_changed()

    def _on_create_template(self) -> None:
        slot = self._selected_slot
        if not self._slot_modified.get(slot) or not self._slot_bands[slot]:
            return
        new_name = self._prompt_new_template_name()
        if new_name is None:
            return
        self._persist_and_push(slot, new_name, is_new=True,
                               btn=self.btn_apply_eq,
                               busy_key="btn_apply_busy", idle_key="btn_apply")

    def _on_update_template(self) -> None:
        slot = self._selected_slot
        name = self.template_combos[slot].currentData()
        if name not in self._user_templates:
            return
        if not self._slot_modified.get(slot) or not self._slot_bands[slot]:
            return
        self._persist_and_push(slot, name, is_new=False,
                               btn=self.btn_save_eq,
                               busy_key="btn_save_eq_busy", idle_key="btn_save_eq")

    # ------------------------------------------------------ persistence

    def _persist_and_push(self, slot: int, name: str, *, is_new: bool,
                          btn: QPushButton, busy_key: str, idle_key: str) -> None:
        bands = self._slot_bands[slot]
        btn.setEnabled(False)
        btn.setText(t(busy_key))
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        QApplication.processEvents()
        try:
            state = _written_state(name, bands, self._slot_bandwidths(slot))
            gain, new_bands = state["gain"], state["bands"]
            # Device first: a write it refuses leaves library, disk and combos
            # untouched instead of holding a preset that can never be pushed.
            # Played, not saved: save_values() would also save every change
            # live mode played elsewhere, behind Sync's back. Sync saves it.
            with self._device_lock:
                self._write_slot(slot, state)
            self._slot_live[slot] = state
        except Exception as e:
            QApplication.restoreOverrideCursor()
            btn.setText(t(idle_key))
            self._update_apply_enabled()
            QMessageBox.warning(self, t("err_title"),
                                t("err_template_apply", error=repr(e) if not str(e) else e))
            return
        self._library_backup.setdefault(name, self._user_templates.get(name))
        self._user_templates[name] = {"gain": list(gain), "bands": new_bands}
        # The slot shows the preset, unsaved on the base until Sync, like a
        # preset picked in its combo.
        self._slot_bw_edits[slot] = {b: new_bands[b][1] for b in astroeq.BANDWIDTH_BANDS}
        self._slot_pending[slot] = {1, 2, 3, 4, 5}
        # Only this slot changed on the device: a global reload would drop the
        # other slots' unsynced edits and forget the device's active slot.
        self._refresh_combos(select={slot: name})
        self._rematch()
        self._show_new_values(name, skip=slot)
        QApplication.restoreOverrideCursor()
        btn.setText(t(idle_key))
        self._refresh_meter()
        self._update_apply_enabled()
        self._emit_dirty_if_changed()
        try:
            _save_user_templates(self._user_templates)
        except OSError as e:
            # The device holds the preset; only the library file failed.
            QMessageBox.warning(self, t("err_title"), t("err_template_save", error=e))

    def _prompt_new_template_name(self, suggestion: str | None = None) -> str | None:
        if suggestion is None:
            existing = set(self._all_templates())
            i = 1
            while f"{t('default_template_name')} {i}" in existing:
                i += 1
            suggestion = f"{t('default_template_name')} {i}"
        while True:
            name, ok = QInputDialog.getText(
                self,
                t("dlg_save_preset_title"),
                t("dlg_save_preset_label"),
                text=suggestion,
            )
            if not ok:
                return None
            name = name.strip()
            if not name:
                continue
            if len(name.encode()) > MAX_NAME_BYTES:
                QMessageBox.warning(self, t("err_title"),
                                    t("err_name_too_long", max=MAX_NAME_BYTES))
                continue
            if name in _EQ_TEMPLATES:
                QMessageBox.warning(self, t("err_title"),
                                    t("err_name_builtin", name=name))
                continue
            if name in self._user_templates:
                resp = QMessageBox.question(
                    self, t("dlg_save_preset_title"),
                    t("dlg_overwrite_user", name=name),
                )
                if resp != QMessageBox.StandardButton.Yes:
                    continue
            return name

    # ------------------------------------------ Command Center files

    def import_presets(self) -> list[str]:
        """Tools menu: pick .astroeq files exported by Astro Command Center."""
        paths, _ = QFileDialog.getOpenFileNames(
            self, t("act_import_presets"), str(Path.home()), t("filter_astroeq"))
        return self.import_files(paths)

    def import_files(self, paths) -> list[str]:
        """Add each .astroeq file as a user template named after the file.

        Command Center shows imported presets by file name, so we do the same.
        A preset identical to an existing one (builtin or user) is reused
        silently; the same name with different values opens the usual name
        dialog. Returns the imported names.
        """
        imported = []
        overwritten = []
        added = False
        for path in map(Path, paths):
            try:
                template = astroeq.parse(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as e:
                QMessageBox.warning(self, t("err_title"),
                                    t("err_import", name=path.name, error=e))
                continue
            name = path.stem.strip()
            if self._all_templates().get(name) == template:
                imported.append(name)  # already there, identical: nothing to ask
                continue
            if (not name or name in self._all_templates()
                    or len(name.encode()) > MAX_NAME_BYTES):
                name = self._prompt_new_template_name(suggestion=name or None)
                if name is None:
                    continue
            if name in self._user_templates:
                overwritten.append(name)  # the name dialog confirmed it
            self._user_templates[name] = template
            imported.append(name)
            added = True
        if added:
            try:
                _save_user_templates(self._user_templates)
            except OSError as e:
                QMessageBox.warning(self, t("err_title"), t("err_template_save", error=e))
            self._rematch()
            for name in overwritten:
                self._show_new_values(name)
            self._refresh_meter()
            self._update_apply_enabled()
            self._emit_dirty_if_changed()
        return imported

    def load_into_selected_slot(self, name: str) -> None:
        """Put a template in the selected EQ slot, as if picked in its combo:
        it shows on the meter and stays pending until synced."""
        combo = self.template_combos[self._selected_slot]
        idx = combo.findData(name)
        if idx < 0:
            return
        if idx == combo.currentIndex():
            # Qt emits nothing for the current index: reapply it, or the slot's
            # edited bands would stay while the import reports it loaded.
            self._on_template_combo_changed(self._selected_slot)
        else:
            combo.setCurrentIndex(idx)

    def export_preset(self) -> str | None:
        """Tools menu: save a template as a .astroeq file for Command Center."""
        names = sorted(self._all_templates(), key=str.casefold)
        current = self.template_combos[self._selected_slot].currentData()
        name, ok = QInputDialog.getItem(
            self, t("act_export_preset"), t("dlg_export_label"), names,
            names.index(current) if current in names else 0, False)
        if not ok:
            return None
        default = Path.home() / (name.replace("/", "-") + astroeq.SUFFIX)
        dialog = QFileDialog(self, t("act_export_preset"), str(default), t("filter_astroeq"))
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        # The dialog adds the suffix itself, so its overwrite check sees the
        # name that is actually written.
        dialog.setDefaultSuffix(astroeq.SUFFIX.lstrip("."))
        if not dialog.exec():
            return None
        path = dialog.selectedFiles()[0]
        try:
            self.export_file(name, path)
        except OSError as e:
            QMessageBox.warning(self, t("err_title"), t("err_export", error=e))
            return None
        return name

    def export_file(self, name: str, path) -> None:
        text = astroeq.dump(name, self._all_templates()[name])
        Path(path).write_text(text, encoding="utf-8", newline="")

    def _show_new_values(self, name: str, skip: int | None = None) -> None:
        """Another slot showing the user preset `name`, just redefined, takes its
        new values and needs a Sync, unless it holds unsynced edits of its own."""
        tpl = self._user_templates[name]
        for s, combo in self.template_combos.items():
            if s == skip or combo.currentData() != name or not self._slot_bands[s]:
                continue
            if self._device_templates.get(s) == name:
                continue  # the base already holds the new definition
            if not self._slot_pending[s]:
                self._slot_bands[s] = _values(tpl)
                self._slot_bw_edits[s] = {}
                self._slot_pending[s] = {1, 2, 3, 4, 5}
            self._update_modified(s)

    def _refresh_combos(self, select: dict[int, str]) -> None:
        all_names = sorted(self._all_templates(), key=str.casefold)
        for slot, combo in self.template_combos.items():
            was_blocked = combo.blockSignals(True)
            current = select.get(slot) or combo.currentData()
            listed = [combo.itemData(i) for i in range(combo.count())
                      if combo.itemData(i) != self.ON_DEVICE]
            if listed != all_names:  # the library changed: rebuild the list
                combo.clear()
                for name in all_names:
                    combo.addItem(self._template_icon(name), name, name)
            # A slot with unsynced edits on the base's own values keeps them as
            # its reference, even once a template takes that name (an import):
            # its Sync must not write that template's bandwidths.
            self._sync_device_item(slot, keep=(
                current == self.ON_DEVICE and bool(self._slot_pending[slot])
                and self._device_templates.get(slot) is None))
            if current == self.ON_DEVICE and combo.findData(current) < 0:
                # Its name became a template (an import): show the slot under it
                # instead of falling back to the first template.
                current = self._device_target(slot)
            if current is not None:
                idx = combo.findData(current)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            combo.blockSignals(was_blocked)

    def _sync_device_item(self, slot: int, keep: bool = False) -> None:
        """Show the "<name> (on the base)" entry only while the slot holds a
        preset that matches no template and isn't named after one."""
        combo = self.template_combos[slot]
        idx = combo.findData(self.ON_DEVICE)
        if idx >= 0:
            combo.removeItem(idx)
        data = self._slot_device.get(slot)
        if data is not None and (keep or self._device_target(slot) == self.ON_DEVICE):
            label = t("device_preset", name=data["name"] or t("preset_n", n=slot))
            icon = themes.lucide("headphones")
            combo.insertItem(0, icon, label, self.ON_DEVICE)

    # ------------------------------------------------------ device reads

    def _read_slot(self, slot: int) -> tuple[dict | None, dict | None]:
        """The slot as saved on the base, and as the headset plays it: live
        mode writes without saving. (None, None) if a read fails.

        Caller must hold ``self._device_lock``."""
        try:
            gain = self.device.get_eq_preset_gain(slot)
            fbs = [self.device.get_eq_preset_freq_and_bw(slot, b) for b in (1, 2, 3, 4, 5)]
            saved = {
                "name": self.device.get_eq_preset_name(slot, saved=True),
                "gain": gain.saved_gain,
                "bands": {b: (fb.saved_center_freq, fb.saved_bandwidth)
                          for b, fb in enumerate(fbs, start=1)},
            }
            played = {
                "name": self.device.get_eq_preset_name(slot),
                "gain": gain.gain,
                "bands": {b: (fb.center_freq, fb.bandwidth)
                          for b, fb in enumerate(fbs, start=1)},
            }
        except Exception:
            return None, None
        return saved, played

    # ------------------------------------------------------ helpers

    def _all_templates(self) -> dict:
        return {**_EQ_TEMPLATES, **self._user_templates}

    @staticmethod
    def _template_icon(name: str) -> QIcon:
        if name in _EQ_TEMPLATES:
            return themes.lucide("headphones")
        return themes.lucide("star")

    def _match_template(self, data: dict) -> str | None:
        for name, tpl in self._all_templates().items():
            if (name == data["name"] and tpl["gain"] == data["gain"]
                    and tpl["bands"] == data["bands"]):
                return name
        return None

    def _resolve(self, slot: int) -> tuple[str, dict | None]:
        """The slot's reference and the name a Sync writes for it: the template
        its combo shows, or for "<name> (on the base)" the base's own values.
        Every path goes through here, so a new kind of entry is handled once."""
        name = self.template_combos[slot].currentData()
        if name == self.ON_DEVICE:
            device = self._slot_device.get(slot)
            return (device["name"] if device else ""), device
        return name or "", self._all_templates().get(name)

    def _reference(self, slot: int) -> dict | None:
        """What the slot is compared with, reset to and synced as."""
        return self._resolve(slot)[1]

    def _device_target(self, slot: int) -> str | None:
        """What a slot shows for what the base holds: the template it matches,
        else its name's template, else "<name> (on the base)"; None if unread."""
        data = self._slot_device.get(slot)
        if data is None:
            return None
        if self._device_templates.get(slot):
            return self._device_templates[slot]
        return data["name"] if data["name"] in self._all_templates() else self.ON_DEVICE

    def _rematch(self) -> None:
        """Match what each slot holds on the base against the library again,
        without reading the device: after a reload, a sync, or a library change.
        A slot without unsynced edits shows the template it holds, else its
        name's template, else "<name> (on the base)"; a slot with edits keeps
        the reference it shows."""
        for slot, data in self._slot_device.items():
            self._device_templates[slot] = self._match_template(data) if data else None
        idle = [s for s in self.template_combos if not self._slot_pending[s]]
        self._refresh_combos(select={
            s: self._device_target(s) for s in idle if self._slot_device.get(s)})
        for slot in idle:
            if self._slot_device.get(slot) is None:
                # Unread: show no preset rather than one the slot may not hold.
                combo = self.template_combos[slot]
                was_blocked = combo.blockSignals(True)
                combo.setCurrentIndex(-1)
                combo.blockSignals(was_blocked)
        for slot in self.template_combos:
            self._update_modified(slot)

    def _update_modified(self, slot: int) -> None:
        """Mark the bands that differ from the slot's reference."""
        bands = self._slot_bands[slot]
        ref = self._reference(slot)
        if not bands or ref is None:
            self._slot_modified[slot] = set(range(1, 6)) if bands else set()
            return
        ref_values = _values(ref)
        # The bandwidths count too: _slot_bandwidths says which ones the slot
        # holds. The shelves' come from the base while nothing is queued.
        bw = self._slot_bandwidths(slot)
        device = None if self._slot_pending[slot] else self._slot_device.get(slot)
        self._slot_modified[slot] = {
            b for b in range(1, 6)
            if bands[b - 1] != ref_values[b - 1]
            or (b in bw and bw[b] != ref["bands"][b][1])
            or (b not in bw and device is not None
                and device["bands"][b][1] != ref["bands"][b][1])
        }

    def _refresh_meter(self) -> None:
        slot = self._selected_slot
        self.meter.set_state(
            self._slot_bands.get(slot, []),
            self._slot_modified.get(slot, set()),
        )

    def _update_apply_enabled(self) -> None:
        slot = self._selected_slot
        modified = bool(self._slot_modified.get(slot))
        current_tpl = self.template_combos[slot].currentData()
        self.btn_save_eq.setEnabled(modified and current_tpl in self._user_templates)
        self.btn_apply_eq.setEnabled(modified)
        self.btn_reset_eq.setEnabled(modified)
        self.btn_advanced_eq.setEnabled(bool(self._slot_bands.get(slot)))
        for s, btn in self.template_delete_btns.items():
            enabled = self.template_combos[s].currentData() in self._user_templates
            btn.setEnabled(enabled)
            eff = btn.graphicsEffect()
            if eff is not None:
                eff.setOpacity(1.0 if enabled else 0.0)

    def _emit_dirty_if_changed(self, force: bool = False) -> None:
        is_dirty = self.has_pending()
        if force or is_dirty != self._last_dirty:
            self._last_dirty = is_dirty
            self.dirty_changed.emit(is_dirty)
