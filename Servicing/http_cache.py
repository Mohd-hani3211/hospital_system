import hashlib
from urllib.parse import parse_qsl, urlencode

from django.core.cache import cache
from django.http import HttpResponseNotModified


def normalize_query_string(query_string):
    pairs = parse_qsl(query_string or "", keep_blank_values=True)
    pairs.sort()
    return urlencode(pairs)


def permission_scope_hash(permission_scope):
    canonical = str(permission_scope or "").strip()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def get_permission_scope_hash(user):
    if not getattr(user, "is_authenticated", False):
        return permission_scope_hash("anonymous")
    try:
        from maintenance.selectors import get_permissions

        permissions = get_permissions(user=user)
    except Exception:
        permissions = None
    if permissions is None:
        canonical = "none"
    else:
        fields = []
        try:
            for field in permissions._meta.fields:
                if getattr(field, "primary_key", False):
                    continue
                fields.append(
                    "{}={}".format(
                        field.attname,
                        getattr(permissions, field.attname, None),
                    )
                )
        except AttributeError:
            canonical = repr(sorted(getattr(permissions, "__dict__", {}).items()))
        else:
            canonical = "|".join(sorted(fields))
    return permission_scope_hash(canonical)


def build_strong_etag(
    *,
    user,
    normalized_query,
    cache_version_key,
    extra="",
):
    user_id = getattr(user, "pk", "anonymous")
    cache_version = cache.get(cache_version_key)
    if cache_version is None:
        cache.add(cache_version_key, 1, timeout=None)
        cache_version = cache.get(cache_version_key) or 1
    canonical = "|".join(
        (
            str(user_id),
            get_permission_scope_hash(user),
            normalize_query_string(normalized_query),
            str(cache_version),
            str(extra or ""),
        )
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return '"{}"'.format(digest)


def set_partial_cache_headers(response):
    response["Cache-Control"] = "private, no-cache"
    response["Vary"] = "Cookie, Accept-Encoding"
    return response


def apply_partial_conditional_response(request, response, etag):
    set_partial_cache_headers(response)
    response["ETag"] = etag
    if_none_match = request.headers.get("If-None-Match", "")
    candidates = {
        candidate.strip().strip("W/")
        for candidate in if_none_match.split(",")
        if candidate.strip()
    }
    if etag.strip("W/") in candidates:
        not_modified = HttpResponseNotModified()
        set_partial_cache_headers(not_modified)
        not_modified["ETag"] = etag
        return not_modified
    return response
