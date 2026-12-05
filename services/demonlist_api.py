import asyncio
import logging
from contextlib import nullcontext
from time import perf_counter
from typing import Any, Dict, List

import aiohttp
from utils.record_links import youtube_url

from database.models import (
    add_record,
    get_player_by_id,
    get_player_records,
    update_record_status,
    upsert_levels,
)

logger = logging.getLogger(__name__)

API_BASE_URL = "https://api.demonlist.org"
LEVELS_ENDPOINT = f"{API_BASE_URL}/level/classic/list"
PLAYER_ENDPOINT = f"{API_BASE_URL}/user/record/list"

# The API's unpaginated response currently stalls after roughly 24 KB. Small
# pages avoid that broken chunked response and put a bound on each request.
PAGE_SIZE = 50
PAGE_WINDOW = 20
RECORD_SYNC_CONCURRENCY = 4
MAX_LEVELS = 5_000
REQUEST_ATTEMPTS = 3
UPDATE_TIMEOUT = 120
_update_lock = asyncio.Lock()
REQUEST_TIMEOUT = aiohttp.ClientTimeout(
    total=12,
    connect=5,
    sock_connect=5,
    sock_read=7,
)


class DemonlistAPIError(RuntimeError):
    """Raised when Demonlist data cannot be downloaded or validated."""


class LevelUpdateBusy(DemonlistAPIError):
    """Another manual or scheduled level update is already running."""


def _get_collection(payload: Any, key: str) -> List[Dict[str, Any]]:
    if not isinstance(payload, dict):
        raise DemonlistAPIError("API returned a non-object response")

    data = payload.get("data")
    collection = data.get(key) if isinstance(data, dict) else None
    if not isinstance(collection, list):
        raise DemonlistAPIError(f"API response does not contain data.{key}")
    return collection


async def _request_collection(session, endpoint: str, key: str, params: dict):
    for attempt in range(1, REQUEST_ATTEMPTS + 1):
        try:
            async with session.get(endpoint, params=params) as response:
                response.raise_for_status()
                return _get_collection(await response.json(), key)
        except DemonlistAPIError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            if attempt == REQUEST_ATTEMPTS:
                offset = params.get("offset", 0)
                raise DemonlistAPIError(
                    f"request for {key} at offset {offset} failed after "
                    f"{REQUEST_ATTEMPTS} attempts: {exc}"
                ) from exc
            await asyncio.sleep(0.5 * attempt)


async def _fetch_all_levels(session) -> List[Dict[str, Any]]:
    levels: List[Dict[str, Any]] = []
    seen_ids = set()

    window_size = PAGE_SIZE * PAGE_WINDOW
    for base_offset in range(0, MAX_LEVELS, window_size):
        tasks = [asyncio.create_task(
            _request_collection(
                session,
                LEVELS_ENDPOINT,
                "levels",
                {"limit": PAGE_SIZE, "offset": offset},
            ))
            for offset in range(base_offset, base_offset + window_size, PAGE_SIZE)
        ]
        try:
            pages = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        reached_end = False
        for page in pages:
            for level in page:
                level_id = level.get("id") if isinstance(level, dict) else None
                if level_id is None or level_id in seen_ids:
                    raise DemonlistAPIError('Invalid or repeated level ID in paginated response')
                seen_ids.add(level_id)
                levels.append(level)

            if len(page) < PAGE_SIZE:
                reached_end = True
                break

        if reached_end:
            break
    else:
        raise DemonlistAPIError(
            f"level list exceeded the safety limit of {MAX_LEVELS} entries"
        )

    if not levels:
        raise DemonlistAPIError("API returned an empty level list")
    return levels


def _normalize_level(level: Dict[str, Any]):
    level_id = level.get("id")
    level_name = level.get("name")
    position = level.get("placement")
    if level_id is None or not level_name or position is None:
        return None

    creator_obj = (
        level.get("holder")
        or level.get("publisher")
        or level.get("creator")
        or level.get("verifier")
    )
    creator = "Unknown"
    if isinstance(creator_obj, dict):
        creator = creator_obj.get("username") or creator_obj.get("name") or "Unknown"
    elif isinstance(creator_obj, str):
        creator = creator_obj

    ingame_id = level.get("ingame_id")
    if ingame_id is not None:
        ingame_id = int(ingame_id)

    return (
        int(level_id),
        str(level_name),
        int(position),
        creator,
        ingame_id,
    )


