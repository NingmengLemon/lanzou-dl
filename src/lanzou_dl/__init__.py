"""Batch downloader for Lanzou Cloud (蓝奏云) share links."""

from .acw import ChallengeError, solve
from .client import ChallengeFailed, Client, LanzouError, Throttle
from .downloader import FileResult, download_all
from .share import (
    DownloadTarget,
    RemoteFile,
    SharePasswordError,
    ShareRef,
    list_files,
    parse_share_url,
)

__all__ = [
    "ChallengeError",
    "ChallengeFailed",
    "Client",
    "DownloadTarget",
    "FileResult",
    "LanzouError",
    "RemoteFile",
    "SharePasswordError",
    "ShareRef",
    "Throttle",
    "download_all",
    "list_files",
    "parse_share_url",
    "solve",
]

__version__ = "0.1.0"
