"""Durable per-owner settings copies; transfers wait for the matching League login."""

import copy
import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from app.api.developer_api import DataError
from app.api.game_clients import find_client
from app.api.league_settings import read_settings, apply_settings, validate_snapshot
from app.core.client_switcher import NativeClient, SwitchError, atomic_write
from app.core.session_store import _dpapi, VaultError
from app.core.storage import APPDATA_DIR


class SettingsApplyError(DataError):
    """A transfer failed after its durable destination backup was written."""


class LeagueSettingsStore:
    def __init__(self, path=None):
        self.path = Path(path or Path(APPDATA_DIR) / "league-settings.dpapi")

    def load(self):
        if not self.path.exists():
            return {"profiles": {}, "pending": {}, "backups": {}}
        try:
            if self.path.stat().st_size > 32 * 1024 * 1024:
                raise ValueError()
            data = json.loads(_dpapi(self.path.read_bytes(), decrypt=True))
            if data.get("version") != 1 or any(not isinstance(data.get(k), dict) for k in ("profiles", "pending", "backups")):
                raise ValueError()
            return data
        except (OSError, ValueError, AttributeError, VaultError):
            raise DataError("Не удалось открыть копии настроек League. Существующий файл сохранён.") from None

    def save(self, data):
        try:
            payload = json.dumps({**data, "version": 1}, allow_nan=False).encode()
            if len(payload) > 30 * 1024 * 1024:
                raise ValueError()
            atomic_write(self.path, _dpapi(payload))
        except (OSError, ValueError, VaultError):
            raise DataError("Не удалось сохранить копию настроек League. Перенос остановлен.") from None


class MemoryLeagueSettingsStore:
    def __init__(self):
        self.data = {"profiles": {}, "pending": {}, "backups": {}}
    def load(self): return copy.deepcopy(self.data)
    def save(self, data): self.data = copy.deepcopy(data)


