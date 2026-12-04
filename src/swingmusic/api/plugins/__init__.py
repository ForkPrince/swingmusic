from flask_openapi3 import APIBlueprint, Tag
from pydantic import BaseModel, Field

from swingmusic.api.auth import admin_required
from swingmusic.config import UserConfig
from swingmusic.db.userdata import PluginTable
from swingmusic.plugins.accounts import (
    DEFAULT_API_URLS,
    DEFAULT_AUTH_URLS,
    SERVICE_LABELS,
    SERVICES,
    delete_account,
    find_account,
    get_scrobble_accounts,
    new_account_id,
    sanitize_account,
    sync_legacy_account,
    upsert_account,
)
from swingmusic.plugins.lastfm import LastFmPlugin, LibreFmPlugin
from swingmusic.plugins.listenbrainz import ListenBrainzPlugin
from swingmusic.utils.auth import get_current_userid

bp_tag = Tag(name="Plugins", description="Manage plugins")
api = APIBlueprint("plugins", __name__, url_prefix="/plugins", abp_tags=[bp_tag])


@api.get("/")
def get_all_plugins():
    """
    List all plugins
    """
    plugins = PluginTable.get_all()
    return {"plugins": plugins}


class PluginBody(BaseModel):
    plugin: str = Field(description="The plugin name", example="lyrics")


class PluginActivateBody(PluginBody):
    active: bool = Field(
        description="New plugin active state", example=False, default=False
    )


@api.post("/setactive")
@admin_required()
def activate_deactivate_plugin(body: PluginActivateBody):
    """
    Activate/Deactivate plugin
    """
    name = body.plugin
    PluginTable.activate(name, body.active)

    return {"message": "OK"}, 200


class PluginSettingsBody(PluginBody):
    settings: dict = Field(
        description="The new plugin settings", example={"key": "value"}
    )


@api.post("/settings")
@admin_required()
def update_plugin_settings(body: PluginSettingsBody):
    """
    Update plugin settings
    """
    plugin = body.plugin
    settings = body.settings

    if not plugin or not settings:
        return {"error": "Missing plugin or settings"}, 400

    PluginTable.update_settings(plugin, settings)
    plugin = PluginTable.get_by_name(plugin)

    return {"status": "success", "settings": plugin.settings}


class LastFmSessionBody(BaseModel):
    token: str = Field(description="The token to use to create the session")


@api.post("/lastfm/session/create")
def create_lastfm_session(body: LastFmSessionBody):
    """
    Create a Last.fm session
    """
    if not body.token:
        return {"error": "Missing token"}, 400

    lastfm = LastFmPlugin(current_userid=get_current_userid())
    info = lastfm.get_session_info(body.token)
    session_key = info["key"] if info else None

    if session_key:
        config = UserConfig()
        current_user = get_current_userid()
        config.lastfmSessionKeys[str(current_user)] = session_key
        config.lastfmSessionKeys = config.lastfmSessionKeys
        sync_legacy_account(
            config, current_user, "lastfm",
            api_url=config.lastfmApiUrl,
            auth_url=config.lastfmAuthUrl,
            api_key=config.lastfmApiKey,
            api_secret=config.lastfmApiSecret,
            session_key=session_key,
            user_name=info["name"],
        )

    return {"status": "success", "session_key": session_key}


@api.post("/lastfm/session/delete")
def delete_lastfm_session():
    """
    Delete the Last.fm session
    """
    config = UserConfig()
    current_user = get_current_userid()
    config.lastfmSessionKeys[str(current_user)] = ""
    config.lastfmSessionKeys = config.lastfmSessionKeys
    sync_legacy_account(config, current_user, "lastfm", session_key=None)

    return {"status": "success"}


class LibreFmSessionBody(BaseModel):
    token: str = Field(description="The token to use to create the session")


@api.post("/librefm/session/create")
def create_librefm_session(body: LibreFmSessionBody):
    """
    Create a Libre.fm session
    """
    if not body.token:
        return {"error": "Missing token"}, 400

    librefm = LibreFmPlugin(current_userid=get_current_userid())
    info = librefm.get_session_info(body.token)
    session_key = info["key"] if info else None

    if session_key:
        config = UserConfig()
        current_user = get_current_userid()
        config.librefmSessionKeys[str(current_user)] = session_key
        config.librefmSessionKeys = config.librefmSessionKeys
        sync_legacy_account(
            config, current_user, "librefm",
            api_url="https://libre.fm/2.0/",
            auth_url="https://libre.fm/api/auth/",
            session_key=session_key,
            user_name=info["name"],
        )

    return {"status": "success", "session_key": session_key}


