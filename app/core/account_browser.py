"""Open the selected Riot account in an isolated, temporary browser context."""

import copy
import threading
import time
import uuid
from urllib.parse import urljoin, urlsplit

import requests
from PyQt6.QtCore import QObject, pyqtSignal

from app.api.account_details import (PORTAL, _response_json, page_csrf,
                                     same_owner as response_owner, AccountDetailsError)
from app.api.riot_api import SSO_COOKIE_NAMES, _riot_api_headers
from app.core.patchright_login import _use_bundled_chromium
from app.core.search import account_key
from app.core.sessions import same_owner, timestamp


class BrowserLoginRequired(Exception):
    pass


class AccountBrowserError(Exception):
    pass


def _riot_domain(domain):
    domain = (domain or "").lstrip(".").lower()
    return domain == "riotgames.com" or domain.endswith(".riotgames.com")


def _portal_page(session):
    url = PORTAL + "/"
    for _ in range(8):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443)
                or parsed.hostname not in ("account.riotgames.com", "auth.riotgames.com", "authenticate.riotgames.com")):
            raise AccountBrowserError("Riot перенаправил вход на неизвестный адрес.")
        # Riot's current sign-in UI is on this host. Do not turn an expired SSO
        # into an unexplained redirect error or open another account's browser.
        if parsed.hostname == "authenticate.riotgames.com":
            raise BrowserLoginRequired()
        response = session.get(url, timeout=(5, 15), allow_redirects=False)
        if response.status_code not in (301, 302, 303, 307, 308):
            return response
        location = response.headers.get("Location")
        if not location:
            break
        url = urljoin(url, location)
    raise AccountBrowserError("Riot не завершил вход в настройки аккаунта. Повторите позже.")


def prepare_browser_session(account, record):
    """Use normal Riot SSO; verify the owner before showing any personal page."""
    if not same_owner(account, record):
        raise BrowserLoginRequired()
    expiry = timestamp(record.get("cookie_expires_at"))
    sso = record.get("sso") or {}
    if (record.get("status") in ("login", "forgotten") or not sso.get("ssid")
            or (expiry and expiry <= time.time())):
        raise BrowserLoginRequired()
    try:
        with requests.Session() as session:
            session.trust_env = False
            for name, value in sso.items():
                if name in SSO_COOKIE_NAMES and isinstance(value, str) and value:
                    session.cookies.set(name, value, domain="auth.riotgames.com", path="/", secure=True)
            page = _portal_page(session)
            csrf = page_csrf(page.text)
            if page.status_code != 200 or not csrf:
                raise BrowserLoginRequired()
            response = session.get(PORTAL + "/api/account/v1/user", headers=_riot_api_headers(csrf),
                                   timeout=(5, 15), allow_redirects=False)
            if response.status_code in (401, 403):
                raise BrowserLoginRequired()
            user = _response_json(response)
            if not response_owner(account["puuid"], user):
                raise AccountBrowserError("Riot вернул другой аккаунт. Окно браузера не открыто.")
            cookies = []
            for cookie in session.cookies:
                domain = cookie.domain.lstrip(".").lower()
                if not _riot_domain(domain) or cookie.is_expired():
                    continue
                item = {"name": cookie.name, "value": cookie.value,
                                "domain": cookie.domain, "path": cookie.path or "/",
                                "secure": True, "httpOnly": cookie.has_nonstandard_attr("HttpOnly"),
                                "sameSite": cookie.get_nonstandard_attr("SameSite", "Lax")}
                if item["sameSite"] not in ("Lax", "Strict", "None"):
                    item["sameSite"] = "Lax"
                if cookie.expires:
                    item["expires"] = cookie.expires
                if cookie.name in SSO_COOKIE_NAMES:
                    item["httpOnly"] = True
                if cookie.name.startswith("__Host-"):
                    item.pop("domain")
                    item.pop("path")
                    item["url"] = "https://" + domain + "/"
                cookies.append(item)
            return cookies
    except requests.RequestException:
        raise AccountBrowserError("Не удалось связаться с Riot. Повторите открытие браузера.") from None
    except AccountDetailsError as exc:
        raise AccountBrowserError(str(exc)) from None


