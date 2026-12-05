"""Recipient-scoped conversation rehearsals without credentials or side effects.

Only explicitly selected recipients use rehearsal state. Other recipients keep
their production state. An unreadable/invalid policy blocks all routing until an
operator repairs it; an absent policy preserves the previous production flow.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Iterable


CHANNELS = ("whatsapp", "telegram_user", "telegram_bot")
MAX_TARGETS = 512
MAX_POLICY_BYTES = 256 * 1024
MAX_SAFE_INTEGER = 9007199254740991
_HASH = re.compile(r"[a-f0-9]{64}", re.ASCII)
_WA_ID = re.compile(r"([1-9][0-9]{0,31})(?::[0-9]+)?@(s\.whatsapp\.net|hosted|lid|hosted\.lid)", re.ASCII)


def _normalize_identity(channel: str, identity: object) -> str | None:
    if channel == "whatsapp":
        if not isinstance(identity, str):
            return None
        match = _WA_ID.fullmatch(identity)
        return f"{match[1]}@{match[2]}" if match else None
    if channel not in CHANNELS or isinstance(identity, bool):
        return None
    if isinstance(identity, int):
        value = identity
    elif isinstance(identity, str) and re.fullmatch(r"[0-9]{1,16}", identity, re.ASCII):
        value = int(identity)
    else:
        return None
    return str(value) if 0 < value <= MAX_SAFE_INTEGER else None


def fingerprint_identity(channel: str, identity: object) -> str | None:
    """Hash one validated identity in its channel namespace."""
    normalized = _normalize_identity(channel, identity)
    if normalized is None:
        return None
    return hashlib.sha256(f"conversation-test-v1\0{channel}\0{normalized}".encode("utf-8")).hexdigest()


def _validate_payload(payload: Any) -> dict:
    if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
        raise ValueError("unsupported conversation test policy")
    if set(payload) - {"version", "enabled", "generation", "targets"}:
        raise ValueError("unexpected policy fields")
    if type(payload.get("enabled")) is not bool:
        raise ValueError("enabled must be boolean")
    generation = payload.get("generation", 0)
    if type(generation) is not int or not 0 <= generation <= MAX_SAFE_INTEGER:
        raise ValueError("generation must be a non-negative safe integer")
    targets = payload.get("targets")
    if not isinstance(targets, dict) or set(targets) != set(CHANNELS):
        raise ValueError("targets must contain all supported channels")
    for values in targets.values():
        if not isinstance(values, (list, tuple)) or len(values) > MAX_TARGETS:
            raise ValueError("invalid target list")
        if any(not isinstance(value, str) or not _HASH.fullmatch(value) for value in values):
            raise ValueError("targets must contain identity hashes only")
    return payload


@dataclass(frozen=True)
class Route:
    scope: str
    revision: str
    channel: str
    identity_keys: tuple[str, ...]
    policy_path: Path
    has_whatsapp_pn: bool = False


@dataclass(frozen=True)
class Policy:
    path: Path
    revision: str
    valid: bool
    enabled: bool
    generation: int
    targets: dict[str, tuple[str, ...]]

    def _route_keys(self, channel: str, keys: tuple[str, ...], has_whatsapp_pn: bool = False) -> Route:
        scope = "blocked"
        if self.valid and channel in CHANNELS:
            scope = "test" if self.enabled and any(key in self.targets[channel] for key in keys) else "prod"
            if (channel == "whatsapp" and self.enabled and self.targets[channel]
                    and scope == "prod" and not has_whatsapp_pn):
                scope = "blocked"
        return Route(scope, self.revision, channel, keys, self.path, has_whatsapp_pn)

    def route(self, channel: str, identities: Iterable[object] | object) -> Route:
        if isinstance(identities, (str, int)) or identities is None:
            identities = [identities]
        identities = tuple(identities)
        keys = tuple(sorted({key for identity in identities if (key := fingerprint_identity(channel, identity))}))
        has_pn = channel == "whatsapp" and any(
            normalized and normalized.endswith(("@s.whatsapp.net", "@hosted"))
            for identity in identities if (normalized := _normalize_identity(channel, identity))
        )
        return self._route_keys(channel, keys, has_pn)

    def current(self, route: Route) -> bool:
        return current(route)


def load_policy(path: str | Path) -> Policy:
    """Read policy without creating files, sessions, or network connections."""
    policy_path = Path(path).resolve()
    empty = {channel: () for channel in CHANNELS}
    try:
        with policy_path.open("rb") as handle:
            raw = handle.read(MAX_POLICY_BYTES + 1)
    except FileNotFoundError:
        return Policy(policy_path, "missing", True, False, 0, empty)
    except OSError:
        return Policy(policy_path, "unreadable", False, False, 0, empty)
    revision = hashlib.sha256(raw).hexdigest()
    try:
        if len(raw) > MAX_POLICY_BYTES:
            raise ValueError("policy is too large")
        payload = _validate_payload(json.loads(raw.decode("utf-8")))
    except (UnicodeError, ValueError, TypeError):
        return Policy(policy_path, revision, False, False, 0, empty)
    return Policy(policy_path, revision, True, payload["enabled"], payload.get("generation", 0), {
        channel: tuple(payload["targets"][channel]) for channel in CHANNELS
    })


def current(route: Route) -> bool:
    """Revalidate before effects; rehearsal edits do not cancel unrelated prod."""
    if not isinstance(route, Route) or route.scope not in {"prod", "test"}:
        return False
    latest = load_policy(route.policy_path)._route_keys(route.channel, route.identity_keys, route.has_whatsapp_pn)
    return latest.scope == route.scope and (route.scope == "prod" or latest.revision == route.revision)


def state_path(production_path: str | Path, route: Route | str) -> Path:
    """Choose state storage; a new policy revision starts an empty rehearsal."""
    path = Path(production_path)
    scope = route if isinstance(route, str) else route.scope
    if scope == "prod":
        return path
    if scope != "test" or not isinstance(route, Route) or not _HASH.fullmatch(route.revision):
        raise ValueError("blocked or invalid route has no state path")
    return path.parent / "conversation_tests" / route.revision / path.name


def _phone_jids(phone: object) -> tuple[str, str]:
    if not isinstance(phone, str) or len(phone) > 32 or not re.fullmatch(r"\+[1-9][0-9 ().-]*", phone, re.ASCII):
        raise ValueError("WhatsApp recipient must be an international number beginning with +")
    digits = re.sub(r"[ ().-]", "", phone[1:])
    if not 7 <= len(digits) <= 15:
        raise ValueError("invalid international WhatsApp number")
    return f"{digits}@s.whatsapp.net", f"{digits}@hosted"


def build_policy(*, enabled: bool, whatsapp_numbers: Iterable[object] = (),
                 telegram_user_ids: Iterable[object] = (), telegram_bot_ids: Iterable[object] = (),
                 generation: int = 0) -> dict:
    """Build persisted config from explicit operator input, retaining only hashes."""
    targets: dict[str, list[str]] = {channel: [] for channel in CHANNELS}
    for phone in whatsapp_numbers:
        targets["whatsapp"].extend(fingerprint_identity("whatsapp", jid) for jid in _phone_jids(phone))
    for channel, values in (("telegram_user", telegram_user_ids), ("telegram_bot", telegram_bot_ids)):
        for value in values:
            key = fingerprint_identity(channel, value)
            if key is None:
                raise ValueError("Telegram recipient must be a positive private chat ID")
            targets[channel].append(key)
    payload = {"version": 1, "enabled": enabled, "generation": generation,
               "targets": {channel: sorted(set(values)) for channel, values in targets.items()}}
    return _validate_payload(payload)


def save_policy(path: str | Path, payload: dict) -> Policy:
    """Atomically save validated hash-only configuration. Caller coordinates edits."""
    _validate_payload(payload)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_POLICY_BYTES:
        raise ValueError("policy is too large")
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".conversation-test-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return load_policy(destination)


def configure_policy(path: str | Path, **kwargs: Any) -> Policy:
    """Start a new rehearsal generation from explicit targets; keep old state."""
    previous = load_policy(path)
    kwargs["generation"] = previous.generation + 1
    return save_policy(path, build_policy(**kwargs))
