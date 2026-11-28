from __future__ import annotations

import re
from typing import Final

_KEY_NAME: Final = (
    r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]*(?:api[_-]?key|secret|token|password|passwd)[A-Za-z0-9_.-]*"
)
_VALUE: Final = r"(?!\[REDACTED)(?![$%<{])[^\s\"'`,;\\]{12,}"

_TOKEN_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
            r"(?:(?:(?!-----BEGIN )[\s\S])*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
            r"|[A-Za-z0-9+/=\s\\]*)",
            re.DOTALL,
        ),
    ),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openrouter_key", re.compile(r"\bsk-or-[A-Za-z0-9_-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?=[A-Za-z_-]*[0-9])[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("slack_token", re.compile(r"\bxox[abp]-[A-Za-z0-9-]{10,}")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
)

_PREFIXED_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("bearer", re.compile(r"(?i)(\bBearer[ \t]+)(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{12,}")),
    (
        "basic_auth",
        re.compile(r"(?i)(\bAuthorization[ \t]*:[ \t]*Basic[ \t]+)[A-Za-z0-9+/=]{8,}"),
    ),
    (
        "url_credentials",
        re.compile(r"(://[^\s:/@\"'\\]*:)(?!\[REDACTED)(?![$%<{])[^\s/@\"'\\]+(?=@)"),
    ),
    (
        "secret_value",
        re.compile(rf"(?i)({_KEY_NAME}\\?[\"']?[ \t]*[=:][ \t]*\\?[\"']?){_VALUE}"),
    ),
)


def redact(text: str) -> tuple[str, int]:
    total = 0
    for kind, pattern in _TOKEN_PATTERNS:
        text, count = pattern.subn(f"[REDACTED:{kind}]", text)
        total += count
    for kind, pattern in _PREFIXED_PATTERNS:
        text, count = pattern.subn(rf"\g<1>[REDACTED:{kind}]", text)
        total += count
    return text, total
