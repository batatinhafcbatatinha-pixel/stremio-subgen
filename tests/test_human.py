import gzip
import io
import zipfile

from subgen.config import Config
from subgen.human import HumanSubtitles, parse_ass, parse_id, parse_srt, rank, similarity
from subgen.sources import Candidate, Query, episode_fits, search_text, subdl_rows, unpack

SRT = "1\n00:00:01,000 --> 00:00:02,000\nWatch Online Movies www.osdb.link/x\n\n2\n00:00:03,500 --> 00:00:05,000\nOlá\n"


class FakeResponse:
    def __init__(self, content=b"", status=200):
        self.content, self.status_code = content, status

    def raise_for_status(self):
        pass


class FakeSession:
    def __init__(self, files):
        self.headers, self.files = {}, files

    def get(self, url, headers=None, timeout=0):
        if url in self.files:
            return FakeResponse(self.files[url])
        return FakeResponse(b"{}", 404)


def zipped(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def test_parse_id():
    assert parse_id("tt0475900:1:2") == ("tt0475900", 1, 2)
    assert parse_id("tt111161") == ("tt111161", None, None)
    assert parse_id("kitsu:1") is None


def test_release_name_wins_over_downloads():
    good = Candidate("A", "1", "eng", "Show.S01E01.1080p.WEB-DL.x264-GRP", downloads=5)
    popular = Candidate("B", "2", "eng", "Show.S01E01.DVDRip.XviD-OTHER", downloads=50000)
    assert rank([popular, good], "Show.S01E01.1080p.WEB-DL.x264-GRP.mkv")[0] is good
    assert similarity(None, "anything") == 0.0


def test_episode_filter():
    assert episode_fits("Show.S01E01.720p", 1, 1)
    assert not episode_fits("Show.S01E02.720p", 1, 1)
    assert episode_fits("Show.S01.Complete.720p", 1, 3)  # season pack
    assert not episode_fits("Show.S02.Complete", 1, 3)
    assert not episode_fits("show.sxxexx.special", 1, 1)
    assert episode_fits("Show 1x01 (LOL)", 1, 1)
    assert search_text("Anthony Bourdain: No Reservations") == "Anthony Bourdain No Reservations"


def test_pack_gives_the_episode_and_gzip_and_plain():
    pack = zipped({"show.s01e01.srt": "one", "show.s01e02.srt": "two"})
    assert unpack(pack, 1, 2) == b"two"
    assert unpack(pack, 1, 9) is None  # not in this pack
    assert unpack(gzip.compress(b"plain"), None, None) == b"plain"
    assert unpack(zipped({"movie.ass": "a", "movie.srt": "s"}), None, None) == b"s"


def test_ass_dialogue_lines():
    ass = "[Script Info]\nTitle: x\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n" \
          r"Dialogue: 0,0:00:01.50,0:00:03.00,Default,,0,0,0,,{\i1}Olá,\Nmundo" + "\n"
    cues = parse_ass(ass)
    assert len(cues) == 1 and cues[0].start == 1.5 and cues[0].text == "Olá,\nmundo"


def test_subdl_rows():
    page = '<h4 class="x">Show.S01E01.720p-GRP</h4><span>E01</span><a data-subtitle-download href="https://dl.subdl.com/subtitle/1-2.zip?t=a&amp;b">' \
           '<h4>Show.S01E02-GRP</h4><span> E02 </span><a data-subtitle-download href="https://dl.subdl.com/subtitle/3-4.zip">'
    assert subdl_rows(page) == [("Show.S01E01.720p-GRP", 1, "https://dl.subdl.com/subtitle/1-2.zip?t=a&b"), ("Show.S01E02-GRP", 2, "https://dl.subdl.com/subtitle/3-4.zip")]


def fake_source(rows):
    return lambda http, q: [Candidate(src, key, lang, release, hash_match=exact, url=f"http://dl/{key}") for src, key, lang, release, exact in rows]


def test_exact_file_first_broken_left_out_and_ads_removed(tmp_path):
    rows = [("OpenSubtitles", "os-1", "pob", "Film.1080p-AAA", False), ("OpenSubtitles", "os-2", "pob", "Film.720p-BBB", True),
            ("SubDL", "subdl-3", "eng", "Film.1080p-AAA", False), ("SubDL", "subdl-4", "eng", "Film.Broken", False)]
    files = {"http://dl/os-1": SRT.encode(), "http://dl/os-2": gzip.compress(SRT.encode()), "http://dl/subdl-3": zipped({"a.srt": SRT}),
             "http://dl/subdl-4": zipped({"readme.txt": "no subtitles"})}
    human = HumanSubtitles(Config(cache_dir=str(tmp_path)), session=FakeSession(files), sources={"fake": fake_source(rows)})
    human.meta = lambda imdb, series: ("Film", 2000)
    found = human.listing("http://h", "tt1", "abc", 123, "Film.1080p-AAA.mkv")
    ids = [item["id"] for item in found]
    assert "human-subdl-4" not in ids
    portuguese = [item for item in found if item["lang"] == "por"]
    assert portuguese[0]["id"] == "human-os-2" and portuguese[0]["exact"] is True
    assert portuguese[0]["label"] == "Português (Brasil) · OpenSubtitles"
    cues = parse_srt(human.srt("os-2"))
    assert [cue.text for cue in cues] == ["Olá"] and cues[0].start == 3.5
