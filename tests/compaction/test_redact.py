import json
import time

import pytest
from ringleader.compaction.redact import redact

FILLER = "Ab3" * 12

SECRETS = [
    (
        "private_key",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEow" + FILLER + "\n-----END RSA PRIVATE KEY-----",
    ),
    ("anthropic_key", "sk-ant-api03-" + FILLER),
    ("openrouter_key", "sk-or-v1-" + FILLER),
    ("openai_key", "sk-proj-" + FILLER),
    ("github_token", "ghp_" + FILLER),
    ("github_token", "gho_" + FILLER),
    ("github_token", "github_pat_11" + FILLER),
    ("slack_token", "xoxb-1234-" + FILLER),
    ("aws_key", "AKIA" + "ABCDEFGH23456789"),
    ("jwt", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0." + FILLER),
]


@pytest.mark.parametrize(("kind", "secret"), SECRETS)
def test_each_token_pattern_is_replaced_with_its_kind(kind, secret):
    text, count = redact(f"before {secret} after")
    assert text == f"before [REDACTED:{kind}] after"
    assert count == 1


def test_a_truncated_private_key_block_is_still_redacted():
    text, count = redact("key: -----BEGIN OPENSSH PRIVATE KEY-----\\nb3BlbnNz" + FILLER)
    assert text == "key: [REDACTED:private_key]"
    assert count == 1


def test_bearer_keeps_the_scheme():
    assert redact("Authorization: Bearer " + FILLER) == (
        "Authorization: Bearer [REDACTED:bearer]",
        1,
    )


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("OPENROUTER_API_KEY=" + FILLER, "OPENROUTER_API_KEY=[REDACTED:secret_value]"),
        ("db_password = '" + FILLER + "'", "db_password = '[REDACTED:secret_value]'"),
        ('{"client_secret": "' + FILLER + '"}', '{"client_secret": "[REDACTED:secret_value]"}'),
        (
            '{\\"authToken\\": \\"' + FILLER + '\\"}',
            '{\\"authToken\\": \\"[REDACTED:secret_value]\\"}',
        ),
    ],
)
def test_secret_assignments_keep_the_key(line, expected):
    assert redact(line) == (expected, 1)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("POSTGRES_PASSWORD: " + FILLER, "POSTGRES_PASSWORD: [REDACTED:secret_value]"),
        ("{'api_key': '" + FILLER + "'}", "{'api_key': '[REDACTED:secret_value]'}"),
        ("X-Api-Key: " + FILLER, "X-Api-Key: [REDACTED:secret_value]"),
        (
            'export OPENAI_API_KEY=\\"' + FILLER + '\\"',
            'export OPENAI_API_KEY=\\"[REDACTED:secret_value]\\"',
        ),
        ("postgres://app:hunter2@db:5432/x", "postgres://app:[REDACTED:url_credentials]@db:5432/x"),
        ("redis://:" + FILLER + "@cache", "redis://:[REDACTED:url_credentials]@cache"),
        ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "Authorization: Basic [REDACTED:basic_auth]"),
    ],
)
def test_more_secret_forms_are_replaced(line, expected):
    assert redact(line) == (expected, 1)


def test_pgp_private_key_block_is_redacted():
    block = (
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQOY"
        + FILLER
        + "\n-----END PGP PRIVATE KEY BLOCK-----"
    )
    assert redact(block) == ("[REDACTED:private_key]", 1)


def test_json_encoded_assignment_is_redacted():
    text = json.dumps({"command": 'export OPENAI_API_KEY="' + FILLER + '"'})
    assert redact(text) == (
        '{"command": "export OPENAI_API_KEY=\\"[REDACTED:secret_value]\\""}',
        1,
    )


def test_long_hyphenated_run_redacts_in_linear_time():
    started = time.monotonic()
    redact("a-" * 100_000)
    assert time.monotonic() - started < 2


def test_count_sums_every_replacement():
    text = " ".join(secret for _kind, secret in SECRETS)
    redacted, count = redact(text)
    assert count == len(SECRETS)
    assert redacted.count("[REDACTED:") == len(SECRETS)


@pytest.mark.parametrize(
    "prose",
    [
        "The token expired, so refresh the token before retrying the password reset flow.",
        "Set max_output_tokens to a larger budget; the secret is to keep prompts short.",
        "api_key = $OPENROUTER_API_KEY_FROM_ENVIRONMENT",
        "GOOGLE_CLIENT_SECRET=\nNEXT_PUBLIC_SITE_URL_VALUE",
        "Use Bearer authentication for the dashboard endpoints.",
        "the task-scheduler-with-long-name runs nightly",
    ],
)
def test_prose_and_references_are_left_alone(prose):
    assert redact(prose) == (prose, 0)


def test_repeated_unterminated_private_key_markers_redact_in_linear_time():
    started = time.monotonic()
    text, count = redact("-----BEGIN PRIVATE KEY-----\n" * 20_000)
    assert time.monotonic() - started < 2
    assert count == 20_000 and "PRIVATE KEY" not in text


def test_a_terminated_private_key_block_is_redacted_whole():
    block = "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAK\n-----END RSA PRIVATE KEY-----"
    text, count = redact(f"before\n{block}\nafter")
    assert (
        count == 1 and text.startswith("before\n[REDACTED:private_key]") and text.endswith("after")
    )
