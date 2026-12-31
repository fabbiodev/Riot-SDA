import copy
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import base64
from contextlib import nullcontext
from unittest.mock import patch
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pyzipper
from PyQt6.QtWidgets import QApplication, QDialog

from app.core.account_archive import (archive_bytes, write_archive, read_archive, is_duplicate, FORMAT,
                                      ArchiveError, ArchivePasswordRequired, ArchivePasswordError)
from app.core.search import account_key
from app.core.storage import load_accounts, save_accounts
from app.core.client_switcher import ClientVault, generated_snapshot, PRIVATE_FILES, private_owner, SwitchError
from app.core.session_store import VaultError, SessionStore
from app.ui.archive_dialog import ArchiveExportDialog
from app.ui.main_window import MainWindow

ACCOUNT = {"name": "Owner#Custom", "login": "owner", "puuid": "synthetic-owner", "local_id": "original",
           "seed": "JBSWY3DPEHPK3PXP", "league_region": "EUW",
           "games": {"lol": {"region": "EUW", "level": 30,
               "characters": [{"id": "103", "name": "Ари", "skin_ids": ["1", "2"]}],
               "skins": [{"id": "1", "name": "Дух цветения Ари"}, {"id": "2", "name": "ДУХ ЦВЕТЕНИЯ АРИ"}]}}}


def manifest(entries):
    return json.dumps({"format": FORMAT, "version": 1, "accounts": entries}, ensure_ascii=False).encode()


def native_files(owner=ACCOUNT["puuid"], created_at=None):
    created_at = created_at or time.time()
    payload = {"sub": owner, "aud": "riot-client", "iss": "https://auth.riotgames.com", "exp": created_at + 3600}
    token = "header." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + ".signature"
    return generated_snapshot({"puuid": owner, "id_token": token, "refresh_token": "synthetic-native-refresh",
                               "created_at": created_at, "scopes": ["openid", "offline_access"]})


class AccountArchiveTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "accounts.zip"

    def tearDown(self):
        self.directory.cleanup()

    def plain(self, content, name="accounts.json"):
        with zipfile.ZipFile(self.path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(name, content)

    def test_plain_profiles_and_aes_sessions_roundtrip(self):
        source = dict(ACCOUNT, personal_details={"email": "private@example.invalid"}, access_token="never-export")
        sessions = {account_key(source): {"puuid": source["puuid"], "status": "ready",
                    "sso": {"ssid": "synthetic-cookie", "unrelated": "excluded"},
                    "access_token": "never-export", "cookie_expires_at": 10**10}}
        original = copy.deepcopy(source)
        for password in ("", "пароль 🔐"):
            write_archive(self.path, [source], sessions, password, include_sessions=bool(password))
            with pyzipper.AESZipFile(str(self.path)) as archive:
                info = archive.infolist()[0]
                self.assertEqual(bool(info.flag_bits & 1), bool(password))
                if password:
                    self.assertEqual(info.wz_aes_strength, 3)
                    archive.setpassword(password.encode())
                raw = archive.read("accounts.json")
                self.assertNotIn(b"never-export", raw)
                self.assertNotIn(b"private@example.invalid", raw)
                self.assertNotIn(b"unrelated", raw)
            entries = read_archive(self.path, password)
            profile = entries[0]["profile"]
            self.assertEqual(profile["name"], source["name"])
            self.assertNotEqual(profile["local_id"], source["local_id"])
            self.assertEqual(len(profile["games"]["lol"]["skins"]), 1)
            self.assertEqual(profile["games"]["lol"]["characters"][0]["skin_ids"], ["1"])
            self.assertEqual(entries[0]["session"], {"puuid": source["puuid"], "sso": {"ssid": "synthetic-cookie"},
                                                  "cookie_expires_at": 10**10} if password else {})
        self.assertEqual(source, original)

    def test_sessions_require_password_and_explicit_export(self):
        account = dict(ACCOUNT, sso={"ssid": "synthetic-cookie"})
        files = native_files()
        with self.assertRaises(ArchiveError):
            archive_bytes([account], include_sessions=True, client_sessions={ACCOUNT["puuid"]: files})
        write_archive(self.path, [account], client_sessions={ACCOUNT["puuid"]: files})
        with zipfile.ZipFile(self.path) as archive:
            self.assertNotIn(b"synthetic-cookie", archive.read("accounts.json"))
            self.assertNotIn(b"synthetic-native-refresh", archive.read("accounts.json"))
        self.assertEqual(read_archive(self.path)[0]["session"], {})
        write_archive(self.path, [account], password="password")
        self.assertEqual(read_archive(self.path, "password")[0]["session"], {})

    def test_native_session_roundtrip_preserves_owner_and_restore_window_only(self):
        files = native_files()
        doc = json.loads(files[PRIVATE_FILES[0]])
        doc["unrelated-settings"] = {"path": "never-export"}
        files[PRIVATE_FILES[0]] = json.dumps(doc).encode()
        files[PRIVATE_FILES[1]] = b"never-export"
        write_archive(self.path, [ACCOUNT], password="password", include_sessions=True,
                      client_sessions={ACCOUNT["puuid"]: files})
        incoming = read_archive(self.path, "password")[0]["client_session"]
        self.assertEqual(private_owner(incoming), ACCOUNT["puuid"])
        self.assertEqual(set(incoming), {PRIVATE_FILES[0]})
        self.assertNotIn(b"never-export", incoming[PRIVATE_FILES[0]])
        restored = json.loads(incoming[PRIVATE_FILES[0]])["psl"]["authorization"]["riot-client"]
        self.assertEqual(restored, doc["psl"]["authorization"]["riot-client"])

    def test_wrong_owner_and_device_bound_native_sessions_are_rejected(self):
        files = native_files("other-owner")
        with self.assertRaises(ArchiveError):
            archive_bytes([ACCOUNT], password="password", include_sessions=True,
                          client_sessions={ACCOUNT["puuid"]: files})
        files = native_files()
        doc = json.loads(files[PRIVATE_FILES[0]])
        doc["psl"]["authorization"]["riot-client"]["is_dpop_bound"] = True
        files[PRIVATE_FILES[0]] = json.dumps(doc).encode()
        with self.assertRaises(ArchiveError):
            archive_bytes([ACCOUNT], password="password", include_sessions=True,
                          client_sessions={ACCOUNT["puuid"]: files})

    def test_expired_native_sessions_are_not_exported_or_revived(self):
        files = native_files(created_at=time.time() - 7200)
        write_archive(self.path, [ACCOUNT], password="password", include_sessions=True,
                      client_sessions={ACCOUNT["puuid"]: files})
        self.assertEqual(read_archive(self.path, "password")[0]["client_session"], {})

    def test_old_sso_archives_still_import_but_new_plain_sessions_are_rejected(self):
        entry = {"profile": ACCOUNT, "session": {"puuid": ACCOUNT["puuid"], "sso": {"ssid": "synthetic-cookie"}}}
        self.plain(manifest([entry]))
        self.assertEqual(read_archive(self.path)[0]["session"]["sso"]["ssid"], "synthetic-cookie")
        data = json.loads(manifest([entry])); data["version"] = 2
        self.plain(json.dumps(data).encode())
        with self.assertRaises(ArchiveError):
            read_archive(self.path, "unused-password")

    def test_new_native_manifest_is_validated_before_any_import(self):
        entry = {"profile": ACCOUNT, "client_session": {PRIVATE_FILES[0]: base64.b64encode(native_files()[PRIVATE_FILES[0]]).decode()}}
        for malformed in ("invalid-base64!", base64.b64encode(native_files("other")[PRIVATE_FILES[0]]).decode()):
            entry["client_session"][PRIVATE_FILES[0]] = malformed
            data = {"format": FORMAT, "version": 2, "accounts": [{"profile": ACCOUNT}, entry]}
            with pyzipper.AESZipFile(self.path, "w", encryption=pyzipper.WZ_AES) as archive:
                archive.setpassword(b"password")
                archive.writestr("accounts.json", json.dumps(data).encode())
            with self.assertRaises(ArchiveError):
                read_archive(self.path, "password")

    def test_seedless_profiles_and_revoked_or_foreign_sessions(self):
        profile = {"name": "Profile#Tag", "puuid": "owner", "seed": None, "login": ""}
        for record in ({"puuid": "other", "sso": {"ssid": "foreign"}},
                       {"puuid": "owner", "status": "forgotten", "sso": {"ssid": "revoked"}}):
            write_archive(self.path, [profile], {account_key(profile): record})
            entries = read_archive(self.path)
            self.assertNotIn("seed", entries[0]["profile"])
            self.assertEqual(entries[0]["session"], {})

    def test_password_required_wrong_password_and_truncated_archive(self):
        write_archive(self.path, [ACCOUNT], password="correct")
        with self.assertRaises(ArchivePasswordRequired):
            read_archive(self.path)
        with self.assertRaises(ArchivePasswordError):
            read_archive(self.path, "wrong")
        self.path.write_bytes(self.path.read_bytes()[:60])
        with self.assertRaises(ArchiveError):
            read_archive(self.path, "correct")

    def test_format_paths_extra_members_and_expansion_limit_are_rejected(self):
        for content, name in ((b"not json", "accounts.json"), (b"{}", "../accounts.json"),
                              (b'{"format":"other","version":1,"accounts":[]}', "accounts.json")):
            self.plain(content, name)
            with self.assertRaises(ArchiveError):
                read_archive(self.path)
        self.plain(manifest([{"profile": ACCOUNT}]))
        with zipfile.ZipFile(self.path, "a") as archive:
            archive.writestr("extra.txt", "unexpected")
        with self.assertRaises(ArchiveError):
            read_archive(self.path)
        self.plain(b" " * 1000)
        with patch("app.core.account_archive.MAX_JSON", 100), self.assertRaises(ArchiveError):
            read_archive(self.path)
        self.assertEqual(list(Path(self.directory.name).iterdir()), [self.path])

    def test_whole_archive_is_validated_before_import_and_owner_mismatch_is_rejected(self):
        for bad in ({"profile": dict(ACCOUNT, games={"lol": {"characters": "bad"}})},
                    {"profile": dict(ACCOUNT, seed="bad")},
                    {"profile": ACCOUNT, "session": {"puuid": "other", "sso": {"ssid": "foreign"}}}):
            self.plain(manifest([{"profile": ACCOUNT}, bad]))
            with self.assertRaises(ArchiveError):
                read_archive(self.path)

    def test_existing_archive_survives_failed_export_and_account_duplicates_use_identity(self):
        self.path.write_bytes(b"previous backup")
        with self.assertRaises(ArchiveError):
            write_archive(self.path, [{"name": "No identity"}])
        self.assertEqual(self.path.read_bytes(), b"previous backup")
        self.assertTrue(is_duplicate(dict(ACCOUNT, puuid="SYNTHETIC-OWNER", seed="different"), [ACCOUNT]))
        self.assertTrue(is_duplicate(dict(ACCOUNT, puuid="new-owner"), [ACCOUNT]))
        self.assertFalse(is_duplicate({"name": ACCOUNT["name"], "puuid": "different"}, [ACCOUNT]))

    def test_account_save_is_atomic_and_persists_unique_collection(self):
        path = Path(self.directory.name) / "accounts.json"
        previous = b'[{"name":"previous"}]'
        path.write_bytes(previous)
        with patch("app.core.storage.ACCOUNTS_FILE", str(path)):
            with patch("app.core.client_switcher.os.replace", side_effect=OSError("disk unavailable")):
                with self.assertRaises(OSError):
                    save_accounts([copy.deepcopy(ACCOUNT)])
            self.assertEqual(path.read_bytes(), previous)
            save_accounts([copy.deepcopy(ACCOUNT)])
            self.assertEqual(len(load_accounts()[0]["games"]["lol"]["skins"]), 1)

    def test_import_cannot_write_a_vault_larger_than_its_reader_accepts(self):
        store = SessionStore(Path(self.directory.name) / "qr-sessions.dpapi")
        store.path.write_bytes(b"previous vault")
        with patch("app.core.session_store._dpapi", return_value=b"x" * (4 * 1024 * 1024 + 1)), \
                self.assertRaises(VaultError):
            store.save({})
        self.assertEqual(store.path.read_bytes(), b"previous vault")
        vault = ClientVault(self.directory.name)
        vault.path.write_bytes(b"previous native vault")
        with patch("app.core.client_switcher._dpapi", return_value=b"x" * 100), \
                patch("app.core.client_switcher.MAX_FILE", 1), self.assertRaises(SwitchError):
            vault._write(vault.path, {"sessions": {}})
        self.assertEqual(vault.path.read_bytes(), b"previous native vault")


class AccountArchiveUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_export_dialog_validates_password_and_allows_plain_backup(self):
        dialog = ArchiveExportDialog(2, ACCOUNT, selected_only=True)
        self.assertEqual(dialog.scope.currentData(), "selected")
        dialog._save()
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        dialog.password.setText("one")
        dialog.confirm.setText("two")
        dialog._save()
        self.assertIn("не совпадают", dialog.error.text())
        dialog.protect.setChecked(False)
        self.assertFalse(dialog.include_sessions.isChecked())
        self.assertFalse(dialog.include_sessions.isEnabled())
        dialog._save()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.archive_password(), "")
        dialog.deleteLater()

    def test_zip_import_skips_existing_accounts_and_restores_sso_to_protected_manager(self):
        with patch("app.ui.main_window.FcmService"), patch("app.ui.main_window.threading.Thread"), \
             patch("app.ui.main_window.save_accounts"):
            win = MainWindow(accounts=[copy.deepcopy(ACCOUNT)], start_services=False)
            incoming = {"name": "New#Tag", "puuid": "new-owner", "local_id": "new-local"}
            win._apply_zip_import([{"profile": copy.deepcopy(ACCOUNT), "session": {}},
                                  {"profile": incoming, "session": {"sso": {"ssid": "synthetic-cookie"}}},
                                  {"profile": dict(incoming, local_id="duplicate"), "session": {}}])
            self.assertEqual(len(win.accounts), 2)
            self.assertEqual(win.dashboard.selected_key, account_key(incoming))
            self.assertEqual(win.sessions.sessions[account_key(incoming)]["sso"]["ssid"], "synthetic-cookie")
            self.assertNotIn("sso", incoming)
            self.assertNotIn("access_token", incoming)
            self.assertTrue(win.dashboard.export_action.isEnabled())
            win.timer.stop()
            win._stop_rank_refresh()
            win.deleteLater()
            self.app.processEvents()

    def test_native_import_is_reprotected_and_duplicates_are_skipped(self):
        with tempfile.TemporaryDirectory() as directory, patch("app.ui.main_window.FcmService"), \
                patch("app.ui.main_window.save_accounts"):
            win = MainWindow(accounts=[], start_services=False)
            self.addCleanup(win.deleteLater)
            self.addCleanup(win.timer.stop)
            self.addCleanup(win._stop_rank_refresh)
            win.client_sessions.vault = ClientVault(directory)
            win.client_sessions.native.exclusive = nullcontext
            incoming = copy.deepcopy(ACCOUNT)
            files = native_files()
            win._apply_zip_import([{"profile": incoming, "session": {}, "client_session": files}])
            self.assertEqual(len(win.accounts), 1)
            self.assertEqual(win.client_sessions.vault.files(ACCOUNT["puuid"]), files)
            self.assertNotIn(b"synthetic-native-refresh", win.client_sessions.vault.path.read_bytes())
            win._apply_zip_import([{"profile": incoming, "session": {}, "client_session": files}])
            self.assertEqual(len(win.accounts), 1)

    def test_export_button_saves_all_profiles_and_both_session_types(self):
        with tempfile.TemporaryDirectory() as directory, patch("app.ui.main_window.FcmService"), \
                patch("app.ui.main_window.capture_current"):
            win = MainWindow(accounts=[copy.deepcopy(ACCOUNT), {"name": "Other#Tag", "puuid": "other-owner"}],
                             start_services=False)
            self.addCleanup(win.deleteLater)
            self.addCleanup(win.timer.stop)
            self.addCleanup(win._stop_rank_refresh)
            win.client_sessions.vault = ClientVault(directory)
            win.client_sessions.native.exclusive = nullcontext
            win.client_sessions.vault.put(ACCOUNT["puuid"], native_files())
            win.sessions.put(ACCOUNT, {"ssid": "synthetic-cookie"})
            dialog = ArchiveExportDialog(2, ACCOUNT)
            dialog.password.setText("password")
            dialog.confirm.setText("password")
            path = Path(directory) / "export.zip"
            with patch("app.ui.main_window.ArchiveExportDialog", return_value=dialog), \
                    patch.object(dialog, "exec", return_value=QDialog.DialogCode.Accepted), \
                    patch("app.ui.main_window.QFileDialog.getSaveFileName", return_value=(str(path), "")):
                win._export_zip_accounts()
            entries = read_archive(path, "password")
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[0]["session"]["sso"], {"ssid": "synthetic-cookie"})
            self.assertEqual(private_owner(entries[0]["client_session"]), ACCOUNT["puuid"])

    def test_failed_import_rolls_back_both_vaults_and_preserves_existing_profiles(self):
        with tempfile.TemporaryDirectory() as directory, patch("app.ui.main_window.FcmService"), \
                patch("app.ui.main_window.save_accounts", side_effect=OSError("disk full")), \
                patch("app.ui.main_window.show_error") as error:
            win = MainWindow(accounts=[copy.deepcopy(ACCOUNT)], start_services=False)
            self.addCleanup(win.deleteLater)
            self.addCleanup(win.timer.stop)
            self.addCleanup(win._stop_rank_refresh)
            win.client_sessions.vault = ClientVault(directory)
            win.client_sessions.native.exclusive = nullcontext
            win.client_sessions.vault.put(ACCOUNT["puuid"], native_files())
            previous = win.client_sessions.vault.records()
            incoming = {"name": "New#Tag", "puuid": "new-owner", "local_id": "new-local"}
            original_qr = copy.deepcopy(win.sessions.sessions)
            with patch.object(win.sessions.store, "save") as save:
                win._apply_zip_import([{"profile": incoming, "session": {"sso": {"ssid": "synthetic-cookie"}},
                                       "client_session": native_files("new-owner")}])
                self.assertEqual(save.call_count, 2)
                self.assertEqual(save.call_args.args[0], original_qr)
            self.assertEqual(win.client_sessions.vault.records(), previous)
            self.assertEqual(win.sessions.sessions, original_qr)
            self.assertEqual(len(win.accounts), 1)
            error.assert_called_once()
