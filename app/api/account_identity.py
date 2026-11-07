"""Read the current Riot ID and League platform from the owner's Riot session."""

import requests

from app.api.developer_api import DataError
from app.api.rankings import region_from_userinfo


class IdentityError(Exception):
    def __init__(self, message, retry_after=60):
        super().__init__(message)
        self.retry_after = retry_after


def fetch_account_identity(account, token):
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.get("https://auth.riotgames.com/userinfo",
                                   headers={"Authorization": "Bearer " + token},
                                   timeout=(5, 15), allow_redirects=False)
        if response.status_code == 429:
            retry = response.headers.get("Retry-After", "")
            raise IdentityError("Riot ограничил обновление профиля.",
                                min(int(retry), 86400) if retry.isdigit() else 60)
        if response.status_code != 200:
            raise IdentityError("Не удалось проверить Riot ID и сервер аккаунта.")
        data = response.json()
    except (requests.RequestException, ValueError):
        raise IdentityError("Не удалось связаться с Riot для проверки профиля.") from None
    owner = str(account.get("puuid") or "").casefold()
    if not owner or not isinstance(data, dict) or str(data.get("sub") or "").casefold() != owner:
        raise IdentityError("Riot вернул профиль другого аккаунта.")
    result = {}
    acct = data.get("acct")
    if isinstance(acct, dict):
        name, tag = acct.get("game_name"), acct.get("tag_line")
        if (isinstance(name, str) and isinstance(tag, str) and name.strip() and tag.strip()
                and len(name) <= 64 and len(tag) <= 32
                and not any(ord(char) < 32 or char == "#" for char in name + tag)):
            result["riot_id"] = name.strip() + "#" + tag.strip()
    try:
        result["league_region"] = region_from_userinfo(account, data)
    except DataError:
        pass  # Missing League information must not erase a known server or block a rename.
    if not result:
        raise IdentityError("Riot не предоставил Riot ID или сервер аккаунта.")
    return result
