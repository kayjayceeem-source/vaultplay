"""VaultPlay package."""

__version__ = "1.7.2.1"

# v1.7.1 review H1: every ffmpeg child passes the shared admission gate.
from .ffmpeg_admission import install_ffmpeg_admission as _install_ffmpeg_admission

_install_ffmpeg_admission()
