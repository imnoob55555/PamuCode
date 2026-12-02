import os

import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "real_global_settings_path: keep bootstrap.GLOBAL_SETTINGS_PATH unpatched")

_HOST_ENV_PREFIXES = ("PAMU_",)
_HOST_ENV_NAMES = {
    "MODEL_ID", "FALLBACK_MODEL_ID", "LOG_LEVEL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "OPENAI_COMPATIBLE_PROTOCOL",
}


def _host_provider_variables():
    from agent_app.adapters.providers import PROVIDERS

    names = set(_HOST_ENV_NAMES)
    for spec in PROVIDERS.values():
        names.update(name for name in (spec.key_env, spec.base_url_env) if name)
    return names


@pytest.fixture(autouse=True)
def isolated_user_skills(tmp_path_factory, monkeypatch):
    """Keep the developer's ~/.claude, ~/.agents and ~/.pamu skills out of tests."""
    from agent_app import config

    monkeypatch.setattr(config, "USER_HOME", tmp_path_factory.mktemp("home"))


@pytest.fixture(autouse=True)
def isolated_host_configuration(request, tmp_path_factory, monkeypatch):
    """Keep provider keys, PAMU_* settings and ~/.pamu/.settings of the developer's shell out of tests."""
    from agent_app import bootstrap

    provider_variables = _host_provider_variables()
    for name in list(os.environ):
        if name in provider_variables or name.startswith(_HOST_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)
    if request.node.get_closest_marker("real_global_settings_path") is None:
        monkeypatch.setattr(bootstrap, "GLOBAL_SETTINGS_PATH", tmp_path_factory.mktemp("settings") / ".settings")
