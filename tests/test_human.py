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


def test_legendei_post_fits_title_episode_and_year():
    from subgen.sources import legendei_fits
    series = Query("tt1", 3, 1, "The Bear", 2022)
    assert legendei_fits("The Bear S03E01 1080p WEB H264 SuccessfulCrab", series)
    assert not legendei_fits("The Bear S03E02 1080p WEB", series)
    assert not legendei_fits("The Bears S03E01 1080p", series)
    movie = Query("tt2", None, None, "Oppenheimer", 2023)
    assert legendei_fits("Oppenheimer 2023 1080p Bluray", movie)
    assert not legendei_fits("Oppenheimer 1985 DVDRip", movie)
    assert not legendei_fits("Oppenheimer S01E01 720p", movie)


def test_bsplayer_needs_the_hash_and_reads_items():
    from subgen import sources

    assert sources.bsplayer(None, Query("tt1", None, None, "X", 2004)) == []
    answers = {
        "logIn": "<return><result><status>OK</status></result><data>tok</data></return>",
        "searchSubtitles": ("<return><result><status>OK</status></result><data>"
                            "<item><subID>7</subID><subLang>por</subLang><subName>Night.Watch.2004.srt</subName>"
                            "<subDownloadLink>http://download.bsplayer-subtitles.com/download/file/x</subDownloadLink></item>"
                            "<item><subID>8</subID><subLang>rus</subLang><subName>a.srt</subName>"
                            "<subDownloadLink>http://d/y</subDownloadLink></item></data></return>"),
        "logOut": "<return/>",
    }
    original = sources._bsplayer_call
    sources._bsplayer_call = lambda http, url, name, params: answers[name]
    try:
        found = sources.bsplayer(None, Query("tt0403358", None, None, "Night Watch", 2004, "09a2c497663259cb", 733589504))
    finally:
        sources._bsplayer_call = original
    assert [(c.lang, c.release, c.hash_match) for c in found] == [("por", "Night.Watch.2004", True)]


def test_bad_santa_prefers_same_cut_unless_hash_matches():
    video = "Bad.Santa.2003.UNRATED.1080p.BluRay.x264-ETRG.mkv"
    other = Candidate("A", "1", "pob", "Bad.Santa.2003.Directors.Cut.1080p.BluRay.x264-ETRG", downloads=90000)
    same = Candidate("B", "2", "pob", "Bad Santa Unrated 720p")
    unknown = Candidate("C", "3", "pob", "Bad Santa 2003")
    assert rank([other, unknown, same], video) == [same, unknown, other]
    assert rank([unknown, other, same], "Bad Santa Director's Cut.mp4")[0] is other
    other.hash_match = True
    assert rank([same, other], video)[0] is other


def test_overrun_is_specific_to_current_movie_cut(tmp_path):
    rows = [("A", "long", "pob", "Bad Santa 2003 BluRay", False), ("B", "short", "pob", "Movie", False)]
    long = "".join(f"{i}\n01:32:0{i},000 --> 01:32:0{i},900\nDialogue\n\n" for i in range(1, 5))
    files = {"http://dl/long": long.encode(), "http://dl/short": SRT.encode()}
    human = HumanSubtitles(Config(cache_dir=str(tmp_path)), session=FakeSession(files), sources={"fake": fake_source(rows)})
    human.meta = lambda imdb, series: ("Bad Santa", 2003)
    def best(duration):
        return human.search("tt0307987", filename="Bad Santa 2003 BluRay.mkv", duration_ms=duration)[0].key
    assert [item.key for item in human.search("tt0307987", duration_ms=5312056)] == ["short"]
    assert best(5312056) == "short"
    assert best(6000000) == "long"
    assert best(None) == "long"


def test_spares_cover_other_cuts_without_more_downloads():
    from subgen.human import _preview_candidates, PER_LANGUAGE, SPARE
    budget = PER_LANGUAGE + SPARE
    items = [Candidate("A", str(i), "eng", f"Movie Unrated {i}") for i in range(budget)]
    director = Candidate("B", "dc", "eng", "Movie Directors Cut")
    assert _preview_candidates(items + [director], None) == items
    selected = _preview_candidates(items + [director], 5312056)
    assert len(selected) == budget and selected[-1] is director
    assert selected[:PER_LANGUAGE] == items[:PER_LANGUAGE]
