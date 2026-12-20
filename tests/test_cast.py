from subgen import cast
import requests


def test_wikidata_denied_still_uses_exact_billed_actor(monkeypatch):
    def lookup(url, **params):
        if "wikidata" in url:
            raise requests.HTTPError("403")
        assert "tvmaze" in url
        return [{"person": {"name": "Test Actor", "image": {"medium": "https://photo"}}}]
    monkeypatch.setattr(cast, "lookup", lookup)
    cast.portrait.cache_clear()
    rows = cast.resolve("tt1234567", ["Test Actor", "Test Actor"])
    assert rows == [{"actor": "Test Actor", "character": None, "photo": "https://photo"}]


def test_ambiguous_search_uses_wikipedia_and_preserves_role(monkeypatch):
    def lookup(url, **params):
        if "wikidata" in url:
            return {"results": {"bindings": [{"actorLabel": {"value": "Test Actor"},
                                               "roleLabel": {"value": "Captain"}}]}}
        if "tvmaze" in url:
            return [{"person": {"name": "Test Actor"}}] * 2
        return {"type": "standard", "title": "Test Actor", "thumbnail": {"source": "https://portrait"}}
    monkeypatch.setattr(cast, "lookup", lookup)
    cast.portrait.cache_clear()
    rows = cast.resolve("tt1234567", [])
    assert rows == [{"actor": "Test Actor", "character": "Captain", "photo": "https://portrait"}]


def test_bad_id_is_rejected_before_lookup(monkeypatch):
    monkeypatch.setattr(cast, "lookup", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError()))
    assert cast.resolve("invalid", ["Actor"]) == []
