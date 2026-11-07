import copy
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QSettings
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from app.api.developer_api import DataError
from app.api.league_settings import read_settings, apply_settings, contains_settings, ENDPOINTS, SAVE, VOICE_PREFERENCES
from app.core.league_settings import (LeagueSettingsService, LeagueSettingsStore,
                                      MemoryLeagueSettingsStore, LeagueSettingsManager)
from app.ui.league_settings_dialog import ClientLaunchDialog, LeagueSettingsDialog
from app.core.application_lock import ApplicationLock

A = {"name": "Source#TEST", "puuid": "owner-a", "local_id": "a"}
B = {"name": "Target#TEST", "puuid": "owner-b", "local_id": "b"}
C = {"name": "Third#TEST", "puuid": "owner-c", "local_id": "c"}
SETTINGS = {"game": {"HUD": {"MinimapScale": 1.25}, "Volume": {"MasterVolume": 0.7}},
            "input": {"GameEvents": {"evtPlayerMoveClick": "[Button 2]"}}}
OLD = {"game": {"HUD": {"MinimapScale": 0.5}, "Volume": {"MasterVolume": 0.1}},
       "input": {"GameEvents": {"evtPlayerMoveClick": "[Button 3]"}}}


class FakeLCU:
    port = 12345
    password = "synthetic-local-secret"
    def __init__(self, owner="owner-a", snapshot=None):
        self.owner = owner
        self.phase = "Lobby"
        self.ready = True
        self.values = copy.deepcopy(snapshot or SETTINGS)
        self.session = Mock()
        self.session.request.side_effect = self.request
        self.writes = []
        self.fail_input = False
        self.save_ok = True

    def get(self, path):
        if path.endswith("/current-summoner"):
            return {"puuid": self.owner, "gameName": "Source" if self.owner == "owner-a" else "Target", "tagLine": "TEST"}
        if path.endswith("/ready"): return self.ready
        if path.endswith("gameflow-phase"): return self.phase
        if path == VOICE_PREFERENCES: return {"data": {"pushToTalkTeamKey": "[c]"}, "schemaVersion": 1}
        for key, endpoint in ENDPOINTS.items():
            if path == endpoint: return copy.deepcopy(self.values[key])
        raise AssertionError(path)

    def request(self, method, url, **kwargs):
        self.writes.append((method, url, copy.deepcopy(kwargs)))
        for key, endpoint in ENDPOINTS.items():
            if url.endswith(endpoint):
                if key == "input" and self.fail_input:
                    self.fail_input = False
                    return Mock(status_code=500)
                self.values[key] = copy.deepcopy(kwargs["json"])
        r = Mock(status_code=200)
        r.json.return_value = self.save_ok if url.endswith(SAVE) else {}
        return r


