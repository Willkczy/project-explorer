"""Secret-like value patterns shared by the startup preflight and per-read checks."""

import re

SECRET_PATTERNS = {
    "private-key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "provider-token": re.compile(
        r"\b(?:sk-(?:proj-|ant-api\d+-)?[A-Za-z0-9_-]{32,}|gsk_[A-Za-z0-9]{32,}|gh[pousr]_[A-Za-z0-9]{30,}|AIza[A-Za-z0-9_-]{30,})\b"
    ),
    "aws-access-id": re.compile(r"\bAKIA[A-Z0-9]{16}\b"),
}


def find_secret(text: str) -> tuple[str, int] | None:
    """Return the first secret-like kind and its 1-based line, or None."""
    first = None
    for kind, pattern in SECRET_PATTERNS.items():
        match = pattern.search(text)
        if match and (first is None or match.start() < first[1]):
            first = (kind, match.start())
    if first is None:
        return None
    return first[0], text.count("\n", 0, first[1]) + 1


WITHHELD = "[withheld: contains a secret-like value]"


def withhold(text: str) -> str:
    """The text, or a placeholder when it holds a secret-like value."""
    return WITHHELD if find_secret(text) else text
