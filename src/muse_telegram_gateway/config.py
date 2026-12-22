"""Gateway configuration: dataclasses and boundary validation.

The config file is operator-written input, so parse_config checks
the things that would otherwise fail silently or break isolation:
unknown keys (typos), duplicate client/bot/token, a bot without an
owner, and one id holding two roles. Fine-grained shape (username
spelling, host/port types) is left to getMe verification and to
bind/connect failing fast at startup.
"""
import json
import re
from dataclasses import dataclass, field

SHA256_RE = re.compile(r"[0-9a-f]{64}")


class ConfigError(ValueError):
    pass


@dataclass
class BotConfig:
    bot_id: int
    username: str
    bot_token: str
    owner_ids: list
    allowed_ids: list = field(default_factory=list)
    partner_bot_ids: list = field(default_factory=list)
    strict_commands: bool = False
    instant_ack: bool = False
    client_id: str = ""


@dataclass
class ClientConfig:
    client_id: str
    token_sha256: str
    bots: list = field(default_factory=list)

    @property
    def bot_ids(self):
        return [b.bot_id for b in self.bots]


@dataclass
class GatewayConfig:
    host: str
    port: int
    db_path: str
    clients: list
    bus_cross_client: bool = True
    verify_bots: bool = True

    @property
    def bots(self):
        return [b for c in self.clients for b in c.bots]

    def bot(self, bot_id):
        for b in self.bots:
            if b.bot_id == bot_id:
                return b
        return None

    def client(self, client_id):
        for c in self.clients:
            if c.client_id == client_id:
                return c
        return None


def _pos_int(value, what):
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ConfigError(f"{what} must be a positive integer, got {value!r}")
    return value


def _id_list(value, what):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError(f"{what} must be a list of numeric ids")
    return [_pos_int(v, what) for v in value]


def _bool_field(obj, key, default, what):
    value = obj.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{what} must be a boolean, got {value!r}")
    return value


def _reject_unknown(obj, allowed, what):
    if not isinstance(obj, dict):
        raise ConfigError(f"{what} must be a JSON object")
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise ConfigError(
            f"{what}: unknown keys {unknown} (allowed: {sorted(allowed)})")


def parse_config(raw):
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    _reject_unknown(raw, {"listen", "db_path", "clients",
                          "bus_cross_client", "verify_bots"}, "config")
    listen = raw.get("listen") or {}
    _reject_unknown(listen, {"host", "port"}, "listen")
    raw_clients = raw.get("clients")
    if not isinstance(raw_clients, list) or not raw_clients:
        raise ConfigError("clients must be a non-empty list")

    clients = []
    seen_clients, seen_bots, seen_token_hashes = set(), set(), set()
    for rc in raw_clients:
        _reject_unknown(rc, {"client_id", "token_sha256", "bots"}, "client")
        client_id = rc.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            raise ConfigError(
                f"client_id must be a non-empty string, got {client_id!r}")
        if client_id in seen_clients:
            raise ConfigError(f"duplicate client_id {client_id!r}")
        seen_clients.add(client_id)
        raw_hash = rc.get("token_sha256")
        token_hash = raw_hash.lower() if isinstance(raw_hash, str) else ""
        if not SHA256_RE.fullmatch(token_hash):
            raise ConfigError(
                f"client {client_id}: token_sha256 must be 64 hex chars "
                "(sha256 of the client bearer token; see docs/vps.md)")
        if token_hash in seen_token_hashes:
            raise ConfigError(
                "duplicate token_sha256 (each client needs its own token; "
                "a shared hash would make clients indistinguishable)")
        seen_token_hashes.add(token_hash)
        raw_bots = rc.get("bots")
        if not isinstance(raw_bots, list) or not raw_bots:
            raise ConfigError(f"client {client_id}: bots must be a non-empty list")
        bots = []
        for rb in raw_bots:
            _reject_unknown(rb, {"bot_id", "username", "bot_token",
                                 "owner_ids", "allowed_ids",
                                 "partner_bot_ids", "strict_commands",
                                 "instant_ack"}, f"client {client_id} bot")
            bot_id = _pos_int(rb.get("bot_id"), f"client {client_id} bot_id")
            if bot_id in seen_bots:
                raise ConfigError(
                    f"duplicate bot_id {bot_id} (one getUpdates consumer per bot)")
            seen_bots.add(bot_id)
            username = rb.get("username")
            if not isinstance(username, str):
                raise ConfigError(
                    f"bot {bot_id}: username must be a non-empty string")
            username = username.strip().lstrip("@")
            if not username:
                raise ConfigError(f"bot {bot_id}: username is required")
            bot_token = rb.get("bot_token")
            if not isinstance(bot_token, str) or not bot_token.strip():
                raise ConfigError(
                    f"bot {bot_id}: bot_token is required for getUpdates")
            owners = _id_list(rb.get("owner_ids"), f"bot {bot_id} owner_ids")
            if not owners:
                raise ConfigError(
                    f"bot {bot_id}: owner_ids must be non-empty (fail closed; "
                    "find your numeric id via @userinfobot)")
            allowed = _id_list(rb.get("allowed_ids"),
                               f"bot {bot_id} allowed_ids")
            partners = _id_list(rb.get("partner_bot_ids"),
                                f"bot {bot_id} partner_bot_ids")
            # One id, one role: an overlap would silently shadow a
            # role when the lists merge (e.g. a partner bot also in
            # owner_ids would be dropped as a non-bot sender).
            overlap = (set(owners) & set(allowed)) \
                | (set(owners) & set(partners)) \
                | (set(allowed) & set(partners))
            if overlap:
                raise ConfigError(
                    f"bot {bot_id}: role lists overlap on {sorted(overlap)} "
                    "(one id, one role)")
            bots.append(BotConfig(
                bot_id=bot_id,
                username=username,
                bot_token=bot_token,
                owner_ids=owners,
                allowed_ids=allowed,
                partner_bot_ids=partners,
                strict_commands=_bool_field(
                    rb, "strict_commands", False,
                    f"bot {bot_id} strict_commands"),
                instant_ack=_bool_field(
                    rb, "instant_ack", False, f"bot {bot_id} instant_ack"),
                client_id=client_id,
            ))
        clients.append(ClientConfig(client_id=client_id,
                                    token_sha256=token_hash, bots=bots))
    return GatewayConfig(
        host=listen.get("host", "127.0.0.1"),
        port=listen.get("port", 8787),
        db_path=raw.get("db_path") or "gateway.db",
        clients=clients,
        bus_cross_client=_bool_field(raw, "bus_cross_client", True,
                                     "bus_cross_client"),
        verify_bots=_bool_field(raw, "verify_bots", True, "verify_bots"))


def load_config(path):
    with open(path, encoding="utf-8") as fh:
        return parse_config(json.load(fh))
