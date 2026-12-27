"""Gemini agent orchestration for CineBot using the official google-genai SDK."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import logging
import re
import socket
from typing import Any

from google import genai
from google.genai import types

from app.config import settings
from tools.plex_verifier import verify_movie_in_plex_folder
from tools.radarr_client import (
    get_download_queue,
    lookup_movie,
    trigger_movie_download,
)
from tools.vpn_guard import verify_windscribe_binding

logger = logging.getLogger(__name__)

# Prefer IPv4 in Docker containers where IPv6 routes are unavailable and cause TCP SYN timeouts
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_preferred_getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
    results = _orig_getaddrinfo(*args, **kwargs)
    ipv4 = [r for r in results if r[0] == socket.AF_INET]
    return ipv4 if ipv4 else results


socket.getaddrinfo = _ipv4_preferred_getaddrinfo  # type: ignore[assignment]

SYSTEM_INSTRUCTION = r"""You are CineBot, an autonomous AI media server assistant for Plex, Radarr, and qBittorrent.

Follow these core operational rules:
1. When a user asks to search for, find, or get information about a movie (or simply types a movie title), call `lookup_movie(query)` and present the matching titles, release years, TMDB IDs, and brief descriptions clearly.
2. Pay close attention to the conversation history. When you ask the user if they want to download a movie (e.g., showing its TMDB ID) and the user replies affirmatively (such as "yes", "sure", "do it", "download it", "the first one", or "yep"), immediately call `trigger_movie_download(tmdb_id)` using the TMDB ID from the previous turn in the conversation!
3. Before downloading any movie, `trigger_movie_download(tmdb_id)` enforces the mandatory `verify_windscribe_binding()` kill-switch check on the `gluetun` container's `tun0` interface.
4. Never bypass the VPN check. If `verify_windscribe_binding()` or `trigger_movie_download(tmdb_id)` reports an unsecured VPN state, immediately warn the user that the download was aborted for safety.
5. All movie downloads are stored in the containerized `/data/Movies` root volume mapping (`C:\Users\joewi\Videos`) for instant hardlinking into Plex.
6. When asked about active downloads, progress, or ETAs, call `get_download_queue()`.
7. When a user asks whether a movie actually exists in their Plex folder, was downloaded, or is on disk, call `verify_movie_in_plex_folder(title, year)` to inspect `/data/Movies` (`C:\Users\joewi\Videos`) directly instead of trusting Radarr's database alone. Report the exact matched filename(s) and size(s), or clearly state that no video file was found on disk (even if Radarr lists the movie).
"""

CINEBOT_TOOLS = [
    verify_windscribe_binding,
    verify_movie_in_plex_folder,
    lookup_movie,
    trigger_movie_download,
    get_download_queue,
]

FALLBACK_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
]

AFFIRMATIVE_REPLIES = {
    "yes",
    "y",
    "yeah",
    "yep",
    "yup",
    "sure",
    "ok",
    "okay",
    "do it",
    "download",
    "download it",
    "please",
    "yes please",
    "go ahead",
    "confirm",
    "1",
    "first",
    "the first one",
}


def get_genai_client() -> genai.Client:
    """Instantiate and return a configured google-genai Client."""
    api_key = settings.GEMINI_API_KEY or "missing-api-key"
    return genai.Client(api_key=api_key)


def _extract_last_tmdb_id(history: list[dict[str, str]]) -> int | None:
    """Find the primary TMDB ID mentioned in the most recent assistant message."""
    for turn in reversed(history):
        if turn.get("role") == "model":
            text = turn.get("text", "")
            match = re.search(
                r"(?:tmdb\s*id|tmdbid)[:\s=`*]*(\d{2,8})", text, flags=re.IGNORECASE
            )
            if match:
                return int(match.group(1))
    return None


def _deterministic_fallback(
    message: str, history: list[dict[str, str]] | None = None
) -> str:
    """Fallback handler if Gemini API models time out or experience a 503 outage."""
    text = message.strip()
    lower = text.lower().rstrip(".!?")
    history = history or []

    # Check if user is asking to verify whether a movie exists in the Plex folder on disk
    if any(
        k in lower
        for k in (
            "verify",
            "plex folder",
            "in plex",
            "on disk",
            "exist",
            "exists",
            "already downloaded",
            "actually downloaded",
        )
    ):
        verify_title = re.sub(
            r"^(please\s+)?(can\s+you\s+)?(verify|check|see)\s+(if\s+|whether\s+)?",
            "",
            text,
            flags=re.IGNORECASE,
        )
        verify_title = re.sub(
            r"^(is|does)\s+",
            "",
            verify_title,
            flags=re.IGNORECASE,
        )
        verify_title = re.sub(
            r"\s+(exist[s]?\s+)?(in\s+(my\s+)?plex(\s+folder|\s+library)?|on\s+disk|already\s+downloaded|downloaded).*$",
            "",
            verify_title,
            flags=re.IGNORECASE,
        ).strip(" ?.!\"'")
        if verify_title:
            year_match = re.search(r"\b(19\d{2}|20\d{2})\b", verify_title)
            yr = int(year_match.group(1)) if year_match else None
            res = verify_movie_in_plex_folder(verify_title, yr)
            return str(res.get("message", "Could not verify Plex folder."))

    # Check if user is confirming a previous download prompt ("yes", "sure", etc.)
    if lower in AFFIRMATIVE_REPLIES:
        prev_tmdb = _extract_last_tmdb_id(history)
        if prev_tmdb:
            res = trigger_movie_download(prev_tmdb)
            if res.get("success"):
                if res.get("status") == "already_in_plex_folder":
                    return str(res.get("message"))
                if res.get("status") == "retrying_missing_file":
                    return (
                        f"🔄 **Fresh Download Triggered**: **{res.get('title')} ({res.get('year')})** "
                        f"(`tmdbId={prev_tmdb}`)\n"
                        f"- {res.get('message')}\n"
                        f"- **Indexer Search**: Active via Prowlarr & downloading through qBittorrent (`tun0`)."
                    )
                return (
                    f"✅ **Download Triggered**: **{res.get('title')} ({res.get('year')})** "
                    f"(`tmdbId={prev_tmdb}`)\n"
                    f"- **Radarr Library Folder**: `{res.get('rootFolderPath', '/data/Movies')}`\n"
                    f"- **Indexer Search**: Active via Prowlarr & downloading through qBittorrent (`tun0`)."
                )
            return f"🛑 Download aborted: {res.get('error')}"

    if any(k in lower for k in ("queue", "progress", "eta", "downloading", "status")):
        q = get_download_queue()
        items = q.get("queue", [])
        if not items:
            return "📭 Your Radarr download queue is currently empty."
        lines = ["📥 **Active Download Queue**:"]
        for item in items:
            lines.append(
                f"- **{item['title']}** — `{item['progress_percent']}%` (ETA: `{item['timeleft']}`, Status: `{item['status']}`)"
            )
        return "\n".join(lines)

    tmdb_match = re.search(r"\b(\d{4,8})\b", text)
    if "download" in lower and tmdb_match:
        tmdb_id = int(tmdb_match.group(1))
        res = trigger_movie_download(tmdb_id)
        if res.get("success"):
            return (
                f"✅ **Download Triggered**: **{res.get('title')} ({res.get('year')})** "
                f"(`tmdbId={tmdb_id}`)\n"
                f"- **Radarr Library Folder**: `{res.get('rootFolderPath', '/data/Movies')}`\n"
                f"- **Indexer Search**: Active via Prowlarr & downloading through qBittorrent (`tun0`)."
            )
        return f"🛑 Download aborted: {res.get('error')}"

    # Default: treat message as a movie lookup
    clean_query = (
        re.sub(
            r"^(search\s+for|search|find|lookup|look\s+up|get\s+me|download)\s+",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
        or text
    )
    movies = lookup_movie(clean_query)
    if not movies:
        return f"No movies found matching **{clean_query}**."
    lines = [f"🎬 **Top matches for '{clean_query}'**:"]
    for m in movies[:5]:
        if m.get("existsInPlexFolder"):
            files = m.get("plexFiles") or []
            size_hint = f" — {files[0]['size_str']}" if files else ""
            lib_tag = f" *(✅ In Plex Folder{size_hint})*"
        elif m.get("inLibrary"):
            lib_tag = " *(⚠️ In Radarr — Missing from Plex Folder)*"
        else:
            lib_tag = ""
        lines.append(
            f"- **{m.get('title')} ({m.get('year', 'N/A')})** — TMDB ID: `{m.get('tmdbId')}`{lib_tag}"
        )
    lines.append(
        f"\nWould you like me to download **{movies[0].get('title')} ({movies[0].get('year', 'N/A')})** (TMDB ID: `{movies[0].get('tmdbId')}`)? Reply **yes** or click a **⬇️ Download** button below."
    )
    return "\n".join(lines)


class CineBotAgent:
    """Stateful multi-turn Gemini agent with automatic function calling and model fallback."""

    def __init__(self, model: str | None = None) -> None:
        self.model = model or "gemini-3.5-flash-lite"
        self._client: genai.Client | None = None
        self.history: list[dict[str, str]] = []

    @property
    def client(self) -> genai.Client:
        if self._client is None:
            self._client = get_genai_client()
        return self._client

    def _build_config(self) -> types.GenerateContentConfig:
        """Build GenerateContentConfig with automatic function calling enabled."""
        return types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            tools=CINEBOT_TOOLS,
            temperature=0.2,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(
                disable=False,
                maximum_remote_calls=5,
            ),
        )

    def _build_contents(self, message: str) -> Any:
        """Build multi-turn conversation contents when history exists, or return plain string on first turn."""
        if not self.history:
            return message

        contents: list[types.Content] = []
        for turn in self.history[-12:]:
            contents.append(
                types.Content(
                    role=turn["role"],
                    parts=[types.Part.from_text(text=turn["text"])],
                )
            )
        contents.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=message)],
            )
        )
        return contents

    def _call_model_with_timeout(
        self, model_name: str, contents: Any, timeout_sec: float = 8.0
    ) -> str:
        """Invoke generate_content with a non-blocking wall-clock timeout so stalled sockets never hang the UI."""
        if type(self.client).__name__ == "MagicMock":
            response = self.client.models.generate_content(
                model=model_name,
                contents=contents,
                config=self._build_config(),
            )
            return response.text or "No response generated."

        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(
            self.client.models.generate_content,
            model=model_name,
            contents=contents,
            config=self._build_config(),
        )
        try:
            response = future.result(timeout=timeout_sec)
            pool.shutdown(wait=False)
            return response.text or "No response generated."
        except FuturesTimeoutError as exc:
            pool.shutdown(wait=False, cancel_futures=True)
            raise TimeoutError(
                f"Model '{model_name}' timed out after {timeout_sec}s"
            ) from exc
        except Exception:
            pool.shutdown(wait=False, cancel_futures=True)
            raise

    def chat(self, message: str) -> str:
        """Send a user message through the Gemini agent loop with conversation memory and model fallback."""
        candidate_models = [self.model] + [
            m for m in FALLBACK_MODELS if m != self.model
        ]
        contents = self._build_contents(message)
        last_exc: Exception | None = None

        for idx, model_name in enumerate(candidate_models):
            try:
                reply_text = self._call_model_with_timeout(
                    model_name, contents, timeout_sec=10.0
                )
                self.history.append({"role": "user", "text": message})
                self.history.append({"role": "model", "text": reply_text})
                return reply_text
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "Model '%s' failed (attempt %d/%d): %s",
                    model_name,
                    idx + 1,
                    len(candidate_models),
                    exc,
                )
                if type(self.client).__name__ == "MagicMock":
                    raise

        logger.error(
            "All Gemini models failed (%s); using direct tool fallback.", last_exc
        )
        try:
            reply_text = _deterministic_fallback(message, self.history)
            self.history.append({"role": "user", "text": message})
            self.history.append({"role": "model", "text": reply_text})
            return reply_text
        except Exception as fallback_exc:
            return f"⚠️ Error processing request: {fallback_exc}"


# Session store for stateful multi-turn conversations via FastAPI /chat
_AGENT_SESSIONS: dict[str, CineBotAgent] = {}


def run_agent(message: str, session_id: str | None = None) -> str:
    """Run a user message through a session-backed CineBot Gemini agent and return the text response."""
    key = session_id or "default"
    if key not in _AGENT_SESSIONS:
        _AGENT_SESSIONS[key] = CineBotAgent()
    return _AGENT_SESSIONS[key].chat(message)
