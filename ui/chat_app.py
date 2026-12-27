"""Chainlit frontend for CineBot with hands-free auto-refresh and completion push notifications."""

import asyncio
from datetime import datetime
import logging
from pathlib import Path
import re
import sys
from typing import Any

# Ensure workspace root is on sys.path when invoked via `chainlit run ui/chat_app.py`
PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import chainlit as cl
import qbittorrentapi
import requests

from app.agent import CineBotAgent
from app.config import settings
from app.main import send_push_notification
from tools.plex_verifier import verify_movie_in_plex_folder
from tools.radarr_client import (
    get_download_queue,
    lookup_movie,
    trigger_movie_download,
)
from tools.vpn_guard import verify_windscribe_binding

logger = logging.getLogger(__name__)

CONVERSATIONAL_REPLIES = {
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
    "no",
    "nope",
    "cancel",
    "stop",
    "thanks",
    "thank you",
    "1",
    "2",
    "3",
    "first",
    "the first one",
    "second",
    "the second one",
}

COMPLETED_STATES = {
    "uploading",
    "stalledup",
    "pausedup",
    "queuedup",
    "checkingup",
    "forcedup",
}


def format_vpn_badge(vpn_status: dict[str, Any]) -> str:
    """Render a Markdown VPN status badge from verify_windscribe_binding() output."""
    if vpn_status.get("is_bound"):
        iface = vpn_status.get("interface") or settings.VPN_INTERFACE
        ip_addr = vpn_status.get("ip") or "10.8.0.1"
        return f"🛡️ **VPN Status**: `🟢 SECURE ({iface} @ {ip_addr})`"
    return "🛡️ **VPN Status**: `🔴 UNSECURED — Kill-Switch Active (Downloads Blocked)`"


