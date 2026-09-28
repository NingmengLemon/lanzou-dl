"""Batch downloader for Lanzou Cloud (蓝奏云) share links."""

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
    "download_all",
    "list_files",
    "parse_share_url",
    "sha256_file",
    "solve",
    "verify",
]

__version__ = "0.1.0"
