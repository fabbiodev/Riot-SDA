"""Owner-checked gameplay preferences and key bindings through the local LCU."""

import copy
import json
import math
import warnings

import requests
from urllib3.exceptions import InsecureRequestWarning

from app.api.developer_api import DataError
from app.api.game_clients import find_client
from app.core.league_config import read_extra, validate_extra, apply_extra

ENDPOINTS = {"game": "/lol-game-settings/v1/game-settings",
             "input": "/lol-game-settings/v1/input-settings"}
SAVE = "/lol-game-settings/v1/save"
VOICE_PREFERENCES = "/lol-settings/v1/account/lol-premade-voice"
VOICE_KEYS = {"evtPushToTalk": "pushToTalkKey", "evtPushToTalkTeam": "pushToTalkTeamKey"}


def validate_snapshot(snapshot):
    if (not isinstance(snapshot, dict) or not set(ENDPOINTS) <= set(snapshot) or set(snapshot) - {*ENDPOINTS, "extra"}
            or any(not isinstance(snapshot[k], dict) or not snapshot[k] for k in ENDPOINTS)):
        raise DataError("Копия настроек League неполная. Откройте League и сохраните её заново.")
    if "extra" in snapshot:
        validate_extra(snapshot["extra"])
    try:
        raw = json.dumps(snapshot, allow_nan=False)
    except (TypeError, ValueError):
        raise DataError("Некорректная копия настроек League.") from None
    if len(raw.encode()) > 1024 * 1024:
        raise DataError("Копия настроек League слишком большая.")
    return copy.deepcopy(snapshot)


def check_owner(client, owner):
    current = client.get("/lol-summoner/v1/current-summoner")
    if not owner or str(current.get("puuid") or "").casefold() != str(owner).casefold():
        raise DataError("Аккаунт League изменился. Настройки не перенесены.")
    if client.get("/lol-game-settings/v1/ready") is not True:
        raise DataError("League ещё загружает настройки. Попробуйте после загрузки клиента.")


def read_settings(client=None, owner=None):
    client = client or find_client("lol")
    me = client.get("/lol-summoner/v1/current-summoner")
    actual = str(me.get("puuid") or "")
    check_owner(client, owner or actual)
    snapshot = validate_snapshot({key: client.get(path) for key, path in ENDPOINTS.items()})
    extra = read_extra(client, snapshot["game"])
    if extra is not None:
        snapshot["extra"] = extra
    check_owner(client, owner or actual)
    return {"owner": actual.casefold(), "name": str(me.get("gameName") or "") + "#" + str(me.get("tagLine") or ""),
            "snapshot": snapshot}


def write_request(client, method, path, payload=None):
    if path not in (*ENDPOINTS.values(), SAVE, VOICE_PREFERENCES) or method not in ("PATCH", "POST"):
        raise DataError("Неизвестная операция с настройками League.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", InsecureRequestWarning)
            response = client.session.request(method, f"https://127.0.0.1:{client.port}{path}",
                auth=("riot", client.password), json=payload, verify=False,
                timeout=(3, 10), allow_redirects=False)
        if response.status_code not in (200, 204):
            raise DataError(f"League не сохранила настройки (HTTP {response.status_code}).")
        if path == SAVE and response.status_code == 200 and response.json() is not True:
            raise DataError("League не подтвердила сохранение настроек.")
    except (requests.RequestException, ValueError):
        raise DataError("Не удалось получить подтверждение сохранения настроек League.") from None


def contains_settings(actual, desired, path=()):
    if isinstance(desired, dict):
        return isinstance(actual, dict) and all(k in actual and contains_settings(actual[k], v, path + (k,)) for k, v in desired.items())
    if len(path) >= 3 and path[0] == "input" and (path[1].endswith("Events") or path[1] == "WASD"):
        unbound = (None, "", "[<Unbound>]")
        if desired in unbound and actual in unbound:
            return True
    if type(actual) in (int, float) and type(desired) in (int, float):
        return math.isclose(actual, desired, rel_tol=1e-7, abs_tol=1e-8)
    if path and path[0] == "extra" and isinstance(actual, str) and isinstance(desired, str):
        try:
            return math.isclose(float(actual), float(desired), rel_tol=1e-7, abs_tol=1e-8)
        except ValueError:
            return False
    return actual == desired


