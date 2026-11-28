import json

import camlock
import pytest
from ringleader.commands import config as config_cmd
from ringleader.compaction.camlock_port import camlock_client, connection_settings
from ringleader.config import Config, load_config


class MemoryKeyStore:
    def __init__(self, keys=None, fail=False):
        self.keys = dict(keys or {})
        self.fail = fail

    def get_key(self, provider):
        if self.fail:
            raise OSError("keychain locked")
        return self.keys.get(provider)

    def set_key(self, provider, key):
        self.keys[provider] = key


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    return tmp_path / "ringleader" / "config.json"


def use_store(monkeypatch, store):
    real = camlock_client
    monkeypatch.setattr(
        config_cmd, "camlock_client", lambda **kw: real(key_store=store, environ={}, **kw)
    )


def tty(monkeypatch, value):
    monkeypatch.setattr("sys.stdin.isatty", lambda: value, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: value, raising=False)


def test_compact_settings_set_and_show(state, capsys):
    assert config_cmd.cmd_config(["set", "compact.model", "openai/gpt-5.6-terra"]) == 0
    assert config_cmd.cmd_config(["set", "compact.effort", "high"]) == 0
    capsys.readouterr()

    config_cmd.cmd_config(["show"])

    out = capsys.readouterr().out
    assert "compact.model: openai/gpt-5.6-terra" in out
    assert "compact.effort: high" in out
    assert "connection: not configured" in out


def test_compact_settings_default_resets(state):
    config_cmd.cmd_config(["set", "compact.model", "large"])
    config_cmd.cmd_config(["set", "compact.effort", "max"])

    config_cmd.cmd_config(["set", "compact.model", "default"])
    config_cmd.cmd_config(["set", "compact.effort", "default"])

    cfg = load_config()
    assert (cfg.compact_model, cfg.compact_effort) == ("standard", "low")


@pytest.mark.parametrize(
    ("key", "value"),
    [("compact.effort", "extreme"), ("compact.model", "two words"), ("compact.model", "")],
)
def test_invalid_compact_values_are_rejected(state, capsys, key, value):
    assert config_cmd.cmd_config(["set", key, value]) == 2
    assert key in capsys.readouterr().err
    assert not state.exists()


def test_connect_refuses_without_a_terminal(state, monkeypatch, capsys):
    tty(monkeypatch, False)

    assert config_cmd.cmd_config(["connect"]) == 2
    assert "interactive terminal" in capsys.readouterr().err


def test_connect_saves_the_selected_mapping(state, monkeypatch, capsys):
    tty(monkeypatch, True)
    use_store(monkeypatch, MemoryKeyStore())
    chosen = camlock.Settings(camlock.Provider.OPENROUTER, camlock.CredentialSource.APP_KEY)
    monkeypatch.setattr(camlock, "configure_cli", lambda client: chosen)

    assert config_cmd.cmd_config(["connect"]) == 0

    assert json.loads(state.read_text())["ai_connection"] == chosen.to_mapping()
    capsys.readouterr()
    config_cmd.cmd_config(["show"])
    assert "connection: openrouter via app_key" in capsys.readouterr().out


def test_connect_cancel_changes_nothing(state, monkeypatch, capsys):
    tty(monkeypatch, True)
    use_store(monkeypatch, MemoryKeyStore())
    monkeypatch.setattr(camlock, "configure_cli", lambda client: None)

    assert config_cmd.cmd_config(["connect"]) == 0

    assert "canceled" in capsys.readouterr().out
    assert not state.exists()


def test_connect_reports_a_camlock_error(state, monkeypatch, capsys):
    tty(monkeypatch, True)
    use_store(monkeypatch, MemoryKeyStore())

    def refuse(client):
        raise camlock.CamlockError(camlock.ErrorCode.KEY_REJECTED)

    monkeypatch.setattr(camlock, "configure_cli", refuse)

    assert config_cmd.cmd_config(["connect"]) == 1

    assert "key_rejected" in capsys.readouterr().err
    assert not state.exists()


