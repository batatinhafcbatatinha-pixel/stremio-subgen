from subgen.probe import hdr_format, summarize


def test_hdr10_plus_and_dolby_vision():
    stream = {
        "color_transfer": "smpte2084",
        "side_data_list": [{"side_data_type": "DOVI configuration record", "dv_profile": 8, "dv_bl_signal_compatibility_id": 1}],
        "_frames": [{"side_data_list": [
            {"side_data_type": "HDR Dynamic Metadata SMPTE2094-40 (HDR10+)"},
            {"side_data_type": "Mastering display metadata", "min_luminance": "50/10000", "max_luminance": "10000000/10000"},
            {"side_data_type": "Content light level metadata", "max_content": 1000, "max_average": 400},
        ]}],
    }
    info = hdr_format(stream)
    assert info["formats"] == ["Dolby Vision 8.1", "HDR10+", "HDR10"]
    assert info["masteringDisplay"] == {"minLuminance": 0.005, "maxLuminance": 1000.0}
    assert info["maxCll"] == 1000 and info["maxFall"] == 400


def test_sdr_summary():
    raw = {
        "format": {"format_name": "matroska,webm", "duration": "60.5", "size": "1000", "bit_rate": "8000"},
        "streams": [
            {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160, "avg_frame_rate": "24000/1001", "pix_fmt": "yuv420p10le", "color_primaries": "bt709"},
            {"codec_type": "audio", "codec_name": "eac3", "channels": 6, "channel_layout": "5.1(side)", "tags": {"language": "por"}},
            {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng"}},
        ],
    }
    info = summarize(raw)
    assert info["video"]["fps"] == 23.976
    assert info["video"]["bitDepth"] == 10
    assert info["video"]["hdr"] is False
    assert info["audio"][0]["language"] == "por"
    assert info["subtitles"][0]["codec"] == "subrip"
