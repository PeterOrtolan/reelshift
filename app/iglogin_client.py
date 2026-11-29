"""
iglogin_client.py - Instagram OAuth flow + token management.

Supports TWO flows, branched on the token record's `kind` field:

  * "classic" (default, also for old records with no `kind`):
    Instagram API with Instagram Login. graph.instagram.com host.
    authorize = instagram.com/oauth/authorize?client_id&scope&response_type=code
    exchange  = api.instagram.com/oauth/access_token -> graph.instagram.com long token (60d)
    publish   = graph.instagram.com/v21.0/{ig_id}/media (video_url handed to Meta)
    refresh   = graph.instagram.com/refresh_access_token

  * "unified":
    Instagram API with Unified Login (Facebook Login for Business + config_id).
    graph.facebook.com host. One Business Integration System User Access Token
    can cover several IG accounts the client shared.
    authorize = facebook.com/dialog/oauth?client_id&config_id&response_type=code&override_default_response_type=true
    exchange  = graph.facebook.com/{ver}/oauth/access_token (no short/long step; no expires_in)
    discover  = graph.facebook.com/{ver}/me/assigned_instagram_accounts -> /{id}?fields=username
    publish   = graph.facebook.com/{ver}/{ig_id}/media with upload_type=resumable; file bytes
                uploaded by the bot (NOT the video_url), since Unified Login does not accept
                a remote video_url the way classic IG Login does.
    health    = debug_token check (input_token + access_token=APP_ID|APP_SECRET); no refresh.

Tokens are stored in a JSON file keyed by IG user_id. Unified tokens are stored
under EACH covered ig_id (same record), so get_token(ig_id) resolves for any
account the token covers.

classic flow is unchanged from the pre-unified behavior.
"""
import os
import time
import json
import secrets
import logging
import tempfile
from pathlib import Path
from datetime import datetime, timedelta
from urllib.parse import quote

import requests

log = logging.getLogger("iglogin")

# --- classic (Instagram API with Instagram Login) ---
AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
SHORT_TOKEN_URL = "https://api.instagram.com/oauth/access_token"
LONG_TOKEN_URL = "https://graph.instagram.com/access_token"
REFRESH_URL = "https://graph.instagram.com/refresh_access_token"
GRAPH_BASE = "https://graph.instagram.com/v21.0"
SCOPES = "instagram_business_basic,instagram_business_content_publish"

# --- unified (Instagram API with Unified Login / Facebook Login for Business) ---
FB_DIALOG_URL = "https://www.facebook.com/dialog/oauth"
FB_OAUTH_TOKEN_URL = "https://graph.facebook.com"   # + /{ver}/oauth/access_token
DEFAULT_FB_GRAPH_VERSION = "v27.0"


