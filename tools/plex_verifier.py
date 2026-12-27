"""Direct filesystem verification for movies in the Plex library folder."""

from pathlib import Path
import re
from typing import Any

from app.config import settings

VIDEO_EXTENSIONS = {
    ".mkv",
    ".mp4",
    ".avi",
    ".mov",
    ".m4v",
    ".wmv",
    ".ts",
    ".webm",
    ".mpg",
    ".mpeg",
}

# Ignore tiny samples or truncated/empty placeholder files (< 50 MB)
MIN_VIDEO_SIZE_BYTES = 50 * 1024 * 1024

STOP_TOKENS = {
    "1080p",
    "2160p",
    "720p",
    "480p",
    "4k",
    "uhd",
    "bluray",
    "brrip",
    "bdrip",
    "webrip",
    "webdl",
    "web",
    "hdrip",
    "dvdrip",
    "remux",
    "x264",
    "x265",
    "h264",
    "h265",
    "hevc",
    "10bit",
    "aac",
    "ac3",
    "dts",
    "dd5",
    "ddp5",
    "truehd",
    "atmos",
    "yts",
    "yify",
    "galaxyrg",
    "tgx",
    "neonoir",
    "rarbg",
    "amzn",
    "nf",
    "multi",
    "extended",
    "unrated",
    "directors",
    "cut",
    "3d",
    "hsbs",
    "hsb",
}


def _format_size(num_bytes: int) -> str:
    """Format byte count into a human-readable GB/MB string."""
    gb = num_bytes / (1024**3)
    if gb >= 1.0:
        return f"{gb:.2f} GB"
    mb = num_bytes / (1024**2)
    return f"{mb:.1f} MB"


def _normalize_tokens(text: str) -> list[str]:
    """Normalize a movie title or filename into comparable alphanumeric tokens."""
    cleaned = re.sub(r"['’]", "", text.lower())
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned)
    tokens = [t for t in cleaned.split() if t and t not in STOP_TOKENS]
    return tokens