@api.post("/librefm/session/delete")
def delete_librefm_session():
    """
    Delete the Libre.fm session
    """
    config = UserConfig()
    current_user = get_current_userid()
    config.librefmSessionKeys[str(current_user)] = ""
    config.librefmSessionKeys = config.librefmSessionKeys
    sync_legacy_account(config, current_user, "librefm", session_key=None)

    return {"status": "success"}


class ListenBrainzTokenBody(BaseModel):
    token: str = Field(description="ListenBrainz user token")
    base_url: str | None = Field(
        default=None, description="Custom ListenBrainz API base URL"
    )


@api.post("/listenbrainz/token")
def set_listenbrainz_token(body: ListenBrainzTokenBody):
    """
    Save ListenBrainz token for current user
    """
    if not body.token:
        return {"error": "Missing token"}, 400

    base_url = body.base_url.strip().rstrip("/") if body.base_url else None

    config = UserConfig()
    current_user = get_current_userid()

    plugin = ListenBrainzPlugin(current_userid=current_user)
    user_name = plugin.validate_token(body.token, base_url)
    if user_name is None:
        return {"error": "Invalid token"}, 401

    if base_url:
        config.listenbrainzBaseUrl = base_url

    config.listenbrainzTokens[str(current_user)] = body.token
    config.listenbrainzTokens = config.listenbrainzTokens
    sync_legacy_account(
        config, current_user, "listenbrainz",
        api_url=base_url or config.listenbrainzBaseUrl,
        token=body.token,
        user_name=user_name,
    )

    return {"status": "success", "user_name": user_name}


@api.delete("/listenbrainz/token")
def delete_listenbrainz_token():
    """
    Delete ListenBrainz token for current user
    """
    config = UserConfig()
    current_user = get_current_userid()
    try:
        config.listenbrainzTokens.pop(str(current_user))
    except KeyError:
        pass
    config.listenbrainzTokens = config.listenbrainzTokens
    sync_legacy_account(config, current_user, "listenbrainz", token=None)

    return {"status": "success"}


@api.get("/listenbrainz/status")
def listenbrainz_status():
    """
    Check ListenBrainz connectivity for current user
    """
    config = UserConfig()
    current_user = get_current_userid()
    token = config.listenbrainzTokens.get(str(current_user), "")
    if not token:
        return {"connected": False}

    plugin = ListenBrainzPlugin(current_userid=current_user)
    user_name = plugin.validate_token(token)
    return {"connected": user_name is not None, "user_name": user_name or "", "base_url": config.listenbrainzBaseUrl}


# SECTION: Multiple scrobble accounts
#
# One user can connect several Last.fm / Libre.fm / ListenBrainz accounts.
# The legacy per-service endpoints above stay working and write through
# to the matching account, so older clients keep working.


class ScrobbleAccountBody(BaseModel):
    service: str = Field(description="Service: lastfm, librefm or listenbrainz")
    label: str | None = Field(default=None, description="Display name for the account")
    api_url: str | None = Field(default=None, description="API base URL (lastfm-family) or ListenBrainz base URL")
    auth_url: str | None = Field(default=None, description="Auth page URL (lastfm-family)")
    api_key: str | None = Field(default=None, description="API key (Last.fm only; Libre.fm needs none)")
    api_secret: str | None = Field(default=None, description="API secret (Last.fm only)")
    token: str | None = Field(default=None, description="ListenBrainz user token")


class ScrobbleAccountSessionBody(BaseModel):
    token: str = Field(description="The auth token from the browser approval flow")


class ScrobbleAccountPath(BaseModel):
    account_id: str = Field(description="The ID of the scrobble account")


def _account_plugin(account: dict):
    """Plugin bound to an account, for token/session exchange."""
    userid = get_current_userid()
    if account["service"] == "listenbrainz":
        return ListenBrainzPlugin(current_userid=userid, account=account)
    if account["service"] == "librefm":
        return LibreFmPlugin(current_userid=userid, account=account)
    return LastFmPlugin(current_userid=userid, account=account)


