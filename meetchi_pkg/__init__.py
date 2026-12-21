"""Meetchi modular package interface."""
import meetchi as _core

VERSION = _core.VERSION

from .utils import human, safe_name, long_path, filetime_to_unix, Progress
from .io_source import Source, RescueMap, open_source
from .reports import Saver, find_duplicates, move_copies, write_html_report, write_json_manifest, sha256_file
from .vss import parse_vss_output, list_vss_shadows, cmd_vss
from .verify import CORRUPT_DIR, verify_file, verify_directory, cmd_verify

__all__ = [
    "VERSION", "human", "safe_name", "long_path", "filetime_to_unix", "Progress",
    "Source", "RescueMap", "open_source",
    "Saver", "find_duplicates", "move_copies", "write_html_report", "write_json_manifest", "sha256_file",
    "parse_vss_output", "list_vss_shadows", "cmd_vss",
    "CORRUPT_DIR", "verify_file", "verify_directory", "cmd_verify",
]
