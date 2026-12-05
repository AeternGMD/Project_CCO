import asyncio
import importlib.util
import sys
import types
import unittest
from collections import defaultdict
from unittest.mock import AsyncMock, MagicMock, patch

if 'aiomysql' not in sys.modules and importlib.util.find_spec('aiomysql') is None:
    sys.modules['aiomysql'] = types.ModuleType('aiomysql')

from handlers import admin
from services import demonlist_api as api
from utils.sync_progress import progress_bar, record_sync_text


class RecordSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_paged_sync_backfills_links_and_reports_unchanged_records(self):
        player = dict(id=1, nickname='Fenya', api_sync=True, demonlist_id='7369')
        urls = [
            'https://www.youtube.com/watch?v=2cbTmRwfs0I?si=5SlgCS-Bw1sY1dzs',
            'https://www.youtube.com/watch?v=t6BBOIausH8?si=WwPvyT-Y2VyKtlSA',
            'https://youtu.be/5-wbdFlLle4?si=OpuISfUkXdXK0El3',
        ]
        records = [dict(level={'id': i}, percent=100, status='accepted', video_url=url)
                   for i, url in enumerate(urls, 1)]
        local = [dict(id=i, level_id=i, progress_start=0, progress_end=100,
                      status='Verified', video_url=None) for i in (1, 2, 3)]
        progress = AsyncMock()
        with (
            patch.object(api, 'get_player_by_id', AsyncMock(return_value=player)),
            patch.object(api, 'PAGE_SIZE', 2),
            patch.object(api, '_request_collection', AsyncMock(side_effect=[records[:2], records[2:]])) as fetch,
            patch.object(api, 'get_player_records', AsyncMock(return_value=local)),
            patch.object(api, 'update_record_status', AsyncMock()) as update,
            patch.object(api, 'add_record', AsyncMock()) as add,
        ):
            self.assertTrue(await api.sync_player_records(1, progress_callback=progress))
        self.assertEqual([0, 2], [c.args[3]['offset'] for c in fetch.await_args_list])
        self.assertEqual(3, update.await_count)
        add.assert_not_awaited()
        self.assertEqual('https://www.youtube.com/watch?v=5-wbdFlLle4', update.await_args.args[2])
        self.assertEqual(('records', 3, 3), progress.await_args.args)
        self.assertIn(('download', 2, None), [c.args for c in progress.await_args_list])

    async def test_partial_progress_does_not_block_completion_and_broken_reporter_does_not_abort(self):
        player = dict(id=1, nickname='Player', api_sync=True, demonlist_id='1')
        row = dict(level={'id': 2}, percent=100, status='accepted', video_url='https://youtu.be/5-wbdFlLle4')
        local = [dict(id=1, level_id=2, progress_start=0, progress_end=75, status='Manual')]
        with (
            patch.object(api, 'get_player_by_id', AsyncMock(return_value=player)),
            patch.object(api, '_request_collection', AsyncMock(return_value=[row])),
            patch.object(api, 'get_player_records', AsyncMock(return_value=local)),
            patch.object(api, 'update_record_status', AsyncMock()) as update,
            patch.object(api, 'add_record', AsyncMock()) as add,
            self.assertLogs(api.logger, level='WARNING'),
        ):
            self.assertTrue(await api.sync_player_records(1, progress_callback=AsyncMock(side_effect=RuntimeError('Telegram offline'))))
        update.assert_not_awaited()
        add.assert_awaited_once_with(1, 2, 0, 100, 'Verified', video_url='https://www.youtube.com/watch?v=5-wbdFlLle4')

    async def test_manual_sync_filters_players_counts_failures_and_throttles_edits(self):
        msg = types.SimpleNamespace(edit_text=AsyncMock())
        message = types.SimpleNamespace(answer=AsyncMock(return_value=msg))
        players = [dict(id=i, nickname=f'Player{i}', api_sync=True, demonlist_id=str(i)) for i in (1, 2)]
        players += [dict(id=3, nickname='Disabled', api_sync=False, demonlist_id='3'),
                    dict(id=4, nickname='No ID', api_sync=True, demonlist_id='-')]

        async def sync(profiles, progress_callback):
            for i in range(101):
                await progress_callback(1, 'Player2', 'records', i, 100)
            return 2, 1

        with (
            patch.object(admin, 'fetch_levels', AsyncMock(return_value=1800)),
            patch('database.models.get_all_players', AsyncMock(return_value=players)),
            patch.object(admin, 'sync_players_records', side_effect=sync) as process,
            patch.object(admin, 'monotonic', side_effect=[0, 3] + [4] * 100),
        ):
            await admin.cmd_info_update(message)
        process.assert_awaited_once()
        self.assertEqual(players[:2], process.await_args.args[0])
        self.assertEqual(3, msg.edit_text.await_count)
        self.assertIn('Player2', msg.edit_text.await_args_list[-2].args[0])
        final = msg.edit_text.await_args.args[0]
        self.assertIn('2/2 · 100%', final)
        self.assertIn('Успешно: 1; с ошибкой: 1', final)

    async def test_batch_shares_http_session_caps_workers_and_continues_after_failure(self):
        players = [dict(id=i, nickname=f'Player{i}', api_sync=True, demonlist_id=str(i))
                   for i in range(1, 7)]
        four_started = asyncio.Event()
        offsets = defaultdict(list)
        session = object()
        client = MagicMock()
        client.__aenter__.return_value = session
        active = peak = 0

        async def get_player(player_id):
            return players[player_id - 1]

        async def request(handle, endpoint, key, params):
            nonlocal active, peak
            self.assertIs(session, handle)
            self.assertEqual((api.PLAYER_ENDPOINT, 'records'), (endpoint, key))
            profile = params['user_id']
            offset = params['offset']
            offsets[profile].append(offset)
            active += 1
            peak = max(peak, active)
            try:
                if active == 4:
                    four_started.set()
                await four_started.wait()
                await asyncio.sleep(0)
                if profile == '2':
                    raise api.DemonlistAPIError('profile temporarily unavailable')
                if profile == '1':
                    ids = [101, 102] if offset == 0 else [103]
                else:
                    ids = [int(profile)]
                return [dict(level={'id': level_id}, percent=100, status='accepted')
                        for level_id in ids]
            finally:
                active -= 1

        with (
            patch.object(api.aiohttp, 'ClientSession', return_value=client) as factory,
            patch.object(api, 'PAGE_SIZE', 2),
            patch.object(api, 'get_player_by_id', side_effect=get_player),
            patch.object(api, '_request_collection', side_effect=request),
            patch.object(api, 'get_player_records', AsyncMock(return_value=[])),
            patch.object(api, 'add_record', AsyncMock()) as add,
            self.assertLogs(api.logger, level='ERROR'),
        ):
            result = await asyncio.wait_for(api.sync_players_records(players), timeout=3)

        self.assertEqual((6, 1), result)
        self.assertEqual(4, peak)
        factory.assert_called_once()
        client.__aenter__.assert_awaited_once()
        client.__aexit__.assert_awaited_once()
        self.assertEqual({'1': [0, 2], **{str(i): [0] for i in range(2, 7)}}, dict(offsets))
        self.assertCountEqual(
            [(1, 101), (1, 102), (1, 103), (3, 3), (4, 4), (5, 5), (6, 6)],
            [call.args[:2] for call in add.await_args_list],
        )

    async def test_progress_edit_does_not_hold_up_sync_or_overwrite_final_summary(self):
        edit_started = asyncio.Event()
        sync_finished = asyncio.Event()
        allow_edit_to_finish = asyncio.Event()
        edits = []
        msg = types.SimpleNamespace()

        async def edit(text, **kwargs):
            if 'Player1' in text:
                edit_started.set()
                await allow_edit_to_finish.wait()
            edits.append(text)

        async def sync(players, progress_callback):
            await progress_callback(0, 'Player1', 'download', 50, None)
            await edit_started.wait()
            await progress_callback(0, 'Player2', 'download', 10, None)
            sync_finished.set()
            return 2, 0

        msg.edit_text = AsyncMock(side_effect=edit)
        message = types.SimpleNamespace(answer=AsyncMock(return_value=msg))
        players = [dict(id=i, nickname=f'Player{i}', api_sync=True, demonlist_id=str(i))
                   for i in (1, 2)]
        with (
            patch.object(admin, 'fetch_levels', AsyncMock(return_value=1800)),
            patch('database.models.get_all_players', AsyncMock(return_value=players)),
            patch.object(admin, 'sync_players_records', side_effect=sync),
            patch.object(admin, 'monotonic', side_effect=[0, 3, 6]),
        ):
            task = asyncio.create_task(admin.cmd_info_update(message))
            try:
                await asyncio.wait_for(sync_finished.wait(), timeout=3)
                self.assertFalse(task.done())
            finally:
                allow_edit_to_finish.set()
                await asyncio.wait_for(task, timeout=3)
        self.assertIn('Player1', edits[-2])
        self.assertIn('Успешно: 2; с ошибкой: 0', edits[-1])
        self.assertFalse(any('Player2' in text for text in edits))

    async def test_second_manual_run_is_blocked_during_record_sync(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        msg = types.SimpleNamespace(edit_text=AsyncMock())
        first = types.SimpleNamespace(answer=AsyncMock(return_value=msg))
        second = types.SimpleNamespace(answer=AsyncMock())
        players = [dict(id=1, nickname='Player', api_sync=True, demonlist_id='1')]

        async def sync(profiles, progress_callback):
            entered.set()
            await release.wait()
            return 1, 0

        with (
            patch.object(admin, 'fetch_levels', AsyncMock(return_value=1800)) as levels,
            patch('database.models.get_all_players', AsyncMock(return_value=players)),
            patch.object(admin, 'sync_players_records', side_effect=sync),
        ):
            task = asyncio.create_task(admin.cmd_info_update(first))
            try:
                await asyncio.wait_for(entered.wait(), timeout=3)
                await admin.cmd_info_update(second)
                levels.assert_awaited_once()
                self.assertIn('уже выполняется', second.answer.await_args.args[0])
            finally:
                release.set()
                await asyncio.wait_for(task, timeout=3)
            await admin.cmd_info_update(first)
            self.assertEqual(2, levels.await_count)


class ProgressTextTests(unittest.TestCase):
    def test_progress_text_has_player_and_record_bars(self):
        text = record_sync_text(1800, 1, 4, 'Fenya', 'records', 20, 50)
        self.assertIn('1/4 · 25%', text)
        self.assertIn('20/50 · 40%', text)
        self.assertIn('Fenya', text)
        self.assertIn('Получено: 50', record_sync_text(1800, 0, 4, 'Fenya', 'download', 50))
        self.assertIn('0/0 · 100%', progress_bar(0, 0))
