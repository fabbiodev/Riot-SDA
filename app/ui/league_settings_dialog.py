"""League settings controls, with explicit deferred transfer status."""

from datetime import datetime

from PyQt6.QtCore import QSettings
from PyQt6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QComboBox, QCheckBox,
                            QDialogButtonBox, QListWidget)

from app.api.developer_api import DataError
from app.ui.dashboard import plain_label
from app.ui.motion import AnimatedButton as QPushButton


class ClientLaunchDialog(QDialog):
    def __init__(self, account, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Переключить аккаунт")
        self.setMinimumWidth(440)
        box = QVBoxLayout(self)
        box.addWidget(plain_label(account.get("name", ""), "dialogTitle"))
        self.preserve_note = plain_label("Настройки League сохраняются и переносятся автоматически.")
        box.addWidget(self.preserve_note)
        note = plain_label("Клавиши, управление, звук и интерфейс будут взяты из текущей или последней сохранённой копии. "
                           "Настройки применятся после входа в League. "
                           "Назначенные в настройках приложения переносы выполняются отдельно.", "mutedLabel")
        note.setWordWrap(True)
        box.addWidget(note)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Открыть Riot Client")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)


class LeagueSettingsDialog(QDialog):
    def __init__(self, manager, accounts, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Настройки League of Legends")
        self.resize(570, 540)
        self.manager, self.accounts = manager, accounts
        self.settings = QSettings("RiotAuthLocal", "Desktop")
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label("Настройки League", "dialogTitle"))
        self.show_switch_dialog = QCheckBox("Показывать окно перед переключением аккаунта")
        self.show_switch_dialog.setChecked(self.settings.value("league_show_switch_dialog", False, type=bool))
        self.show_switch_dialog.toggled.connect(lambda value: self.settings.setValue("league_show_switch_dialog", value))
        layout.addWidget(self.show_switch_dialog)
        layout.addWidget(plain_label("Настройки League сохраняются при каждом переключении.", "mutedLabel"))
        note = plain_label("Клавиши, управление, звук, интерфейс и игровые параметры. "
                           "Размер магазина и цветовая палитра берутся из расширенной копии файлов игры. "
                           "Копия сохраняется, пока League открыт на аккаунте из Riot SDA. "
                           "Настройки других аккаунтов применятся при следующем входе в League, в главном меню или лобби. "
                           "Riot SDA должен оставаться открытым.", "mutedLabel")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.source = QComboBox()
        layout.addWidget(plain_label("Взять настройки аккаунта"))
        layout.addWidget(self.source)
        row = QHBoxLayout()
        self.capture_button = QPushButton("Обновить из League")
        self.copy_button = QPushButton("Перенести на остальные")
        row.addWidget(self.capture_button)
        row.addWidget(self.copy_button)
        layout.addLayout(row)
        self.status = plain_label("", "mutedLabel")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.accounts_list = QListWidget()
        self.accounts_list.setObjectName("accountList")
        layout.addWidget(self.accounts_list, 1)
        row = QHBoxLayout()
        self.restore_button = QPushButton("Вернуть прежние настройки")
        self.cancel_button = QPushButton("Отменить ожидающие")
        row.addWidget(self.restore_button)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)
        self.capture_button.clicked.connect(manager.capture)
        self.copy_button.clicked.connect(lambda: manager.transfer(self.source.currentData()))
        self.cancel_button.clicked.connect(manager.cancel_pending)
        self.restore_button.clicked.connect(self._restore)
        self.source.currentIndexChanged.connect(self._buttons)
        self.accounts_list.currentRowChanged.connect(self._buttons)
        manager.changed.connect(self.refresh)
        manager.completed.connect(self.status.setText)
        manager.failed.connect(self.status.setText)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("Закрыть")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.finished.connect(self._disconnect)
        self.refresh()

    def _disconnect(self):
        for signal, slot in ((self.manager.changed, self.refresh), (self.manager.completed, self.status.setText),
                             (self.manager.failed, self.status.setText)):
            signal.disconnect(slot)

    def refresh(self):
        try:
            self.data = self.manager.service.store.load()
        except DataError as exc:
            self.status.setText(str(exc))
            self.data = {"profiles": {}, "pending": {}, "backups": {}}
        selected = self.source.currentData()
        row = self.accounts_list.currentRow()
        self.source.blockSignals(True)
        self.source.clear()
        self.accounts_list.clear()
        self.owners = []
        for account in self.accounts:
            owner = str(account.get("puuid") or "").casefold()
            profile = self.data["profiles"].get(owner)
            name = account.get("name", "")
            if profile:
                stamp = datetime.fromtimestamp(profile["updated_at"]).strftime("%d.%m %H:%M")
                coverage = " · старая копия: без магазина и палитры" if "extra" not in profile["snapshot"] else ""
                self.source.addItem(name + " · " + stamp + coverage, owner)
            pending = self.data["pending"].get(owner)
            if pending:
                state = ("Ошибка: " + pending["error"]) if pending.get("error") else ("Ожидает входа · из " + pending["source"])
            else:
                state = "Копия сохранена" if profile else "Откройте League для сохранения копии"
            self.owners.append(owner)
            self.accounts_list.addItem(name + " — " + state)
            self.accounts_list.item(self.accounts_list.count() - 1).setToolTip(name + "\n" + state)
        if self.source.findData(selected) >= 0:
            self.source.setCurrentIndex(self.source.findData(selected))
        self.source.blockSignals(False)
        if self.owners:
            self.accounts_list.setCurrentRow(max(0, min(row, len(self.owners) - 1)))
        self._buttons()

    def _buttons(self):
        if not hasattr(self, "data"): return
        busy = self.manager.busy
        owner = self.source.currentData()
        self.copy_button.setEnabled(not busy and bool(owner) and any(o and o != owner for o in self.owners))
        self.capture_button.setEnabled(not busy)
        self.cancel_button.setEnabled(not busy and bool(self.data["pending"]))
        row = self.accounts_list.currentRow()
        self.restore_button.setEnabled(not busy and row >= 0 and self.owners[row] in self.data["backups"])

    def _restore(self):
        row = self.accounts_list.currentRow()
        if row >= 0: self.manager.restore(self.owners[row])
