import sys
from pathlib import Path


def llama_server_path(voice_home: Path) -> Path:
    name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    return voice_home / "llamacpp" / "bin" / name
