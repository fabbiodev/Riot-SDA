import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app.api.developer_api import DataError
from app.api.game_clients import LocalClient
from app.api.league_settings import read_settings, apply_settings, validate_snapshot, contains_settings
from app.core.league_config import read_extra, apply_extra, build_files
from app.core.session_store import _dpapi
from test_league_settings import FakeLCU, SETTINGS, A, B


class ConfigTransferTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.config = self.root / "Config"
        self.config.mkdir()
        self.client = FakeLCU(owner=B["puuid"])
        self.client.config_dir = self.config
        self.ini = self.config / "game.cfg"
        self.persisted = self.config / "PersistedSettings.json"
        self.ini.write_bytes(b"; keep this comment\r\n[General]\r\nWidth=2560\r\n[HUD]\r\nShopScale=0.3000\r\nMinimapScale=0.5\r\n[ColorPalette]\r\nColorPalette=0\r\n")
        self.document = {"description": "synthetic", "files": [
            {"name": "Game.cfg", "sections": [
                {"name": "HUD", "settings": [{"name": "ShopScale", "value": "0.3000"},
                                               {"name": "MinimapScale", "value": "0.5000"}]},
                {"name": "ColorPalette", "settings": [{"name": "ColorPalette", "value": "0"}]}]},
            {"name": "Input.ini", "sections": [{"name": "GameEvents", "settings": [{"name": "synthetic", "value": "[q]"}]}]}]}
        self.persisted.write_text(json.dumps(self.document), encoding="utf-8")
        self.extra = {"HUD": {"ShopScale": "0.7000", "ItemShopResizeWidth": "1300"},
                      "ColorPalette": {"ColorPalette": "1"}}
        self.storage = self.root / "appdata"
        self.stack = patch("app.core.storage.APPDATA_DIR", str(self.storage))
        self.stack.start()
        self.addCleanup(self.stack.stop)

    def test_read_captures_store_and_palette_but_does_not_guess_from_shared_game_cfg(self):
        self.ini.write_text("[HUD]\nShopScale=0.9\n[ColorPalette]\nColorPalette=1\n", encoding="utf-8")
        extra = read_extra(self.client, SETTINGS["game"])
        self.assertEqual(extra, {"HUD": {"ShopScale": "0.3000"}, "ColorPalette": {"ColorPalette": "0"}})
        record = read_settings(self.client, B["puuid"])
        self.assertEqual(record["snapshot"]["extra"], extra)

    def test_merge_preserves_resolution_comments_unknown_files_and_unrelated_bindings(self):
        raw = [self.ini.read_bytes(), self.persisted.read_bytes()]
        merged = build_files(raw, self.extra)
        self.assertIn(b"Width=2560\r\n", merged[0])
        self.assertIn(b"; keep this comment\r\n", merged[0])
        self.assertIn(b"ShopScale=0.7000\r\n", merged[0])
        self.assertIn(b"ColorPalette=1\r\n", merged[0])
        self.assertEqual(merged[0].count(b"[HUD]"), 1)
        self.assertEqual(json.loads(merged[1])["files"][1], self.document["files"][1])

    def test_guard_and_encrypted_byte_exact_backup_precede_every_file_write(self):
        raw = [self.ini.read_bytes(), self.persisted.read_bytes()]
        guard = Mock()
        apply_extra(self.client, self.extra, guard)
        self.assertGreaterEqual(guard.call_count, 4)
        self.assertEqual(read_extra(self.client, SETTINGS["game"]), self.extra)
        backups = list((self.storage / "league-config-backups").glob("*.dpapi"))
        self.assertEqual(len(backups), 1)
        self.assertNotIn(b"ShopScale", backups[0].read_bytes())
        import base64
        saved = json.loads(_dpapi(backups[0].read_bytes(), decrypt=True))
        self.assertEqual([base64.b64decode(x) for x in saved["files"]], raw)

    def test_second_file_write_failure_restores_first_and_keeps_original_backup(self):
        from app.core.client_switcher import atomic_write
        raw = [self.ini.read_bytes(), self.persisted.read_bytes()]
        def fail(path, content):
            if Path(path) == self.persisted: raise OSError("synthetic full disk")
            atomic_write(path, content)
        with patch("app.core.client_switcher.atomic_write", side_effect=fail), self.assertRaises(DataError):
            apply_extra(self.client, self.extra, Mock())
        self.assertEqual([self.ini.read_bytes(), self.persisted.read_bytes()], raw)

    def test_cannot_write_without_durable_backup_or_into_new_owner(self):
        raw = [self.ini.read_bytes(), self.persisted.read_bytes()]
        with patch("app.core.session_store._dpapi", side_effect=OSError("synthetic encryption failure")), self.assertRaises(DataError):
            apply_extra(self.client, self.extra, Mock())
        self.assertEqual([self.ini.read_bytes(), self.persisted.read_bytes()], raw)
        with self.assertRaises(DataError):
            apply_extra(self.client, self.extra, Mock(side_effect=DataError("owner changed")))
        self.assertEqual([self.ini.read_bytes(), self.persisted.read_bytes()], raw)

    def test_unknown_settings_paths_nonnumeric_values_and_duplicates_rejected(self):
        for extra in [{"General": {"Width": "1920"}}, {"HUD": {"../elsewhere": "1"}},
                      {"HUD": {"ShopScale": "1\n[General]\nWidth=1"}}, {"HUD": {"ShopScale": "nan"}}]:
            with self.subTest(extra=extra), self.assertRaises(DataError):
                validate_snapshot({**SETTINGS, "extra": extra})
        self.ini.write_text("[HUD]\nShopScale=1\nShopScale=2\n", encoding="utf-8")
        with self.assertRaises(DataError): read_extra(self.client, SETTINGS["game"])

    def test_missing_or_corrupt_extra_files_do_not_become_an_empty_complete_copy(self):
        self.persisted.write_text("{broken", encoding="utf-8")
        with self.assertRaises(DataError): read_settings(self.client)
        self.persisted.unlink()
        with self.assertRaises(DataError): read_settings(self.client)

    def test_legacy_snapshots_work_and_new_snapshot_reaches_both_files(self):
        with patch("psutil.process_iter", return_value=[]):
            saved = apply_settings(self.client, B["puuid"], {**SETTINGS, "extra": self.extra})
        self.assertTrue(contains_settings(saved, {**SETTINGS, "extra": self.extra}))
        self.assertIn(b"ShopScale=0.7000", self.ini.read_bytes())
        self.assertIn(b"ColorPalette=1", self.ini.read_bytes())
        self.assertEqual(validate_snapshot(SETTINGS), SETTINGS)

    def test_actual_game_process_blocks_file_write_even_if_gameflow_is_stale(self):
        raw = [self.ini.read_bytes(), self.persisted.read_bytes()]
        process = Mock(info={"name": "League of Legends.exe"})
        with patch("psutil.process_iter", return_value=[process]), self.assertRaises(DataError):
            apply_settings(self.client, B["puuid"], {**SETTINGS, "extra": self.extra})
        self.assertEqual([self.ini.read_bytes(), self.persisted.read_bytes()], raw)

    def test_lockfile_config_path_follows_this_installation_without_guessing(self):
        lockfile = self.root / "lockfile"
        lockfile.write_text("LeagueClient:123:12345:synthetic-password:https", encoding="utf-8")
        client = LocalClient.from_lockfile(lockfile)
        self.assertEqual(client.config_dir, self.config.resolve())
        client.session.close()


if __name__ == "__main__": unittest.main()