class LeagueSettingsService:
    """Every read/modify/write operation is serialized by NativeClient.exclusive."""
    def __init__(self, store=None, client_factory=None):
        self.store = store or LeagueSettingsStore()
        self.client_factory = client_factory or (lambda: find_client("lol"))
        self.failed_owners = set()

    @contextmanager
    def _client(self):
        client = self.client_factory()
        try:
            yield client
        finally:
            client.session.close()

    def _cache(self, data, record):
        owner = record["owner"]
        previous = data["profiles"].get(owner, {})
        if previous.get("snapshot") != record["snapshot"] or previous.get("name") != record["name"]:
            # Existing requests made from this same basic snapshot can gain
            # the previously missing extras when the source is opened again.
            if "extra" in record["snapshot"] and "extra" not in previous.get("snapshot", {}):
                for request in data["pending"].values():
                    requested = request.get("snapshot", {})
                    same_source = request.get("source_owner") == owner or request.get("source") == previous.get("name")
                    if (same_source and "extra" not in requested and all(
                            requested.get(k) == record["snapshot"].get(k) for k in ("game", "input"))):
                        requested["extra"] = copy.deepcopy(record["snapshot"]["extra"])
            data["profiles"][owner] = {"name": record["name"], "snapshot": record["snapshot"], "updated_at": time.time()}
            self.store.save(data)

    def capture(self, accounts):
        with self._client() as client:
            record = read_settings(client)
        if record["owner"] not in {str(a.get("puuid") or "").casefold() for a in accounts}:
            return None
        data = self.store.load()
        # Never turn a half-applied destination into a new source.
        if record["owner"] in data["pending"]:
            raise DataError("Сначала завершите или отмените ожидающий перенос для исходного аккаунта.")
        self._cache(data, record)
        return record

    def prepare_switch(self, target, accounts, native_owner):
        data = self.store.load()
        if native_owner and str(native_owner).casefold() == str(target.get("puuid") or "").casefold():
            return None  # Opening the current account does not replace its settings.
        if str(native_owner or "").casefold() in data["pending"]:
            raise DataError("Сначала завершите или отмените ожидающий перенос для исходного аккаунта.")
        try:
            with self._client() as client:
                record = read_settings(client)
        except DataError:
            record = None
        if record is None and not native_owner:
            return None  # No signed-in source exists; retain the target's own settings.
        if record:
            if native_owner and record["owner"] != str(native_owner).casefold():
                raise DataError("В League и Riot Client открыты разные аккаунты. Переключение остановлено.")
            if record["owner"] not in {str(a.get("puuid") or "").casefold() for a in accounts}:
                raise DataError("Добавьте исходный аккаунт League в Riot SDA перед переносом настроек.")
            if record["owner"] in data["pending"]:
                raise DataError("Сначала завершите или отмените ожидающий перенос для исходного аккаунта.")
            self._cache(data, record)
        if record and record["owner"] == str(target.get("puuid") or "").casefold():
            return None
        if not record:
            profile = data["profiles"].get(str(native_owner or "").casefold())
            if not profile:
                raise DataError("Откройте League на исходном аккаунте, чтобы сохранить его настройки перед переключением.")
            record = {**profile, "owner": str(native_owner).casefold()}
        return {"snapshot": validate_snapshot(record["snapshot"]), "source": record["name"],
                "source_owner": record["owner"], "reason": "switch"}

    def commit_switch(self, target, prepared):
        data = self.store.load()
        owner = str(target.get("puuid") or "").casefold()
        if prepared:
            original = data["pending"].get(owner, {}).get("original")
            data["pending"][owner] = {**prepared, "created_at": time.time()}
            if original:
                data["pending"][owner]["original"] = original
            self.store.save(data)

    def queue_all(self, source_owner, accounts):
        data = self.store.load()
        source_owner = str(source_owner).casefold()
        profile = data["profiles"].get(source_owner)
        if not profile:
            raise DataError("Сначала откройте League на исходном аккаунте: Riot SDA сохранит его настройки.")
        snapshot = validate_snapshot(profile["snapshot"])
        count = 0
        for owner in {str(a.get("puuid") or "").casefold() for a in accounts} - {"", source_owner}:
            original = data["pending"].get(owner, {}).get("original")
            data["pending"][owner] = {"snapshot": copy.deepcopy(snapshot), "source": profile["name"],
                                      "source_owner": source_owner, "reason": "copy", "created_at": time.time()}
            if original:
                data["pending"][owner]["original"] = original
            count += 1
        if not count:
            raise DataError("Нет других аккаунтов с подтверждённым ID для переноса.")
        self.store.save(data)
        self.failed_owners.difference_update(data["pending"])
        return count

    def cancel_pending(self):
        data = self.store.load()
        data["pending"] = {}
        self.store.save(data)
        self.failed_owners.clear()

    def queue_restore(self, owner):
        owner = str(owner).casefold()
        data = self.store.load()
        backup = data["backups"].get(owner)
        if not backup:
            raise DataError("Для этого аккаунта пока нет копии перед переносом.")
        data["pending"][owner] = {"snapshot": validate_snapshot(backup["snapshot"]), "source": "Резервная копия",
                                  "reason": "restore", "created_at": time.time()}
        self.store.save(data)
        self.failed_owners.discard(owner)

    def poll(self, accounts):
        with self._client() as client:
            return self._poll_client(client, accounts)

    def _poll_client(self, client, accounts):
        record = read_settings(client)
        owner = record["owner"]
        if owner not in {str(a.get("puuid") or "").casefold() for a in accounts}:
            return ""
        data = self.store.load()
        pending = data["pending"].get(owner)
        if not pending:
            self._cache(data, record)
            return ""
        if pending.get("error") or owner in self.failed_owners:
            return ""
        if client.get("/lol-gameflow/v1/gameflow-phase") not in ("None", "Lobby"):
            return ""
        # This durable backup also survives an interrupted or partially applied transfer.
        if "original" not in pending:
            pending["original"] = record["snapshot"]
            if pending.get("reason") != "restore":
                data["backups"][owner] = {"snapshot": record["snapshot"], "name": record["name"], "updated_at": time.time()}
            self.store.save(data)
        try:
            saved = apply_settings(client, owner, pending["snapshot"])
        except DataError as exc:
            # Retain the request and its original backup; retry only after a new user request.
            pending["error"] = str(exc)
            self.failed_owners.add(owner)
            message = str(exc)
            try:
                self.store.save(data)
            except DataError as storage_error:
                message += "\n" + str(storage_error)
            try:
                apply_settings(client, owner, pending["original"])
            except DataError:
                pass
            raise SettingsApplyError(message) from None
        data["pending"].pop(owner)
        data["profiles"][owner] = {"name": record["name"], "snapshot": saved, "updated_at": time.time()}
        self.store.save(data)
        message = ("Настройки League перенесены: " if "extra" in pending["snapshot"] else
                   "Настройки из старой копии перенесены (без магазина и палитры): ")
        return message + record["name"]