def test_show_reports_key_unavailable_when_the_store_raises(state, monkeypatch, capsys):
    use_store(monkeypatch, MemoryKeyStore(fail=True))
    cfg = load_config()
    cfg.ai_connection = {"provider": "openrouter", "credential_source": "app_key"}
    from ringleader.config import save_config

    save_config(cfg)

    config_cmd.cmd_config(["show"])

    out = capsys.readouterr().out
    assert "connection: openrouter via app_key" in out
    assert "key: unavailable (store_unavailable)" in out


def test_show_reports_a_stored_key(state, monkeypatch, capsys):
    use_store(monkeypatch, MemoryKeyStore({camlock.Provider.OPENROUTER: "sk-or-x"}))
    cfg = load_config()
    cfg.ai_connection = {"provider": "openrouter", "credential_source": "app_key"}
    from ringleader.config import save_config

    save_config(cfg)

    config_cmd.cmd_config(["show"])

    assert "key: available" in capsys.readouterr().out


def test_connection_settings_none_valid_invalid():
    assert connection_settings(Config()) is None
    valid = {"provider": "openrouter", "credential_source": "environment"}
    settings = connection_settings(Config(ai_connection=valid))
    assert settings is not None
    assert settings.to_mapping() == valid
    with pytest.raises(ValueError, match="ai_connection"):
        connection_settings(Config(ai_connection={"provider": "nope"}))


def _compact_model_for(client, provider):
    return client._tasks["compact"].resolve_model(provider)


def test_camlock_client_resolves_a_level_and_an_id():
    store = MemoryKeyStore()
    small = camlock_client(key_store=store, environ={}, model="small")
    explicit = camlock_client(key_store=store, environ={}, model="openai/gpt-5.6-terra")
    assert _compact_model_for(small, camlock.Provider.OPENROUTER) == "openai/gpt-5.6-luna"
    assert _compact_model_for(explicit, camlock.Provider.OPENROUTER) == "openai/gpt-5.6-terra"


def test_camlock_client_uses_an_injected_falsy_store(monkeypatch):
    class Falsy(MemoryKeyStore):
        def __len__(self):
            return 0

    def no_keyring(*args, **kwargs):
        raise AssertionError("real keyring used")

    monkeypatch.setattr(camlock, "KeyringStore", no_keyring)
    camlock_client(key_store=Falsy(), environ={})


def test_default_key_store_is_the_ringleader_keyring(monkeypatch):
    seen = []
    monkeypatch.setattr(
        camlock, "KeyringStore", lambda app_id: seen.append(app_id) or MemoryKeyStore()
    )
    camlock_client(environ={})
    assert seen == ["ringleader"]


def test_show_reports_an_invalid_connection(state, capsys):
    cfg = load_config()
    cfg.ai_connection = {"provider": "nope"}
    from ringleader.config import save_config

    save_config(cfg)

    assert config_cmd.cmd_config(["show"]) == 0

    assert "connection: invalid (ai_connection is invalid" in capsys.readouterr().out


def test_show_environment_connection_does_not_consult_the_keychain(state, monkeypatch, capsys):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    cfg = load_config()
    cfg.ai_connection = {"provider": "openrouter", "credential_source": "environment"}
    from ringleader.config import save_config

    save_config(cfg)
    real = camlock_client
    monkeypatch.setattr(
        config_cmd,
        "camlock_client",
        lambda **kw: real(
            key_store=MemoryKeyStore(fail=True), environ={"OPENROUTER_API_KEY": "x"}, **kw
        ),
    )

    config_cmd.cmd_config(["show"])

    out = capsys.readouterr().out
    assert "connection: openrouter via environment" in out
    assert "key: available" in out


def test_compact_defaults_are_not_frozen_into_the_file(state):
    config_cmd.cmd_config(["set", "compact.model", "large"])
    config_cmd.cmd_config(["set", "compact.model", "default"])
    config_cmd.cmd_config(["set", "ai", "claude"])
    assert "compact_model" not in json.loads(state.read_text(encoding="utf-8"))


def test_compact_model_rejects_a_miscased_level(state, capsys):
    assert config_cmd.cmd_config(["set", "compact.model", "Large"]) == 2
    assert "use 'large'" in capsys.readouterr().err


def test_efforts_match_camlock():
    from ringleader.compaction.engine import EFFORTS

    assert tuple(e.value for e in camlock.ReasoningEffort) == EFFORTS
