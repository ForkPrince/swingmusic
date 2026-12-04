"""Multiple scrobble accounts per user.

One Swing Music user can connect several accounts — several Last.fm /
Libre.fm / GNU FM accounts and several ListenBrainz accounts — and a
track is scrobbled to every connected one.

Storage is a single per-user list on UserConfig::

    scrobbleAccounts: dict[user_id, list[account]]

where an account is::

    {
        "id": "<uuid4 hex>",
        "service": "lastfm" | "librefm" | "listenbrainz",
        "label": "My Last.fm",
        "api_url": "http://ws.audioscrobbler.com/2.0/",   # lastfm-family + LB base URL
        "auth_url": "https://www.last.fm/api/auth/",        # lastfm-family only
        "api_key": "...", "api_secret": "...",              # lastfm-family
        "session_key": "...",                               # lastfm-family
        "token": "...",                                     # listenbrainz
        "user_name": "...",                                 # display name from the service
    }

Only the fields a service uses are stored. Secrets (token, session_key,
api_secret) never leave the server: `sanitize_account` strips them for
API responses.

Migration: users who connected before this existed have their single
account in the legacy fields (lastfmSessionKeys, librefmSessionKeys,
listenbrainzTokens + the Last.fm/ListenBrainz URL settings). The first
time their account list is read, those are copied into accounts once
and the list is persisted; the legacy fields are left in place.
"""

import uuid

SERVICES = ("lastfm", "librefm", "listenbrainz")

SERVICE_LABELS = {
    "lastfm": "Last.fm",
    "librefm": "Libre.fm",
    "listenbrainz": "ListenBrainz",
}

DEFAULT_API_URLS = {
    "lastfm": "http://ws.audioscrobbler.com/2.0/",
    "librefm": "https://libre.fm/2.0/",
    "listenbrainz": "https://api.listenbrainz.org",
}

DEFAULT_AUTH_URLS = {
    "lastfm": "https://www.last.fm/api/auth/",
    "librefm": "https://libre.fm/api/auth/",
}

SECRET_FIELDS = ("token", "session_key", "api_secret")


def new_account_id() -> str:
    return uuid.uuid4().hex


def _persist(config) -> None:
    config.scrobbleAccounts = config.scrobbleAccounts


def get_scrobble_accounts(config, userid: int) -> list[dict]:
    """All scrobble accounts for a user, migrating legacy fields once.

    Migration happens exactly on the first read (when the user has no
    list yet), and the returned list is always the stored one — so
    callers that mutate it (upsert/delete/sync) change the persisted
    list, not an orphan copy. Checking `if not accounts` instead
    would re-run the migration on every read of an empty list and
    hand back a fresh list each time, silently dropping new accounts.
    """
    accounts = config.scrobbleAccounts.get(str(userid))
    if accounts is None:
        accounts = _migrate_legacy(config, userid)
        config.scrobbleAccounts[str(userid)] = accounts
        _persist(config)

    return accounts


def _migrate_legacy(config, userid: int) -> list[dict]:
    """Build accounts from the pre-accounts single-account fields."""
    uid = str(userid)
    migrated: list[dict] = []

    lastfm_key = (config.lastfmSessionKeys or {}).get(uid)
    if lastfm_key:
        migrated.append({
            "id": new_account_id(),
            "service": "lastfm",
            "label": SERVICE_LABELS["lastfm"],
            "api_url": getattr(config, "lastfmApiUrl", "") or DEFAULT_API_URLS["lastfm"],
            "auth_url": getattr(config, "lastfmAuthUrl", "") or DEFAULT_AUTH_URLS["lastfm"],
            "api_key": getattr(config, "lastfmApiKey", "") or "",
            "api_secret": getattr(config, "lastfmApiSecret", "") or "",
            "session_key": lastfm_key,
        })

    librefm_key = (config.librefmSessionKeys or {}).get(uid)
    if librefm_key:
        migrated.append({
            "id": new_account_id(),
            "service": "librefm",
            "label": SERVICE_LABELS["librefm"],
            "api_url": DEFAULT_API_URLS["librefm"],
            "auth_url": DEFAULT_AUTH_URLS["librefm"],
            "session_key": librefm_key,
        })

    lb_token = (config.listenbrainzTokens or {}).get(uid)
    if lb_token:
        migrated.append({
            "id": new_account_id(),
            "service": "listenbrainz",
            "label": SERVICE_LABELS["listenbrainz"],
            "api_url": getattr(config, "listenbrainzBaseUrl", "") or DEFAULT_API_URLS["listenbrainz"],
            "token": lb_token,
        })

    return migrated


def find_account(accounts: list[dict], account_id: str) -> dict | None:
    for account in accounts:
        if account.get("id") == account_id:
            return account
    return None


def find_account_by_service(accounts: list[dict], service: str, api_url: str | None = None) -> dict | None:
    for account in accounts:
        if account.get("service") != service:
            continue
        if api_url and account.get("api_url") != api_url:
            continue
        return account
    return None


def sanitize_account(account: dict) -> dict:
    """Copy of an account safe to send to the browser: no secrets."""
    out = {k: v for k, v in account.items() if k not in SECRET_FIELDS}
    out["connected"] = bool(
        account.get("session_key") if account.get("service") != "listenbrainz"
        else account.get("token")
    )
    return out


def upsert_account(config, userid: int, account: dict) -> dict:
    """Insert a new account or replace the one with the same id."""
    accounts = get_scrobble_accounts(config, userid)
    for i, existing in enumerate(accounts):
        if existing.get("id") == account.get("id"):
            accounts[i] = account
            _persist(config)
            return account
    accounts.append(account)
    _persist(config)
    return account


def delete_account(config, userid: int, account_id: str) -> bool:
    accounts = get_scrobble_accounts(config, userid)
    for i, existing in enumerate(accounts):
        if existing.get("id") == account_id:
            del accounts[i]
            _persist(config)
            return True
    return False


def sync_legacy_account(config, userid: int, service: str, **fields) -> dict:
    """Write-through for the legacy single-account endpoints.

    Keeps the accounts list consistent when something (an older client,
    an API call) uses the old per-service token/session endpoints: the
    matching account for that service is updated in place, or created
    if there is none yet. `fields` holds the credential/URL values;
    falsy credential values clear the stored ones.
    """
    accounts = get_scrobble_accounts(config, userid)
    account = find_account_by_service(accounts, service, fields.get("api_url"))
    if account is None:
        account = {
            "id": new_account_id(),
            "service": service,
            "label": SERVICE_LABELS[service],
        }
        accounts.append(account)
    for key, value in fields.items():
        if value:
            account[key] = value
        else:
            account.pop(key, None)
    _persist(config)
    return account
