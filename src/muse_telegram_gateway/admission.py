"""Admission control for incoming Telegram updates.

Decide whether an update enters the queue at all; everyone not
whitelisted is dropped before queueing so stranger spam cannot wake
an agent. Identity is the numeric from.id only. Updates come from
the Telegram API (allowed_updates: message / edited_message /
callback_query), so their shape is trusted beyond the checks that
decide admission itself.
"""
import re

# A bot_command entity slice: /cmd or /cmd@username, nothing else.
_BOT_COMMAND_RE = re.compile(r"/[A-Za-z0-9_]+(?:@([A-Za-z0-9_]+))?")


def message_of(update):
    callback = update.get("callback_query") or {}
    return (update.get("message") or update.get("edited_message")
            or callback.get("message"))


def _utf16_slice(text, offset, length):
    """Telegram entity offsets are UTF-16 code units; slice the same
    way in Python."""
    raw = text.encode("utf-16-le", "surrogatepass")
    return raw[offset * 2:(offset + length) * 2].decode(
        "utf-16-le", "replace")


def directed_at_bot(msg, bot):
    """True only on an exact signal: a reply to this bot (by numeric
    id), a mention entity whose slice is exactly @username, or a
    bot_command entity /cmd@username (a bare /cmd counts only when
    strict_commands is off). Plain-text substrings never count, so
    @username_evil or a quoted mention cannot direct a message."""
    reply_from = (msg.get("reply_to_message") or {}).get("from") or {}
    if reply_from.get("id") == bot.bot_id:
        return True
    username = bot.username.lower()
    for text_key, entities_key in (("text", "entities"),
                                   ("caption", "caption_entities")):
        text = msg.get(text_key)
        if not text:
            continue
        for ent in msg.get(entities_key) or []:
            if ent["type"] not in ("mention", "bot_command"):
                continue
            sliced = _utf16_slice(text, ent["offset"], ent["length"])
            if ent["type"] == "mention":
                if sliced.lower() == "@" + username:
                    return True
            else:
                match = _BOT_COMMAND_RE.fullmatch(sliced)
                if not match:
                    continue
                suffix = match.group(1)
                if suffix is not None:
                    if suffix.lower() == username:
                        return True
                elif not bot.strict_commands:
                    # A bare "/command" reaches every bot in the group;
                    # with strict_commands only /cmd@thisbot counts.
                    return True
    return False


def admission_skip(update, bot, roles):
    """Return a skip reason, or None to admit. roles: {user_id: role}
    (never empty: config requires at least one owner per bot)."""
    callback = update.get("callback_query")
    if callback:
        sender_id = (callback.get("from") or {}).get("id")
        return None if roles.get(sender_id) == "owner" \
            else "non_owner_callback"
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return "non_message_update"
    if msg.get("sender_chat"):
        # Anonymous group admin: the real sender is hidden behind the
        # chat itself, so no whitelist identity exists to admit on.
        return "anonymous_sender_chat_unsupported"
    sender = msg.get("from") or {}
    chat_type = msg["chat"]["type"]
    if sender.get("is_bot"):
        # Bot-to-bot: only whitelisted partner bots, only when
        # directed at this bot (or in a private chat with it).
        if roles.get(sender.get("id")) != "bot":
            return "bot_not_whitelisted"
        if chat_type not in ("group", "supergroup", "private"):
            return "unsupported_chat_type"
        return None if directed_at_bot(msg, bot) or chat_type == "private" \
            else "bot_not_directed"
    if chat_type == "private":
        return None if roles.get(sender.get("id")) else "not_whitelisted"
    if chat_type in ("group", "supergroup"):
        if not directed_at_bot(msg, bot):
            return "group_not_directed"
        return None if roles.get(sender.get("id")) else "not_whitelisted"
    return "unsupported_chat_type"


def qualifies_for_ack(update):
    """Instant-ack only a fresh human message. Admission already
    ensured the sender is whitelisted and (in groups) directed at
    the bot, so nothing else needs re-checking here."""
    msg = update.get("message")
    return bool(msg) and not (msg.get("from") or {}).get("is_bot")
