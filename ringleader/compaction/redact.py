from __future__ import annotations

import re
from typing import Final

_SECRET_KEY: Final = (
    r"(?<![A-Za-z0-9_.-])(?=[A-Za-z0-9_.-]*?(?:api[_-]?key|secret|password|passwd))"
    r"[A-Za-z0-9_.-]*+"
)
_TOKEN_KEY: Final = r"(?<![A-Za-z0-9_.-])(?=[A-Za-z0-9_.-]*?token)[A-Za-z0-9_.-]*+"
_ASSIGN: Final = r"\\?[\"']?[ \t]*[=:][ \t]*\\?[\"']?"
_PLAIN: Final = r"(?!\[REDACTED)(?![$%<{])[^\s\"'`,;\\]{6,}"
_VALUE: Final = rf"(?![0-9.]{{1,11}}(?![^\s\"'`,;\\])){_PLAIN}"
_FLAG_VALUE: Final = rf"(?!-){_PLAIN}"
_QUOTE: Final = r"\\?[\"']?"
_UNQUOTED: Final = r"(?:[^\s\"'\\]|\\(?![\"']))"
_COMMAND_GAP: Final = r"(?:[ \t]+\S+){0,12}?[ \t]+"
_LINE_SPACE: Final = r"(?:[ \t]|\\\r?\n)+"
_CURL_GAP: Final = rf"(?:{_LINE_SPACE}(?!\S*curl\b)\S+)*?{_LINE_SPACE}"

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
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("huggingface_token", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}")),
)

_PREFIXED_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "bearer",
        re.compile(
            r"(?i)(\bBearer[ \t]+)(?:(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{12,}"
            r"|[A-Za-z0-9._~+/=-]{20,})"
        ),
    ),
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
        re.compile(rf"(?i)({_SECRET_KEY}{_ASSIGN}){_PLAIN}"),
    ),
    (
        "secret_value",
        re.compile(rf"(?i)({_TOKEN_KEY}{_ASSIGN}){_VALUE}"),
    ),
    (
        "secret_flag",
        re.compile(
            r"(?i)((?<![\w-])--(?:[a-z0-9]+-)*(?:token|password|passwd|secret|api[-_]?key)"
            rf"(?:[ \t]+|=){_QUOTE}){_FLAG_VALUE}"
        ),
    ),
    (
        "curl_credentials",
        re.compile(
            rf"(\bcurl{_CURL_GAP}(?:-u|--user(?![\w-]))(?:[ \t]*|=){_QUOTE}[^\s:\"'\\]+:)"
            rf"(?!\[REDACTED){_UNQUOTED}+"
        ),
    ),
    (
        "mysql_password",
        re.compile(
            rf"(\b(?:mysql|mariadb|mysqldump|mysqladmin){_COMMAND_GAP}-p[ \t]*{_QUOTE})"
            r"(?!-)(?!\[REDACTED)(?:[^\s\"'`;|&\\]|\\(?![\"']))+"
        ),
    ),
    (
        "docker_auth",
        re.compile(r"(\\?\"auth\\?\"[ \t]*:[ \t]*\\?\")[A-Za-z0-9+/=]{12,}(?=\\?\")"),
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