@api.get("/scrobble-accounts")
def list_scrobble_accounts():
    """
    List the current user's scrobble accounts (secrets stripped)
    """
    config = UserConfig()
    accounts = get_scrobble_accounts(config, get_current_userid())
    return {"accounts": [sanitize_account(a) for a in accounts]}


@api.post("/scrobble-accounts")
def create_scrobble_account(body: ScrobbleAccountBody):
    """
    Add a scrobble account.

    ListenBrainz accounts are validated (and connected) right away: the
    token must check out against the given base URL. Last.fm-family
    accounts are created unconnected; the browser auth flow finishes
    them via POST /scrobble-accounts/<id>/session.
    """
    if body.service not in SERVICES:
        return {"error": f"Unknown service: {body.service}"}, 400

    config = UserConfig()
    current_user = get_current_userid()

    account: dict = {
        "id": new_account_id(),
        "service": body.service,
        "label": (body.label or "").strip() or SERVICE_LABELS[body.service],
        "api_url": (body.api_url or "").strip().rstrip("/")
        or DEFAULT_API_URLS[body.service],
    }
    if body.service in ("lastfm", "librefm"):
        account["auth_url"] = (body.auth_url or "").strip().rstrip("/") or DEFAULT_AUTH_URLS[body.service]
        if body.api_key:
            account["api_key"] = body.api_key.strip()
        if body.api_secret:
            account["api_secret"] = body.api_secret.strip()
        upsert_account(config, current_user, account)
        return {"status": "success", "account": sanitize_account(account)}

    if not body.token:
        return {"error": "Missing token"}, 400
    plugin = ListenBrainzPlugin(current_userid=current_user)
    user_name = plugin.validate_token(body.token.strip(), account["api_url"])
    if user_name is None:
        return {"error": "Invalid token"}, 401
    account["token"] = body.token.strip()
    account["user_name"] = user_name
    upsert_account(config, current_user, account)
    return {"status": "success", "account": sanitize_account(account)}


@api.post("/scrobble-accounts/<account_id>/session")
def create_scrobble_account_session(path: ScrobbleAccountPath, body: ScrobbleAccountSessionBody):
    """
    Finish connecting a Last.fm-family account: exchange the browser
    auth token for a session key and store it on the account.
    """
    account_id = path.account_id
    if not body.token:
        return {"error": "Missing token"}, 400

    config = UserConfig()
    current_user = get_current_userid()
    account = find_account(get_scrobble_accounts(config, current_user), account_id)
    if account is None:
        return {"error": "Account not found"}, 404
    if account["service"] == "listenbrainz":
        return {"error": "ListenBrainz accounts connect with a token, not a session"}, 400

    plugin = _account_plugin(account)
    info = plugin.get_session_info(body.token)
    if info is None:
        return {"error": getattr(plugin, "_auth_error", None) or "Invalid token"}, 401
    account["session_key"] = info["key"]
    account["user_name"] = info["name"]
    upsert_account(config, current_user, account)
    return {"status": "success", "account": sanitize_account(account)}


@api.delete("/scrobble-accounts/<account_id>")
def delete_scrobble_account(path: ScrobbleAccountPath):
    """
    Remove a scrobble account
    """
    account_id = path.account_id
    config = UserConfig()
    if not delete_account(config, get_current_userid(), account_id):
        return {"error": "Account not found"}, 404
    return {"status": "success"}


@api.post("/scrobble-accounts/<account_id>/auth-token")
def get_scrobble_account_auth_token(path: ScrobbleAccountPath):
    """
    Start connecting a Last.fm-family account: ask the service for an
    auth token and return the approval page URL. The API key/secret
    never leave the server — the token is minted here, the user approves
    it in the browser, and POST .../session finishes the connection.
    """
    account_id = path.account_id
    config = UserConfig()
    current_user = get_current_userid()
    account = find_account(get_scrobble_accounts(config, current_user), account_id)
    if account is None:
        return {"error": "Account not found"}, 404
    if account["service"] == "listenbrainz":
        return {"error": "ListenBrainz accounts connect with a token, not a session"}, 400

    plugin = _account_plugin(account)
    try:
        res = plugin.post({"method": "auth.getToken"}, useSessionKey=False)
        token = res.json()["token"]
    except Exception:
        return {"error": "Could not reach the service for an auth token"}, 502
    auth_url = (
        plugin._auth_url().rstrip("/")
        + f"/?api_key={plugin._api_key()}&token={token}"
    )
    return {"status": "success", "token": token, "auth_url": auth_url}