class LeagueSettingsManager(QObject):
    changed = pyqtSignal()
    completed = pyqtSignal(str)
    failed = pyqtSignal(str)
    _finished = pyqtSignal(dict)

    def __init__(self, parent=None, enabled=True, service=None, native=None):
        super().__init__(parent)
        self.enabled = enabled
        self.service = service or LeagueSettingsService(store=None if enabled else MemoryLeagueSettingsStore())
        self.native = native or NativeClient()
        self.accounts = []
        self.busy = False
        self.stopped = False
        self._finished.connect(self._apply)
        self.timer = QTimer(self)
        self.timer.setInterval(5000)
        self.timer.timeout.connect(self.poll)
        if enabled:
            self.timer.start()

    def set_accounts(self, accounts):
        self.accounts = copy.deepcopy(accounts)

    def poll(self):
        if self.enabled and not self.busy and not self.stopped:
            self._run("poll")

    def transfer(self, owner): self._run("transfer", owner)
    def restore(self, owner): self._run("restore", owner)
    def cancel_pending(self): self._run("cancel")
    def capture(self): self._run("capture")

    def _run(self, operation, owner=None):
        if self.busy or self.stopped:
            if operation != "poll": self.failed.emit("Дождитесь завершения операции с настройками League.")
            return
        self.busy = True
        self.changed.emit()
        accounts = copy.deepcopy(self.accounts)
        def worker():
            result = {"operation": operation}
            try:
                with self.native.exclusive():
                    if self.stopped: return
                    if operation == "poll":
                        # LeagueClient.exe is the launcher and is required for LCU.
                        # The service checks gameflow before every settings write.
                        result["message"] = self.service.poll(accounts)
                    elif operation == "capture":
                        if not self.service.capture(accounts): raise DataError("В League открыт аккаунт, которого нет в Riot SDA.")
                        result["message"] = "Копия текущих настроек League обновлена"
                    elif operation == "transfer":
                        # Refresh the source only when it is the currently open League owner.
                        try: self.service.capture(accounts)
                        except DataError: pass
                        count = self.service.queue_all(owner, accounts)
                        result["message"] = f"Перенос назначен для {count} аккаунтов. Настройки применятся при входе в League."
                    elif operation == "restore":
                        self.service.queue_restore(owner)
                        result["message"] = "Восстановление настроек назначено на следующий вход в League"
                    elif operation == "cancel":
                        self.service.cancel_pending()
                        result["message"] = "Ожидающие переносы настроек отменены"
            except (DataError, SwitchError) as exc:
                if operation != "poll": result["error"] = str(exc)
                elif isinstance(exc, SettingsApplyError): result["error"] = str(exc)
            except Exception:
                if operation != "poll": result["error"] = "Не удалось выполнить операцию с настройками League. Копии сохранены."
            finally:
                self._finished.emit(result)
        self.thread = threading.Thread(target=worker, daemon=False, name="league-settings")
        self.thread.start()

    def _apply(self, result):
        self.busy = False
        if self.stopped: return
        self.changed.emit()
        if result.get("error"): self.failed.emit(result["error"])
        elif result.get("message"): self.completed.emit(result["message"])

    def stop(self):
        self.stopped = True
        self.timer.stop()