def build_relay_state(bot_id, flow, secret):
    """Build the self-hosted relay OAuth state: <bot_id>.<flow>.<nonce>.<hmac>.

    flow = "u" (Unified / Facebook Login for Business) or "c" (classic IG Login).
    The HMAC (SHA-256, base64url, unpadded) is verified by the relay so a
    callback can only be routed to the bot that created the state.
    """
    import base64 as _b64, hashlib as _hashlib, hmac as _hmac, secrets as _secrets
    nonce = _secrets.token_urlsafe(16)
    msg = f"{bot_id}.{flow}.{nonce}"
    sig = _b64.urlsafe_b64encode(
        _hmac.new(secret.encode(), msg.encode(), _hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    return f"{msg}.{sig}"


class IGLoginClient:
    def __init__(self, app_id, app_secret, redirect_uri, tokens_path,
                 config_id=None, graph_version=None):
        self.app_id = str(app_id)
        self.app_secret = app_secret
        self.redirect_uri = redirect_uri
        self.tokens_path = str(tokens_path)
        # config_id presence => this app uses the Unified Login flow.
        # Absent => classic Instagram Login flow (default, backwards compatible).
        self.config_id = (str(config_id) if config_id else "")
        self.graph_version = graph_version or os.environ.get("GRAPH_VERSION", DEFAULT_FB_GRAPH_VERSION)
        Path(self.tokens_path).parent.mkdir(parents=True, exist_ok=True)
        if not Path(self.tokens_path).exists():
            self._save({})

    # ---- storage helpers (unchanged) ----
    def _load(self):
        try:
            with open(self.tokens_path) as f:
                return json.load(f)
        except Exception:
            return {}

    def _save(self, data):
        tmp = self.tokens_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.tokens_path)

    @property
    def is_unified(self):
        return bool(self.config_id)

    # ============================================================
    # AUTHORIZE URL
    # ============================================================
    def build_authorize_url(self, state=""):
        """Classic Instagram Login authorize URL (instagram.com/oauth/authorize).

        Used when this app has no config_id (classic flow). Preserved exactly
        from the pre-unified implementation.
        """
        params = {
            "client_id": self.app_id,
            "redirect_uri": self.redirect_uri,
            "scope": SCOPES,
            "response_type": "code",
        }
        if state:
            params["state"] = state
        q = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in params.items())
        return f"{AUTHORIZE_URL}?{q}"

    def build_authorize_url_unified(self, state=""):
        """Unified Login authorize URL (facebook.com/dialog/oauth + config_id).

        Used when this app has a config_id. `scope` is NOT sent: the config_id
        encodes the permissions (per Meta: new apps accept only config_id, not scope).
        A real `state` is required so the poller can route the returned code to the
        unified exchange. The caller should pass a `u.`-prefixed state it generated
        and stored locally; if none is passed we generate one and return it via the
        URL only (caller should prefer passing its own so it can track it).
        """
        if not self.config_id:
            # fall back to classic if misconfigured
            return self.build_authorize_url(state=state)
        if not state:
            state = "u." + secrets.token_urlsafe(16)
        params = {
            "client_id": self.app_id,
            "config_id": self.config_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "override_default_response_type": "true",
            "state": state,
            "prompt": "login",
        }
        q = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in params.items())
        return f"{FB_DIALOG_URL}?{q}"

    # ============================================================
    # CODE -> TOKEN
    # ============================================================
    def exchange_code(self, code):
        """Classic flow: code -> short token -> long token -> save. Returns record."""
        code = code.rstrip("#_").strip()
        # Step 1: short-lived token (1h)
        r = requests.post(SHORT_TOKEN_URL, data={
            "client_id": self.app_id,
            "client_secret": self.app_secret,
            "grant_type": "authorization_code",
            "redirect_uri": self.redirect_uri,
            "code": code,
        }, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"short-token exchange failed [{r.status_code}]: {r.text}")
        short = r.json()
        short_token = short["access_token"]
        user_id = str(short.get("user_id", ""))
        # Step 2: long-lived token (60d)
        r = requests.get(LONG_TOKEN_URL, params={
            "grant_type": "ig_exchange_token",
            "client_secret": self.app_secret,
            "access_token": short_token,
        }, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"long-token exchange failed [{r.status_code}]: {r.text}")
        long_ = r.json()
        long_token = long_["access_token"]
        expires_in = long_.get("expires_in", 60 * 24 * 3600)
        expires_at = (datetime.utcnow() + timedelta(seconds=expires_in)).isoformat()
        # Step 3: fetch username
        username = user_id
        try:
            r = requests.get(f"{GRAPH_BASE}/me", params={
                "fields": "id,username",
                "access_token": long_token,
            }, timeout=15)
            if r.status_code < 400:
                j = r.json()
                username = j.get("username") or username
                if not user_id and j.get("id"):
                    user_id = str(j["id"])
        except Exception as e:
            log.warning(f"username fetch failed: {e}")
        # Save
        data = self._load()
        record = {
            "user_id": user_id,
            "username": username,
            "access_token": long_token,
            "expires_at": expires_at,
            "connected_at": datetime.utcnow().isoformat(),
            "kind": "classic",
            "app_id": self.app_id,
        }
        data[user_id] = record
        self._save(data)
        return record

    def exchange_code_unified(self, code):
        """Unified flow: code -> Business Integration System User Access Token,
        then discover each IG account the client shared.

        One token can cover several IG accounts. We store the SAME record under
        each covered ig_id so get_token(ig_id) resolves for all of them.

        Returns a list of records (one per discovered IG account). Raises on
        exchange failure.
        """
        code = code.rstrip("#_").strip()
        ver = self.graph_version
        # Step 1: exchange code for a System User Access Token.
        # No short->long step; no expires_in in the response (token expiry depends
        # on the configuration; the dashboard preview shows it).
        r = requests.get(f"{FB_OAUTH_TOKEN_URL}/{ver}/oauth/access_token", params={
            "client_id": self.app_id,
            "client_secret": self.app_secret,
            "redirect_uri": self.redirect_uri,
            "code": code,
        }, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"unified token exchange failed [{r.status_code}]: {r.text}")
        tok = r.json()
        access_token = tok.get("access_token")
        if not access_token:
            raise RuntimeError(f"unified exchange returned no access_token: {tok}")
        log.info(f"unified exchange: got token (token_type={tok.get('token_type','?')})")

        # Step 2: discover IG accounts the client shared.
        r = requests.get(f"{FB_OAUTH_TOKEN_URL}/{ver}/me/assigned_instagram_accounts", params={
            "access_token": access_token,
        }, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"assigned_instagram_accounts failed [{r.status_code}]: {r.text}")
        accounts = (r.json() or {}).get("data", [])
        if not accounts:
            raise RuntimeError("client shared no Instagram accounts (unified flow)")
        log.info(f"unified exchange: {len(accounts)} IG account(s) shared")

        # Step 3: fetch username per account + store record under each ig_id.
        records = []
        covered_ids = [str(a.get("id")) for a in accounts]
        now_iso = datetime.utcnow().isoformat()
        data = self._load()
        for a in accounts:
            ig_id = str(a.get("id"))
            username = ig_id
            try:
                ru = requests.get(f"{FB_OAUTH_TOKEN_URL}/{ver}/{ig_id}",
                                  params={"fields": "username", "access_token": access_token},
                                  timeout=15)
                if ru.status_code < 400:
                    username = (ru.json() or {}).get("username") or username
            except Exception as e:
                log.warning(f"unified username fetch for {ig_id} failed: {e}")
            rec = {
                "user_id": ig_id,
                "username": username,
                "access_token": access_token,
                "expires_at": None,           # unified: no expiry from exchange
                "connected_at": now_iso,
                "kind": "unified",
                "app_id": self.app_id,
                "config_id": self.config_id,
                "covered_ids": covered_ids,   # all accounts this token covers
            }
            data[ig_id] = rec
            records.append(rec)
        self._save(data)
        return records

    # ============================================================
    # REFRESH / HEALTH
    # ============================================================
    def refresh_all(self, days_threshold=15, proxy_by_user_id=None):
        """Refresh classic tokens near expiry. Unified tokens are SKIPPED (no
        refresh endpoint); their health is checked separately via debug_token_check.
        """
        data = self._load()
        results = []
        threshold = datetime.utcnow() + timedelta(days=days_threshold)
        proxy_by_user_id = proxy_by_user_id or {}
        for uid, info in list(data.items()):
            # Skip unified tokens — nothing to refresh.
            if info.get("kind") == "unified":
                continue
            try:
                exp = datetime.fromisoformat(info["expires_at"])
            except Exception:
                continue
            if exp > threshold:
                continue
            try:
                _proxy = proxy_by_user_id.get(uid)
                _proxies = {"http": _proxy, "https": _proxy} if _proxy else None
                r = requests.get(REFRESH_URL, params={
                    "grant_type": "ig_refresh_token",
                    "access_token": info["access_token"],
                }, timeout=30, proxies=_proxies)
                if r.status_code >= 400:
                    raise RuntimeError(f"{r.status_code}: {r.text}")
                new = r.json()
                info["access_token"] = new["access_token"]
                info["expires_at"] = (datetime.utcnow() + timedelta(
                    seconds=new.get("expires_in", 60 * 24 * 3600))).isoformat()
                info["last_refreshed"] = datetime.utcnow().isoformat()
                data[uid] = info
                results.append({"username": info.get("username"), "status": "ok"})
            except Exception as e:
                results.append({"username": info.get("username"), "status": "error", "error": str(e)})
        self._save(data)
        return results

    def debug_token_check(self, proxy_by_user_id=None, apps_by_id=None):
        """Daily health check for unified tokens via /debug_token.

        Resolves the viewing app PER TOKEN: prefers the app_id recorded on the
        token (the app that issued it), then falls back to iterating every app
        in apps_by_id (for older tokens with no app_id), and finally the
        client's own (active) app. This avoids false 'needs reconnect' alerts
        when a deployment rotates to a new Meta app while existing accounts
        still hold tokens issued by the previous app(s).
        Marks needs_reconnect=True when the token is genuinely invalid, or when
        no app in INSTAGRAM_APPS can debug it (issuing app unknown/removed). On a
        successful check the token record's app_id is backfilled if missing.
        """
        data = self._load()
        results = []
        proxy_by_user_id = proxy_by_user_id or {}
        apps_by_id = apps_by_id or {}
        # Only check each unique access_token once (unified tokens are shared
        # across covered_ids), but report per ig_id.
        checked_tokens = set()
        ver = self.graph_version
        # candidate viewing apps: token's own app first (if known), then all
        # others, then the client's active app as a last resort.
        all_apps = list(apps_by_id.items()) + [(self.app_id, self.app_secret)]
        for uid, info in list(data.items()):
            if info.get("kind") != "unified":
                continue
            tok = info.get("access_token")
            if tok in checked_tokens:
                continue
            checked_tokens.add(tok)
            _proxy = proxy_by_user_id.get(uid)
            _proxies = {"http": _proxy, "https": _proxy} if _proxy else None
            tok_app = str(info.get("app_id") or "")
            ordered = []
            if tok_app and tok_app in apps_by_id:
                ordered.append((tok_app, apps_by_id[tok_app]))
            for _aid, _asec in all_apps:
                if (_aid, _asec) not in ordered:
                    ordered.append((_aid, _asec))
            resolved = False
            last_err = None
            for _aid, _asec in ordered:
                try:
                    r = requests.get(f"{FB_OAUTH_TOKEN_URL}/{ver}/debug_token", params={
                        "input_token": tok,
                        "access_token": f"{_aid}|{_asec}",
                    }, timeout=30, proxies=_proxies)
                except Exception as e:
                    last_err = str(e)
                    continue
                if r.status_code >= 400:
                    _txt = r.text or ""
                    # App_id/viewing-app mismatch -> try the next candidate app.
                    if "App_id in the input_token did not match" in _txt or '"code":100' in _txt:
                        last_err = f"{r.status_code}: {_txt[:200]}"
                        continue
                    # Any other 400+ (e.g. 190 invalid token) -> genuinely invalid.
                    info["needs_reconnect"] = True
                    info["last_health_check"] = datetime.utcnow().isoformat()
                    results.append({"username": info.get("username"), "status": "invalid",
                                    "error": f"{r.status_code}: {_txt[:200]}"})
                    resolved = True
                    break
                d = (r.json() or {}).get("data", {})
                is_valid = d.get("is_valid", False)
                if is_valid:
                    info["needs_reconnect"] = False
                    info["app_id"] = _aid  # backfill the resolved app_id
                    info["last_health_check"] = datetime.utcnow().isoformat()
                    results.append({"username": info.get("username"), "status": "ok"})
                    resolved = True
                    break
                else:
                    info["needs_reconnect"] = True
                    info["last_health_check"] = datetime.utcnow().isoformat()
                    results.append({"username": info.get("username"), "status": "invalid",
                                    "error": d.get("error", {}).get("message", "is_valid=false")})
                    resolved = True
                    break
            if not resolved:
                # Every candidate returned an app-mismatch (token's issuing app
                # not in INSTAGRAM_APPS) or a transport error. Treat as invalid
                # so the client is alerted to /igconnect on a known app.
                info["needs_reconnect"] = True
                info["last_health_check"] = datetime.utcnow().isoformat()
                results.append({"username": info.get("username"), "status": "invalid",
                                "error": f"app_id mismatch on all known apps: {last_err}"})
        self._save(data)
        return results

    # ============================================================
    # READ
    # ============================================================
    def list_tokens(self):
        return list(self._load().values())

    def get_token(self, user_id):
        """Return the full record for an ig_id. Caller checks rec['kind']
        (defaults to 'classic' for old records) to pick host + publish method."""
        return self._load().get(str(user_id))

    # ============================================================
    # PUBLISH
    # ============================================================
    def publish_reel(self, user_id, video_url, caption="", share_to_feed=True,
                     poll_interval=10, poll_max_tries=60, proxy_url=None):
        """Classic flow: post a Reel via graph.instagram.com.

        Meta fetches the video from `video_url` (an R2/public URL). Unchanged
        from the pre-unified implementation.
        """
        rec = self.get_token(user_id)
        if not rec:
            raise RuntimeError(f"No IG Login token stored for user_id {user_id}")
        token = rec["access_token"]
        _proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None

        # Step 1: create media container
        payload = {
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption,
            "share_to_feed": "true" if share_to_feed else "false",
            "access_token": token,
        }
        r = requests.post(f"{GRAPH_BASE}/{user_id}/media", data=payload, timeout=60, proxies=_proxies)
        if r.status_code >= 400:
            raise RuntimeError(f"container create failed [{r.status_code}]: {r.text}")
        container_id = r.json().get("id")
        if not container_id:
            raise RuntimeError(f"no container id in response: {r.text}")
        log.info(f"IG Login publish: container {container_id} created for user {user_id}")

        # Step 2: poll container status (racy: tolerate up to 5 ERROR polls)
        last_status = None
        consecutive_errors = 0
        error_retry_max = 5
        for i in range(poll_max_tries):
            time.sleep(poll_interval)
            r = requests.get(
                f"{GRAPH_BASE}/{container_id}",
                params={"fields": "status_code,status", "access_token": token},
                timeout=30, proxies=_proxies,
            )
            if r.status_code >= 400:
                raise RuntimeError(f"container poll failed [{r.status_code}]: {r.text}")
            j = r.json()
            last_status = j.get("status_code", "?")
            log.info(f"IG Login publish: container {container_id} status={last_status} (poll {i+1})")
            if last_status == "FINISHED":
                break
            elif last_status == "EXPIRED":
                raise RuntimeError(f"container expired: {j}")
            elif last_status == "ERROR":
                consecutive_errors += 1
                if consecutive_errors >= error_retry_max:
                    raise RuntimeError(f"container ERROR after {error_retry_max} consecutive polls: {j}")
                log.warning(f"transient ERROR, retrying ({consecutive_errors}/{error_retry_max})")
            else:
                consecutive_errors = 0
        else:
            raise RuntimeError(f"container status polling timeout (last status: {last_status})")

        # Step 3: publish
        r = requests.post(
            f"{GRAPH_BASE}/{user_id}/media_publish",
            data={"creation_id": container_id, "access_token": token},
            timeout=60, proxies=_proxies,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"publish failed [{r.status_code}]: {r.text}")
        media_id = r.json().get("id")
        log.info(f"IG Login publish: SUCCESS media_id={media_id}")
        return media_id

    def publish_reel_unified(self, user_id, video_url, caption="", share_to_feed=True,
                             poll_interval=10, poll_max_tries=60, proxy_url=None):
        """Unified flow: post a Reel via graph.facebook.com with RESUMABLE upload.

        The bot fetches the video from `video_url` to a local temp file and
        uploads the bytes to Meta's resumable upload URI. Unified Login does NOT
        accept a remote video_url the way classic IG Login does — the file must
        come from the bot. Returns media_id.

        Single-chunk upload (entire file in one POST to the upload uri). Tested
        with ~5.6MB; for much larger files, implement chunked offsets.
        """
        rec = self.get_token(user_id)
        if not rec:
            raise RuntimeError(f"No token stored for user_id {user_id}")
        token = rec["access_token"]
        ver = self.graph_version
        _proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None

        # Step 0: fetch video to a local temp file (NOT through proxy — R2 is ours).
        tmp_path = None
        try:
            r = requests.get(video_url, stream=True, timeout=120)
            if r.status_code >= 400:
                raise RuntimeError(f"video fetch failed [{r.status_code}]")
            fd, tmp_path = tempfile.mkstemp(suffix=".mp4")
            with os.fdopen(fd, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
            file_size = os.path.getsize(tmp_path)
            log.info(f"unified publish: fetched {file_size} bytes to {tmp_path}")

            # Step 1: create resumable container
            r = requests.post(f"{FB_OAUTH_TOKEN_URL}/{ver}/{user_id}/media",
                              params={
                                  "media_type": "REELS",
                                  "upload_type": "resumable",
                                  "caption": caption,
                                  "share_to_feed": "true" if share_to_feed else "false",
                                  "access_token": token,
                              }, timeout=60, proxies=_proxies)
            if r.status_code >= 400:
                raise RuntimeError(f"resumable container create failed [{r.status_code}]: {r.text}")
            cj = r.json()
            container_id = cj.get("id")
            upload_uri = cj.get("uri")
            if not container_id or not upload_uri:
                raise RuntimeError(f"resumable create missing id/uri: {cj}")
            log.info(f"unified publish: container {container_id}, upload_uri set")

            # Step 2: upload file bytes to the upload uri (single chunk).
            # Headers: Authorization: OAuth <token>, offset: 0, file_size: <size>
            with open(tmp_path, "rb") as f:
                file_bytes = f.read()
            r = requests.post(upload_uri, data=file_bytes, headers={
                "Authorization": f"OAuth {token}",
                "offset": "0",
                "file_size": str(file_size),
            }, timeout=300, proxies=_proxies)
            if r.status_code >= 400:
                raise RuntimeError(f"resumable upload failed [{r.status_code}]: {r.text}")
            log.info(f"unified publish: bytes uploaded ({file_size} bytes)")

            # Step 3: poll container status (same racy rule: tolerate up to 5 ERROR)
            last_status = None
            consecutive_errors = 0
            error_retry_max = 5
            for i in range(poll_max_tries):
                time.sleep(poll_interval)
                r = requests.get(
                    f"{FB_OAUTH_TOKEN_URL}/{ver}/{container_id}",
                    params={"fields": "status_code,status", "access_token": token},
                    timeout=30, proxies=_proxies,
                )
                if r.status_code >= 400:
                    raise RuntimeError(f"container poll failed [{r.status_code}]: {r.text}")
                j = r.json()
                last_status = j.get("status_code", "?")
                log.info(f"unified publish: container {container_id} status={last_status} (poll {i+1})")
                if last_status == "FINISHED":
                    break
                elif last_status == "EXPIRED":
                    raise RuntimeError(f"container expired: {j}")
                elif last_status == "ERROR":
                    consecutive_errors += 1
                    if consecutive_errors >= error_retry_max:
                        raise RuntimeError(f"container ERROR after {error_retry_max} consecutive polls: {j}")
                    log.warning(f"transient ERROR, retrying ({consecutive_errors}/{error_retry_max})")
                else:
                    consecutive_errors = 0
            else:
                raise RuntimeError(f"container status polling timeout (last status: {last_status})")

            # Step 4: publish
            r = requests.post(
                f"{FB_OAUTH_TOKEN_URL}/{ver}/{user_id}/media_publish",
                params={"creation_id": container_id, "access_token": token},
                timeout=60, proxies=_proxies,
            )
            if r.status_code >= 400:
                raise RuntimeError(f"publish failed [{r.status_code}]: {r.text}")
            media_id = r.json().get("id")
            log.info(f"unified publish: SUCCESS media_id={media_id}")
            return media_id
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass

    # ============================================================
    # REMOVE
    # ============================================================
    def remove(self, user_id):
        data = self._load()
        removed = data.pop(str(user_id), None)
        self._save(data)
        return removed
