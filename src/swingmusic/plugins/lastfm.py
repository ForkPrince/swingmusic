import json
import logging
import time
from hashlib import md5
from typing import Any
from urllib.parse import quote_plus

import requests

from swingmusic.config import UserConfig
from swingmusic.logger import log as _log
from swingmusic.models.track import Track
from swingmusic.plugins import Plugin, plugin_method
from swingmusic.settings import Paths
from swingmusic.utils.threading import background

log = _log or logging.getLogger(__name__)


class LastFmPlugin(Plugin):
    """
    Scrobbler for Last.fm and any service speaking the same
    AudioScrobbler 2.0 protocol (Libre.fm / GNU FM, ...).

    A service is described by class attributes; subclasses only override
    those. The API URL / auth URL are methods (not constants) so a later
    layer can make them configurable per service without touching the
    protocol code below.
    """

    SERVICE_NAME = "lastfm"
    SERVICE_LABEL = "Last.fm"
    DEFAULT_API_URL = "http://ws.audioscrobbler.com/2.0/"
    DEFAULT_AUTH_URL = "https://www.last.fm/api/auth/"
    API_KEY_ATTR = "lastfmApiKey"
    API_SECRET_ATTR = "lastfmApiSecret"
    SESSION_KEYS_ATTR = "lastfmSessionKeys"
    API_URL_ATTR = "lastfmApiUrl"
    AUTH_URL_ATTR = "lastfmAuthUrl"
    DUMP_DIR = "lastfm"

    UPLOADING_DUMPS = False

    def __init__(self, current_userid: int, account: dict | None = None):
        self.config = UserConfig()
        self.current_userid = current_userid
        self._account = account
        self._auth_error: str | None = None
        super().__init__(self.SERVICE_NAME, f"{self.SERVICE_LABEL} scrobbler")
        self.set_active(
            bool(
                self._api_key()
                and self._api_secret()
                and self._session_keys().get(str(self.current_userid))
            )
        )

    # SECTION: service identity / endpoints

    def _api_key(self) -> str:
        if self._account is not None:
            return self._account.get("api_key") or getattr(self.config, self.API_KEY_ATTR, "") or ""
        return getattr(self.config, self.API_KEY_ATTR, "") or ""

    def _api_secret(self) -> str:
        if self._account is not None:
            return self._account.get("api_secret") or getattr(self.config, self.API_SECRET_ATTR, "") or ""
        return getattr(self.config, self.API_SECRET_ATTR, "") or ""

    def _session_keys(self) -> dict[str, str]:
        if self._account is not None:
            return {str(self.current_userid): self._account.get("session_key", "") or ""}
        return getattr(self.config, self.SESSION_KEYS_ATTR, {}) or {}

    def _set_session_keys(self, keys: dict[str, str]) -> None:
        if self._account is not None:
            self._account["session_key"] = keys.get(str(self.current_userid), "") or ""
            self.config.scrobbleAccounts = self.config.scrobbleAccounts
            return
        setattr(self.config, self.SESSION_KEYS_ATTR, keys)

    def _api_url(self) -> str:
        if self._account is not None:
            return self._account.get("api_url") or self._config_api_url()
        return self._config_api_url()

    def _config_api_url(self) -> str:
        if self.API_URL_ATTR:
            return getattr(self.config, self.API_URL_ATTR, "") or self.DEFAULT_API_URL
        return self.DEFAULT_API_URL

    def _auth_url(self) -> str:
        if self._account is not None:
            return self._account.get("auth_url") or self._config_auth_url()
        return self._config_auth_url()

    def _config_auth_url(self) -> str:
        if self.AUTH_URL_ATTR:
            return getattr(self.config, self.AUTH_URL_ATTR, "") or self.DEFAULT_AUTH_URL
        return self.DEFAULT_AUTH_URL

    def _dump_dir_name(self) -> str:
        if self._account is not None:
            return f"{self.DUMP_DIR}-{self._account.get('id', '')[:8]}"
        return self.DUMP_DIR

    def get_api_signature(self, data: dict[str, Any]) -> str:
        params = {k: v for k, v in data.items()}

        signature = "".join(f"{k}{v}" for k, v in sorted(params.items()))
        signature += self._api_secret()

        return md5(signature.encode("utf-8")).hexdigest()

    def post(self, data: dict[str, Any], useSessionKey: bool = True):
        url = f"{self._api_url().rstrip('/')}/?format=json"
        data["api_key"] = self._api_key()
        if useSessionKey:
            data["sk"] = self._session_keys().get(str(self.current_userid))

        data["api_sig"] = self.get_api_signature(data)

        final_url = (
            url + "&" + "&".join(f"{k}={quote_plus(str(v))}" for k, v in data.items())
        )

        return requests.post(final_url)

    def get_session_key(self, token: str):
        info = self.get_session_info(token)
        return info["key"] if info else None

    def get_session_info(self, token: str):
        """Exchange an auth token for a session, returning its key and
        the account's user name (or None if the exchange failed). On
        failure, `self._auth_error` holds the service's own message so
        the caller can show it instead of a generic error."""
        data = {
            "method": "auth.getSession",
            "token": token,
        }

        res = None
        try:
            res = self.post(data, useSessionKey=False)
            payload = res.json()
            session = payload["session"]
            self._auth_error = None
            return {"key": session["key"], "name": session.get("name", "")}
        except Exception as e:
            message = None
            if res is not None:
                try:
                    payload = res.json()
                    if isinstance(payload, dict):
                        message = payload.get("message")
                except Exception:
                    pass
            self._auth_error = str(message) if message else (str(e) or "Invalid token")
            log.error(
                "get_session_info failed: %s (response: %s)",
                self._auth_error,
                getattr(res, "text", "")[:500] if res is not None else None,
            )
            return None

    @plugin_method
    @background
    def scrobble(self, track: Track, timestamp: int):
        data = {
            "method": "track.scrobble",
            "artist": track.artists[0]["name"],
            "track": track.title,
            "timestamp": timestamp,
            "album": track.album,
            "albumArtist": track.albumartists[0]["name"],
        }

        success = self.post_scrobble_data({**data})

        if not success:
            self.dump_scrobble(data)
        else:
            self.upload_dumps()

        return success

    def post_scrobble_data(self, data: dict[str, Any]):
        """
        Uploads the scrobble data and handles the
        response from the lastfm scrobble endpoint.
        """
        try:
            res = self.post(data)
        except Exception as e:
            log.warn("scrobble response error" + str(e))
            return False

        try:
            res_json: dict[str, Any] = res.json()
        except requests.exceptions.JSONDecodeError:
            return False

        if res_json.get("error"):
            log.error(f"{self.SERVICE_LABEL}: scrobble error" + str(res_json))

            if res_json["error"] == 9:
                log.error(f"{self.SERVICE_LABEL}: Invalid session key")
                # Invalid session key
                keys = self._session_keys()
                try:
                    keys.pop(str(self.current_userid))
                except KeyError:
                    pass

                self._set_session_keys(keys)
                return False

        if res_json.get("scrobbles", {}).get("@attr", {}).get("accepted") == 1:
            return True

        return False

    # SECTION: Persistence
    def dump_scrobble(self, data: dict[str, Any]):
        """
        Dumps the scrobble data to a file in the plugin directory.
        """
        dump_dir = Paths().plugins_path / self._dump_dir_name()
        if not dump_dir.exists():
            dump_dir.mkdir(parents=True, exist_ok=True)

        path = dump_dir / f"{int(time.time())}.json"
        path.write_text(json.dumps(data))

    def upload_dumps(self):
        """
        Uploads the scrobble dumps to the scrobble endpoint.
        """
        if type(self).UPLOADING_DUMPS:
            return

        type(self).UPLOADING_DUMPS = True
        dump_dir = Paths().plugins_path / self._dump_dir_name()

        if not dump_dir.exists():
            type(self).UPLOADING_DUMPS = False
            return

        try:
            for file in dump_dir.iterdir():
                with open(file, "r") as f:
                    data = json.load(f)
                    success = self.post_scrobble_data(data)

                    if success:
                        file.unlink()
        finally:
            type(self).UPLOADING_DUMPS = False


class LibreFmPlugin(LastFmPlugin):
    """
    Libre.fm scrobbler (GNU FM).

    Libre.fm speaks the same AudioScrobbler 2.0 protocol as Last.fm — only
    the endpoints differ (https://libre.fm/2.0/ and
    https://libre.fm/api/auth/). GNU FM does not require per-application
    API registration: it only checks that the API key is 32 characters
    long, so the client ships a fixed key/secret pair (derived from the
    app name; admins can override them in config). No key/secret entry
    is needed in the UI — connecting is just the browser auth flow.
    """

    SERVICE_NAME = "librefm"
    SERVICE_LABEL = "Libre.fm"
    DEFAULT_API_URL = "https://libre.fm/2.0/"
    DEFAULT_AUTH_URL = "https://libre.fm/api/auth/"
    API_KEY_ATTR = "librefmApiKey"
    API_SECRET_ATTR = "librefmApiSecret"
    SESSION_KEYS_ATTR = "librefmSessionKeys"
    API_URL_ATTR = None
    AUTH_URL_ATTR = None
    DUMP_DIR = "librefm"

    UPLOADING_DUMPS = False