def _extract_years(text: str) -> set[int]:
    """Extract plausible 4-digit movie release years (1900-2099) from a path/name."""
    return {int(m) for m in re.findall(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)", text)}


def _name_matches_title(candidate_name: str, title: str, year: int | None = None) -> bool:
    """Return True if a folder or filename matches the requested movie title (and optional year)."""
    query_tokens = _normalize_tokens(title)
    # Remove explicit year from query tokens if it matches the year parameter
    if year is not None:
        query_tokens = [t for t in query_tokens if t != str(year)]

    if not query_tokens:
        return False

    candidate_tokens = _normalize_tokens(candidate_name)
    if not candidate_tokens:
        return False

    # Every meaningful token from the requested title must appear in the candidate name
    candidate_set = set(candidate_tokens)
    if not all(tok in candidate_set for tok in query_tokens):
        return False

    # If a specific year was requested and the candidate clearly specifies a *different* year, reject
    if year is not None:
        candidate_years = _extract_years(candidate_name)
        if candidate_years and year not in candidate_years:
            # Allow +/- 1 year tolerance for release vs digital date differences
            if not any(abs(cy - year) <= 1 for cy in candidate_years):
                return False

    return True


def verify_movie_in_plex_folder(
    title: str,
    year: int | None = None,
    root_folder: str | None = None,
) -> dict[str, Any]:
    """Check the actual Plex movies folder on disk to verify whether a video file exists.

    Args:
        title: The movie title to search for (e.g. "Sinners", "Evil Dead Burn").
        year: Optional 4-digit release year to disambiguate remakes/sequels.
        root_folder: Optional override for the Plex movies root directory (defaults to /data/Movies).

    Returns:
        A dictionary with `exists_on_disk`, `folder_exists_without_video`, `matches`,
        `empty_matching_folders`, `root_folder`, `host_folder`, and a human-readable `message`.
    """
    folder_path = Path(root_folder or settings.PLEX_ROOT_FOLDER or "/data/Movies")
    host_folder = r"C:\Users\joewi\Videos"

    if not folder_path.exists() or not folder_path.is_dir():
        return {
            "title": title,
            "year": year,
            "exists_on_disk": False,
            "folder_exists_without_video": False,
            "root_folder": str(folder_path),
            "host_folder": host_folder,
            "matches": [],
            "empty_matching_folders": [],
            "message": (
                f"⚠️ Plex movies folder `{folder_path}` is not accessible from CineBot. "
                "Verify the volume mount in docker-compose.yml."
            ),
        }

    matched_files: list[dict[str, Any]] = []
    empty_matching_folders: list[str] = []

    try:
        entries = sorted(folder_path.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        return {
            "title": title,
            "year": year,
            "exists_on_disk": False,
            "folder_exists_without_video": False,
            "root_folder": str(folder_path),
            "host_folder": host_folder,
            "matches": [],
            "empty_matching_folders": [],
            "message": f"⚠️ Could not read Plex folder `{folder_path}`: {exc}",
        }

    for entry in entries:
        if entry.is_file():
            if entry.suffix.lower() in VIDEO_EXTENSIONS and _name_matches_title(
                entry.stem, title, year
            ):
                try:
                    size_bytes = entry.stat().st_size
                except OSError:
                    size_bytes = 0
                if size_bytes >= MIN_VIDEO_SIZE_BYTES:
                    matched_files.append(
                        {
                            "path": str(entry),
                            "relative_path": entry.name,
                            "size_bytes": size_bytes,
                            "size_str": _format_size(size_bytes),
                        }
                    )
        elif entry.is_dir():
            folder_matches = _name_matches_title(entry.name, title, year)
            dir_video_matches: list[dict[str, Any]] = []

            try:
                for subfile in entry.rglob("*"):
                    if not subfile.is_file():
                        continue
                    if subfile.suffix.lower() not in VIDEO_EXTENSIONS:
                        continue
                    if not folder_matches and not _name_matches_title(
                        subfile.stem, title, year
                    ):
                        continue
                    try:
                        size_bytes = subfile.stat().st_size
                    except OSError:
                        size_bytes = 0
                    if size_bytes >= MIN_VIDEO_SIZE_BYTES:
                        dir_video_matches.append(
                            {
                                "path": str(subfile),
                                "relative_path": str(subfile.relative_to(folder_path)),
                                "size_bytes": size_bytes,
                                "size_str": _format_size(size_bytes),
                            }
                        )
            except OSError:
                continue

            if dir_video_matches:
                matched_files.extend(dir_video_matches)
            elif folder_matches:
                empty_matching_folders.append(entry.name)

    year_label = f" ({year})" if year else ""
    if matched_files:
        file_lines = [
            f"`{m['relative_path']}` ({m['size_str']})" for m in matched_files[:5]
        ]
        return {
            "title": title,
            "year": year,
            "exists_on_disk": True,
            "folder_exists_without_video": False,
            "root_folder": str(folder_path),
            "host_folder": host_folder,
            "matches": matched_files,
            "empty_matching_folders": empty_matching_folders,
            "message": (
                f"✅ **Found in Plex Folder** (`{host_folder}`): **{title}{year_label}** — "
                + ", ".join(file_lines)
            ),
        }

    if empty_matching_folders:
        return {
            "title": title,
            "year": year,
            "exists_on_disk": False,
            "folder_exists_without_video": True,
            "root_folder": str(folder_path),
            "host_folder": host_folder,
            "matches": [],
            "empty_matching_folders": empty_matching_folders,
            "message": (
                f"⚠️ **Missing Video File**: Found folder `{empty_matching_folders[0]}` in "
                f"`{host_folder}`, but it contains **no valid movie file** (>= 50 MB). "
                "The previous download likely did not finish or failed to import."
            ),
        }

    return {
        "title": title,
        "year": year,
        "exists_on_disk": False,
        "folder_exists_without_video": False,
        "root_folder": str(folder_path),
        "host_folder": host_folder,
        "matches": [],
        "empty_matching_folders": [],
        "message": (
            f"❌ **Not Found in Plex Folder**: No video file matching **{title}{year_label}** "
            f"was found in `{host_folder}`."
        ),
    }
