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
        assert alice.receive_json() == {"type": "members", "members": ["Alice"], "people": [{"id": welcome["id"], "name": "Alice", "avatar": None}]}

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


def test_party_emotes(tmp_path):
    client = make_client(tmp_path)
    with client.websocket_connect("/party/emo123") as alice:
        alice.send_json({"type": "join", "name": "Alice"})
        alice_id = alice.receive_json()["id"]
        alice.receive_json()
        with client.websocket_connect("/party/emo123") as bob:
            bob.send_json({"type": "join", "name": "Bob"})
            bob_id = bob.receive_json()["id"]
            people = bob.receive_json()["people"]
            assert [person["name"] for person in people] == ["Alice", "Bob"]
            assert alice.receive_json()["people"][1]["id"] == bob_id

            bob.send_json({"type": "emote", "emote": "nope"})  # unknown: dropped
            bob.send_json({"type": "emote", "emote": "funny"})
            bob.send_json({"type": "emote", "emote": "sad"})  # too soon: dropped
            expected = {"type": "emote", "id": bob_id, "name": "Bob", "emote": "funny"}
            assert alice.receive_json() == expected
            assert bob.receive_json() == expected

            alice.send_json({"type": "emote", "emote": "clap"})
            assert bob.receive_json() == {"type": "emote", "id": alice_id, "name": "Alice", "emote": "clap"}


def test_party_avatars(tmp_path):
    client = make_client(tmp_path)
    with client.websocket_connect("/party/ava123") as alice:
        alice.send_json({"type": "join", "name": "Alice", "avatar": "0a1b2c"})
        alice.receive_json()
        assert alice.receive_json()["people"][0]["avatar"] == "0a1b2c"
        with client.websocket_connect("/party/ava123") as bob:
            bob.send_json({"type": "join", "name": "Bob", "avatar": "<script>"})  # bad shape: dropped
            bob.receive_json()
            assert [person["avatar"] for person in bob.receive_json()["people"]] == ["0a1b2c", None]
            alice.receive_json()

            bob.send_json({"type": "avatar", "avatar": "zz9"})
            roster = alice.receive_json()
            assert roster["type"] == "members"
            assert roster["people"][1]["avatar"] == "zz9"
            assert bob.receive_json()["people"][1]["avatar"] == "zz9"


def test_party_info_and_app(tmp_path, monkeypatch):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><title>app</title>", encoding="utf-8")
    monkeypatch.setenv("SUBGEN_WEB_DIR", str(web))
    client = make_client(tmp_path)
    info = client.get("/party/info").json()
    assert info["app"] is True
    assert all(url.startswith("http://") for url in info["urls"])
    assert "<title>app</title>" in client.get("/app/").text
    assert client.get("/app", follow_redirects=False).status_code in (301, 302, 307)
