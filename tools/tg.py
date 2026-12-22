#!/usr/bin/env python3
"""Telegram Bot API helper for the Muse telegram bridge.

Auth: the `custom.telegram-bot` connector credential (bot token, api_key
with url_path_segment placement "/bot{}"). The real token never appears
here; Muse swaps the surrogate in only on requests to api.telegram.org.
Never print request URLs.

Commands:
  tg.py get-me
  tg.py get-updates [--limit <n>]   (pre-webhook: discover sender user_ids)
  tg.py set-webhook --url https://<host>/tg-webhook --secret-file <path>
  tg.py delete-webhook
  tg.py get-webhook-info
  tg.py send-message --chat-id <id> --text "..." [--reply-to <msg_id>] [--parse-mode MarkdownV2]
  tg.py edit-message --chat-id <id> --message-id <n> --text "..." [--parse-mode ...]
  tg.py delete-message --chat-id <id> --message-id <n>
  tg.py chat-action --chat-id <id> [--action typing]
  tg.py react --chat-id <id> --message-id <n> --emoji "👍"
  tg.py answer-callback --callback-query-id <id> [--text "..."]
  tg.py get-file --file-id <id> --out <path>
  tg.py send-photo --chat-id <id> (--file <path> | --url <url-or-file_id>) [--caption "..."]
  tg.py send-document --chat-id <id> (--file <path> | --url <url-or-file_id>) [--caption "..."]
  tg.py set-commands [--commands-json '<json list>']
  tg.py set-profile [--description "..."] [--short-description "..."]
  tg.py set-bot-to-bot [--off]   (Bot-to-Bot Communication Mode via setMySettings)
  tg.py get-chat --chat-id <id|@username>   (resolve a username to its numeric id)

send-message splits text over Telegram's 4096-char limit into chunks.
edit-message edits the first chunk into the target message and sends any
remainder as follow-up messages. All commands print one JSON object.
"""
import argparse
import http.client
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
try:
    from dynamic_credentials import read_json_response, url_with_surrogate_path_segment
except ImportError:
    # Outside Muse (CI, a user's own machine) there is no vault
    # surrogate: fall back to a BOT_TOKEN environment variable so the
    # module still imports and works in direct mode.
    def read_json_response(response):
        return json.loads(response.read().decode("utf-8"))

    def url_with_surrogate_path_segment(template, credential, allowed_hosts=None):
        token = os.environ.get("BOT_TOKEN", "")
        if not token:
            raise RuntimeError(
                "dynamic_credentials is unavailable and BOT_TOKEN is not set; "
                "run inside Muse or set BOT_TOKEN"
            )
        return template.format(token)

# Multi-bridge: point TELEGRAM_BOT_CREDENTIAL at another vault
# credential (e.g. custom.telegram-bot-2) to act as a different bot.
CREDENTIAL = os.environ.get("TELEGRAM_BOT_CREDENTIAL", "custom.telegram-bot")
HOSTS = ["api.telegram.org"]
MAX_LEN = 4096


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _open(request, timeout=40.0):
    return urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout)


def coerce_chat_id(chat_id):
    """Telegram accepts numeric chat ids; send them as ints, not strings."""
    text = str(chat_id).strip()
    return int(text) if re.fullmatch(r"-?[0-9]+", text) else chat_id


def _retry_delay(result):
    retry_after = (result.get("parameters") or {}).get("retry_after", 1) \
        if isinstance(result.get("parameters"), dict) else 1
    try:
        secs = float(retry_after)
    except (TypeError, ValueError):
        secs = 1.0
    return min(max(secs, 0.5), 30.0)


def _send_json_request(request, timeout):
    try:
        with _open(request, timeout) as response:
            result = read_json_response(response)
    except urllib.error.HTTPError as exc:
        try:
            result = read_json_response(exc)
        except Exception:
            result = {"ok": False, "error_code": exc.code,
                      "description": exc.reason or f"HTTP {exc.code}"}
        finally:
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError,
            http.client.HTTPException, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return {"ok": False, "error_code": 0, "description": str(reason)}
    if not isinstance(result, dict):
        return {"ok": False, "error_code": 0,
                "description": "telegram api returned non-object JSON"}
    return result


