"""Shared test setup."""
from pathlib import Path

import pytest
from cli_session import installed, pacing


@pytest.fixture(autouse=True)
def checkout_counts_as_installed(monkeypatch):
    """cli_session refuses live traffic outside a mise install; the suite never has any (sockets are disabled), so its checkout venv counts as one."""
    monkeypatch.setattr(installed, "INSTALLS", Path(installed.__file__).resolve().parent.parent)


@pytest.fixture(autouse=True)
def own_counts(monkeypatch, tmp_path):
    """Never the account's real count or its caps."""
    monkeypatch.setattr(pacing, "COUNTS", tmp_path / "counts")
    monkeypatch.setattr(pacing, "CAPS", tmp_path / "caps.json")
