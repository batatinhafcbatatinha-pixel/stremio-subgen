"""Tray app for Windows: runs the service in the background with an icon by the clock.

Menu: open the service status, start with Windows (on/off), quit.
Start it with `pythonw -m subgen.tray` (no console window) or start-subgen-tray.bat.
Needs pystray and Pillow (requirements.txt).
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

import uvicorn

from .app import create_app
from .config import Config

STARTUP_NAME = "stremio-subgen.cmd"


def startup_dir() -> Path:
    """The user's Startup folder (programs there run at sign-in)."""
    return Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def startup_script(project: Path, python: Path) -> str:
    """Batch file that starts the tray app (and Ollama, as start-subgen.bat does)."""
    pythonw = python.with_name("pythonw.exe") if python.name.lower() == "python.exe" else python
    return (
        "@echo off\r\n"
        f'cd /d "{project}"\r\n'
        'if exist "%LOCALAPPDATA%\Programs\Ollama\ollama.exe" start "" /b "%LOCALAPPDATA%\Programs\Ollama\ollama.exe" serve\r\n'
        f'start "" "{pythonw}" -m subgen.tray\r\n'
    )


def startup_enabled(folder: Path | None = None) -> bool:
    return ((folder or startup_dir()) / STARTUP_NAME).exists()


def set_startup(enabled: bool, folder: Path | None = None, project: Path | None = None, python: Path | None = None) -> None:
    target = (folder or startup_dir()) / STARTUP_NAME
    if enabled:
        target.parent.mkdir(parents=True, exist_ok=True)
        project = project or Path(__file__).resolve().parent.parent
        target.write_text(startup_script(project, python or Path(sys.executable)), encoding="utf-8")
    elif target.exists():
        target.unlink()


def _icon_image():
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((4, 12, 60, 52), radius=10, fill=(123, 91, 245, 255))
    draw.rectangle((14, 30, 50, 34), fill=(255, 255, 255, 255))
    draw.rectangle((14, 39, 40, 43), fill=(255, 255, 255, 255))
    return image


def main() -> None:
    import pystray

    config = Config()
    server = uvicorn.Server(uvicorn.Config(create_app(config), host=config.host, port=config.port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    def open_status(_icon=None, _item=None):
        webbrowser.open(f"http://127.0.0.1:{config.port}/health")

    def toggle_startup(_icon, _item):
        set_startup(not startup_enabled())

    def quit_app(icon, _item):
        server.should_exit = True
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("stremio-subgen", open_status, default=True),
        pystray.MenuItem("Iniciar com o Windows", toggle_startup, checked=lambda _item: startup_enabled()),
        pystray.MenuItem("Sair", quit_app),
    )
    pystray.Icon("stremio-subgen", _icon_image(), f"stremio-subgen (porta {config.port})", menu).run()
    thread.join(timeout=5)


if __name__ == "__main__":
    if sys.platform != "win32":
        subprocess.run([sys.executable, "-m", "subgen"], check=False)
    else:
        main()
