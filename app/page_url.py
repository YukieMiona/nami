from urllib.parse import unquote_plus, urlparse, urlunparse

# Keep generic keys such as `ref`: a site can use them to select content.
_TRACKING_KEYS = frozenset({"fbclid", "gclid", "dclid", "msclkid", "yclid", "mc_cid", "mc_eid", "ref_src", "spm"})


def tracks(part: str) -> bool:
    key = unquote_plus(part.split("=", 1)[0]).lower()
    return key.startswith("utm_") or key in _TRACKING_KEYS


def without_tracking(url: str) -> str:
    """Remove tracking keys. Keep the other query parts in order and preserve the fragment."""
    parts = urlparse(url)
    kept = [part for part in parts.query.split("&") if not tracks(part)]
    if len(kept) == len(parts.query.split("&")):
        return url
    return urlunparse(parts._replace(query="&".join(p for p in kept if p)))