class SettingsApiTests(unittest.TestCase):
    def test_roundtrip_uses_only_owner_checked_loopback_settings_endpoints(self):
        c = FakeLCU(owner="owner-b", snapshot=OLD)
        self.assertEqual(apply_settings(c, B["puuid"], SETTINGS), SETTINGS)
        self.assertEqual(len(c.writes), 4)
        for method, url, options in c.writes:
            self.assertTrue(url.startswith("https://127.0.0.1:12345/"))
            self.assertFalse(options["allow_redirects"])
            self.assertFalse(options["verify"])
            self.assertEqual(options["auth"], ("riot", "synthetic-local-secret"))

    def test_wrong_owner_unready_client_and_live_game_do_not_write(self):
        for owner, ready, phase in [("wrong", True, "Lobby"), (B["puuid"], False, "Lobby"),
                                     (B["puuid"], True, "InProgress"), (B["puuid"], True, "ChampSelect")]:
            c = FakeLCU(owner=owner)
            c.ready, c.phase = ready, phase
            with self.subTest(owner=owner, ready=ready, phase=phase), self.assertRaises(DataError):
                apply_settings(c, B["puuid"], SETTINGS)
            self.assertEqual(c.writes, [])

    def test_owner_switch_between_reads_and_writes_cannot_overwrite_new_owner(self):
        c = FakeLCU(owner=B["puuid"])
        original = c.request
        def request(method, url, **kwargs):
            response = original(method, url, **kwargs)
            c.owner = "someone-else"
            return response
        c.session.request.side_effect = request
        with self.assertRaises(DataError): apply_settings(c, B["puuid"], SETTINGS)
        self.assertEqual(len(c.writes), 1)

    def test_failed_save_and_incomplete_settings_are_not_reported_as_success(self):
        c = FakeLCU(owner=B["puuid"])
        c.save_ok = False
        with self.assertRaises(DataError): apply_settings(c, B["puuid"], SETTINGS)
        with self.assertRaises(DataError): apply_settings(c, B["puuid"], {"game": {}})

    def test_lcu_float_rounding_and_explicit_unbound_keys_are_equivalent(self):
        expected = {"game": {"HUD": {"MinimapScale": 1.7100000381469727}},
                    "input": {"GameEvents": {"evtPushToTalk": "", "evtShowCharacterMenu": "[c]"}}}
        actual = {"game": {"HUD": {"MinimapScale": 1.7100000381469729}},
                  "input": {"GameEvents": {"evtPushToTalk": "[<Unbound>]", "evtShowCharacterMenu": "[c]"}}}
        self.assertTrue(contains_settings(actual, expected))
        actual["input"]["GameEvents"]["evtShowCharacterMenu"] = "[<Unbound>]"
        self.assertFalse(contains_settings(actual, expected))
        actual["input"]["GameEvents"]["evtShowCharacterMenu"] = "[c]"
        actual["game"]["HUD"]["MinimapScale"] = 1.7
        self.assertFalse(contains_settings(actual, expected))

    def test_event_bindings_are_cleared_before_new_keys_and_empty_values_are_disabled(self):
        c = FakeLCU(owner=B["puuid"])
        desired = copy.deepcopy(SETTINGS)
        desired["input"]["GameEvents"].update(evtPushToTalkTeam="", evtShowCharacterMenu="[c]")
        desired["input"]["WASD"] = {"evtPushToTalkTeam": ""}
        apply_settings(c, B["puuid"], desired)
        clear, set_bindings = [w for w in c.writes if w[1].endswith(ENDPOINTS["input"])]
        self.assertEqual(clear[2]["json"]["GameEvents"]["evtShowCharacterMenu"], "[<Unbound>]")
        self.assertEqual(set_bindings[2]["json"]["GameEvents"]["evtShowCharacterMenu"], "[c]")
        self.assertEqual(set_bindings[2]["json"]["GameEvents"]["evtPushToTalkTeam"], "[<Unbound>]")
        self.assertEqual(clear[2]["json"]["WASD"]["evtPushToTalkTeam"], "[<Unbound>]")
        self.assertEqual(set_bindings[2]["json"]["WASD"]["evtPushToTalkTeam"], "[<Unbound>]")
        voice = [w for w in c.writes if w[1].endswith(VOICE_PREFERENCES)]
        self.assertEqual(voice[0][2]["json"]["data"]["pushToTalkTeamKey"], "[<Unbound>]")
        self.assertLess(c.writes.index(voice[0]), c.writes.index(clear))

    def test_voice_preferences_cannot_restore_an_old_key_over_character_menu(self):
        class VoiceLCU(FakeLCU):
            voice_key = "[c]"
            def request(self, method, url, **kwargs):
                response = super().request(method, url, **kwargs)
                if url.endswith(VOICE_PREFERENCES):
                    self.voice_key = kwargs["json"]["data"].get("pushToTalkTeamKey", self.voice_key)
                if url.endswith(ENDPOINTS["input"]):
                    events = self.values["input"]["GameEvents"]
                    events["evtPushToTalkTeam"] = self.voice_key
                    if self.voice_key == "[c]" and events.get("evtShowCharacterMenu") == "[c]":
                        events["evtShowCharacterMenu"] = "[<Unbound>]"
                return response
        c = VoiceLCU(owner=B["puuid"])
        desired = copy.deepcopy(SETTINGS)
        desired["input"]["GameEvents"].update(evtPushToTalkTeam="", evtShowCharacterMenu="[c]")
        saved = apply_settings(c, B["puuid"], desired)
        self.assertTrue(contains_settings(saved, desired))
        self.assertEqual(c.voice_key, "[<Unbound>]")
        self.assertEqual(saved["input"]["GameEvents"]["evtShowCharacterMenu"], "[c]")


class SettingsServiceTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryLeagueSettingsStore()
        self.client = FakeLCU()
        self.service = LeagueSettingsService(self.store, lambda: self.client)
        self.accounts = [A, B, C]
        self.service.capture(self.accounts)

    def test_transfer_is_queued_for_other_confirmed_accounts_and_applied_on_their_login(self):
        self.assertEqual(self.service.queue_all(A["puuid"], self.accounts + [{"name": "No owner"}, B]), 2)
        self.assertEqual(set(self.store.load()["pending"]), {B["puuid"], C["puuid"]})
        self.assertEqual(self.client.writes, [])
        self.client = FakeLCU(owner=B["puuid"], snapshot=OLD)
        self.assertIn("Target#TEST", self.service.poll(self.accounts))
        self.assertEqual(self.client.values, SETTINGS)
        doc = self.store.load()
        self.assertEqual(doc["backups"][B["puuid"]]["snapshot"], OLD)
        self.assertNotIn(B["puuid"], doc["pending"])
        self.assertIn(C["puuid"], doc["pending"])

    def test_capturing_extended_source_upgrades_only_matching_old_pending_copies(self):
        self.service.queue_all(A["puuid"], self.accounts)
        doc = self.store.load()
        doc['pending'][C['puuid']]['snapshot']['game']['HUD']['MinimapScale'] = 9
        self.store.save(doc)
        extended = copy.deepcopy(SETTINGS)
        extended['extra'] = {'HUD': {'ShopScale': '0.7000'}, 'ColorPalette': {'ColorPalette': '1'}}
        self.service._cache(self.store.load(), {'owner': A['puuid'], 'name': A['name'], 'snapshot': extended})
        doc = self.store.load()
        self.assertEqual(doc['pending'][B['puuid']]['snapshot']['extra'], extended['extra'])
        self.assertNotIn('extra', doc['pending'][C['puuid']]['snapshot'])

    def test_backup_must_be_durable_before_the_first_patch(self):
        self.service.queue_all(A["puuid"], self.accounts)
        self.client = FakeLCU(owner=B["puuid"], snapshot=OLD)
        with patch.object(self.store, "save", side_effect=DataError("disk full")), self.assertRaises(DataError):
            self.service.poll(self.accounts)
        self.assertEqual(self.client.writes, [])

    def test_partial_failure_restores_original_and_requires_explicit_retry(self):
        self.service.queue_all(A["puuid"], self.accounts)
        self.client = FakeLCU(owner=B["puuid"], snapshot=OLD)
        self.client.fail_input = True
        with self.assertRaises(DataError): self.service.poll(self.accounts)
        self.assertEqual(self.client.values, OLD)
        self.assertIn("error", self.store.load()["pending"][B["puuid"]])
        self.client.writes.clear()
        self.service.poll(self.accounts)
        self.assertEqual(self.client.writes, [])
        # One failed owner does not prevent another owner's queued transfer.
        self.client = FakeLCU(owner=C["puuid"], snapshot=OLD)
        self.service.poll(self.accounts)
        self.assertEqual(self.client.values, SETTINGS)

    def test_restore_preserves_backup_and_pending_transfer_can_be_cancelled(self):
        self.service.queue_all(A["puuid"], self.accounts)
        self.client = FakeLCU(owner=B["puuid"], snapshot=OLD)
        self.service.poll(self.accounts)
        self.service.queue_restore(B["puuid"])
        self.service.poll(self.accounts)
        self.assertEqual(self.client.values, OLD)
        self.assertEqual(self.store.load()["backups"][B["puuid"]]["snapshot"], OLD)
        self.service.cancel_pending()
        self.assertFalse(self.store.load()["pending"])

    def test_disk_failure_while_recording_patch_error_still_rolls_back_and_stops_retries(self):
        self.service.queue_all(A["puuid"], self.accounts)
        self.client = FakeLCU(owner=B["puuid"], snapshot=OLD)
        self.client.fail_input = True
        save = self.store.save
        calls = []
        def fail_after_backup(data):
            calls.append(True)
            if len(calls) > 1: raise DataError("disk full")
            return save(data)
        with patch.object(self.store, "save", side_effect=fail_after_backup), self.assertRaises(DataError):
            self.service.poll(self.accounts)
        self.assertEqual(self.client.values, OLD)
        self.client.writes.clear()
        self.service.poll(self.accounts)
        self.assertFalse(self.client.writes)

    def test_switch_preparation_uses_live_settings_and_commit_is_deferred_until_success(self):
        prepared = self.service.prepare_switch(B, self.accounts, A["puuid"])
        self.assertFalse(self.store.load()["pending"])
        self.service.commit_switch(B, prepared)
        self.assertEqual(self.store.load()["pending"][B["puuid"]]["snapshot"], SETTINGS)

    def test_closed_league_uses_only_cached_settings_of_confirmed_native_owner(self):
        self.service.client_factory = Mock(side_effect=DataError("closed"))
        prepared = self.service.prepare_switch(B, self.accounts, A["puuid"])
        self.assertEqual(prepared["snapshot"], SETTINGS)
        with self.assertRaises(DataError): self.service.prepare_switch(B, self.accounts, "unknown-owner")

    def test_first_launch_or_opening_current_account_does_not_require_a_source_copy(self):
        self.service.client_factory = Mock(side_effect=DataError("closed"))
        self.assertIsNone(self.service.prepare_switch(B, self.accounts, ""))
        self.assertIsNone(self.service.prepare_switch(B, self.accounts, B["puuid"]))
        self.assertFalse(self.store.load()["pending"])

    def test_live_owner_mismatch_and_storage_failure_stop_switch_preparation(self):
        with self.assertRaises(DataError): self.service.prepare_switch(B, self.accounts, C["puuid"])
        self.client.values = copy.deepcopy(OLD)
        with patch.object(self.store, "save", side_effect=DataError("disk full")), self.assertRaises(DataError):
            self.service.prepare_switch(B, self.accounts, A["puuid"])

    def test_other_owners_and_in_game_transfers_wait_without_mutation(self):
        self.service.queue_all(A["puuid"], self.accounts)
        for owner, phase in [("unknown", "Lobby"), (B["puuid"], "ChampSelect"), (B["puuid"], "InProgress")]:
            self.client = FakeLCU(owner, OLD)
            self.client.phase = phase
            self.service.poll(self.accounts)
            self.assertFalse(self.client.writes)
        self.assertEqual(len(self.store.load()["pending"]), 2)

    def test_dpapi_roundtrip_and_corruption_are_not_silently_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LeagueSettingsStore(Path(directory) / "settings.dpapi")
            store.save(self.store.load())
            self.assertEqual(store.load()["profiles"][A["puuid"]]["snapshot"], SETTINGS)
            self.assertNotIn(b"MinimapScale", store.path.read_bytes())
            store.path.write_bytes(b"broken")
            with self.assertRaises(DataError): store.load()
            self.assertEqual(store.path.read_bytes(), b"broken")


class SettingsUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_launch_choice_and_bulk_dialog_expose_saved_sources_pending_and_restore(self):
        launch = ClientLaunchDialog(B)
        self.assertIn("автоматически", launch.preserve_note.text())
        store = MemoryLeagueSettingsStore()
        service = LeagueSettingsService(store, lambda: FakeLCU())
        service.capture([A, B])
        service.queue_all(A["puuid"], [A, B])
        manager = LeagueSettingsManager(enabled=False, service=service)
        manager.set_accounts([A, B])
        dialog = LeagueSettingsDialog(manager, [A, B])
        self.assertEqual(dialog.source.count(), 1)
        self.assertEqual(dialog.source.currentData(), A["puuid"])
        self.assertTrue(dialog.copy_button.isEnabled())
        self.assertIn("Ожидает входа", dialog.accounts_list.item(1).text())
        self.assertTrue(dialog.cancel_button.isEnabled())
        self.assertFalse(dialog.restore_button.isEnabled())
        dialog.reject()
        manager.stop()
        launch.reject()
        self.app.processEvents()

    def test_second_app_cannot_open_the_same_account_directory(self):
        if os.name != "nt": self.skipTest("Windows mutex")
        with tempfile.TemporaryDirectory() as directory:
            first, second = ApplicationLock(directory), ApplicationLock(directory)
            try:
                self.assertTrue(first.acquire())
                self.assertFalse(second.acquire())
                first.close()
                self.assertTrue(second.acquire())
            finally:
                first.close()
                second.close()

    def test_open_league_launcher_does_not_block_queued_settings_worker(self):
        service = Mock()
        service.poll.return_value = ""
        native = Mock()
        native.exclusive.side_effect = lambda: nullcontext()
        native.game_running.return_value = True  # Native account switch includes LeagueClient.exe.
        manager = LeagueSettingsManager(enabled=False, service=service, native=native)
        manager.set_accounts([A, B])
        manager._run("poll")
        deadline = time.monotonic() + 2
        while manager.busy and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(manager.busy)
        service.poll.assert_called_once_with([A, B])
        native.game_running.assert_not_called()
        manager.stop()


if __name__ == "__main__": unittest.main()
