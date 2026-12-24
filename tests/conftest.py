
from pathlib import Path

import pytest

from dash_roadmap.config import load_team
from dash_roadmap.state_guard import StateGuard

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def platform():
    return load_team("platform", ROOT)


@pytest.fixture
def state(tmp_path):
    return StateGuard(tmp_path.resolve() / "runtime", "platform")


@pytest.fixture(autouse=True)
def offline_decisions(monkeypatch):
    from dash_roadmap import register, sync

    monkeypatch.setattr(sync, "read_register", lambda *args, **kwargs: register.unread_register("register_disabled"))
