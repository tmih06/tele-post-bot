"""TryPost API client (Cloud by default; base URL configurable).

Docs checked (docs.trypost.it): Bearer workspace key, `Accept:
application/json` on every call, 60 req/min per workspace with a
`Retry-After` header on 429, `409` means "retry the request".

Upload flow that matters for multi-destination posting:
- `POST /uploads` (multipart, field `media`) returns a single-use
  `upload_token` plus the stored media `url`.
- `POST /posts/batch` takes that token once as shared top-level `media`
  and applies it to every destination in the batch (the documented
  multi-channel pattern). A token is spent by the first post that takes
  it outside a batch, so sequential single posts must reuse the created
  post's `media[].id` instead; the batch call is what makes one token
  safe to share, and this runner always posts through the batch endpoint.
- The batch call is never blind-retried on network errors or 5xx: the
  server may have committed the posts and only the response was lost, and
  the single-use upload token would be spent. Only 429/409 (rejected
  before commit) are retried. After an ambiguous failure the runner
  reconciles per destination account by media size + original_filename,
  content, and created-after (TryPost copies media per destination, so
  the upload URL matches at most one created post), and if that cannot
  prove the outcome it fails instead of reposting.
"""

from __future__ import annotations

import calendar
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Callable

# Platform -> video content type. Platforms absent here do not accept video
# through a content type this bot can pick safely, so they are skipped when
# TARGET_ACCOUNT_IDS is unset.
PLATFORM_VIDEO_CONTENT_TYPE = {
    "tiktok": "tiktok_video",
    "youtube": "youtube_short",
    "instagram": "instagram_reel",
    "instagram-facebook": "instagram_reel",
    "facebook": "facebook_reel",
    "linkedin": "linkedin_post",
    "linkedin-page": "linkedin_page_post",
    "x": "x_post",
    "threads": "threads_post",
    "bluesky": "bluesky_post",
    "mastodon": "mastodon_post",
    "pinterest": "pinterest_video_pin",
    "discord": "discord_message",
    "telegram": "telegram_post",
    "google_business": "google_business_post",
}

_TIKTOK_PRIVACY_PREFERENCE = (
    "PUBLIC_TO_EVERYONE",
    "FOLLOWER_OF_CREATOR",
    "MUTUAL_FOLLOW_FRIENDS",
    "SELF_ONLY",
)

STATUS_BY_MODE = {
    "draft": {"status": "draft"},
    "queue": {"status": "scheduled", "queue": "next"},
    "now": {"status": "publishing"},
}


