"""Additional numeric game preferences absent from the LCU settings schema."""

import configparser
import copy
import json
import math
import re
from pathlib import Path

from app.api.developer_api import DataError

# Only per-player preferences, never device, login, patcher or version settings.
EXTRA_SECTIONS = {"HUD", "ItemShop", "ColorPalette", "Accessibility"}
NUMBER = re.compile(r"-?\d+(?:\.\d+)?\Z")
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_ ]{0,95}\Z")
MAX_FILE = 2 * 1024 * 1024


def validate_extra(extra):
    if not isinstance(extra, dict) or set(extra) - EXTRA_SECTIONS:
        raise DataError("Некорректная расширенная копия настроек League.")
    for section, values in extra.items():
        if not isinstance(values, dict) or len(values) > 256:
            raise DataError("Некорректная расширенная копия настроек League.")
        for key, value in values.items():
            if (not isinstance(key, str) or not NAME.fullmatch(key) or not isinstance(value, str)
                    or len(value) > 32 or not NUMBER.fullmatch(value) or not math.isfinite(float(value))):
                raise DataError("Некорректный параметр расширенной копии League.")
    return copy.deepcopy(extra)


def config_paths(client):
    directory = getattr(client, "config_dir", None)
    if not isinstance(directory, (str, Path)):
        return None
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise DataError("Папка конфигурации League недоступна или является ссылкой.")
    paths = [directory / "game.cfg", directory / "PersistedSettings.json"]
    if any(p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_FILE for p in paths):
        raise DataError("Файлы конфигурации League недоступны или имеют неизвестный размер.")
    return paths


def decode_files(raw):
    try:
        cfg = configparser.ConfigParser(interpolation=None, strict=True)
        cfg.optionxform = str
        cfg.read_string(raw[0].decode("utf-8-sig"))
        doc = json.loads(raw[1].decode("utf-8-sig"))
        files = doc["files"]
        game = [f for f in files if f.get("name", "").casefold() == "game.cfg"]
        if len(game) != 1 or not isinstance(game[0].get("sections"), list):
            raise ValueError()
        return cfg, doc, game[0]
    except (ValueError, KeyError, TypeError, AttributeError, UnicodeError, configparser.Error):
        raise DataError("Не удалось прочитать конфигурацию League. Файлы сохранены без изменений.") from None


def read_extra(client, game_settings):
    paths = config_paths(client)
    if paths is None:
        return None
    try:
        cfg, doc, game = decode_files([p.read_bytes() for p in paths])
        extra = {}
        for section in game["sections"]:
            name = section["name"]
            if name not in EXTRA_SECTIONS:
                continue
            for item in section.get("settings", []):
                key, value = item["name"], item["value"]
                if key in game_settings.get(name, {}) or not isinstance(value, str) or not NUMBER.fullmatch(value):
                    continue
                # PersistedSettings is the per-account source; game.cfg may
                # still contain values left over from a different account.
                extra.setdefault(name, {})[key] = value
        return validate_extra(extra)
    except OSError:
        raise DataError("Не удалось прочитать дополнительные настройки League.") from None


def merge_cfg(raw, extra):
    text = raw.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    remaining = copy.deepcopy(extra)
    section = None
    output = []
    for line in lines:
        heading = re.match(r"\s*\[([^\]]+)\]\s*$", line.rstrip())
        if heading:
            if section in remaining:
                for k, v in remaining.pop(section).items(): output.append(f"{k}={v}{newline}")
            section = heading[1]
        entry = re.match(r"\s*([^=;#]+?)\s*=", line)
        if entry and section in remaining and entry[1] in remaining[section]:
            value = remaining[section].pop(entry[1])
            line = f"{entry[1]}={value}{newline}"
        output.append(line if line.endswith(("\r", "\n")) else line + newline)
    if section in remaining:
        for k, v in remaining.pop(section).items(): output.append(f"{k}={v}{newline}")
    for name, values in remaining.items():
        output.append(f"{newline}[{name}]{newline}")
        for k, v in values.items(): output.append(f"{k}={v}{newline}")
    return (b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b"") + "".join(output).encode("utf-8")


def build_files(raw, extra):
    extra = validate_extra(extra)
    cfg, doc, game = decode_files(raw)
    for name, values in extra.items():
        sections = [s for s in game["sections"] if s.get("name") == name]
        if len(sections) > 1:
            raise DataError("Повторная секция конфигурации League. Перенос остановлен.")
        if not sections:
            sections = [{"name": name, "settings": []}]
            game["sections"].append(sections[0])
        items = sections[0]["settings"]
        for key, value in values.items():
            matches = [i for i in items if i.get("name") == key]
            if len(matches) > 1:
                raise DataError("Повторный параметр конфигурации League. Перенос остановлен.")
            if matches: matches[0]["value"] = value
            else: items.append({"name": key, "value": value})
    return [merge_cfg(raw[0], extra), json.dumps(doc, ensure_ascii=False, indent=4).encode("utf-8")]


def apply_extra(client, extra, guard):
    """Caller has persisted a per-owner snapshot backup before any mutation."""
    from app.core.client_switcher import atomic_write
    from app.core.session_store import _dpapi
    from app.core.storage import APPDATA_DIR
    import base64
    import hashlib
    import uuid
    paths = config_paths(client)
    if paths is None:
        raise DataError("Не удалось определить папку League для дополнительных настроек.")
    extra = validate_extra(extra)
    if not extra: return
    try:
        guard()
        raw = [p.read_bytes() for p in paths]
        merged = build_files(raw, extra)
        # Keep byte-exact originals protected even after a process interruption.
        digest = hashlib.sha256(str(paths[0].parent.resolve()).casefold().encode()).hexdigest()
        journal = Path(APPDATA_DIR) / "league-config-backups" / (digest + "-" + uuid.uuid4().hex + ".dpapi")
        payload = {"paths": [str(p) for p in paths], "files": [base64.b64encode(b).decode() for b in raw]}
        atomic_write(journal, _dpapi(json.dumps(payload).encode()))
        for i, (path, expected) in enumerate(zip(paths, raw)):
            guard()
            if path.read_bytes() != expected:
                raise DataError("Игра изменила конфигурацию во время переноса. Повторите после матча.")
            atomic_write(path, merged[i])
        guard()
        observed = [p.read_bytes() for p in paths]
        if observed != merged:
            raise DataError("Игра перезаписала дополнительные настройки. Повторите после матча.")
    except Exception as exc:
        # Do not write into a new owner's files or into a match that started.
        if 'raw' in locals() and 'merged' in locals():
            try:
                for i, path in enumerate(paths):
                    guard()
                    if path.read_bytes() == merged[i]: atomic_write(path, raw[i])
            except (OSError, DataError):
                pass
        if isinstance(exc, DataError): raise
        raise DataError("Не удалось сохранить дополнительные настройки League. Резервная копия сохранена.") from None