def _render_progress_bar(percent: float, width: int = 12) -> str:
    """Build a compact Unicode progress bar for the given percentage."""
    clamped = max(0.0, min(100.0, percent))
    filled = int(round((clamped / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


def _format_eta(seconds: int | None, fallback: str = "Calculating...") -> str:
    """Convert qBittorrent ETA seconds into human-readable HH:MM:SS."""
    if seconds is None or seconds < 0 or seconds >= 8640000:
        return fallback
    hrs, rem = divmod(int(seconds), 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _format_bytes(num_bytes: float) -> str:
    """Format byte count as MB or GB."""
    gb = num_bytes / (1024**3)
    if gb >= 1.0:
        return f"{gb:.2f} GB"
    mb = num_bytes / (1024**2)
    return f"{mb:.1f} MB"


def _fetch_live_qbit_torrents() -> list[dict[str, Any]]:
    """Query qBittorrent directly for real-time torrent progress, speed, seeds, and state."""
    try:
        client = qbittorrentapi.Client(
            host=settings.QBIT_HOST,
            port=settings.QBIT_PORT,
            username=settings.QBIT_USER,
            password=settings.QBIT_PASS,
        )
        try:
            client.auth_log_in()
        except Exception:
            pass
        torrents = client.torrents_info()
        results: list[dict[str, Any]] = []
        for t in torrents:
            pct = round(float(getattr(t, "progress", 0.0)) * 100.0, 2)
            state_str = str(getattr(t, "state", "downloading"))
            is_complete = pct >= 100.0 or state_str.lower() in COMPLETED_STATES
            dlspeed_mb = round(float(getattr(t, "dlspeed", 0.0)) / (1024 * 1024), 2)
            downloaded = float(getattr(t, "downloaded", 0.0) or 0.0)
            total_size = float(getattr(t, "size", 0.0) or getattr(t, "total_size", 0.0) or 0.0)
            eta_sec = getattr(t, "eta", None)
            results.append(
                {
                    "hash": getattr(t, "hash", ""),
                    "name": getattr(t, "name", "Unknown"),
                    "progress_percent": pct,
                    "downloaded_str": _format_bytes(downloaded),
                    "total_size_str": _format_bytes(total_size),
                    "state": "completed (ready on Plex)" if is_complete else state_str,
                    "is_complete": is_complete,
                    "dlspeed_mb": dlspeed_mb,
                    "seeds": getattr(t, "num_seeds", 0),
                    "peers": getattr(t, "num_leechs", 0),
                    "eta": "Done" if is_complete else _format_eta(eta_sec),
                }
            )
        return results
    except Exception as exc:
        logger.debug("Live qBittorrent query skipped: %s", exc)
        return []


def format_queue_summary(
    queue_data: dict[str, Any],
    qbit_items: list[dict[str, Any]] | None = None,
) -> str:
    """Format only currently active downloads into a clear Markdown summary."""
    qbit_items = qbit_items or []
    active_qbit = [t for t in qbit_items if not t.get("is_complete")]

    if active_qbit:
        lines = [
            f"📥 **Active Downloads ({len(active_qbit)})** *(auto-updating every 5s)*:"
        ]
        for t in active_qbit:
            pct = t["progress_percent"]
            bar = _render_progress_bar(pct)
            size_info = f"{t.get('downloaded_str', '0 MB')} / {t.get('total_size_str', '? GB')}"
            lines.append(
                f"- **{t['name']}**\n"
                f"  `{bar}` **{pct:.2f}%** (`{size_info}`) | Speed: `{t['dlspeed_mb']} MB/s` | "
                f"Seeds: `{t['seeds']}` | State: `{t['state']}` | ETA: `{t['eta']}`"
            )
        return "\n".join(lines)

    radarr_items = [
        item
        for item in queue_data.get("queue", [])
        if float(item.get("progress_percent", 0.0)) < 100.0
        and str(item.get("status", "")).lower() != "completed"
    ]
    if not radarr_items:
        return "📭 **Active Downloads (0)**: All finished downloads have been imported to Plex (`/data/Movies`)."

    lines = [f"📥 **Active Downloads ({len(radarr_items)})**:"]
    for item in radarr_items:
        pct = float(item.get("progress_percent", 0.0))
        bar = _render_progress_bar(pct)
        lines.append(
            f"- **{item.get('title')}**\n"
            f"  `{bar}` **{pct:.2f}%** | State: `{item.get('trackedDownloadState') or item.get('status')}` "
            f"| ETA: `{item.get('timeleft', 'Calculating...')}`"
        )
    return "\n".join(lines)


def _fetch_backend_webhook_notifications() -> list[dict[str, Any]]:
    """Fetch Radarr webhook notifications from the FastAPI server process on port 8000."""
    try:
        resp = requests.get("http://127.0.0.1:8000/webhooks/notifications", timeout=2)
        if resp.ok:
            return resp.json().get("notifications", [])
    except Exception:
        pass
    return []


async def flush_webhook_notifications() -> None:
    """Display any new Radarr Grab/Download webhook notifications in the chat session."""
    all_notifs = await asyncio.to_thread(_fetch_backend_webhook_notifications)
    seen_count = cl.user_session.get("seen_notifications", 0)
    current_total = len(all_notifs)
    if current_total > seen_count:
        new_items = all_notifs[seen_count:current_total]
        cl.user_session.set("seen_notifications", current_total)
        for item in new_items:
            await cl.Message(
                author="Radarr Webhook",
                content=item.get("message", "Download status update received."),
            ).send()


async def _background_download_watcher() -> None:
    """Background task that auto-updates download progress in-place and pushes completion alerts."""
    notified_hashes: set[str] = set()
    initial_torrents = await asyncio.to_thread(_fetch_live_qbit_torrents)
    for t in initial_torrents:
        if t.get("is_complete") and t.get("hash"):
            notified_hashes.add(t["hash"])

    while True:
        try:
            await asyncio.sleep(5)
            await flush_webhook_notifications()

            qbit_items = await asyncio.to_thread(_fetch_live_qbit_torrents)
            newly_completed: list[dict[str, Any]] = []
            has_active = False

            for t in qbit_items:
                t_hash = t.get("hash", "")
                if t.get("is_complete"):
                    if t_hash and t_hash not in notified_hashes:
                        notified_hashes.add(t_hash)
                        newly_completed.append(t)
                else:
                    has_active = True

            existing_msg: cl.Message | None = cl.user_session.get("queue_status_msg")

            if has_active or newly_completed:
                if not has_active:
                    cl.user_session.set("queue_header_prefix", "")
                vpn_status = await asyncio.to_thread(verify_windscribe_binding)
                badge = format_vpn_badge(vpn_status)
                queue_data = await asyncio.to_thread(get_download_queue)
                summary = format_queue_summary(queue_data, qbit_items)
                now_str = datetime.now().strftime("%I:%M:%S %p")
                header_prefix: str = cl.user_session.get("queue_header_prefix", "")
                prefix_block = f"{header_prefix}\n\n" if header_prefix else ""
                updated_content = (
                    f"{badge} | 🕒 *Auto-updated: `{now_str}`*\n\n"
                    f"{prefix_block}{summary}"
                )

                if existing_msg is not None:
                    existing_msg.content = updated_content
                    await existing_msg.update()
                else:
                    refresh_action = [
                        cl.Action(
                            name="check_queue",
                            payload={},
                            label="🔄 Refresh Download Status",
                        )
                    ]
                    new_msg = cl.Message(content=updated_content, actions=refresh_action)
                    await new_msg.send()
                    cl.user_session.set("queue_status_msg", new_msg)

            for comp in newly_completed:
                name = comp.get("name", "Movie")
                await cl.Message(
                    content=(
                        f"🎉 **Download Complete!**\n"
                        f"**{name}** has reached **100%** and been imported to `/data/Movies` (`C:\\Users\\joewi\\Videos`). Ready to watch on Plex!"
                    )
                ).send()
                await asyncio.to_thread(
                    send_push_notification,
                    "🍿 CineBot: Download Complete!",
                    f"{name} has finished downloading (100%) and is ready in your Plex Movies library!",
                    "white_check_mark,popcorn",
                )
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Background watcher warning: %s", exc)


def _ensure_watcher_running() -> None:
    """Ensure the 5-second background download watcher task is active in the current session."""
    watcher_task: asyncio.Task[Any] | None = cl.user_session.get("watcher_task")
    if watcher_task is None or watcher_task.done():
        new_task = asyncio.create_task(_background_download_watcher())
        cl.user_session.set("watcher_task", new_task)


@cl.on_chat_start
async def on_chat_start() -> None:
    """Initialize user session, verify Windscribe/Gluetun VPN binding, and start live watcher."""
    cl.user_session.set("agent", CineBotAgent())
    initial_notifs = await asyncio.to_thread(_fetch_backend_webhook_notifications)
    cl.user_session.set("seen_notifications", len(initial_notifs))

    vpn_status = await asyncio.to_thread(verify_windscribe_binding)
    badge = format_vpn_badge(vpn_status)
    root_folder = settings.PLEX_ROOT_FOLDER or "/data/Movies"
    ntfy_url = f"{settings.NTFY_URL.rstrip('/')}/{settings.NTFY_TOPIC}"

    welcome_md = (
        f"# 🍿 Welcome to CineBot\n"
        f"{badge} | 📁 **Plex Root**: `{root_folder}` (`C:\\Users\\joewi\\Videos`)\n"
        f"🔔 **Mobile Push Topic**: [`{ntfy_url}`]({ntfy_url})\n\n"
        "Ask me to search for a movie, download a title by name or TMDB ID, "
        "verify whether a movie exists in your Plex folder (e.g. *\"Verify Sinners in Plex\"*), "
        "or check your active Radarr/qBittorrent download queue."
    )
    actions = [
        cl.Action(
            name="check_queue",
            payload={},
            label="🔄 Check Active Downloads",
        )
    ]
    welcome_msg = cl.Message(content=welcome_md, actions=actions)
    await welcome_msg.send()

    _ensure_watcher_running()


@cl.on_chat_end
async def on_chat_end() -> None:
    """Clean up background watcher task when chat session disconnects."""
    watcher_task: asyncio.Task[Any] | None = cl.user_session.get("watcher_task")
    if watcher_task and not watcher_task.done():
        watcher_task.cancel()


@cl.action_callback("check_queue")
async def on_check_queue_action(action: cl.Action) -> None:
    """Update the existing download status message in-place instead of appending new messages."""
    _ensure_watcher_running()
    vpn_status = await asyncio.to_thread(verify_windscribe_binding)
    badge = format_vpn_badge(vpn_status)
    queue_data, qbit_items = await asyncio.gather(
        asyncio.to_thread(get_download_queue),
        asyncio.to_thread(_fetch_live_qbit_torrents),
    )
    summary = format_queue_summary(queue_data, qbit_items)
    now_str = datetime.now().strftime("%I:%M:%S %p")

    header_prefix: str = cl.user_session.get("queue_header_prefix", "")
    prefix_block = f"{header_prefix}\n\n" if header_prefix else ""
    updated_content = (
        f"{badge} | 🕒 *Last refreshed: `{now_str}`*\n\n"
        f"{prefix_block}{summary}"
    )

    existing_msg: cl.Message | None = cl.user_session.get("queue_status_msg")
    if existing_msg is not None:
        existing_msg.content = updated_content
        await existing_msg.update()
    else:
        refresh_action = [
            cl.Action(
                name="check_queue",
                payload={},
                label="🔄 Refresh Download Status",
            )
        ]
        new_msg = cl.Message(content=updated_content, actions=refresh_action)
        await new_msg.send()
        cl.user_session.set("queue_status_msg", new_msg)

    await flush_webhook_notifications()


@cl.action_callback("verify_plex_movie")
async def on_verify_plex_action(action: cl.Action) -> None:
    """Directly verify whether a movie file exists in the Plex folder on disk."""
    _ensure_watcher_running()
    title = str(action.payload.get("title", "")).strip()
    year_val = action.payload.get("year")
    year = int(year_val) if isinstance(year_val, int) or (isinstance(year_val, str) and year_val.isdigit()) else None
    tmdb_id = action.payload.get("tmdbId")

    result = await asyncio.to_thread(verify_movie_in_plex_folder, title, year)
    actions: list[cl.Action] = []
    if not result.get("exists_on_disk") and tmdb_id:
        actions.append(
            cl.Action(
                name="download_movie",
                payload={"tmdbId": int(tmdb_id), "title": title},
                label=f"⬇️ Download {title} ({year or 'N/A'})",
            )
        )
    await cl.Message(content=result.get("message", "Verification complete."), actions=actions).send()


@cl.action_callback("download_movie")
async def on_download_action(action: cl.Action) -> None:
    """Handle one-click movie download button from search results with mandatory VPN check."""
    _ensure_watcher_running()
    tmdb_id = int(action.payload.get("tmdbId", 0))
    title = action.payload.get("title", f"TMDB #{tmdb_id}")

    status_msg = cl.Message(
        content=f"⏳ **Verifying Gluetun VPN (`tun0`), checking Plex folder & adding *{title}* (`tmdbId={tmdb_id}`) to Radarr...**"
    )
    await status_msg.send()

    result = await asyncio.to_thread(trigger_movie_download, tmdb_id)
    vpn_status = await asyncio.to_thread(verify_windscribe_binding)
    badge = format_vpn_badge(vpn_status)

    if result.get("success") and result.get("status") == "already_in_plex_folder":
        status_msg.content = f"{badge}\n\n{result.get('message')}"
        status_msg.actions = []
        await status_msg.update()
        await flush_webhook_notifications()
        return

    if result.get("success"):
        await asyncio.sleep(2.5)
        queue_data, qbit_items = await asyncio.gather(
            asyncio.to_thread(get_download_queue),
            asyncio.to_thread(_fetch_live_qbit_torrents),
        )
        queue_md = format_queue_summary(queue_data, qbit_items)
        now_str = datetime.now().strftime("%I:%M:%S %p")
        theater_warning = (
            f"\n- ⚠️ **Theater Release Notice**: This movie is currently `{result.get('releaseStatus')}`. "
            "Only CAM rips may be available right now, which Radarr's `HD-1080p` profile skips until an HD/WEB-DL release drops."
            if str(result.get("releaseStatus", "")).lower() in ("incinemas", "announced")
            else ""
        )
        if result.get("status") == "retrying_missing_file":
            header_info = (
                f"🔄 **Missing File Detected — Fresh Search Triggered**: **{result.get('title', title)} "
                f"({result.get('year', '')})** (`tmdbId={tmdb_id}`)\n"
                f"- **Plex Folder Check**: No valid video file found in `C:\\Users\\joewi\\Videos`; Radarr was refreshed & re-searched.\n"
                f"- **Plex Destination**: `{result.get('rootFolderPath', '/data/Movies')}` (`C:\\Users\\joewi\\Videos`)\n"
                f"- **Monitored**: `{result.get('monitored', True)}` | **Download Client**: `qBittorrent (Gluetun tun0)`"
                f"{theater_warning}"
            )
        else:
            header_info = (
                f"✅ **Movie Added & Search Triggered**: **{result.get('title', title)} "
                f"({result.get('year', '')})** (`tmdbId={tmdb_id}`)\n"
                f"- **Plex Destination**: `{result.get('rootFolderPath', '/data/Movies')}` (`C:\\Users\\joewi\\Videos`)\n"
                f"- **Monitored**: `{result.get('monitored', True)}` | **Download Client**: `qBittorrent (Gluetun tun0)`"
                f"{theater_warning}"
            )
        cl.user_session.set("queue_header_prefix", header_info)
        msg = (
            f"{badge} | 🕒 *Last refreshed: `{now_str}`*\n\n"
            f"{header_info}\n\n"
            f"{queue_md}"
        )
        actions = [
            cl.Action(
                name="check_queue",
                payload={},
                label="🔄 Refresh Download Status",
            )
        ]
        status_msg.content = msg
        status_msg.actions = actions
        await status_msg.update()
        cl.user_session.set("queue_status_msg", status_msg)
    else:
        msg = (
            f"{badge}\n\n"
            f"🛑 **Download Aborted for {title}**: {result.get('error', 'VPN check failed.')}"
        )
        status_msg.content = msg
        status_msg.actions = []
        await status_msg.update()

    await flush_webhook_notifications()


def _extract_search_query(user_text: str) -> str | None:
    """Extract a movie search query from user text if the message looks like a movie lookup/request."""
    lower = user_text.lower().strip().rstrip(".!?")
    if not lower or lower in CONVERSATIONAL_REPLIES:
        return None
    if any(
        k in lower
        for k in (
            "queue",
            "status",
            "vpn",
            "progress",
            "eta",
            "help",
            "verify",
            "plex folder",
            "in plex",
            "on disk",
            "exist",
        )
    ):
        return None
    cleaned = re.sub(
        r"^(please\s+)?(can\s+you\s+)?(search\s+for|search|find|lookup|look\s+up|get\s+me|download|add|watch)\s+",
        "",
        user_text.strip(),
        flags=re.IGNORECASE,
    ).strip()
    if cleaned.lower().rstrip(".!?") in CONVERSATIONAL_REPLIES:
        return None
    return cleaned or user_text.strip()


@cl.on_message
async def on_message(message: cl.Message) -> None:
    """Process incoming chat messages, showing immediate Radarr search results before the LLM finishes."""
    _ensure_watcher_running()
    await flush_webhook_notifications()

    agent: CineBotAgent = cl.user_session.get("agent") or CineBotAgent()
    user_text = message.content.strip()

    thinking_msg = cl.Message(content="⏳ *CineBot is checking Radarr & VPN status...*")
    await thinking_msg.send()

    vpn_status = await asyncio.to_thread(verify_windscribe_binding)
    badge = format_vpn_badge(vpn_status)

    elements: list[Any] = []
    actions: list[cl.Action] = []
    quick_preview_lines: list[str] = []

    query_term = _extract_search_query(user_text)
    if query_term:
        try:
            movies = await asyncio.to_thread(lookup_movie, query_term)
            if movies:
                quick_preview_lines.append(
                    f"🎬 **Found {len(movies)} matches in Radarr for '{query_term}'** *(top 3 shown below)*:"
                )
            for movie in movies[:3]:
                title = movie.get("title", "Unknown")
                year = movie.get("year", "N/A")
                tmdb_id = movie.get("tmdbId")
                if movie.get("existsInPlexFolder"):
                    files = movie.get("plexFiles") or []
                    size_hint = f" — {files[0]['size_str']}" if files else ""
                    in_lib = f" *(✅ In Plex Folder{size_hint})*"
                elif movie.get("inLibrary"):
                    in_lib = " *(⚠️ In Radarr — Missing from Plex Folder)*"
                else:
                    in_lib = ""
                poster_url = movie.get("remotePoster")
                quick_preview_lines.append(
                    f"- **{title} ({year})** — TMDB ID: `{tmdb_id}`{in_lib}"
                )
                if poster_url:
                    elements.append(
                        cl.Image(
                            name=f"{title} ({year})",
                            url=poster_url,
                            display="inline",
                        )
                    )
                if tmdb_id:
                    dl_label = (
                        f"🔄 Re-download {title} ({year})"
                        if movie.get("inLibrary") and not movie.get("existsInPlexFolder")
                        else f"⬇️ Download {title} ({year})"
                    )
                    actions.append(
                        cl.Action(
                            name="download_movie",
                            payload={"tmdbId": int(tmdb_id), "title": title},
                            label=dl_label,
                        )
                    )
                actions.append(
                    cl.Action(
                        name="verify_plex_movie",
                        payload={"title": title, "year": year, "tmdbId": tmdb_id},
                        label=f"📁 Verify {title} in Plex",
                    )
                )

            if quick_preview_lines:
                preview_md = "\n".join(quick_preview_lines)
                thinking_msg.content = (
                    f"{badge}\n\n{preview_md}\n\n⏳ *Generating AI summary...*"
                )
                thinking_msg.elements = elements
                thinking_msg.actions = actions
                await thinking_msg.update()
        except Exception as exc:
            logger.debug("Poster preview lookup skipped: %s", exc)

    try:
        reply_text = await asyncio.to_thread(agent.chat, user_text)
    except Exception as exc:
        logger.exception("Chat error")
        reply_text = f"⚠️ Error communicating with agent: `{exc}`"

    has_queue_button = False
    if "download" in reply_text.lower() or user_text.lower().strip() in CONVERSATIONAL_REPLIES:
        actions.append(
            cl.Action(
                name="check_queue",
                payload={},
                label="🔄 Refresh Download Status",
            )
        )
        has_queue_button = True

    thinking_msg.content = f"{badge}\n\n{reply_text}"
    thinking_msg.elements = elements
    thinking_msg.actions = actions
    await thinking_msg.update()

    if has_queue_button:
        cl.user_session.set("queue_header_prefix", reply_text)
        cl.user_session.set("queue_status_msg", thinking_msg)

    await flush_webhook_notifications()