class TryPostError(Exception):
    def __init__(
        self,
        message: str,
        status: int | None = None,
        errors: dict | None = None,
        retry_after_sec: float | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status = status
        self.errors = errors or {}
        self.retry_after_sec = retry_after_sec

    @property
    def retryable(self) -> bool:
        return self.status in (409, 429, 500, 502, 503, 504) or self.status is None

    @property
    def may_have_committed(self) -> bool:
        """Network/5xx on a write: the server may have committed and only
        the response was lost. Such errors are never blind-retried."""
        return self.status is None or self.status >= 500


def truncate_codepoints(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    chars = list(text)
    return "".join(chars[:limit]) if len(chars) > limit else text


def sanitize_youtube_title(text: str) -> str:
    cleaned = " ".join(text.replace("<", " ").replace(">", " ").split())
    cleaned = truncate_codepoints(cleaned, 100).strip()
    return cleaned or "Untitled video"


def pick_tiktok_privacy(configured: str, creator_info: dict | None) -> str:
    options = []
    if creator_info is not None:
        raw_options = creator_info.get("privacy_level_options") or []
        options = [str(o) for o in raw_options]
    if configured and (not options or configured in options):
        return configured
    for preferred in _TIKTOK_PRIVACY_PREFERENCE:
        if not options or preferred in options:
            return preferred
    return options[0] if options else "PUBLIC_TO_EVERYONE"


def destination_for_account(
    account: dict,
    caption: str,
    video_title: str,
    mode: str,
    tiktok_privacy: str | None = None,
    discord_channel_id: str = "",
    pinterest_board_id: str = "",
) -> dict | None:
    platform = str(account.get("platform") or "")
    content_type = PLATFORM_VIDEO_CONTENT_TYPE.get(platform)
    if content_type is None:
        return None

    content = caption
    if mode != "draft":
        limit = account.get("max_content_length")
        if isinstance(limit, int) and limit > 0:
            content = truncate_codepoints(content, limit)

    destination: dict = {
        "social_account_id": str(account.get("id") or ""),
        "content_type": content_type,
        "content": content,
    }
    meta: dict = {}
    if platform == "youtube":
        meta["title"] = sanitize_youtube_title(video_title or content)
    if platform == "tiktok" and tiktok_privacy:
        meta["privacy_level"] = tiktok_privacy
    if platform == "discord" and discord_channel_id:
        meta["channel_id"] = discord_channel_id
    if platform == "pinterest" and pinterest_board_id:
        meta["board_id"] = pinterest_board_id
    if meta:
        destination["meta"] = meta
    return destination


def build_batch_payload(
    mode: str,
    caption: str,
    upload_token: str,
    destinations: list[dict],
) -> dict:
    payload: dict = {
        **STATUS_BY_MODE[mode],
        "content": caption,
        "media": [{"upload_token": upload_token}],
        "destinations": destinations,
    }
    return payload


def resolve_caption(user_caption: str | None, video_title: str) -> str:
    caption = (user_caption or "").strip()
    return caption if caption else video_title.strip()


def post_account_id(post: dict) -> str:
    """Social account id of a listed post, across API shape variants."""
    account = post.get("social_account")
    if isinstance(account, dict) and account.get("id"):
        return str(account["id"])
    for key in ("social_account_id", "account_id"):
        if post.get(key):
            return str(post[key])
    destination = post.get("destination")
    if isinstance(destination, dict) and destination.get("social_account_id"):
        return str(destination["social_account_id"])
    return ""


def _parse_created_at(value) -> float | None:
    """Epoch seconds for TryPost timestamps ('Y-m-d H:i:s' UTC or ISO)."""
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = time.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        try:
            parsed = time.strptime(text[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return float(calendar.timegm(parsed))


def _media_matches(media: dict, upload_url: str, upload_size: int, upload_filename: str) -> bool:
    if upload_url and media.get("url") == upload_url:
        return True
    if upload_size <= 0:
        return False
    try:
        size_matches = int(media.get("size")) == upload_size
    except (TypeError, ValueError):
        return False
    if not size_matches:
        return False
    filename = media.get("original_filename")
    if upload_filename and filename and str(filename) != upload_filename:
        return False
    return True


def _content_matches(post_content, expected_content: str) -> bool:
    if not expected_content:
        return True
    # An empty/missing post text can never prove a non-empty caption: old
    # posts with the same account and media size must not match on that.
    if not isinstance(post_content, str) or post_content == "":
        return False
    # Destination text is the caption, truncated per account when publishing,
    # so either an exact match or a truncated prefix of it counts.
    return post_content == expected_content or expected_content.startswith(post_content)


class TryPostClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 3,
        connection_factory=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.sleep = sleep
        self.max_attempts = max_attempts
        # Injectable for tests: a callable (host, port, timeout) returning an
        # http.client-shaped connection. Defaults to real HTTPS/HTTP below.
        self.connection_factory = connection_factory

    # -- low level ---------------------------------------------------------

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    def _parse_error(self, status: int, headers, raw: bytes) -> TryPostError:
        message = f"TryPost returned HTTP {status}"
        errors: dict = {}
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace") or "{}")
            if isinstance(parsed, dict):
                if isinstance(parsed.get("message"), str):
                    message = parsed["message"]
                if isinstance(parsed.get("errors"), dict):
                    errors = parsed["errors"]
        except ValueError:
            pass
        retry_after = None
        raw_retry = headers.get("Retry-After") if headers else None
        if raw_retry is not None:
            try:
                retry_after = float(raw_retry)
            except (TypeError, ValueError):
                retry_after = None
        return TryPostError(message, status=status, errors=errors, retry_after_sec=retry_after)

    def _request_json(self, method: str, path: str, body: dict | None = None) -> dict:
        url = f"{self.base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers=self._headers(
            {"Content-Type": "application/json"} if data is not None else None
        ))
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                raw = response.read()
                parsed = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                return parsed if isinstance(parsed, dict) else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read() if exc.fp else b""
            raise self._parse_error(exc.code, exc.headers, raw) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TryPostError(f"Could not reach TryPost: {exc}", status=None) from exc

    def _with_retry(self, operation: Callable[[], dict]) -> dict:
        attempt = 0
        while True:
            attempt += 1
            try:
                return operation()
            except TryPostError as exc:
                if not exc.retryable or attempt >= self.max_attempts:
                    raise
                wait = exc.retry_after_sec
                if wait is None:
                    wait = min(60.0, float(2 ** attempt))
                self.sleep(max(0.0, min(wait, 300.0)))

    def _request_precommit_retry(self, method: str, path: str, body: dict | None = None) -> dict:
        """Request that may only be retried on 429/409.

        Those statuses mean the request was rejected before anything was
        committed, so reusing the payload (and its single-use upload
        token) is safe. Network errors and 5xx are ambiguous and are
        raised immediately for reconciliation by the caller.
        """
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._request_json(method, path, body)
            except TryPostError as exc:
                if exc.status not in (409, 429) or attempt >= self.max_attempts:
                    raise
                wait = exc.retry_after_sec
                if wait is None:
                    wait = min(60.0, float(2**attempt))
                self.sleep(max(0.0, min(wait, 300.0)))

    # -- endpoints ----------------------------------------------------------

    def list_social_accounts(self) -> list[dict]:
        accounts: list[dict] = []
        page = 1
        while page <= 20:
            parsed = self._with_retry(
                lambda p=page: self._request_json("GET", f"/social-accounts?page={p}")
            )
            data = parsed.get("data") or []
            accounts.extend(item for item in data if isinstance(item, dict))
            meta = parsed.get("meta") or {}
            current = meta.get("current_page")
            last = meta.get("last_page")
            if not isinstance(current, int) or not isinstance(last, int) or current >= last:
                break
            page += 1
        return accounts

    def get_tiktok_creator_info(self, account_id: str) -> dict:
        return self._with_retry(
            lambda: self._request_json(
                "GET", f"/social-accounts/{urllib.parse.quote(account_id)}/tiktok-creator-info"
            )
        )

    def list_posts(self, status: str | None = None, page: int = 1) -> dict:
        # No status by default: `publishing` is not an accepted filter value
        # (the API rejects it with 422), so callers that need a status subset
        # filter locally instead of crashing on a POST_MODE=now retry.
        query = f"page={page}"
        if status:
            query = f"status={urllib.parse.quote(status)}&{query}"
        return self._with_retry(lambda: self._request_json("GET", f"/posts?{query}"))

    def _iter_listed_posts(self, max_pages: int = 5):
        page = 1
        while page <= max_pages:
            parsed = self.list_posts(None, page)
            posts = [p for p in (parsed.get("data") or []) if isinstance(p, dict)]
            yield posts
            meta = parsed.get("meta") or {}
            current = meta.get("current_page")
            last = meta.get("last_page")
            if not isinstance(current, int) or not isinstance(last, int) or current >= last:
                break
            page += 1

    def find_posts_by_media_url(self, media_url: str, expected_count: int) -> list[dict]:
        """Legacy reconciliation by the uploaded media URL.

        Kept for compatibility; batch posts copy media per destination, so
        this matches at most the first destination. Prefer
        reconcile_batch_posts, which matches per destination account.
        """
        if not media_url or expected_count <= 0:
            return []
        found: list[dict] = []
        seen_ids: set[str] = set()
        for posts in self._iter_listed_posts():
            for post in posts:
                post_id = str(post.get("id") or "")
                if post_id and post_id in seen_ids:
                    continue
                for media in post.get("media") or []:
                    if isinstance(media, dict) and media.get("url") == media_url:
                        found.append(post)
                        if post_id:
                            seen_ids.add(post_id)
                        break
            if len(found) >= expected_count:
                break
        return found

    def reconcile_batch_posts(
        self,
        expected_account_ids: list[str],
        upload_url: str = "",
        upload_size: int = 0,
        upload_filename: str = "",
        content: str = "",
        created_after: float | None = None,
        statuses: tuple[str, ...] | None = None,
        max_pages: int = 5,
    ) -> list[dict]:
        """Find the posts a lost batch response may have created.

        One post per expected destination account, matched locally (the
        list endpoint is called without a status filter) by account, media
        size + original_filename (or the exact upload URL), content, and
        created-after. Returns matches in expected-account order; a short
        list means the outcome could not be fully proven.
        """
        expected = [str(a) for a in expected_account_ids if str(a)]
        if not expected:
            return []
        # Small slack for clock skew between runner and TryPost.
        earliest = (created_after - 120.0) if created_after else None
        by_account: dict[str, dict] = {}
        for posts in self._iter_listed_posts(max_pages=max_pages):
            for post in posts:
                account_id = post_account_id(post)
                if account_id not in expected or account_id in by_account:
                    continue
                status = str(post.get("status") or "")
                if statuses and status and status not in statuses:
                    continue
                if earliest is not None:
                    created = _parse_created_at(post.get("created_at"))
                    if created is not None and created < earliest:
                        continue
                if not _content_matches(post.get("content"), content):
                    continue
                media_items = [m for m in (post.get("media") or []) if isinstance(m, dict)]
                if not any(
                    _media_matches(m, upload_url, upload_size, upload_filename)
                    for m in media_items
                ):
                    continue
                by_account[account_id] = post
            if len(by_account) >= len(expected):
                break
        return [by_account[a] for a in expected if a in by_account]

    def upload_media(self, file_path: str, filename: str = "video.mp4") -> dict:
        def _operation() -> dict:
            return self._upload_once(file_path, filename)

        return self._with_retry(_operation)

    def _upload_once(self, file_path: str, filename: str) -> dict:
        import os

        parsed_url = urllib.parse.urlparse(self.base_url)
        host = parsed_url.hostname or ""
        port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
        default_class = (
            http.client.HTTPSConnection if parsed_url.scheme == "https" else http.client.HTTPConnection
        )
        connection_class = self.connection_factory or default_class
        base_path = parsed_url.path.rstrip("/")
        boundary = f"clipdrop-{uuid.uuid4().hex}"
        size = os.path.getsize(file_path)
        header = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="media"; filename="{filename}"\r\n'
            "Content-Type: video/mp4\r\n\r\n"
        ).encode("utf-8")
        footer = f"\r\n--{boundary}--\r\n".encode("utf-8")
        total_length = len(header) + size + len(footer)

        def _body_chunks():
            yield header
            with open(file_path, "rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
            yield footer

        connection = connection_class(host, port, timeout=1800)
        try:
            connection.request(
                "POST",
                f"{base_path}/uploads",
                body=_body_chunks(),
                headers={
                    **self._headers({"Content-Type": f"multipart/form-data; boundary={boundary}"}),
                    "Content-Length": str(total_length),
                },
            )
            response = connection.getresponse()
            raw = response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise TryPostError(f"Upload to TryPost failed: {exc}", status=None) from exc
        finally:
            connection.close()

        if response.status not in (200, 201):
            raise self._parse_error(response.status, response.headers, raw)
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        except ValueError as exc:
            raise TryPostError("TryPost upload returned unreadable JSON.", status=None) from exc
        if not isinstance(parsed, dict) or not parsed.get("upload_token"):
            raise TryPostError("TryPost upload did not return an upload_token.", status=None)
        return parsed

    def create_posts_batch(self, payload: dict) -> list[dict]:
        # Never blind-retry: a network/5xx failure may mean the batch
        # committed and the response was lost (the upload token is spent).
        # Only pre-commit 429/409 are retried inside _request_precommit_retry.
        parsed = self._request_precommit_retry("POST", "/posts/batch", payload)
        posts = parsed.get("posts") or []
        return [post for post in posts if isinstance(post, dict)]

    def create_post_single(self, payload: dict) -> dict:
        """Create one post; used by tests and kept for the id-reuse path.

        Same no-blind-retry rule as the batch call.
        """
        return self._request_precommit_retry("POST", "/posts", payload)
