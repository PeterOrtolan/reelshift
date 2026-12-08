"""
tiktok_client.py - TikTok Content Posting API OAuth + publish flow.

Mirrors the structure of iglogin_client.py so the bot loop, the oauth-relay,
and the Telegram /tiktokconnect flow treat TikTok exactly like IG Login.

Flow:
  authorize = www.tiktok.com/v2/auth/authorize/?client_key&scope&response_type=code&redirect_uri&state
  exchange   = open.tiktokapis.com/v2/oauth/token/ (grant_type=authorization_code)
               -> access_token + refresh_token + open_id + expires_in
  publish    = open.tiktokapis.com/v2/post/publish/video/init/ (FILE_UPLOAD chunked)
               -> publish_id + upload_url
               -> PUT upload_url (chunked, Content-Range)
               -> POST /v2/post/publish/status/fetch/ (publish_id) -> SUCCESS
  refresh    = open.tiktokapis.com/v2/oauth/token/ (grant_type=refresh_token)

Tokens are stored in tiktok_tokens.json keyed by open_id (TikTok's stable
per-user id). The same record is linked back to the IG account config via a
`tiktok_open_id` field set on configs/accounts/<model>.json at connect time
(matched by username), so post_queue_item can resolve the TikTok target for an
IG-scheduled item without a second mapping.

IMPORTANT: until the TikTok developer app passes the Content Posting API audit,
ALL direct posts are forced to PRIVATE (self-only) viewing. Public direct
publish requires the app to be approved AND audited. Set TIKTOK_PRIVACY_LEVEL
to override the default privacy_level (default PUBLIC_TO_EVERYONE).

FILE_UPLOAD is used (not PULL_FROM_URL) because PULL_FROM_URL requires verified
URL/domain ownership in the TikTok dev portal; FILE_UPLOAD just needs the video
bytes, which the bot already fetches for the IG Unified flow.
"""
import os
import time
import json
import logging
import tempfile
from pathlib import Path
from datetime import datetime, timedelta
from urllib.parse import quote

import requests

log = logging.getLogger("tiktok")

# --- endpoints (Content Posting API v2) ---
TT_AUTHORIZE_URL = "https://www.tiktok.com/v2/auth/authorize/"
TT_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
TT_API_BASE = "https://open.tiktokapis.com"
TT_INIT_PATH = "/v2/post/publish/video/init/"
TT_STATUS_PATH = "/v2/post/publish/status/fetch/"
TT_USER_INFO_PATH = "/v2/user/info/"
SCOPES = "video.publish,user.info.basic"
DEFAULT_PRIVACY = "PUBLIC_TO_EVERYONE"   # requires audited app; unaudited -> forced private


