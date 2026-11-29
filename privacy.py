"""Remove credentials from text before it enters saved troubleshooting data."""

import re
from collections.abc import Iterable


_REDACTED = "[redacted credential]"
_KEY = re.compile(r"(?<![A-Za-z0-9_-])(?:sk-|sess-)[A-Za-z0-9_-]{16,}")
_BEARER = re.compile(r"(\bBearer[ \t]+)[A-Za-z0-9._~+/-]{8,}=*", re.IGNORECASE)
_ASSIGNMENT = re.compile(
    r"""(\b(?:[A-Za-z0-9]*[_ -])?(?:api[_ -]?key|password|access[_ -]?token|client[_ -]?secret)[ \t]*[:=][ \t]*)"""
    r"""(?:"[^"\r\n]+"|'[^'\r\n]+'|[A-Za-z0-9._~+/=-]+)""",
    re.IGNORECASE,
)
_URL_PASSWORD = re.compile(r"(\bhttps?://[^\s/@:]+:)[^\s/@]+(?=@)", re.IGNORECASE)


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Remove known credential values and recognizable credential patterns."""
    known = sorted({secret for secret in secrets if secret}, key=len, reverse=True)
    if known:
        matches = "|".join(re.escape(secret) for secret in known)
        text = re.sub(matches, _REDACTED, text)

    text = _KEY.sub(_REDACTED, text)
    for pattern in (_BEARER, _ASSIGNMENT, _URL_PASSWORD):
        text = pattern.sub(lambda match: match[1] + _REDACTED, text)
    return text
