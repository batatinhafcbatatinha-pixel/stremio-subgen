from pathlib import Path

from subgen import tray


def test_startup_toggle(tmp_path):
    folder = tmp_path / "Startup"
    assert not tray.startup_enabled(folder)
    tray.set_startup(True, folder, project=Path("C:/apps/stremio-subgen"), python=Path("C:/apps/stremio-subgen/.venv/Scripts/python.exe"))
    script = (folder / tray.STARTUP_NAME).read_text(encoding="utf-8")
    assert 'cd /d "C:' in script and "pythonw.exe" in script and "-m subgen.tray" in script
    assert tray.startup_enabled(folder)
    tray.set_startup(False, folder)
    assert not tray.startup_enabled(folder)
