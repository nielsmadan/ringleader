import json

import camlock
import httpx
import pytest
from ringleader import enrichment, harvesting, models
from ringleader.analysis import labels
from ringleader.commands import config as config_cmd
from ringleader.config import Config
from ringleader.models import ModelError

SETTINGS = camlock.Settings(camlock.Provider.OPENROUTER, camlock.CredentialSource.ENVIRONMENT)
KEY = "sk-or-v1-" + "0" * 64


@pytest.mark.parametrize(
    ("task", "schema", "result", "level"),
    [
        (
            "harvest",
            harvesting.HARVEST_SCHEMA,
            {"summary": "done", "gotchas": [], "decisions": [], "whatChanged": []},
            "standard",
        ),
        ("harvest", harvesting.MEMORY_HARVEST_SCHEMA, {"markdown": "note"}, "standard"),
        (
            "enrich",
            enrichment.ENRICH_SCHEMA,
            {"status": "finished", "whatItIs": "task", "suggestedName": "example"},
            "small",
        ),
        (
            "analyze",
            labels.MESSAGE_LABEL_SCHEMA,
            {"labels": [{"id": "1", "kind": "other"}]},
            "small",
        ),
    ],
)
def test_task_sends_redacted_structured_request(monkeypatch, task, schema, result, level):
    def respond(request):
        body = json.loads(request.content)
        wire = body["response_format"]["json_schema"]["schema"]
        assert wire["additionalProperties"] is False
        assert body["model"] == camlock.Task(task, camlock.ModelLevel(level)).resolve_model(
            SETTINGS.provider
        )
        assert body["messages"] == [
            {"role": "user", "content": "credential [REDACTED:openrouter_key]"}
        ]
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}],
            },
        )

    create_client = models.camlock_client
    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        monkeypatch.setattr(
            models,
            "camlock_client",
            lambda **kw: create_client(
                environ={"OPENROUTER_API_KEY": KEY}, http_client=transport, **kw
            ),
        )
        model = models.active_model(Config(ai="camlock", ai_connection=SETTINGS.to_mapping()), task)
        assert harvesting.tool_free_completion(model)
        assert model.complete_json("credential " + KEY, schema) == result


def test_unavailable_connection(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert models.active_model(Config(ai="camlock")) is None
    assert models.active_model(Config(ai="camlock", ai_connection={"invalid": "config"})) is None
    assert models.active_model(Config(ai="camlock", ai_connection=SETTINGS.to_mapping())) is None


def test_cancelled_call(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    model = models.active_model(Config(ai="camlock", ai_connection=SETTINGS.to_mapping()))
    with pytest.raises(ModelError, match="cancelled"):
        models.with_cancel(model, lambda: True).complete_json("draft", harvesting.HARVEST_SCHEMA)


def test_switch_refuses_cli_alias(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert config_cmd.cmd_config(["set", "model", "haiku"]) == 0
    assert config_cmd.cmd_config(["set", "ai", "camlock"]) == 2
    assert "set model to a Camlock level" in capsys.readouterr().err


def test_override_records_the_resolved_model(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    cfg = Config(
        ai="camlock",
        ai_connection=SETTINGS.to_mapping(),
        model="example/harvest",
        analyze_model="large",
    )
    assert models.active_model(cfg, "harvest").model == "example/harvest"
    assert models.active_model(cfg, "enrich").model == "example/harvest"
    assert models.active_model(cfg, "analyze").model == camlock.Task(
        "analyze", camlock.ModelLevel.LARGE
    ).resolve_model(SETTINGS.provider)


def test_provider_failure_uses_model_error(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    model = models.active_model(Config(ai="camlock", ai_connection=SETTINGS.to_mapping()))

    def rejected(*args, **kwargs):
        raise camlock.CamlockError(camlock.ErrorCode.INVALID_STRUCTURED_OUTPUT)

    monkeypatch.setattr(camlock.Client, "complete", rejected)
    with pytest.raises(ModelError, match=r"Camlock harvest failed .*invalid_structured_output"):
        model.complete_json("draft", harvesting.HARVEST_SCHEMA)


def test_enrichment_redacts_authorization_before_clipping(tmp_path):
    token = "opaque-fixture-credential"
    content = (
        "Authorization: Bearer " + token + " " + "z" * (enrichment.TAIL_CHARS - len(token) - 3)
    )
    path = tmp_path / "session.jsonl"
    path.write_text(json.dumps({"type": "user", "message": {"content": content}}))
    thread = {"source": "claude-code", "sessionId": "session", "file": str(path)}
    assert token in enrichment.session_tail(thread)
    outbound = enrichment.enrich_prompt(thread, enrichment._redacted_tail(thread))
    assert token not in outbound


def test_analysis_redacts_before_clipping_or_normalizing_errors():
    from ringleader.analysis import codex, taxonomy

    token = "opaque-fixture-credential"
    output = (
        "x" * codex.TAIL_CHARS
        + " Authorization: Bearer "
        + token
        + " "
        + "z" * (codex.TAIL_CHARS - len(token) - 13)
    )
    error = codex._error_text(1, codex._clip(output))
    signature = taxonomy.error_signature("shell", "", "other", error)
    assert token not in error
    assert token not in signature
