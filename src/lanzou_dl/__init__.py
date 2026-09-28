"""Batch downloader for Lanzou Cloud (蓝奏云) share links."""

from importlib.metadata import PackageNotFoundError, version

from .acw import ChallengeError, solve
from .client import ChallengeFailed, Client, LanzouError, Throttle
from .downloader import FileResult, download_all, sha256_file
from .report import Report, ReportError, VerifyResult, verify
from .share import (
    DownloadTarget,
    RemoteFile,
    SharePasswordError,
    ShareRef,
    list_files,
    parse_share_url,
)

try:
    # pyproject.toml is the single source of truth for the version.
    __version__ = version("lanzou-dl")
except PackageNotFoundError:  # pragma: no cover - only when run from a bare checkout
    __version__ = "0+unknown"

__all__ = [
    "ChallengeError",
    "ChallengeFailed",
    "Client",
    "DownloadTarget",
    "FileResult",
    "LanzouError",
    "RemoteFile",
    "Report",
    "ReportError",
    "SharePasswordError",
    "ShareRef",
    "Throttle",
    "VerifyResult",
    "__version__",
    "download_all",
    "list_files",
    "parse_share_url",
    "sha256_file",
    "solve",
    "verify",
]
