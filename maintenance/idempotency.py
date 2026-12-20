import hashlib
import re
from typing import Any

from django.core.cache import cache
from django.http import HttpResponseRedirect, JsonResponse


PROCESSING_TTL_SECONDS = 30
COMPLETED_REPLAY_TTL_SECONDS = 300
MIN_IDEMPOTENCY_KEY_LENGTH = 16
MAX_IDEMPOTENCY_KEY_LENGTH = 128

_IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
_ROUTE_PART_PATTERN = re.compile(r"[^A-Za-z0-9_.-]+")


class InvalidIdempotencyKey(ValueError):
    pass


def validate_idempotency_key(key: str | None) -> str:
    normalized = (key or "").strip()
    if (
        len(normalized) < MIN_IDEMPOTENCY_KEY_LENGTH
        or len(normalized) > MAX_IDEMPOTENCY_KEY_LENGTH
        or not _IDEMPOTENCY_KEY_PATTERN.fullmatch(normalized)
    ):
        raise InvalidIdempotencyKey(
            "مفتاح التكرار غير صالح؛ استخدم مفتاحاً بطول 16 إلى 128 حرفاً."
        )
    return normalized


def _normalize_route(route: str) -> str:
    normalized = _ROUTE_PART_PATTERN.sub("_", (route or "").strip())
    return normalized.strip("_")[:160] or "unknown_route"


def build_idempotency_cache_key(
    *,
    route: str,
    user_id: int | str,
    object_id: int | str,
    idempotency_key: str,
    action_mode: str = "",
) -> str:
    raw_key = validate_idempotency_key(idempotency_key)
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    route_name = _normalize_route(route)
    if action_mode:
        route_name = f"{route_name}_{_normalize_route(action_mode)}"
    return f"idempotency:{route_name}:{user_id}:{object_id}:{key_hash}"


def begin_idempotency(*, cache_key: str) -> dict[str, Any]:
    existing = cache.get(cache_key)
    if isinstance(existing, dict):
        state = existing.get("state")
        if state == "completed":
            return {"outcome": "completed", "payload": existing}
        if state == "processing":
            return {"outcome": "processing"}

    acquired = cache.add(
        cache_key,
        {"state": "processing"},
        timeout=PROCESSING_TTL_SECONDS,
    )
    if not acquired:
        existing = cache.get(cache_key)
        if isinstance(existing, dict) and existing.get("state") == "completed":
            return {"outcome": "completed", "payload": existing}
        return {"outcome": "processing"}
    return {"outcome": "acquired"}


def complete_idempotency(
    *,
    cache_key: str,
    status: int,
    redirect_url: str,
    object_id: int | str,
    safe_message: str = "",
) -> None:
    payload = {
        "state": "completed",
        "status": status,
        "redirect_url": redirect_url,
        "object_id": object_id,
        "safe_message": safe_message[:500],
    }
    cache.set(cache_key, payload, timeout=COMPLETED_REPLAY_TTL_SECONDS)


def release_idempotency(*, cache_key: str) -> None:
    cache.delete(cache_key)


def replay_idempotency_response(payload: dict[str, Any], *, is_ajax: bool = False):
    redirect_url = str(payload.get("redirect_url") or "/")
    status = int(payload.get("status") or 302)
    if is_ajax:
        return JsonResponse(
            {
                "status": "ok",
                "redirect_url": redirect_url,
                "object_id": payload.get("object_id"),
                "message": payload.get("safe_message") or "",
            },
            status=200,
        )
    return HttpResponseRedirect(redirect_url)
