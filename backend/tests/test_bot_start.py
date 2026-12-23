from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.dependencies import get_db
from src.api.routers import auth


@pytest.mark.parametrize(
    ("body", "status", "saved"),
    [
        ({"telegram_id": 7_000_000_001}, 204, [(7_000_000_001, None)]),
        ({"telegram_id": 1, "source": "infobook"}, 204, [(1, "infobook")]),
        ({"telegram_id": 1, "source": "other"}, 422, []),
    ],
)
def test_start_is_saved_without_link(body, status, saved):
    rows, commits = [], []

    async def commit():
        commits.append(1)

    app = FastAPI()
    app.include_router(auth.router)
    app.dependency_overrides[get_db] = lambda: SimpleNamespace(
        add=rows.append, commit=commit
    )
    with TestClient(app) as client:
        assert client.post("/auth/start", json=body).status_code == status
    assert [(r.telegram_id, r.source) for r in rows] == saved
    assert len(commits) == len(saved)
