import pytest
from fastapi.testclient import TestClient

from subgen.app import create_app
from subgen.config import Config
from subgen.sync import SyncStore

ACCOUNT = "a" * 32


def test_most_recent_change_wins_entry_by_entry(tmp_path):
    store = SyncStore(str(tmp_path))
    store.merge(ACCOUNT, {"lists.custom": {"value": "[1]", "updatedAt": 100}, "prefs.series": {"value": "{}", "updatedAt": 100}})
    data = store.merge(ACCOUNT, {"lists.custom": {"value": "[old]", "updatedAt": 50}, "prefs.series": {"value": "{\"a\":1}", "updatedAt": 200}})
    assert data["lists.custom"]["value"] == "[1]"
    assert data["prefs.series"]["value"] == "{\"a\":1}"
    data = store.merge(ACCOUNT, {"lists.custom": {"value": None, "updatedAt": 300}})
    assert data["lists.custom"] == {"value": None, "updatedAt": 300}  # deletion travels too


def test_rejects_bad_input(tmp_path):
    store = SyncStore(str(tmp_path))
    with pytest.raises(ValueError):
        store.get("../etc")
    with pytest.raises(ValueError):
        store.merge(ACCOUNT, {"bad key!": {"value": "x", "updatedAt": 1}})
    with pytest.raises(ValueError):
        store.merge(ACCOUNT, {"k": {"value": 5, "updatedAt": 1}})
    future = store.merge(ACCOUNT, {"k": {"value": "x", "updatedAt": 10**15}})
    assert future["k"]["updatedAt"] < 10**15  # a wrong clock does not win forever


def test_http(tmp_path):
    client = TestClient(create_app(Config(cache_dir=str(tmp_path))))
    assert client.get(f"/sync/{ACCOUNT}").json() == {"entries": {}}
    response = client.post(f"/sync/{ACCOUNT}", json={"changes": {"skip.marks": {"value": "{}", "updatedAt": 5}}})
    assert response.json()["entries"]["skip.marks"]["value"] == "{}"
    assert client.get("/sync/nothex").status_code == 400
