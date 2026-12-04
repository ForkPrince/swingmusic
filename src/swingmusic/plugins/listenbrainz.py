import json
import logging
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

import requests

from swingmusic.config import UserConfig
from swingmusic.logger import log as _log
from swingmusic.models.track import Track
from swingmusic.plugins import Plugin, plugin_method
from swingmusic.settings import Paths
from swingmusic.utils.threading import background

log = _log or logging.getLogger(__name__)

from importlib.metadata import version as _pkg_version

_MBID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_VERSION: str | None = None


class ListenBrainzPlugin(Plugin):
    UPLOADING_DUMPS = False

    _LB_LOCK = threading.Lock()
    _LB_LAST_CALL = 0.0
    _LB_RATE_LIMIT_UNTIL = 0.0
    _LB_MIN_INTERVAL = 1.05

    SubmitOutcome = Literal["ok", "retry", "drop", "auth"]

    def __init__(self, current_userid: int, account: dict | None = None):
        self.config = UserConfig()
        self.current_userid = current_userid
        self._account = account
        super().__init__("listenbrainz", "ListenBrainz scrobbler")
        token = self._token()
        self.set_active(bool(token))

    def _token(self) -> str:
        if self._account is not None:
            return self._account.get("token", "") or ""
        return self.config.listenbrainzTokens.get(str(self.current_userid), "")

    def _user_agent(self) -> str:
        ver = self._get_version() or "dev"
        return f"SwingMusic/{ver} ( https://github.com/swingmx/swingmusic )"

    @classmethod
    def _throttle(cls) -> None:
        """Wait until at least _LB_MIN_INTERVAL has passed since the last
        ListenBrainz call, honouring a 429-imposed wait if one was set."""
        with cls._LB_LOCK:
            wait_until = max(cls._LB_LAST_CALL + cls._LB_MIN_INTERVAL, cls._LB_RATE_LIMIT_UNTIL)
            delay = wait_until - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            cls._LB_LAST_CALL = time.monotonic()

    @classmethod
    def _note_rate_limit(cls, res) -> None:
        """If the server says we are rate limited, push the next allowed
        call out so the next attempt does not hammer it again."""
        try:
            if res.status_code != 429:
                return
            wait = res.headers.get("Retry-After") or res.headers.get("X-RateLimit-Reset-In")
            delay = float(wait) if wait is not None else 60.0
        except Exception:
            delay = 60.0
        with cls._LB_LOCK:
            cls._LB_RATE_LIMIT_UNTIL = max(cls._LB_RATE_LIMIT_UNTIL, time.monotonic() + delay)

    def _get_headers(self, token: str | None = None) -> dict[str, str]:
        if token is None:
            token = self._token()
        return {
            "Authorization": f"Token {token}",
            "Content-Type": "application/json",
            "User-Agent": self._user_agent(),
        }

    def _get_base_url(self) -> str:
        if self._account is not None:
            return (self._account.get("api_url") or "https://api.listenbrainz.org").rstrip("/")
        return self.config.listenbrainzBaseUrl.rstrip("/")

    def _dump_dir_name(self) -> str:
        if self._account is not None:
            return f"listenbrainz-{self._account.get('id', '')[:8]}"
        return "listenbrainz"

    def validate_token(self, token: str, base_url: str | None = None) -> str | None:
        """Validate a token against GET /1/validate-token.

        Returns the ListenBrainz user_name when the token is valid, else None.

        NOTE: per the API docs, BOTH a valid and an invalid token answer
        HTTP 200 with ``"code": 200`` in the body — the only thing that
        distinguishes them is ``"valid": true/false``. Checking the status
        code or ``code`` alone accepts every token, so ``valid`` is the
        only signal used here.
        """
        url = f"{(base_url or self._get_base_url()).rstrip('/')}/1/validate-token"
        try:
            self._throttle()
            res = requests.get(
                url, headers=self._get_headers(token), timeout=10
            )
            data = res.json()
            if res.status_code == 200 and data.get("valid") is True:
                return data.get("user_name") or ""
            return None
        except Exception as e:
            log.warn(f"ListenBrainz [{url}] validate error: {e}")
            return None

    def _build_payload(self, track: Track, timestamp: int | None, listen_type: str) -> dict[str, Any]:
        artist_names = [a.get("name") for a in (track.artists or []) if a.get("name")]
        artist_names = [n.strip() for n in artist_names if n and n.strip()]
        artist_name = ", ".join(artist_names) if artist_names else "Unknown Artist"

        track_metadata: dict[str, Any] = {
            "artist_name": artist_name,
            "track_name": track.title or track.og_title or "Unknown Title",
        }
        if track.album and track.album.strip() and track.album.strip().lower() != "unknown":
            track_metadata["release_name"] = track.album.strip()

        additional_info: dict[str, Any] = {}
        if track.duration:
            try:
                additional_info["duration_ms"] = int(round(float(track.duration) * 1000))
            except Exception:
                pass
        if track.track:
            additional_info["tracknumber"] = str(track.track)
        if track.disc:
            try:
                disc = int(track.disc)
                if disc > 0:
                    additional_info["discnumber"] = str(disc)
            except Exception:
                pass
        if track.albumartists:
            ra_names = [a.get("name", "").strip() for a in track.albumartists if a.get("name")]
            ra_names = [n for n in ra_names if n]
            if ra_names:
                additional_info["release_artist_name"] = ", ".join(ra_names)
        if track.genres:
            try:
                if isinstance(track.genres, list):
                    tags = [g.get("name", "").strip() for g in track.genres if isinstance(g, dict) and g.get("name")]
                    tags = [t for t in tags if t][:50]
                    if tags:
                        additional_info["tags"] = tags
                elif isinstance(track.genres, str) and track.genres.strip():
                    additional_info["tags"] = [track.genres.strip()]
            except Exception:
                pass
        for k, v in self._extract_extra_info(track).items():
            if k not in additional_info and v not in (None, "", [], {}):
                additional_info[k] = v
        ver = self._get_version()
        additional_info["submission_client"] = "SwingMusic"
        additional_info["media_player"] = "SwingMusic"
        if ver:
            additional_info["submission_client_version"] = ver
            additional_info["media_player_version"] = ver
        if additional_info:
            track_metadata["additional_info"] = additional_info

        payload: dict[str, Any] = {"track_metadata": track_metadata}
        if listen_type == "single":
            payload["listened_at"] = int(timestamp) if timestamp else int(time.time())

        return {
            "listen_type": listen_type,
            "payload": [payload],
        }

    def _get_version(self) -> str:
        global _VERSION
        if _VERSION is not None:
            return _VERSION
        try:
            _VERSION = _pkg_version("swingmusic")
        except Exception:
            try:
                from swingmusic import __version__ as _v  # type: ignore

                _VERSION = str(_v)
            except Exception:
                _VERSION = ""
        return _VERSION

    def _is_valid_mbid(self, v: str) -> bool:
        try:
            uuid.UUID(v)
            return bool(_MBID_RE.match(v))
        except Exception:
            return False

    def _extract_extra_info(self, track: Track) -> dict[str, Any]:
        extra = getattr(track, "extra", None) or {}
        file_mbids = self._extract_mbids_from_file(track.filepath) if getattr(track, "filepath", None) else {}
        norm: dict[str, Any] = {}
        for k, v in extra.items():
            nk = re.sub(r"[\s_\-]+", "", str(k).lower())
            norm[nk] = v
        for k, v in file_mbids.items():
            nk = re.sub(r"[\s_\-]+", "", str(k).lower())
            if nk not in norm or not norm[nk]:
                norm[nk] = v

        def _first_val(raw: Any) -> str:
            if isinstance(raw, list):
                for item in raw:
                    if item:
                        return str(item).strip()
                return ""
            if raw is None:
                return ""
            return str(raw).strip()

        def _all_vals(raw: Any) -> list[str]:
            if isinstance(raw, list):
                out: list[str] = []
                for item in raw:
                    s = str(item).strip()
                    if s:
                        out.extend([p.strip() for p in re.split(r"[;,]", s) if p.strip()])
                return out
            if raw is None:
                return []
            s = str(raw).strip()
            if not s:
                return []
            return [p.strip() for p in re.split(r"[;,]", s) if p.strip()]

        def lookup(*cands: str) -> str:
            for c in cands:
                nc = re.sub(r"[\s_\-]+", "", c.lower())
                if nc in norm:
                    v = _first_val(norm[nc])
                    if v:
                        return v
                for nk, nv in norm.items():
                    if nc in nk or nk in nc:
                        v = _first_val(nv)
                        if v:
                            return v
            return ""

        def lookup_list(*cands: str) -> list[str]:
            for c in cands:
                nc = re.sub(r"[\s_\-]+", "", c.lower())
                if nc in norm:
                    vals = _all_vals(norm[nc])
                    if vals:
                        return vals
                for nk, nv in norm.items():
                    if nc in nk or nk in nc:
                        vals = _all_vals(nv)
                        if vals:
                            return vals
            return []

        out: dict[str, Any] = {}
        isrc = lookup("isrc", "tsrc")
        if isrc:
            out["isrc"] = isrc.upper() if re.match(r"^[A-Za-z0-9\-]+$", isrc) else isrc
        spotify_id = lookup("spotifyid", "spotifytrackid", "spotifyurl", "spotify_id")
        if spotify_id:
            m = re.search(r"track/([a-zA-Z0-9]{22})", spotify_id)
            if m:
                out["spotify_id"] = f"https://open.spotify.com/track/{m.group(1)}"
            elif re.match(r"^spotify:track:([a-zA-Z0-9]{22})$", spotify_id):
                out["spotify_id"] = f"https://open.spotify.com/track/{spotify_id.rsplit(':', 1)[-1]}"
            elif re.match(r"^[a-zA-Z0-9]{22}$", spotify_id):
                out["spotify_id"] = f"https://open.spotify.com/track/{spotify_id}"
        origin = lookup("originurl", "origin_url", "url", "website")
        if origin and origin.startswith(("http://", "https://")):
            out["origin_url"] = origin
        for lb_key, cands in [
            ("recording_mbid", ["musicbrainztrackid", "musicbrainzrecordingid", "recordingmbid"]),
            ("release_mbid", ["musicbrainzalbumid", "musicbrainzreleaseid", "releasembid"]),
            ("release_group_mbid", ["musicbrainzreleasegroupid", "releasegroupmbid"]),
            ("track_mbid", ["musicbrainzreleasetrackid", "trackmbid"]),
        ]:
            v = lookup(*cands)
            if v and self._is_valid_mbid(v):
                out[lb_key] = v.lower()
        for lb_key, cands in [
            ("artist_mbids", ["musicbrainzartistid", "artistmbids", "musicbrainzalbumartistid"]),
            ("work_mbids", ["musicbrainzworkid", "workmbids"]),
        ]:
            vals = lookup_list(*cands)
            vals = [v.lower() for v in vals if self._is_valid_mbid(v)]
            if vals:
                out[lb_key] = list(dict.fromkeys(vals))
        return out

    def _extract_mbids_from_file(self, filepath: str) -> dict[str, Any]:
        try:
            p = Path(filepath)
            if not p.exists() or not p.is_file():
                return {}
            try:
                from mutagen import File as MutagenFile  # type: ignore
            except Exception:
                return {}
            audio = MutagenFile(filepath)
            if audio is None or not getattr(audio, "tags", None):
                return {}
            tags = audio.tags  # type: ignore
            out: dict[str, Any] = {}
            def add(k: str, v: Any):
                if v:
                    out[k] = v
            for key, val in tags.items():
                lk = str(key).lower()
                vals = val if isinstance(val, list) else [val]
                vals = [str(x).strip() for x in vals if str(x).strip()]
                if not vals:
                    continue
                v0 = vals[0]
                if "musicbrainz_trackid" in lk or "ufid:http://musicbrainz.org" in lk:
                    add("musicbrainz_trackid", v0)
                elif "musicbrainz_albumid" in lk:
                    add("musicbrainz_albumid", v0)
                elif "musicbrainz_releasegroupid" in lk:
                    add("musicbrainz_releasegroupid", v0)
                elif "musicbrainz_artistid" in lk:
                    add("musicbrainz_artistid", ";".join(vals))
                elif "musicbrainz_workid" in lk:
                    add("musicbrainz_workid", ";".join(vals))
                elif lk == "isrc" or lk.endswith(":isrc"):
                    add("isrc", v0)
                elif "spotify" in lk:
                    add("spotify_id", v0)
            return out
        except Exception:
            return {}

    def _post_listens(self, payload: dict[str, Any]) -> SubmitOutcome:
        """POST a listen document to /1/submit-listens.

        Per the API docs a 200 means the listen(s) were accepted, 400 means
        the JSON was invalid, and 401 means the token was rejected. A 400 is
        permanent for that payload, a 401 is permanent until the user saves
        a new token, and only 429/5xx/network errors are worth retrying.
        """
        base = self._get_base_url()
        url = f"{base}/1/submit-listens"
        try:
            self._throttle()
            res = requests.post(url, headers=self._get_headers(), json=payload, timeout=15)
        except Exception as e:
            log.warn(f"ListenBrainz [{base}] request error: {e}")
            return "retry"

        if res.status_code in (200, 202):
            return "ok"

        if res.status_code == 429:
            self._note_rate_limit(res)
            log.warn(f"ListenBrainz [{base}] rate limited (429); listen kept for retry")
            return "retry"

        try:
            body = res.json()
        except Exception:
            body = res.text

        if res.status_code == 401:
            log.error(f"ListenBrainz [{base}] rejected the token (401). Re-enter the token in Settings > Plugins > ListenBrainz; queued listens are kept, nothing will be retried until then.")
            return "auth"

        if res.status_code == 400:
            log.error(f"ListenBrainz [{base}] rejected the listen as invalid (400): {body}. Dropping it instead of retrying it forever.")
            return "drop"

        log.error(f"ListenBrainz [{base}] submit error {res.status_code}: {body}")
        return "retry"

    @plugin_method
    @background
    def scrobble(self, track: Track, timestamp: int):
        payload = self._build_payload(track, timestamp, "single")
        outcome = self._post_listens(payload)

        if outcome == "retry":
            self.dump_scrobble(payload)
        elif outcome == "ok":
            self.upload_dumps()

        return outcome == "ok"

    @plugin_method
    @background
    def submit_playing_now(self, track: Track):
        payload = self._build_payload(track, None, "playing_now")
        try:
            self._post_listens(payload)
        except Exception as e:
            log.warn(f"ListenBrainz [{self._get_base_url()}] playing_now error: {e}")

    def dump_scrobble(self, data: dict[str, Any]):
        dump_dir = Paths().plugins_path / self._dump_dir_name()
        if not dump_dir.exists():
            dump_dir.mkdir(parents=True, exist_ok=True)

        path = dump_dir / f"{int(time.time() * 1000)}.json"
        path.write_text(json.dumps(data))

    def upload_dumps(self):
        if self.UPLOADING_DUMPS:
            return

        self.UPLOADING_DUMPS = True
        dump_dir = Paths().plugins_path / self._dump_dir_name()

        if not dump_dir.exists():
            self.UPLOADING_DUMPS = False
            return

        try:
            for file in sorted(dump_dir.iterdir()):
                if file.suffix != ".json":
                    continue
                try:
                    with open(file, "r") as f:
                        data = json.load(f)
                except Exception:
                    file.unlink(missing_ok=True)
                    continue

                outcome = self._post_listens(data)
                if outcome == "ok":
                    file.unlink(missing_ok=True)
                elif outcome == "drop":
                    file.unlink(missing_ok=True)
                else:
                    break
        finally:
            self.UPLOADING_DUMPS = False
