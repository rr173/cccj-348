"""Shared test fixtures: a fresh service and a client per test."""

from __future__ import annotations

import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import create_app  # noqa: E402


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as test_client:
        yield test_client
    app.state.db.close()


def post_ok(client, url, **kwargs):
    response = client.post(url, **kwargs)
    assert response.status_code < 400, f"{url}: {response.status_code} {response.text}"
    return response.json()


def get_ok(client, url, **kwargs):
    response = client.get(url, **kwargs)
    assert response.status_code < 400, f"{url}: {response.status_code} {response.text}"
    return response.json()


def seed_minimal(client):
    """One episode, one 60s/two-item break, two clients, two contracts."""
    post_ok(client, "/episodes", json={"id": "E1", "season_id": "S", "position": 0})
    post_ok(client, "/slots", json={"id": "A", "episode_id": "E1", "position": 0,
                                    "capacity_seconds": 60, "max_items": 2})
    post_ok(client, "/creatives", json={"id": "c1", "client_id": "X",
                                        "exclusive_category": "cat1",
                                        "duration_seconds": 30})
    post_ok(client, "/creatives", json={"id": "c2", "client_id": "Y",
                                        "exclusive_category": "cat2",
                                        "duration_seconds": 30})
    post_ok(client, "/contracts", json={"id": "kX", "client_id": "X", "priority": 10,
                                        "required_plays": 1, "per_episode_cap": 1,
                                        "episode_ids": ["E1"], "creative_ids": ["c1"]})
    post_ok(client, "/contracts", json={"id": "kY", "client_id": "Y", "priority": 5,
                                        "required_plays": 1, "per_episode_cap": 1,
                                        "episode_ids": ["E1"], "creative_ids": ["c2"]})