def apply_settings(client, owner, snapshot):
    """The caller durably backs up the destination before calling this function."""
    snapshot = validate_snapshot(snapshot)
    for key, path in ENDPOINTS.items():
        check_owner(client, owner)
        if client.get("/lol-gameflow/v1/gameflow-phase") not in ("None", "Lobby"):
            raise DataError("Перенос настроек доступен в главном меню или лобби, вне поиска игры.")
        payload = copy.deepcopy(snapshot[key])
        if key == "input":
            # Voice chat keeps its own key copy and otherwise writes it back
            # over GameEvents, even after a successful input-settings PATCH.
            events = payload.get("GameEvents", {})
            voice_keys = {preference: events[command] or "[<Unbound>]" for command, preference in VOICE_KEYS.items()
                          if command in events}
            if voice_keys:
                check_owner(client, owner)
                if client.get("/lol-gameflow/v1/gameflow-phase") not in ("None", "Lobby"):
                    raise DataError("Начался поиск или игра. Перенос настроек остановлен.")
                resource = client.get(VOICE_PREFERENCES)
                if not isinstance(resource.get("data"), dict) or type(resource.get("schemaVersion")) is not int:
                    raise DataError("League не предоставила настройки клавиш голосового чата.")
                write_request(client, "PATCH", VOICE_PREFERENCES,
                              {"data": voice_keys, "schemaVersion": resource["schemaVersion"]})
            # LCU resolves duplicate key assignments while processing a PATCH.
            # Clear existing event bindings first; empty strings otherwise leave
            # a previous/default binding intact and steal a key from its new command.
            cleared = {}
            for section, values in payload.items():
                if not (section.endswith("Events") or section == "WASD") or not isinstance(values, dict):
                    continue
                cleared[section] = {}
                for name, value in values.items():
                    if value is None or isinstance(value, str) and (not value or value.startswith("[")):
                        cleared[section][name] = "[<Unbound>]"
                        if value is None or value == "":
                            values[name] = "[<Unbound>]"
            if any(cleared.values()):
                write_request(client, "PATCH", path, cleared)
                check_owner(client, owner)
                if client.get("/lol-gameflow/v1/gameflow-phase") not in ("None", "Lobby"):
                    raise DataError("Начался поиск или игра. Перенос настроек остановлен.")
        write_request(client, "PATCH", path, payload)
    check_owner(client, owner)
    if client.get("/lol-gameflow/v1/gameflow-phase") not in ("None", "Lobby"):
        raise DataError("Начался поиск или игра. Перенос настроек остановлен.")
    write_request(client, "POST", SAVE)
    saved = read_settings(client, owner)["snapshot"]
    api_snapshot = {k: snapshot[k] for k in ENDPOINTS}
    if not contains_settings(saved, api_snapshot):
        raise DataError("League применила не все параметры. Прежняя копия сохранена для восстановления.")
    if "extra" in snapshot:
        def guard():
            check_owner(client, owner)
            if client.get("/lol-gameflow/v1/gameflow-phase") not in ("None", "Lobby"):
                raise DataError("Начался поиск или игра. Дополнительные настройки не изменены.")
            # Gameflow can lag a newly started game process.
            import psutil
            if any((p.info.get("name") or "").casefold() == "league of legends.exe"
                   for p in psutil.process_iter(["name"])):
                raise DataError("Закройте матч перед переносом дополнительных настроек.")
        apply_extra(client, snapshot["extra"], guard)
        saved = read_settings(client, owner)["snapshot"]
        if not contains_settings(saved, snapshot):
            raise DataError("League не подтвердила дополнительные настройки. Прежняя копия сохранена.")
    return saved
