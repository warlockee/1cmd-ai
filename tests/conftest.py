"""Shared test setup."""
import pytest


@pytest.fixture(autouse=True)
def _home_is_a_sandbox(tmp_path_factory, monkeypatch):
    """No test may read or write the real home directory.

    Code under test builds shell commands around ~/.ssh and ~/.1cmd; one of
    them once appended a test key to the developer's real authorized_keys.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