async def fetch_levels(progress_callback=None) -> int:
    """One bounded level refresh at a time, shared by manual and hourly runs."""
    if _update_lock.locked():
        raise LevelUpdateBusy('Level update already running')
    async with _update_lock:
        try:
            return await asyncio.wait_for(_update_levels(progress_callback), UPDATE_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise DemonlistAPIError('Level update exceeded the 120-second time limit') from exc


async def _update_levels(progress_callback=None) -> int:
    try:
        async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
            raw_levels = await _fetch_all_levels(session)

        levels = []
        for level in raw_levels:
            normalized = _normalize_level(level)
            if normalized is None:
                raise DemonlistAPIError('API returned a level without required fields')
            levels.append(normalized)

        if not levels:
            raise DemonlistAPIError("API returned no valid levels")

        if progress_callback:
            await progress_callback(0, len(levels))
        await upsert_levels(levels)
        if progress_callback:
            await progress_callback(len(levels), len(levels))

        logger.info("Successfully updated %s levels in cache.", len(levels))
        return len(levels)
    except DemonlistAPIError:
        logger.exception("Failed to fetch levels from Demonlist API")
        raise
    except Exception as exc:
        logger.exception("Failed to update the level cache")
        raise DemonlistAPIError(f"database update failed: {exc}") from exc


async def fetch_pending_records(demonlist_id: str) -> List[Dict[str, Any]]:
    pending = {}
    offset = 0
    previous_page = None
    async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
        while True:
            page = await _request_collection(
                session, PLAYER_ENDPOINT, "records",
                {"user_id": demonlist_id, "limit": PAGE_SIZE, "offset": offset},
            )
            if any(not isinstance(record, dict) for record in page):
                raise DemonlistAPIError("Invalid record in player response")
            if page == previous_page:
                raise DemonlistAPIError("Repeated player records page")
            for record in page:
                record_id = record.get("id")
                if record.get("status") == "waiting":
                    if not isinstance(record_id, int):
                        raise DemonlistAPIError("Missing or invalid waiting record ID")
                    pending[record_id] = record
                elif isinstance(record_id, int):
                    pending.pop(record_id, None)
            if len(page) < PAGE_SIZE:
                return list(pending.values())
            previous_page = page
            offset += PAGE_SIZE


async def sync_players_records(players: List[Dict[str, Any]], progress_callback=None) -> tuple[int, int]:
    """Return counts of completed and failed profiles after bounded synchronization."""
    completed = failed = 0
    if not players:
        return completed, failed

    pending = iter(players)
    async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
        async def worker():
            nonlocal completed, failed
            for player in pending:
                async def report(stage, current, total):
                    await progress_callback(completed, player['nickname'], stage, current, total)

                success = await sync_player_records(
                    player['id'], progress_callback=report if progress_callback else None,
                    session=session,
                )
                completed += 1
                if not success:
                    failed += 1

        async with asyncio.TaskGroup() as tasks:
            for _ in range(min(RECORD_SYNC_CONCURRENCY, len(players))):
                tasks.create_task(worker())
    return completed, failed


async def sync_player_records(player_id: int, progress_callback=None, *, session=None) -> bool:
    """Synchronize accepted 100% records for one configured player."""
    async def report(stage, current, total=None):
        if progress_callback:
            try:
                await progress_callback(stage, current, total)
            except Exception:
                logger.warning('Could not report record sync progress', exc_info=True)

    try:
        player = await get_player_by_id(player_id)
        if not player or not player["api_sync"] or not player.get("demonlist_id") or player["demonlist_id"] == "-":
            return True

        download_start = perf_counter()
        session_context = aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) if session is None else nullcontext(session)
        async with session_context as session:
            offset = 0
            verified_videos = {}
            received = 0
            await report('download', received)

            while True:
                api_records = await _request_collection(
                    session,
                    PLAYER_ENDPOINT,
                    "records",
                    {
                        "user_id": player["demonlist_id"],
                        "limit": PAGE_SIZE,
                        "offset": offset,
                    },
                )
                if not api_records:
                    break
                received += len(api_records)

                for record in api_records:
                    progress = record.get("percent", 100)
                    status = record.get("status", "accepted")
                    if progress == 100 and status == "accepted":
                        level_info = record.get("level", {})
                        if "id" in level_info:
                            level_id = int(level_info['id'])
                            video = youtube_url(record.get('video_url'))
                            verified_videos[level_id] = video or verified_videos.get(level_id)

                await report('download', received)

                if len(api_records) < PAGE_SIZE:
                    break
                offset += PAGE_SIZE

        reconcile_start = perf_counter()
        local_records = await get_player_records(player_id)
        local_completions = {}
        for record in local_records:
            if record['progress_start'] == 0 and record['progress_end'] == 100:
                local_completions.setdefault(record['level_id'], []).append(record)

        total = len(verified_videos)
        await report('records', 0, total)
        for current, (level_id, video) in enumerate(verified_videos.items(), 1):
            existing = local_completions.get(level_id, [])
            if existing:
                for record in existing:
                    if record['status'] != 'Verified' or (video and video != youtube_url(record.get('video_url'))):
                        await update_record_status(record['id'], 'Verified', video)
            else:
                # A partial progress record must not block the accepted completion.
                await add_record(player_id, level_id, 0, 100, 'Verified', video_url=video)
            await report('records', current, total)
        logger.info(
            'Synced player %s: %s completions, %s with YouTube links, download %.2fs, reconcile %.2fs',
            player['nickname'], total, sum(bool(video) for video in verified_videos.values()),
            reconcile_start - download_start, perf_counter() - reconcile_start,
        )
        return True
    except Exception:
        logger.exception("Error syncing records for player ID %s", player_id)
        return False
