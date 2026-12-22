"""Telegram Bot API transport (stdlib urllib)."""
import http.client
import json
import urllib.error
import urllib.request


class TelegramError(Exception):
    """Bot API failure. Carries status/description (and retry_after
    on 429s) only, never the URL (the URL embeds the bot token)."""

    def __init__(self, status, description="", retry_after=None):
        super().__init__(f"telegram api error {status}: {description}".strip())
        self.status = status
        self.description = description
        self.retry_after = retry_after


def _error(status, body):
    if not isinstance(body, dict):
        return TelegramError(status, "")
    retry_after = (body.get("parameters") or {}).get("retry_after")
    return TelegramError(status, body.get("description") or "",
                         retry_after=retry_after)


def default_transport(bot_token, method, params, timeout):
    """POST to the Telegram Bot API; return the parsed JSON dict.
    Raises TelegramError on HTTP/API/network errors."""
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/{method}",
        data=json.dumps(params).encode("utf-8"),
        headers={"content-type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except (ValueError, OSError, http.client.HTTPException):
            body = {}
        finally:
            exc.close()
        raise _error(exc.code, body) from None
    except (urllib.error.URLError, TimeoutError, OSError,
            http.client.HTTPException) as exc:
        reason = str(getattr(exc, "reason", exc)).replace(bot_token, "<redacted>")
        raise TelegramError(0, f"network error: {reason}") from None
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise TelegramError(0, "telegram api returned invalid JSON") from None
    if not isinstance(body, dict):
        raise TelegramError(0, "telegram api returned non-object JSON")
    if body.get("ok") is False:
        raise _error(body.get("error_code") or 0, body)
    return body
