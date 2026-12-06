import gzip

from subgen.config import Config
from subgen.human import HumanSubtitles, parse_id, parse_srt, rank, similarity, Found


def row(file_id, lang, release, hash_="0", downloads=10, season=None, episode=None):
    return {"IDSubtitleFile": file_id, "SubLanguageID": lang, "MovieReleaseName": release, "SubDownloadLink": f"http://dl/{file_id}.gz",
            "SubEncoding": "UTF-8", "SubDownloadsCnt": str(downloads), "MovieHash": hash_, "SubFormat": "srt",
            "SeriesSeason": str(season or 0), "SeriesEpisode": str(episode or 0)}


class FakeResponse:
    def __init__(self, data=None, content=b""):
        self._data, self.content = data, content

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, rows, files):
        self.headers, self.rows, self.files, self.calls = {}, rows, files, []

    def get(self, url, timeout=0):
        self.calls.append(url)
        if url.startswith("http://dl/"):
            return FakeResponse(content=gzip.compress(self.files[url].encode("utf-8")))
        lang = url.rsplit("sublanguageid-", 1)[1]
        by_hash = "moviehash-" in url
        return FakeResponse([r for r in self.rows if r["SubLanguageID"] == lang and (not by_hash or r["MovieHash"] != "0")])


def test_parse_id():
    assert parse_id("tt0475900:1:2") == ("0475900", 1, 2)
    assert parse_id("tt111161") == ("0111161", None, None)
    assert parse_id("kitsu:1") is None


def test_release_name_wins_over_downloads():
    good = Found("1", "eng", "Show.S01E01.1080p.WEB-DL.x264-GRP", "", None, 5, False)
    popular = Found("2", "eng", "Show.S01E01.DVDRip.XviD-OTHER", "", None, 50000, False)
    assert rank([popular, good], "Show.S01E01.1080p.WEB-DL.x264-GRP.mkv")[0] is good
    assert similarity(None, "anything") == 0.0


def test_exact_file_first_and_ads_removed(tmp_path):
    srt = "1\n00:00:01,000 --> 00:00:02,000\nWatch Online Movies www.osdb.link/x\n\n2\n00:00:03,500 --> 00:00:05,000\nOlá\n"
    rows = [row("1", "pob", "Film.1080p-AAA", downloads=900), row("2", "pob", "Film.720p-BBB", hash_="abc", downloads=1), row("3", "eng", "Film.1080p-AAA")]
    session = FakeSession(rows, {"http://dl/2.gz": srt})
    human = HumanSubtitles(Config(cache_dir=str(tmp_path)), session=session)
    found = human.listing("http://h", "tt1", "abc", 123, "Film.1080p-AAA.mkv", can_translate=False)
    portuguese = [item for item in found if item["lang"] == "por"]
    assert portuguese[0]["id"] == "human-2" and portuguese[0]["exact"] is True
    cues = parse_srt(human.srt("2"))
    assert [cue.text for cue in cues] == ["Olá"] and cues[0].start == 3.5


def test_translation_offered_only_without_portuguese(tmp_path):
    rows = [row("9", "eng", "Show S01E01", season=1, episode=1), row("8", "eng", "Show S01E02", season=1, episode=2)]
    human = HumanSubtitles(Config(cache_dir=str(tmp_path)), session=FakeSession(rows, {}))
    human.start_translation = lambda file_id: None
    found = human.listing("http://h", "tt2:1:1", None, None, None, can_translate=True)
    assert [item["id"] for item in found] == ["human-9", "human-9-pt-BR"]
    assert found[1]["translated"] is True and found[1]["url"].endswith("/human/sub/9/pt-BR.srt")
