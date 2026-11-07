"""Periodic owner-checked metadata synchronization, independent of game clients."""

import copy
import threading
import time
import uuid

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from app.api.account_identity import fetch_account_identity, IdentityError
from app.core.search import account_key
from app.core.sessions import same_owner


class AccountIdentityManager(QObject):
    updated = pyqtSignal(dict)
    _finished = pyqtSignal(dict)
    CHECK_INTERVAL = 300

    def __init__(self, sessions, parent=None, enabled=True, fetcher=None, now=None):
        super().__init__(parent)
        self.sessions, self.enabled = sessions, enabled
        self.fetcher = fetcher or fetch_account_identity
        self.now = now or time.monotonic
        self.accounts, self.checked, self.jobs = {}, {}, {}
        self.stopped, self.next_request = False, 0
        self._finished.connect(self._apply)
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.poll)
        sessions.ready.connect(lambda *_: QTimer.singleShot(0, self.poll))
        if enabled:
            self.timer.start()

    def set_accounts(self, accounts):
        self.accounts = {account_key(a): copy.deepcopy(a) for a in accounts}
        self.checked = {key: value for key, value in self.checked.items() if key in self.accounts}
        if self.enabled:
            QTimer.singleShot(0, self.poll)

    def poll(self):
        if not self.enabled or self.stopped or self.jobs or self.now() < self.next_request:
            return
        for key, account in self.accounts.items():
            record = self.sessions.sessions.get(key, {})
            if not same_owner(account, record) or not self.sessions.token(key):
                continue
            generation, checked_at = self.checked.get(key, (None, float('-inf')))
            if record.get("generation") != generation or self.now() - checked_at >= self.CHECK_INTERVAL:
                self.request(key)
                break

    def request(self, key):
        if self.stopped or self.jobs or self.now() < self.next_request:
            return False
        account = self.accounts.get(key)
        record = self.sessions.sessions.get(key, {})
        token = self.sessions.token(key)
        if not account or not same_owner(account, record) or not token:
            return False
        job = {"key": key, "id": uuid.uuid4().hex, "owner": account["puuid"],
               "generation": record.get("generation"), "lookup_name": account.get("name")}
        self.jobs[key] = job["id"]
        threading.Thread(target=self._run, args=(copy.deepcopy(account), token, job), daemon=True).start()
        return True

    def _run(self, account, token, job):
        result = dict(job)
        try:
            result["data"] = self.fetcher(account, token)
        except IdentityError as exc:
            result["retry_after"] = exc.retry_after
        except Exception:
            result["retry_after"] = 60
        if not self.stopped:
            self._finished.emit(result)

    def _apply(self, result):
        key = result["key"]
        if self.jobs.get(key) != result["id"]:
            return
        self.jobs.pop(key)
        if self.stopped:
            return
        self.next_request = self.now() + max(2, result.get("retry_after", 0))
        account = self.accounts.get(key)
        record = self.sessions.sessions.get(key, {})
        if (not account or account.get("puuid") != result["owner"]
                or account.get("name") != result["lookup_name"] or not same_owner(account, record)
                or record.get("generation") != result["generation"]
                or record.get("status") in ("login", "forgotten")):
            return
        self.checked[key] = (result["generation"], self.now())
        if "data" in result:
            self.updated.emit(result)
        else:
            self.checked[key] = (result["generation"], self.now() - self.CHECK_INTERVAL + 60)

    def stop(self):
        self.stopped = True
        self.timer.stop()