def browse_account(account, record, cancelled, focus, opened):
    cookies = prepare_browser_session(account, record)
    if cancelled():
        return
    _use_bundled_chromium()
    from patchright.sync_api import sync_playwright, Error

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            try:
                # Cookies stay in this context. Never use the user's default
                # browser profile, storage_state files, URLs or process args.
                context = browser.new_context(no_viewport=True)
                if cancelled():
                    return
                context.add_cookies(cookies)
                page = context.new_page()
                page.goto(PORTAL + "/", wait_until="domcontentloaded", timeout=45000)
                if cancelled():
                    return
                opened()
                while browser.is_connected() and context.pages and not cancelled():
                    if focus.is_set():
                        focus.clear()
                        context.pages[0].bring_to_front()
                    try:
                        context.pages[0].wait_for_timeout(250)
                    except Error:
                        if not browser.is_connected() or not context.pages:
                            break
                        raise
            finally:
                browser.close()
    except (BrowserLoginRequired, AccountBrowserError):
        raise
    except Exception:
        raise AccountBrowserError("Не удалось открыть браузер Riot. Проверьте установку приложения и повторите.") from None


class AccountBrowserManager(QObject):
    opened = pyqtSignal(str)
    failed = pyqtSignal(str)
    login_required = pyqtSignal(str)
    _event = pyqtSignal(dict)

    def __init__(self, sessions, parent=None, opener=None):
        super().__init__(parent)
        self.sessions = sessions
        self.opener = opener or browse_account
        self.accounts = {}
        self.jobs = {}
        self.stopped = False
        self._event.connect(self._apply)
        sessions.changed.connect(self._cancel_stale)

    def set_accounts(self, accounts):
        self.accounts = {account_key(a): copy.deepcopy(a) for a in accounts}
        self._cancel_stale()

    def _cancel_stale(self):
        for key, job in list(self.jobs.items()):
            current = self.accounts.get(key, {})
            record = self.sessions.sessions.get(key, {})
            if (current.get("puuid") != job["owner"] or not same_owner(current, record)
                    or record.get("generation") != job["generation"]
                    or record.get("status") in ("login", "forgotten")):
                job["cancel"].set()
                self.jobs.pop(key)

    def open(self, account):
        if self.stopped:
            return
        key = account_key(account)
        current = self.accounts.get(key)
        if not current or current.get("puuid") != account.get("puuid"):
            return
        self._cancel_stale()
        if key in self.jobs:
            self.jobs[key]["focus"].set()
            return
        record = copy.deepcopy(self.sessions.sessions.get(key, {}))
        expiry = timestamp(record.get("cookie_expires_at"))
        if (not same_owner(current, record) or record.get("status") in ("login", "forgotten")
                or not record.get("sso", {}).get("ssid") or (expiry and expiry <= time.time())):
            self.login_required.emit(key)
            return
        job = {"id": uuid.uuid4().hex, "owner": current.get("puuid"), "generation": record.get("generation"),
               "cancel": threading.Event(), "focus": threading.Event()}
        self.jobs[key] = job
        snapshot = copy.deepcopy(current)

        def emit(phase, **extra):
            if not job["cancel"].is_set():
                try:
                    self._event.emit({"key": key, "id": job["id"], "phase": phase, **extra})
                except RuntimeError:
                    pass  # The window was destroyed during shutdown.

        def worker():
            try:
                self.opener(snapshot, record, job["cancel"].is_set, job["focus"], lambda: emit("opened"))
                emit("closed")
            except BrowserLoginRequired:
                emit("login")
            except AccountBrowserError as exc:
                emit("error", message=str(exc))
            except Exception:
                emit("error", message="Не удалось открыть браузер выбранного аккаунта.")
        threading.Thread(target=worker, daemon=True).start()

    def _apply(self, result):
        self._cancel_stale()
        key, phase = result["key"], result["phase"]
        job = self.jobs.get(key)
        if self.stopped or not job or job["id"] != result["id"]:
            return
        if phase == "opened":
            self.opened.emit(key)
            return
        self.jobs.pop(key)
        if phase == "login":
            self.login_required.emit(key)
        elif phase == "error":
            self.failed.emit(result["message"])

    def stop(self):
        self.stopped = True
        for job in self.jobs.values():
            job["cancel"].set()
        self.jobs.clear()
