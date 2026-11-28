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
    ("stripe_key", "sk_live_" + FILLER),
    ("stripe_key", "sk_test_" + FILLER),
    ("stripe_key", "rk_live_" + FILLER),
    ("google_api_key", "AIza" + "Sy" + "B" * 33),
    ("gitlab_token", "glpat-" + FILLER),
    ("huggingface_token", "hf_" + FILLER),
    ("npm_token", "npm_" + FILLER),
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


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("PGPASSWORD=s3cretpw psql", "PGPASSWORD=[REDACTED:secret_value] psql"),
        ('{"passwd": "hunter2"}', '{"passwd": "[REDACTED:secret_value]"}'),
        ("SECRET=abc123", "SECRET=[REDACTED:secret_value]"),
        ("export GH_TOKEN=gh1234", "export GH_TOKEN=[REDACTED:secret_value]"),
        ("api_key: k9x8y7", "api_key: [REDACTED:secret_value]"),
        (
            "curl -u admin:hunter2hunter2 https://x.test",
            "curl -u admin:[REDACTED:curl_credentials] https://x.test",
        ),
        (
            "curl -s -X POST --user deploy:pa55word https://x.test",
            "curl -s -X POST --user deploy:[REDACTED:curl_credentials] https://x.test",
        ),
        ("mysql -u root -pSecret db", "mysql -u root -p[REDACTED:mysql_password] db"),
        ("mariadb -h db -p Secret", "mariadb -h db -p [REDACTED:mysql_password]"),
        ("app --token abcdef123", "app --token [REDACTED:secret_flag]"),
        ("cli --password 'hunter22'", "cli --password '[REDACTED:secret_flag]'"),
        ("cli --api-key=k9x8y7z6", "cli --api-key=[REDACTED:secret_value]"),
        ("cli --api-key k9x8y7z6", "cli --api-key [REDACTED:secret_flag]"),
        ("gh --github-token qwertyui", "gh --github-token [REDACTED:secret_flag]"),
        (
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
            "Authorization: Bearer [REDACTED:bearer]",
        ),
        (
            '{"auths": {"r.test": {"auth": "dXNlcjpwYXNzd29yZA=="}}}',
            '{"auths": {"r.test": {"auth": "[REDACTED:docker_auth]"}}}',
        ),
    ],
)
def test_short_and_command_line_credentials_are_replaced(line, expected):
    assert redact(line) == (expected, 1)


COMMAND_SECRETS = [
    ("secret_flag", 'cli --password "hunter22"', "hunter22"),
    ("secret_flag", "app --token 'abcdef123'", "abcdef123"),
    ("secret_flag", "app --api-key k9x8y7z6", "k9x8y7z6"),
    ("curl_credentials", 'curl -u "admin:s3cretpass" https://x.test', "s3cretpass"),
    ("curl_credentials", "curl -u me@example.com:s3cretpass https://x.test", "s3cretpass"),
    (
        "curl_credentials",
        "curl " + " ".join(f"-H h{i}" for i in range(20)) + " -u admin:s3cretpass https://x",
        "s3cretpass",
    ),
    ("curl_credentials", "curl -s \\\n  -X POST \\\n  --user admin:s3cretpass x", "s3cretpass"),
    ("mysql_password", 'mysql -u root -p"Secret123" db', "Secret123"),
    ("mysql_password", "mysql -u root -p'Secret123' db", "Secret123"),
    ("mysql_password", "mysqldump -pSecret123 db", "Secret123"),
    (
        "docker_auth",
        """echo '{"auths":{"r":{"auth":"dXNlcjpwYXNzd29yZA=="}}}' > ~/.docker/config.json""",
        "dXNlcjpwYXNzd29yZA==",
    ),
    ("secret_value", "PGPASSWORD=12345678 psql", "12345678"),
    ("secret_value", 'export DB_PASSWORD="123456"', "123456"),
    ("secret_value", "secret: 1234567890", "1234567890"),
]


@pytest.mark.parametrize(("kind", "command", "secret"), COMMAND_SECRETS)
@pytest.mark.parametrize("encode", [str, lambda c: json.dumps({"command": c})])
def test_command_credentials_are_removed_plain_and_json_encoded(kind, command, secret, encode):
    text, count = redact(encode(command))
    assert secret not in text
    assert text.count(f"[REDACTED:{kind}]") == 1
    assert count == 1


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


@pytest.mark.parametrize(
    "text",
    [
        "curl " * 50_000,
        "curl -u " * 50_000,
        "mysql -p" * 50_000,
        "mysql " + "a " * 100_000,
        "--token " * 50_000,
        "Bearer " + "a" * 200_000,
        "password=" * 50_000,
        "x_token: " + "9" * 200_000,
        "password: " + "9" * 200_000,
        "secret" * 40_000,
        "token" * 40_000,
        "curl" + " -H x" * 100_000,
        "curl" + " -u aaaa" * 50_000,
        "curl \\\n" * 50_000,
        '"curl ' * 50_000,
        "curl " + "xcurl " * 50_000,
        "curl -u a:" + "\\" * 200_000,
        "mysql -p" + "\\" * 200_000,
        '\\"auth\\":\\"' * 50_000,
        '--token \\"' * 50_000,
    ],
)
def test_command_and_flag_patterns_redact_in_linear_time(text):
    started = time.monotonic()
    redact(text)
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
        "Raise max_tokens: 160000 and pass --max-tokens 4000 to the cli.",
        "Set max_output_tokens=128000 and token_budget: 250000.",
        "Read the token from --token-file instead of passing it inline.",
        "mysql -u root -P 3306 --protocol=tcp",
        "curl -u admin https://x.test prompts for the password",
        "git push -u origin main",
        "Bearer tokens are short-lived here.",
        "The hf_hub_download helper and npm_config_cache are unrelated.",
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
