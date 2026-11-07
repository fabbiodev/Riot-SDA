import copy
import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication

from app.api.account_identity import fetch_account_identity, IdentityError
from app.core.account_identity import AccountIdentityManager
from app.core.account_details import AccountDetailsManager, MemoryDetailsStore
from app.core.search import account_key, account_matches
from app.core.session_store import MemorySessionStore
from app.core.sessions import SessionManager
from app.ui.main_window import MainWindow


ACCOUNT = {"name": "Old Name#OLD", "puuid": "owner", "local_id": "stable",
           "login": "unchanged-login", "league_region": "EUW",
           "games": {"lol": {"region": "EUW", "riot_id": "Old Name#OLD", "ranks": {"solo": {"status": "unranked"}}},
                     "valorant": {"region": "EU", "riot_id": "Old Name#OLD"}}}


class IdentityApiTests(unittest.TestCase):
    def fetch(self, data, status=200, headers=None):
        response = Mock(status_code=status, headers=headers or {})
        response.json.return_value = data
        with patch("app.api.account_identity.requests.Session") as constructor:
            session = constructor.return_value.__enter__.return_value
            session.get.return_value = response
            result = fetch_account_identity(ACCOUNT, "synthetic-token")
            self.assertFalse(session.trust_env)
            session.get.assert_called_once_with("https://auth.riotgames.com/userinfo",
                headers={"Authorization": "Bearer synthetic-token"}, timeout=(5, 15), allow_redirects=False)
            return result

    def test_current_name_tag_and_platform_come_from_verified_owner(self):
        self.assertEqual(self.fetch({"sub": "OWNER", "acct": {"game_name": "New Name", "tag_line": "NEW"},
                                     "lol": {"cpid": "NA1"}}),
                         {"riot_id": "New Name#NEW", "league_region": "NA"})

    def test_missing_platform_does_not_discard_valid_rename(self):
        self.assertEqual(self.fetch({"sub": "owner", "acct": {"game_name": "New", "tag_line": "TAG"}}),
                         {"riot_id": "New#TAG"})

    def test_missing_or_malformed_alias_still_allows_confirmed_platform(self):
        self.assertEqual(self.fetch({"sub": "owner", "acct": {"game_name": "Invalid\n", "tag_line": "TAG"},
                                     "lol": {"cpid": "KR"}}), {"league_region": "KR"})

    def test_wrong_owner_and_malformed_responses_are_rejected(self):
        for data in ({"sub": "other", "acct": {"game_name": "Wrong", "tag_line": "TAG"}},
                     [], {"sub": "owner"}, {"sub": "owner", "acct": {"game_name": "x#y", "tag_line": "tag"}}):
            with self.subTest(data=data), self.assertRaises(IdentityError):
                self.fetch(data)

    def test_rate_limits_and_redirects_are_not_treated_as_identity(self):
        with self.assertRaises(IdentityError) as raised:
            self.fetch({}, 429, {"Retry-After": "90000"})
        self.assertEqual(raised.exception.retry_after, 86400)
        with self.assertRaises(IdentityError):
            self.fetch({}, 302)


class FakeSessions(QObject):
    ready = pyqtSignal(str, str)

    def __init__(self):
        super().__init__()
        self.sessions = {account_key(ACCOUNT): {"puuid": "owner", "generation": "first", "status": "ready"}}

    def token(self, key):
        record = self.sessions.get(key, {})
        return "synthetic-token" if record.get("status") == "ready" else None


class IdentityManagerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.sessions = FakeSessions()
        self.clock = [100.0]
        self.manager = AccountIdentityManager(self.sessions, enabled=False, now=lambda: self.clock[0])
        self.manager.set_accounts([ACCOUNT])
        self.changed = Mock()
        self.manager.updated.connect(self.changed)
        self.thread = patch("app.core.account_identity.threading.Thread").start()

    def tearDown(self):
        self.manager.stop()
        self.manager.deleteLater()
        self.app.processEvents()
        patch.stopall()

    def request(self):
        key = account_key(ACCOUNT)
        self.assertTrue(self.manager.request(key))
        job = self.thread.call_args.kwargs['args'][2]
        return {**job, "data": {"riot_id": "New#NEW", "league_region": "NA"}}

    def test_poll_checks_every_five_minutes_and_after_new_session_generation(self):
        result = self.request()
        self.manager._apply(result)
        self.manager.enabled = True
        self.clock[0] += 299
        self.manager.poll()
        self.assertEqual(self.thread.call_count, 1)
        self.clock[0] += 1
        self.manager.poll()
        self.assertEqual(self.thread.call_count, 2)
        job = self.thread.call_args.kwargs['args'][2]
        self.manager._apply({**job, "data": {"riot_id": "New#NEW"}})
        self.clock[0] += 3
        self.sessions.sessions[account_key(ACCOUNT)]['generation'] = 'second'
        self.manager.poll()
        self.assertEqual(self.thread.call_count, 3)

    def test_removed_renamed_replaced_and_forgotten_accounts_reject_inflight_data(self):
        for change in ['removed', 'renamed', 'owner', 'generation', 'forgotten', 'stopped']:
            with self.subTest(change=change):
                self.manager.stopped = False
                self.manager.next_request = 0
                self.manager.set_accounts([ACCOUNT])
                record = self.sessions.sessions[account_key(ACCOUNT)]
                record.update(puuid='owner', generation='first', status='ready')
                result = self.request()
                if change == 'removed': self.manager.set_accounts([])
                if change == 'renamed': self.manager.set_accounts([{**ACCOUNT, 'name': 'Manual#EDIT'}])
                if change == 'owner': record['puuid'] = 'other'
                if change == 'generation': record['generation'] = 'second'
                if change == 'forgotten': record['status'] = 'forgotten'
                if change == 'stopped': self.manager.stop()
                self.manager._apply(result)
        self.changed.assert_not_called()

    def test_rate_limit_stops_other_background_identity_requests(self):
        result = self.request()
        self.manager._apply({k:v for k,v in {**result, 'retry_after':120}.items() if k!='data'})
        self.manager.enabled = True
        self.clock[0] += 119
        self.manager.poll()
        self.assertEqual(self.thread.call_count, 1)
        self.clock[0] += 1
        self.manager.poll()
        self.assertEqual(self.thread.call_count, 2)

    def test_missing_or_wrong_owner_session_does_not_start_request(self):
        record = self.sessions.sessions[account_key(ACCOUNT)]
        record['puuid'] = 'other'
        self.assertFalse(self.manager.request(account_key(ACCOUNT)))
        record.update(puuid='owner', status='forgotten')
        self.assertFalse(self.manager.request(account_key(ACCOUNT)))
        self.thread.assert_not_called()


class IdentityWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.saved = patch('app.ui.main_window.save_accounts').start()
        patch('app.ui.main_window.FcmService').start()
        self.win = MainWindow(accounts=[copy.deepcopy(ACCOUNT)], start_services=False)
        self.key = account_key(ACCOUNT)
        self.win.sessions.sessions[self.key] = {'puuid':'owner', 'generation':'first', 'status':'ready', 'name':ACCOUNT['name']}
        self.result = {'key':self.key, 'owner':'owner', 'generation':'first', 'lookup_name':ACCOUNT['name'],
                       'data':{'riot_id':'New Name#NEW', 'league_region':'NA'}}

    def tearDown(self):
        self.win.account_identity.stop()
        self.win._stop_rank_refresh()
        self.win.timer.stop()
        self.win.deleteLater()
        self.app.processEvents()
        patch.stopall()

    def test_rename_and_transfer_update_search_games_and_session_without_changing_selection(self):
        selection = self.win.dashboard.selected_key
        with patch.object(self.win, '_queue_rank_refresh') as ranks:
            self.win._rank_auto_enabled = True
            self.win._on_account_identity(self.result)
            ranks.assert_called_once()
        a = self.win.accounts[0]
        self.assertEqual(a['name'], 'New Name#NEW')
        self.assertEqual(a['login'], 'unchanged-login')
        self.assertTrue(account_matches(a, 'new name new'))
        self.assertEqual(a['games']['valorant']['riot_id'], a['name'])
        self.assertEqual(a['games']['valorant']['region'], 'EU')
        self.assertEqual(a['games']['lol']['region'], 'NA')
        self.assertNotIn('ranks', a['games']['lol'])
        self.assertEqual(self.win.sessions.sessions[self.key]['name'], a['name'])
        self.assertEqual(self.win.dashboard.selected_key, selection)
        self.saved.assert_called_once()

    def test_manual_route_is_preserved_and_missing_identity_fields_do_not_erase_metadata(self):
        a = self.win.accounts[0]
        a['api_routes'] = {'lol':'EUW', 'lol_manual':True}
        self.result['data'] = {'league_region':'NA'}
        self.win._on_account_identity(self.result)
        self.assertEqual(a['name'], ACCOUNT['name'])
        self.assertEqual(a['league_region'], 'NA')
        self.assertEqual(a['api_routes'], {'lol':'EUW', 'lol_manual':True})

    def test_old_generation_never_changes_profile(self):
        self.result['generation'] = 'old'
        self.win._on_account_identity(self.result)
        self.assertEqual(self.win.accounts[0]['name'], ACCOUNT['name'])
        self.saved.assert_not_called()

    def test_alias_update_keeps_personal_data_refresh_timestamp(self):
        details = self.win.account_details
        details.put_login(ACCOUNT, {'account_riot_id':ACCOUNT['name'], 'birthday':'1990-01-01'})
        before = details.get(ACCOUNT)['updated_at']
        self.win._on_account_identity(self.result)
        after = details.get(self.win.accounts[0])
        self.assertEqual(after['updated_at'], before)
        self.assertEqual(after['riot']['account_riot_id'], 'New Name#NEW')
        self.assertEqual(after['riot']['birthday'], '1990-01-01')
