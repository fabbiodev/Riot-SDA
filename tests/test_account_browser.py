import copy
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import requests
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.core.account_browser import (AccountBrowserManager, prepare_browser_session,
                                      AccountBrowserError, BrowserLoginRequired, _portal_page, browse_account)
from app.core.search import account_key
from app.core.sessions import SessionManager
from app.core.session_store import MemorySessionStore
from app.ui.main_window import MainWindow

ACCOUNT = {"name": "Owner#TEST", "puuid": "owner", "local_id": "local-owner"}
RECORD = {"puuid": "owner", "status": "ready", "generation": "generation",
          "sso": {"ssid": "synthetic-private-cookie", "unrelated": "excluded"}}


class BrowserSessionTests(unittest.TestCase):
    def fake_session(self):
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.cookies = requests.cookies.RequestsCookieJar()
        session.cookies.set("portal-session", "synthetic-portal-cookie", domain="account.riotgames.com", path="/")
        session.cookies.set("riot-wide", "shared", domain=".riotgames.com", path="/")
        session.cookies.set("exclude", "secret", domain="other.example", path="/")
        session.get.return_value = Mock(status_code=200, headers={})
        session.get.return_value.json.return_value = {"sub": "OWNER"}
        return session

    def test_normal_sso_checks_owner_and_only_transfers_scoped_cookies(self):
        session = self.fake_session()
        page = Mock(status_code=200, text='<meta name="csrf-token" content="synthetic-csrf">')
        before = copy.deepcopy(RECORD)
        with patch("app.core.account_browser.requests.Session", return_value=session), \
             patch("app.core.account_browser._portal_page", return_value=page) as portal:
            cookies = prepare_browser_session(ACCOUNT, RECORD)
        portal.assert_called_once_with(session)
        self.assertFalse(session.trust_env)
        session.get.assert_called_once()
        self.assertEqual(session.get.call_args.args[0], "https://account.riotgames.com/api/account/v1/user")
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        self.assertNotIn("Authorization", session.get.call_args.kwargs["headers"])
        self.assertEqual({c["name"] for c in cookies}, {"ssid", "portal-session", "riot-wide"})
        self.assertTrue(all(c["secure"] for c in cookies))
        self.assertEqual({c["domain"] for c in cookies}, {"auth.riotgames.com", "account.riotgames.com", ".riotgames.com"})
        self.assertEqual(next(c for c in cookies if c["name"] == "ssid")["domain"], "auth.riotgames.com")
        self.assertEqual(RECORD, before)

    def test_cookie_domains_paths_and_prefixes_are_preserved_without_sharing(self):
        session = self.fake_session()
        session.cookies.set("same-name", "account", domain="account.riotgames.com", path="/settings")
        session.cookies.set("same-name", "auth", domain="auth.riotgames.com", path="/")
        session.cookies.set("__Host-local", "host", domain="account.riotgames.com", path="/")
        session.cookies.set("exclude", "secret", domain="evilriotgames.com", path="/")
        page = Mock(status_code=200, text='<meta name="csrf-token" content="synthetic-csrf">')
        with patch("app.core.account_browser.requests.Session", return_value=session), \
             patch("app.core.account_browser._portal_page", return_value=page):
            result = prepare_browser_session(ACCOUNT, RECORD)
        copies = [c for c in result if c["name"] == "same-name"]
        self.assertEqual({(c["domain"], c["path"], c["value"]) for c in copies},
                         {("account.riotgames.com", "/settings", "account"), ("auth.riotgames.com", "/", "auth")})
        host = next(c for c in result if c["name"] == "__Host-local")
        self.assertEqual(host["url"], "https://account.riotgames.com/")
        self.assertNotIn("domain", host)
        self.assertFalse(any(c["name"] == "exclude" for c in result))

    def test_missing_expired_forgotten_and_foreign_sessions_never_send_credentials(self):
        for record in ({}, dict(RECORD, puuid="other"), dict(RECORD, status="forgotten"),
                       dict(RECORD, sso={}), dict(RECORD, cookie_expires_at=time.time()-1)):
            with patch("app.core.account_browser.requests.Session") as constructor:
                with self.assertRaises(BrowserLoginRequired):
                    prepare_browser_session(ACCOUNT, record)
                constructor.assert_not_called()

    def test_wrong_owner_and_network_errors_do_not_disclose_secrets(self):
        page = Mock(status_code=200, text='<meta name="csrf-token" content="synthetic-csrf">')
        session = self.fake_session()
        session.get.return_value.json.return_value = {"sub": "other"}
        with patch("app.core.account_browser.requests.Session", return_value=session), \
             patch("app.core.account_browser._portal_page", return_value=page):
            with self.assertRaises(AccountBrowserError):
                prepare_browser_session(ACCOUNT, RECORD)
            session.get.side_effect = requests.ConnectionError("synthetic-private-cookie")
            with self.assertRaises(AccountBrowserError) as error:
                prepare_browser_session(ACCOUNT, RECORD)
            self.assertNotIn("synthetic-private-cookie", str(error.exception))
            session.get.side_effect = None
            session.get.return_value.status_code = 401
            with self.assertRaises(BrowserLoginRequired):
                prepare_browser_session(ACCOUNT, RECORD)

    def test_current_riot_login_redirect_requires_login_and_unknown_hosts_are_rejected(self):
        session = Mock()
        for location, error in (("https://authenticate.riotgames.com/?client_id=accountodactyl-prod", BrowserLoginRequired),
                                ("https://other.example/", AccountBrowserError),
                                ("http://auth.riotgames.com/", AccountBrowserError),
                                ("https://auth.riotgames.com:8443/", AccountBrowserError)):
            session.get.return_value = Mock(status_code=302, headers={"Location": location})
            session.get.reset_mock()
            with self.assertRaises(error):
                _portal_page(session)
            self.assertEqual(session.get.call_count, 1)

    def test_browser_uses_private_context_and_closes_when_cancelled(self):
        import sys
        from types import SimpleNamespace
        playwright = Mock()
        browser = playwright.chromium.launch.return_value
        context = browser.new_context.return_value
        page = context.new_page.return_value
        context.pages = [page]
        cancel = threading.Event()
        opened = Mock()
        page.wait_for_timeout.side_effect = lambda _: cancel.set()
        engine = Mock()
        engine.__enter__ = Mock(return_value=playwright)
        engine.__exit__ = Mock(return_value=False)
        module = SimpleNamespace(sync_playwright=Mock(return_value=engine), Error=RuntimeError)
        cookies = [{"name": "ssid", "value": "private", "domain": "auth.riotgames.com", "path": "/"}]
        with patch.dict(sys.modules, {"patchright.sync_api": module}), \
             patch("app.core.account_browser.prepare_browser_session", return_value=cookies), \
             patch("app.core.account_browser._use_bundled_chromium"):
            browse_account(ACCOUNT, RECORD, cancel.is_set, threading.Event(), opened)
        playwright.chromium.launch.assert_called_once_with(headless=False)
        playwright.chromium.launch_persistent_context.assert_not_called()
        browser.new_context.assert_called_once_with(no_viewport=True)
        context.add_cookies.assert_called_once_with(cookies)
        context.cookies.assert_not_called()
        context.clear_cookies.assert_not_called()
        page.goto.assert_called_once_with("https://account.riotgames.com/", wait_until="domcontentloaded", timeout=45000)
        browser.close.assert_called_once()


class BrowserManagerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.sessions = SessionManager(store=MemorySessionStore(), autostart=False)
        self.key = account_key(ACCOUNT)
        self.sessions.sessions[self.key] = copy.deepcopy(RECORD)
        self.manager = AccountBrowserManager(self.sessions)
        self.manager.set_accounts([ACCOUNT])

    def tearDown(self):
        self.manager.stop()
        self.sessions.stop()
        self.manager.deleteLater()
        self.sessions.deleteLater()
        self.app.processEvents()

    def test_repeat_click_focuses_and_revoked_or_removed_accounts_cancel_browser(self):
        with patch("app.core.account_browser.threading.Thread") as thread:
            self.manager.open(ACCOUNT)
            job = self.manager.jobs[self.key]
            self.manager.open(ACCOUNT)
        self.assertEqual(thread.call_count, 1)
        self.assertTrue(job["focus"].is_set())
        self.sessions.sessions[self.key]["generation"] = "new"
        self.sessions.changed.emit()
        self.assertTrue(job["cancel"].is_set())
        self.assertFalse(self.manager.jobs)
        with patch("app.core.account_browser.threading.Thread"):
            self.manager.open(ACCOUNT)
        job = self.manager.jobs[self.key]
        self.manager.set_accounts([])
        self.assertTrue(job["cancel"].is_set())

    def test_accounts_are_independent_and_late_results_do_not_affect_new_window(self):
        other = {"name": "Other#TEST", "puuid": "other", "local_id": "other"}
        other_key = account_key(other)
        self.sessions.sessions[other_key] = dict(RECORD, puuid="other")
        self.manager.set_accounts([ACCOUNT, other])
        with patch("app.core.account_browser.threading.Thread"):
            self.manager.open(ACCOUNT)
            self.manager.open(other)
        first, second = self.manager.jobs[self.key], self.manager.jobs[other_key]
        self.assertIsNot(first["cancel"], second["cancel"])
        self.sessions.sessions[self.key]["status"] = "forgotten"
        self.sessions.changed.emit()
        self.assertTrue(first["cancel"].is_set())
        self.assertFalse(second["cancel"].is_set())
        failed = Mock()
        self.manager.failed.connect(failed)
        self.manager._apply({"key": self.key, "id": first["id"], "phase": "error", "message": "stale"})
        failed.assert_not_called()

    def test_worker_reports_open_close_and_requires_login_without_valid_sso(self):
        opened, login = Mock(), Mock()
        self.manager.opened.connect(opened)
        self.manager.login_required.connect(login)
        self.manager.opener = lambda account, record, cancelled, focus, notify: notify()
        self.manager.open(ACCOUNT)
        for _ in range(100):
            self.app.processEvents()
            if not self.manager.jobs:
                break
            QTest.qWait(5)
        opened.assert_called_once_with(self.key)
        self.assertFalse(self.manager.jobs)
        self.sessions.sessions[self.key]["status"] = "login"
        self.manager.open(ACCOUNT)
        login.assert_called_once_with(self.key)

    def test_three_dot_action_opens_selected_account(self):
        with patch("app.ui.main_window.FcmService"), patch("app.ui.main_window.save_accounts"):
            win = MainWindow(accounts=[copy.deepcopy(ACCOUNT)], start_services=False)
            with patch.object(win.account_browser, "open") as opener:
                win.dashboard.browser_action.trigger()
            opener.assert_called_once_with(win.accounts[0])
            self.assertTrue(win.dashboard.browser_action.isEnabled())
            win.timer.stop()
            win.account_browser.stop()
            win._stop_rank_refresh()
            win.deleteLater()
            self.app.processEvents()

    def test_browser_reopens_only_after_login_to_the_requested_owner(self):
        with patch("app.ui.main_window.FcmService"), patch("app.ui.main_window.save_accounts"):
            win = MainWindow(accounts=[copy.deepcopy(ACCOUNT)], start_services=False)
            key = account_key(win.accounts[0])
            win._pending_portal_login = (key, "owner")
            with patch.object(win.account_browser, "open") as opener:
                win._on_login_result({"kind": "success", "mode": "session", "target_key": key,
                                      "puuid": "owner", "name": ACCOUNT["name"],
                                      "qr_session": {"ssid": "new-synthetic-cookie"}})
            opener.assert_called_once_with(win.accounts[0])
            self.assertIsNone(win._pending_portal_login)
            win._pending_portal_login = (key, "owner")
            with patch.object(win.account_browser, "open") as opener:
                win._on_login_result({"kind": "cancelled"})
            opener.assert_not_called()
            self.assertIsNone(win._pending_portal_login)
            win.timer.stop()
            win.account_browser.stop()
            win._stop_rank_refresh()
            win.deleteLater()
            self.app.processEvents()