def build_relay_state(bot_id, flow, secret):
    """Build the self-hosted relay OAuth state: <bot_id>.<flow>.<nonce>.<hmac>.

    Identical scheme to iglogin_client.build_relay_state so the shared
    oauth-relay verifies it with one code path. flow = "t" for TikTok.
    """
    import base64 as _b64, hashlib as _hashlib, hmac as _hmac, secrets as _secrets
    nonce = _secrets.token_urlsafe(16)
    msg = f"{bot_id}.{flow}.{nonce}"
    sig = _b64.urlsafe_b64encode(
        _hmac.new(secret.encode(), msg.encode(), _hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    return f"{msg}.{sig}"


class TikTokClient:
    def __init__(self, client_key, client_secret, redirect_uri, tokens_path,
                 privacy_level=None):
        self.client_key = str(client_key)
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.tokens_path = str(tokens_path)
        self.privacy_level = privacy_level or os.environ.get(
            "TIKTOK_PRIVACY_LEVEL", DEFAULT_PRIVACY)
        Path(self.tokens_path).parent.mkdir(parents=True, exist_ok=True)
        if not Path(self.tokens_path).exists():
            self._save({})

    # ---- storage helpers (mirror iglogin_client) ----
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

    # ============================================================
    # AUTHORIZE URL
    # ============================================================
    def build_authorize_url(self, state=""):
        """TikTok Login Kit authorize URL. A real `state` is required so the
        oauth-relay poller can route the returned code to the TikTok exchange.
        """
        params = {
            "client_key": self.client_key,
            "scope": SCOPES,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
        }
        if state:
            params["state"] = state
        q = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in params.items())
        return f"{TT_AUTHORIZE_URL}?{q}"

    # ============================================================
    # CODE -> TOKEN
    # ============================================================
    def exchange_code(self, code):
        """code -> access_token + refresh_token + open_id -> save. Returns record."""
        code = code.rstrip("#_").strip()
        r = requests.post(TT_TOKEN_URL, data={
            "client_key": self.client_key,
            "client_secret": self.client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
        }, timeout=30)
        if r.status_code >= 400:
            raise RuntimeError(f"tiktok token exchange failed [{r.status_code}]: {r.text}")
        j = r.json()
        access_token = j.get("access_token")
        refresh_token = j.get("refresh_token")
        open_id = str(j.get("open_id", ""))
        if not access_token or not open_id:
            raise RuntimeError(f"tiktok exchange missing access_token/open_id: {j}")
        expires_in = j.get("expires_in", 24 * 3600)            # access token ~24h
        refresh_expires_in = j.get("refresh_expires_in", 30 * 24 * 3600)  # ~30d
        expires_at = (datetime.utcnow() + timedelta(seconds=expires_in)).isoformat()
        refresh_expires_at = (datetime.utcnow() + timedelta(
            seconds=refresh_expires_in)).isoformat()

        # Fetch display name for friendly logging/account linking.
        username = open_id
        try:
            ui = requests.get(TT_API_BASE + TT_USER_INFO_PATH,
                              headers={"Authorization": f"Bearer {access_token}"},
                              params={"fields": "open_id,username,display_name"},
                              timeout=15)
            if ui.status_code < 400:
                uj = (ui.json() or {}).get("data", {}).get("user", {})
                username = uj.get("display_name") or uj.get("username") or open_id
        except Exception as e:
            log.warning(f"tiktok username fetch failed: {e}")

        data = self._load()
        record = {
            "open_id": open_id,
            "username": username,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at,
            "refresh_expires_at": refresh_expires_at,
            "connected_at": datetime.utcnow().isoformat(),
            "client_key": self.client_key,
        }
        data[open_id] = record
        self._save(data)
        return record

    # ============================================================
    # REFRESH
    # ============================================================
    def refresh_all(self, days_threshold=2):
        """Refresh access tokens near expiry. TikTok access tokens are short-lived
        (~24h); refresh proactively so scheduled posts don't fail on stale tokens.
        """
        data = self._load()
        results = []
        threshold = datetime.utcnow() + timedelta(days=days_threshold)
        for oid, info in list(data.items()):
            try:
                exp = datetime.fromisoformat(info["expires_at"])
            except Exception:
                continue
            if exp > threshold:
                continue
            try:
                r = requests.post(TT_TOKEN_URL, data={
                    "client_key": self.client_key,
                    "client_secret": self.client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": info["refresh_token"],
                }, timeout=30)
                if r.status_code >= 400:
                    raise RuntimeError(f"{r.status_code}: {r.text}")
                n = r.json()
                info["access_token"] = n["access_token"]
                info["refresh_token"] = n.get("refresh_token", info["refresh_token"])
                info["expires_at"] = (datetime.utcnow() + timedelta(
                    seconds=n.get("expires_in", 24 * 3600))).isoformat()
                info["refresh_expires_at"] = (datetime.utcnow() + timedelta(
                    seconds=n.get("refresh_expires_in", 30 * 24 * 3600))).isoformat()
                info["last_refreshed"] = datetime.utcnow().isoformat()
                data[oid] = info
                results.append({"username": info.get("username"), "status": "ok"})
            except Exception as e:
                results.append({"username": info.get("username"), "status": "error", "error": str(e)})
        self._save(data)
        return results

    # ============================================================
    # READ
    # ============================================================
    def list_tokens(self):
        return list(self._load().values())

    def get_token(self, open_id):
        """Return the full record for an open_id."""
        return self._load().get(str(open_id))

    # ============================================================
    # PUBLISH (direct post, FILE_UPLOAD chunked)
    # ============================================================
    def publish_video(self, open_id, video_url, caption="", privacy_level=None,
                      poll_interval=5, poll_max_tries=72, proxy_url=None,
                      chunk_size=None):
        """Direct-publish a video to TikTok via FILE_UPLOAD (chunked).

        Fetches the video from `video_url` to a temp file, inits the post,
        uploads in chunks, then polls status until SUCCESS/FAILED.
        Returns publicaly_available_post_id on success (falls back to publish_id).

        Mirrors iglogin_client.publish_reel_unified (fetch -> init -> upload -> poll).
        """
        rec = self.get_token(open_id)
        if not rec:
            raise RuntimeError(f"No TikTok token stored for open_id {open_id}")
        token = rec["access_token"]
        _proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        _privacy = privacy_level or self.privacy_level
        tmp_path = None
        try:
            # Step 0: fetch video to a local temp file (NOT through proxy).
            r = requests.get(video_url, stream=True, timeout=120)
            if r.status_code >= 400:
                raise RuntimeError(f"video fetch failed [{r.status_code}]")
            fd, tmp_path = tempfile.mkstemp(suffix=".mp4")
            with os.fdopen(fd, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
            file_size = os.path.getsize(tmp_path)
            log.info(f"tiktok publish: fetched {file_size} bytes to {tmp_path}")

            # Step 1: init post (FILE_UPLOAD).
            _chunk_size = chunk_size or min(file_size, 10 * 1024 * 1024)   # <=10MB chunks
            total_chunk_count = max(1, (file_size + _chunk_size - 1) // _chunk_size)
            post_info = {
                "privacy_level": _privacy,
                "title": (caption or "")[:2200],
                "disable_duet": False,
                "disable_stitch": False,
                "disable_comment": False,
            }
            init_body = {
                "post_info": post_info,
                "source_info": {
                    "source": "FILE_UPLOAD",
                    "video_size": file_size,
                    "chunk_size": _chunk_size,
                    "total_chunk_count": total_chunk_count,
                },
            }
            r = requests.post(
                TT_API_BASE + TT_INIT_PATH,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=UTF-8",
                },
                json=init_body, timeout=60, proxies=_proxies,
            )
            if r.status_code >= 400:
                raise RuntimeError(f"tiktok init failed [{r.status_code}]: {r.text}")
            ij = (r.json() or {}).get("data", {})
            publish_id = ij.get("publish_id")
            upload_url = ij.get("upload_url")
            if not publish_id or not upload_url:
                raise RuntimeError(f"tiktok init missing publish_id/upload_url: {ij}")
            log.info(f"tiktok publish: init OK publish_id={publish_id}, "
                     f"{total_chunk_count} chunk(s), privacy={_privacy}")

            # Step 2: chunked upload (PUT to upload_url, Content-Range).
            with open(tmp_path, "rb") as f:
                for i in range(total_chunk_count):
                    chunk_bytes = f.read(_chunk_size)
                    start = i * _chunk_size
                    end = start + len(chunk_bytes) - 1
                    cr = f"bytes {start}-{end}/{file_size}"
                    r = requests.put(
                        upload_url,
                        data=chunk_bytes,
                        headers={
                            "Content-Type": "video/mp4",
                            "Content-Length": str(len(chunk_bytes)),
                            "Content-Range": cr,
                        },
                        timeout=300, proxies=_proxies,
                    )
                    if r.status_code >= 400:
                        raise RuntimeError(
                            f"tiktok chunk {i+1}/{total_chunk_count} upload "
                            f"failed [{r.status_code}]: {r.text}")
                    log.info(f"tiktok publish: chunk {i+1}/{total_chunk_count} "
                             f"uploaded ({len(chunk_bytes)} bytes)")
            log.info("tiktok publish: all chunks uploaded")

            # Step 3: poll status until SUCCESS/FAILED.
            last_status = None
            for i in range(poll_max_tries):
                time.sleep(poll_interval)
                r = requests.post(
                    TT_API_BASE + TT_STATUS_PATH,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json; charset=UTF-8",
                    },
                    json={"publish_id": publish_id}, timeout=30, proxies=_proxies,
                )
                if r.status_code >= 400:
                    raise RuntimeError(f"tiktok status fetch failed [{r.status_code}]: {r.text}")
                sj = (r.json() or {}).get("data", {})
                last_status = sj.get("status", "?")
                log.info(f"tiktok publish: status={last_status} (poll {i+1})")
                if last_status == "SUCCESS":
                    post_id = sj.get("publicaly_available_post_id") or publish_id
                    log.info(f"tiktok publish: SUCCESS post_id={post_id}")
                    return post_id
                if last_status == "FAILED":
                    fail_reason = sj.get("fail_reason") or sj
                    raise RuntimeError(f"tiktok publish FAILED: {fail_reason}")
            raise RuntimeError(f"tiktok publish status timeout (last: {last_status})")
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass

    # ============================================================
    # REMOVE
    # ============================================================
    def remove(self, open_id):
        data = self._load()
        removed = data.pop(str(open_id), None)
        self._save(data)
        return removed
