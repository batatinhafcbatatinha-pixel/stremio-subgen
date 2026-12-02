from fastapi.testclient import TestClient

from subgen.app import create_app
from subgen.config import Config


def make_client(tmp_path):
    config = Config()
    config.cache_dir = tmp_path
    return TestClient(create_app(config))


def test_party_sync(tmp_path):
    client = make_client(tmp_path)
    with client.websocket_connect("/party/abc123") as alice:
        alice.send_json({"type": "join", "name": "Alice", "media": "ep1"})
        welcome = alice.receive_json()
        assert welcome["type"] == "welcome" and welcome["state"] is None and welcome["media"] == "ep1"
        assert alice.receive_json() == {"type": "members", "members": ["Alice"]}

        alice.send_json({"type": "state", "paused": True, "time": 60000})

        with client.websocket_connect("/party/abc123") as bob:
            bob.send_json({"type": "join", "name": "Bob", "media": "ep1"})
            welcome = bob.receive_json()
            assert welcome["state"]["paused"] is True and welcome["state"]["time"] == 60000 and welcome["state"]["by"] == "Alice"
            assert bob.receive_json()["members"] == ["Alice", "Bob"]
            assert alice.receive_json()["members"] == ["Alice", "Bob"]

            bob.send_json({"type": "state", "paused": False, "time": 90000})
            update = alice.receive_json()
            assert update["type"] == "state" and update["paused"] is False and update["time"] == 90000 and update["by"] == "Bob"

        assert alice.receive_json()["members"] == ["Alice"]


def test_party_rejects_bad_room(tmp_path):
    client = make_client(tmp_path)
    try:
        with client.websocket_connect("/party/a!") as ws:
            ws.receive_json()
        assert False, "should close"
    except Exception:
        pass
