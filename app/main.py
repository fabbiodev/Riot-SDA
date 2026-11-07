import os
import sys
import json

from PyQt6.QtWidgets import QApplication, QMessageBox
from PyQt6.QtGui import QIcon, QPixmap

from app.styles import load_stylesheet, load_font, configure_rendering
from app.core.paths import resource_path
from app.core import debug_log
from app.ui import MainWindow

ICON_PATH = resource_path(os.path.join("images", "icon.ico"))


def _set_app_id():
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "sysys.riot2fa.desktop"
            )
        except Exception:
            pass


def main():
    log_path = debug_log.init()
    if log_path:
        import logging

        from app.version import __version__

        logging.getLogger(__name__).info(
            "Riot2FA v%s starting (debug logging active) -> %s", __version__, log_path
        )
    _set_app_id()
    configure_rendering()
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setFont(load_font())
    app.setStyleSheet(load_stylesheet())
    app.setWindowIcon(QIcon(ICON_PATH))
    if "--check-ui" in sys.argv:
        from PyQt6.QtNetwork import QSslSocket
        from app.ui.dashboard import Dashboard
        from app.api.rankings import TIERS
        from app.core.session_store import _dpapi, VaultError
        from pathlib import Path
        index = sys.argv.index("--check-ui")
        dashboard = Dashboard(load_artwork=False)
        dashboard.resize(1080, 820)
        dashboard.set_accounts([])
        try:
            protected_sessions = _dpapi(_dpapi(b"synthetic-ui-self-check"), decrypt=True) == b"synthetic-ui-self-check"
        except VaultError:
            protected_sessions = False
        from app.version import __version__
        from PyQt6.QtGui import QFont, QFontInfo
        from app.core.sessions import SessionManager
        from app.core.session_store import MemorySessionStore
        from app.core.account_details import AccountDetailsManager, MemoryDetailsStore
        from app.ui.account_details_dialog import AccountDetailsDialog
        check_sessions = SessionManager(store=MemorySessionStore(), autostart=False)
        check_details = AccountDetailsManager(check_sessions, enabled=False, store=MemoryDetailsStore())
        check_account = {"name": "UI check#TEST", "puuid": "synthetic-ui-check"}
        check_details.set_accounts([check_account])
        check_details.put_login(check_account, {"email": "synthetic@example.invalid", "email_verified": True})
        check_dialog = AccountDetailsDialog(check_account, check_details)
        check_details.put_login(check_account, {"authorized_apps": [{"name": "Synthetic one"}, {"name": "Synthetic two"}],
                                               "mfa_factors": [{"factor": "email", "status": "enabled"},
                                                               {"factor": "sms", "status": "disabled"}]})
        check_details.put_login(check_account, {"authorized_apps": [], "mfa_factors": []})
        from app.core.league_settings import LeagueSettingsManager
        from app.ui.league_settings_dialog import LeagueSettingsDialog, ClientLaunchDialog
        check_league = LeagueSettingsManager(enabled=False)
        check_league.set_accounts([check_account])
        check_league_dialog = LeagueSettingsDialog(check_league, [check_account])
        check_launch_dialog = ClientLaunchDialog(check_account)
        from app.core.account_archive import archive_bytes, FORMAT
        import io
        import pyzipper
        try:
            zip_payload = archive_bytes([check_account], password="synthetic-ui-check")
            with pyzipper.AESZipFile(io.BytesIO(zip_payload)) as zip_check:
                zip_check.setpassword(b"synthetic-ui-check")
                zip_aes = json.loads(zip_check.read("accounts.json"))["format"] == FORMAT
        except Exception:
            zip_aes = False
        summary = {"ok": "Inter" in app.font().family(), "font": app.font().family(),
                   "version": __version__,
                   "font_actual": QFontInfo(app.font()).family(),
                   "dpi_scale": app.primaryScreen().devicePixelRatio(),
                   "ui_size_pixels": [round(dashboard.width() * dashboard.devicePixelRatioF()),
                                      round(dashboard.height() * dashboard.devicePixelRatioF())],
                   "font_antialias": bool(app.font().styleStrategy() & QFont.StyleStrategy.PreferAntialias),
                   "account_search": bool(dashboard.account_search),
                   "inventory_search": bool(dashboard.inventory_search),
                   "artwork_delegate": bool(dashboard.inventory_grid.itemDelegate()),
                   "inventory_grid": dashboard.inventory_grid.viewMode() == dashboard.inventory_grid.ViewMode.IconMode,
                   "rank_cards": sorted(dashboard.rank_values),
                   "session_ui": bool(dashboard.session_label), "session_dpapi": protected_sessions,
                   "client_switch_ui": bool(dashboard.launch_button),
                   "league_settings_ui": bool(check_league_dialog.capture_button) and bool(check_launch_dialog.preserve_note.text()),
                   "account_details_ui": bool(dashboard.details_button),
                   "account_browser_ui": bool(dashboard.browser_action),
                   "account_settings_tabs": check_dialog.tabs.count() == 3,
                   "account_settings_refresh": check_dialog.apps_box.count() == 0 and check_dialog.mfa_box.count() == 1,
                   "email_default_masked": "synthetic@" not in check_dialog.email_value.text(),
                   "zip_aes": zip_aes,
                   "rank_assets": all(not QPixmap(resource_path(f"app/assets/ranks/{product}-{tier}.png")).isNull()
                                      for product in ("lol", "tft") for tier in TIERS),
                   "tls": QSslSocket.supportsSsl()}
        summary["ok"] = summary["ok"] and all(summary[field] for field in (
            "font_antialias", "account_search", "inventory_search", "artwork_delegate", "inventory_grid", "rank_assets", "session_ui", "session_dpapi", "client_switch_ui", "league_settings_ui", "account_details_ui", "account_browser_ui", "account_settings_tabs", "account_settings_refresh", "email_default_masked", "zip_aes", "tls"))
        check_league_dialog.reject()
        check_launch_dialog.reject()
        check_league.stop()
        check_dialog.reject()
        check_details.stop()
        check_sessions.stop()
        Path(sys.argv[index + 1]).write_text(json.dumps(summary), encoding="utf-8")
        return
    from app.core.application_lock import ApplicationLock
    guard = ApplicationLock()
    try:
        acquired = guard.acquire()
    except OSError as exc:
        QMessageBox.warning(None, "Riot SDA", str(exc))
        return
    if not acquired:
        QMessageBox.information(None, "Riot SDA", "Приложение уже запущено. Откройте его через значок в трее.")
        return
    # Keep the mutex until Python has joined non-daemon workers, after Qt quits.
    import atexit
    atexit.register(guard.close)
    app.setQuitOnLastWindowClosed(False)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())