def call(method, params=None, timeout=40.0):
    url = url_with_surrogate_path_segment(
        "https://api.telegram.org/bot{}/" + method, CREDENTIAL, allowed_hosts=HOSTS
    )
    body = json.dumps(params or {}).encode("utf-8")
    result = None
    for attempt in range(3):
        request = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        result = _send_json_request(request, timeout)
        # 429 means Telegram did not process the request, so retrying
        # after retry_after cannot duplicate a send.
        if result.get("error_code") == 429 and attempt < 2:
            time.sleep(_retry_delay(result))
            continue
        return result
    return result


def call_multipart(method, fields, file_field, file_path, timeout=120.0):
    """POST multipart/form-data with one local file (sendPhoto etc.)."""
    url = url_with_surrogate_path_segment(
        "https://api.telegram.org/bot{}/" + method, CREDENTIAL, allowed_hosts=HOSTS
    )
    boundary = "----tg" + uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        if value is None:
            continue
        parts.append(
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        parts.append(str(value).encode("utf-8") + b"\r\n")
    filename = os.path.basename(file_path)
    safe_name = re.sub(r'[\r\n"\\]', "_", filename) or "file"
    ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    with open(file_path, "rb") as fh:
        data = fh.read()
    parts.append(
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'
        f'Content-Type: {ctype}\r\n\r\n'.encode()
    )
    parts.append(data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    result = None
    for attempt in range(3):
        request = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
            method="POST",
        )
        result = _send_json_request(request, timeout)
        if result.get("error_code") == 429 and attempt < 2:
            time.sleep(_retry_delay(result))
            continue
        return result
    return result


def split_text(text, limit=MAX_LEN):
    """Split into <=limit chunks, preferring newline/space boundaries."""
    chunks = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        chunk = rest[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        rest = rest[cut:].lstrip("\n ")
    if rest:
        chunks.append(rest)
    return chunks or [""]


DEFAULT_COMMANDS = [
    {"command": "start", "description": "开始使用 / Start"},
    {"command": "help", "description": "查看帮助 / Help"},
    {"command": "status", "description": "查看桥状态 / Bridge status"},
    {"command": "whoami", "description": "查看我的 id 与角色 / My id and role"},
    {"command": "allow", "description": "（主人）加白名单：id / @用户名 / 回复其消息，用户或 bot 均可"},
    {"command": "deny", "description": "（主人）移出白名单：id / @用户名 / 回复其消息"},
    {"command": "list", "description": "（主人）查看白名单 / Owner: list whitelist"},
]

DEFAULT_DESCRIPTION = (
    "小优 · Muse 个人智能体的 Telegram 入口。私聊直接发消息即可；"
    "群里请 @ 本 bot 或回复它的消息。\n"
    "Xiaoyou, the Telegram front door to a Muse personal agent. "
    "Message it privately, or @mention it in a group."
)
DEFAULT_SHORT_DESCRIPTION = "小优 · Muse 个人智能体 | Xiaoyou, a Muse personal agent"


def validate_commands(commands):
    """Validate a BotCommand list against Telegram's rules; return it normalized."""
    if not isinstance(commands, list) or not commands:
        raise ValueError("commands must be a non-empty JSON list")
    if len(commands) > 100:
        raise ValueError("Telegram allows at most 100 commands")
    seen = set()
    normalized = []
    for item in commands:
        if not isinstance(item, dict):
            raise ValueError("each command must be an object")
        command = str(item.get("command", "")).strip().lstrip("/")
        description = str(item.get("description", "")).strip()
        if not re.fullmatch(r"[a-z0-9_]{1,32}", command):
            raise ValueError(f"invalid command name: {command!r} (1-32 chars of a-z0-9_)")
        if not 1 <= len(description) <= 256:
            raise ValueError(f"description for /{command} must be 1-256 chars")
        if command in seen:
            raise ValueError(f"duplicate command: /{command}")
        seen.add(command)
        normalized.append({"command": command, "description": description})
    return normalized


def build_profile_params(description=None, short_description=None):
    """Build setMyDescription / setMyShortDescription params, enforcing limits."""
    description = DEFAULT_DESCRIPTION if description is None else description
    short_description = (
        DEFAULT_SHORT_DESCRIPTION if short_description is None else short_description
    )
    if len(description) > 512:
        raise ValueError("description must be at most 512 chars")
    if len(short_description) > 120:
        raise ValueError("short description must be at most 120 chars")
    return (
        {"description": description},
        {"short_description": short_description},
    )


def _is_parse_error(result):
    return "parse" in str(result.get("description", "")).lower()


def send_message(chat_id, text, reply_to=None, parse_mode=None):
    chat_id = coerce_chat_id(chat_id)
    ids = []
    for i, chunk in enumerate(split_text(text)):
        params = {"chat_id": chat_id, "text": chunk}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_to and i == 0:
            params["reply_parameters"] = {"message_id": reply_to}
        result = call("sendMessage", params)
        if not result.get("ok") and parse_mode and _is_parse_error(result):
            # Formatting broke (e.g. split inside markup): deliver plain.
            params.pop("parse_mode", None)
            result = call("sendMessage", params)
        if not result.get("ok"):
            return {"ok": False, "sent_message_ids": ids, "error": result}
        ids.append(result["result"]["message_id"])
    return {"ok": True, "sent_message_ids": ids}


def edit_message(chat_id, message_id, text, parse_mode=None):
    chat_id = coerce_chat_id(chat_id)
    chunks = split_text(text)
    params = {"chat_id": chat_id, "message_id": message_id, "text": chunks[0]}
    if parse_mode:
        params["parse_mode"] = parse_mode
    result = call("editMessageText", params)
    if not result.get("ok") and parse_mode and _is_parse_error(result):
        params.pop("parse_mode", None)
        result = call("editMessageText", params)
    # "message is not modified" means the desired text is already there.
    if not result.get("ok") and "not modified" not in str(result.get("description", "")).lower():
        return {"ok": False, "error": result}
    extra_ids = []
    for chunk in chunks[1:]:
        follow = send_message(chat_id, chunk, parse_mode=parse_mode)
        if not follow.get("ok"):
            return {"ok": False, "edited": True, "sent_message_ids": extra_ids, "error": follow}
        extra_ids.extend(follow["sent_message_ids"])
    return {"ok": True, "edited_message_id": message_id, "sent_message_ids": extra_ids}


def summarize_updates(updates):
    """Reduce raw getUpdates results to sender candidates for owner setup.

    Returns one row per update with the numeric from.id (the only trusted
    identity), chat type/id, and a short text preview. Used before the
    webhook is set: the owner sends the bot /start, then confirms in
    Muse chat which numeric id is theirs before it goes into OWNER_IDS.
    A username in the preview proves nothing on its own.
    """
    rows = []
    for update in updates or []:
        if not isinstance(update, dict):
            continue
        msg = (update.get("message") or update.get("edited_message")
               or (update.get("callback_query") or {}).get("message") or {})
        sender = (update.get("callback_query") or {}).get("from") or msg.get("from") or {}
        chat = msg.get("chat") or {}
        text = str(msg.get("text") or msg.get("caption") or "")
        rows.append({
            "update_id": update.get("update_id"),
            "user_id": sender.get("id"),
            "is_bot": bool(sender.get("is_bot")),
            "username": sender.get("username"),
            "chat_id": chat.get("id"),
            "chat_type": chat.get("type"),
            "text_preview": text[:80],
        })
    return rows


def main():
    parser = argparse.ArgumentParser(description="Telegram Bot API helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("get-me")
    p = sub.add_parser("get-updates")
    p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("set-webhook")
    p.add_argument("--url", required=True)
    p.add_argument("--secret-file", required=True)
    sub.add_parser("delete-webhook")
    sub.add_parser("get-webhook-info")

    p = sub.add_parser("send-message")
    p.add_argument("--chat-id", required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--reply-to", type=int)
    p.add_argument("--parse-mode")

    p = sub.add_parser("edit-message")
    p.add_argument("--chat-id", required=True)
    p.add_argument("--message-id", type=int, required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--parse-mode")

    p = sub.add_parser("delete-message")
    p.add_argument("--chat-id", required=True)
    p.add_argument("--message-id", type=int, required=True)

    p = sub.add_parser("chat-action")
    p.add_argument("--chat-id", required=True)
    p.add_argument("--action", default="typing")

    p = sub.add_parser("react")
    p.add_argument("--chat-id", required=True)
    p.add_argument("--message-id", type=int, required=True)
    p.add_argument("--emoji", required=True)

    p = sub.add_parser("answer-callback")
    p.add_argument("--callback-query-id", required=True)
    p.add_argument("--text")

    p = sub.add_parser("get-file")
    p.add_argument("--file-id", required=True)
    p.add_argument("--out", required=True)

    p = sub.add_parser("get-chat")
    p.add_argument("--chat-id", required=True, help="numeric id or @username")
    p = sub.add_parser("set-bot-to-bot")
    p.add_argument("--off", action="store_true", help="disable instead of enable")
    p = sub.add_parser("set-commands")
    p.add_argument("--commands-json", help="JSON list of {command, description}; default: /start, /help")

    p = sub.add_parser("set-profile")
    p.add_argument("--description", help="bot description (max 512 chars); has a sensible default")
    p.add_argument("--short-description", help="short description (max 120 chars); has a sensible default")

    for name in ("send-photo", "send-document"):
        p = sub.add_parser(name)
        p.add_argument("--chat-id", required=True)
        p.add_argument("--file", help="local file path to upload")
        p.add_argument("--url", help="public URL or existing file_id")
        p.add_argument("--caption")
        p.add_argument("--reply-to", type=int)

    args = parser.parse_args()

    if args.cmd == "get-me":
        result = call("getMe")
    elif args.cmd == "get-updates":
        # No offset: read-only peek. Telegram confirms updates only when a
        # later call passes a higher offset, so this never consumes them.
        # Fails with 409 while a webhook is active — by design, use it
        # before set-webhook (or after delete-webhook).
        raw = call("getUpdates", {"limit": max(1, min(args.limit, 100)), "timeout": 0})
        if raw.get("ok"):
            result = {"ok": True, "updates": summarize_updates(raw.get("result"))}
        else:
            result = {"ok": False, "error": raw,
                      "hint": "409 means a webhook is active; run get-updates "
                              "before set-webhook or after delete-webhook"}
    elif args.cmd == "set-webhook":
        if not args.url.startswith("https://"):
            print(json.dumps({"ok": False, "error": "webhook url must be https"}))
            return 1
        with open(args.secret_file, encoding="utf-8") as fh:
            secret = fh.read().strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", secret):
            print(json.dumps({"ok": False, "error": "secret_token must be 1-256 chars of A-Za-z0-9_-"}))
            return 1
        result = call("setWebhook", {
            "url": args.url,
            "secret_token": secret,
            "allowed_updates": ["message", "edited_message", "callback_query"],
            "drop_pending_updates": False,
        })
    elif args.cmd == "delete-webhook":
        result = call("deleteWebhook", {"drop_pending_updates": False})
    elif args.cmd == "get-webhook-info":
        result = call("getWebhookInfo")
    elif args.cmd == "send-message":
        result = send_message(args.chat_id, args.text, args.reply_to, args.parse_mode)
    elif args.cmd == "edit-message":
        result = edit_message(args.chat_id, args.message_id, args.text, args.parse_mode)
    elif args.cmd == "delete-message":
        result = call("deleteMessage", {
            "chat_id": coerce_chat_id(args.chat_id),
            "message_id": args.message_id,
        })
    elif args.cmd == "chat-action":
        result = call("sendChatAction", {"chat_id": coerce_chat_id(args.chat_id), "action": args.action})
    elif args.cmd == "react":
        result = call("setMessageReaction", {
            "chat_id": coerce_chat_id(args.chat_id),
            "message_id": args.message_id,
            "reaction": [{"type": "emoji", "emoji": args.emoji}],
        })
    elif args.cmd == "answer-callback":
        params = {"callback_query_id": args.callback_query_id}
        if args.text:
            params["text"] = args.text
        result = call("answerCallbackQuery", params)
    elif args.cmd == "get-file":
        info = call("getFile", {"file_id": args.file_id})
        if not info.get("ok"):
            result = info
        elif not isinstance(info.get("result"), dict) or not info["result"].get("file_path"):
            result = {"ok": False, "error": "getFile response missing file_path"}
        else:
            file_path = info["result"]["file_path"]
            # NOTE: verify at deploy time; the file-download URL shape is
            # https://api.telegram.org/file/bot<token>/<file_path>. If the
            # connector's url_path_segment placement ("/bot{}") does not
            # cover the "/file/bot{}" shape, register a second connector
            # for file downloads (see README).
            url = url_with_surrogate_path_segment(
                "https://api.telegram.org/file/bot{}/" + urllib.parse.quote(file_path, safe="/"),
                CREDENTIAL, allowed_hosts=HOSTS,
            )
            request = urllib.request.Request(url, method="GET")
            try:
                with _open(request, timeout=120) as response:
                    written = 0
                    with open(args.out, "wb") as fh:
                        while True:
                            chunk = response.read(65536)
                            if not chunk:
                                break
                            fh.write(chunk)
                            written += len(chunk)
                result = {"ok": True, "out": args.out, "bytes": written, "file_path": file_path}
            except urllib.error.HTTPError as exc:
                exc.close()
                result = {"ok": False, "error_code": exc.code,
                          "description": exc.reason or f"HTTP {exc.code}"}
            except (urllib.error.URLError, TimeoutError, OSError,
                    http.client.HTTPException) as exc:
                reason = getattr(exc, "reason", exc)
                result = {"ok": False, "error_code": 0, "description": str(reason)}
    elif args.cmd == "get-chat":
        result = call("getChat", {"chat_id": coerce_chat_id(args.chat_id)})
        if result.get("ok"):
            c = result["result"]
            result = {"ok": True, "id": c.get("id"), "type": c.get("type"),
                      "username": c.get("username"),
                      "is_bot": str(c.get("username") or "").lower().endswith("bot")}
    elif args.cmd == "set-bot-to-bot":
        result = call("setMySettings", {"can_communicate_with_bots": not args.off})
        if result.get("ok"):
            result = {"ok": True, "can_communicate_with_bots": not args.off}
    elif args.cmd == "set-commands":
        try:
            commands = validate_commands(
                json.loads(args.commands_json) if args.commands_json else DEFAULT_COMMANDS
            )
        except (ValueError, json.JSONDecodeError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        result = call("setMyCommands", {"commands": commands})
        if result.get("ok"):
            result = {"ok": True, "commands": commands}
    elif args.cmd == "set-profile":
        try:
            desc_params, short_params = build_profile_params(
                args.description, args.short_description
            )
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        desc_result = call("setMyDescription", desc_params)
        short_result = call("setMyShortDescription", short_params)
        result = {
            "ok": bool(desc_result.get("ok") and short_result.get("ok")),
            "description": desc_result,
            "short_description": short_result,
        }
    elif args.cmd in ("send-photo", "send-document"):
        method = "sendPhoto" if args.cmd == "send-photo" else "sendDocument"
        field = "photo" if args.cmd == "send-photo" else "document"
        chat_id = coerce_chat_id(args.chat_id)
        if args.file:
            fields = {"chat_id": chat_id, "caption": args.caption}
            if args.reply_to:
                fields["reply_parameters"] = json.dumps({"message_id": args.reply_to})
            result = call_multipart(method, fields, field, args.file)
        elif args.url:
            params = {"chat_id": chat_id, field: args.url}
            if args.caption:
                params["caption"] = args.caption
            if args.reply_to:
                params["reply_parameters"] = {"message_id": args.reply_to}
            result = call(method, params)
        else:
            print(json.dumps({"ok": False, "error": "pass --file or --url"}))
            return 1
        if result.get("ok"):
            result = {"ok": True, "sent_message_ids": [result["result"]["message_id"]]}
    else:
        return 2

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
