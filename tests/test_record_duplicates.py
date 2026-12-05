import asyncio
from contextlib import asynccontextmanager
import sqlite3
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiogram.types import Message
from database import models
from handlers import admin, record_input
from services import notifications
from services.record_resolver import RecordCatalog


class RecordDatabaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE players (id INTEGER PRIMARY KEY);
            INSERT INTO players VALUES (1);
            CREATE TABLE records (
                id INTEGER PRIMARY KEY, player_id INTEGER, level_id INTEGER,
                progress_start INTEGER, progress_end INTEGER, status TEXT, video_url TEXT);
        ''')
        self.addCleanup(self.db.close)
        self.lock = asyncio.Lock()
        self.sql = []
        self.fail_insert = False
        self.cancel_insert = False
        self.rollbacks = 0

        async def execute(sql, args=None):
            self.sql.append(sql)
            if 'INSERT INTO records' in sql:
                if self.cancel_insert:
                    raise asyncio.CancelledError()
                if self.fail_insert:
                    raise RuntimeError('write failed')
            # Execute the production queries against an isolated SQL database.
            # SQLite has no FOR UPDATE; the connection lock below serializes tests.
            cursor = self.db.execute(sql.replace(' FOR UPDATE', ''), args or ())
            return types.SimpleNamespace(fetchall=AsyncMock(side_effect=lambda: [dict(r) for r in cursor.fetchall()]))

        async def begin():
            self.db.execute('BEGIN')

        async def rollback():
            self.rollbacks += 1
            self.db.rollback()

        @asynccontextmanager
        async def connection():
            async with self.lock:
                yield types.SimpleNamespace(execute=execute, begin=begin,
                                            commit=AsyncMock(side_effect=self.db.commit), rollback=rollback)

        self.patch = patch.object(models, 'get_db_connection', connection)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def rows(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM records ORDER BY id')]

    async def add(self, start=0, end=100, **kwargs):
        return await models.add_record(1, 1, start, end, 'Manual', **kwargs)

    async def test_exact_progress_and_completion_are_idempotent(self):
        for start, end in ((0, 60), (40, 100), (20, 70), (0, 100)):
            with self.subTest(start=start, end=end):
                self.db.execute('DELETE FROM records')
                self.db.commit()
                self.assertEqual(models.RecordWriteResult.ADDED, await self.add(start, end))
                before = self.rows()
                self.assertEqual(models.RecordWriteResult.ALREADY_EXISTS, await self.add(start, end))
                self.assertEqual(before, self.rows())
        self.assertTrue(any('FROM players' in sql and 'FOR UPDATE' in sql for sql in self.sql))

    async def test_improvements_replace_only_relevant_progresses_and_completion_replaces_all(self):
        await self.add(0, 60)
        await self.add(40, 100)
        await self.add(20, 70)
        self.assertEqual(models.RecordWriteResult.COVERED, await self.add(0, 50))
        self.assertEqual(models.RecordWriteResult.COVERED, await self.add(50, 100))
        self.assertEqual(models.RecordWriteResult.ADDED, await self.add(0, 80))
        self.assertEqual(models.RecordWriteResult.ADDED, await self.add(30, 100))
        self.assertEqual({(0, 80), (30, 100), (20, 70)},
                         {(r['progress_start'], r['progress_end']) for r in self.rows()})
        await self.add()
        before = self.rows()
        for start, end in ((0, 60), (40, 100), (20, 70)):
            self.assertEqual(models.RecordWriteResult.COVERED, await self.add(start, end))
        self.assertEqual(before, self.rows())
        self.assertEqual(1, len(before))

    async def test_verified_status_id_and_video_survive_manual_repeat(self):
        url = 'https://www.youtube.com/watch?v=9aFft6uyyk8'
        await models.add_record(1, 1, 0, 100, 'Verified', video_url=url)
        before = self.rows()
        self.assertEqual(models.RecordWriteResult.ALREADY_EXISTS, await self.add())
        self.assertEqual(before, self.rows())
        self.assertEqual(models.RecordWriteResult.VIDEO_UPDATED,
                         await self.add(video_url='https://youtu.be/5-wbdFlLle4'))
        after = self.rows()[0]
        self.assertEqual(before[0]['id'], after['id'])
        self.assertEqual('Verified', after['status'])
        self.assertEqual('https://www.youtube.com/watch?v=5-wbdFlLle4', after['video_url'])

    async def test_api_verification_upgrades_existing_manual_record(self):
        await self.add()
        await models.add_record(1, 1, 0, 100, 'Verified')
        self.assertEqual('Verified', self.rows()[0]['status'])

    async def test_failed_or_cancelled_insert_rolls_back_deleted_progress(self):
        await self.add(0, 60)
        before = self.rows()
        self.fail_insert = True
        with self.assertRaises(RuntimeError):
            await self.add()
        self.fail_insert = False
        self.cancel_insert = True
        with self.assertRaises(asyncio.CancelledError):
            await self.add()
        self.assertEqual(before, self.rows())
        self.assertEqual(2, self.rollbacks)

    async def test_two_simultaneous_writes_create_one_record(self):
        results = await asyncio.gather(self.add(), self.add())
        self.assertCountEqual([models.RecordWriteResult.ADDED, models.RecordWriteResult.ALREADY_EXISTS], results)
        self.assertEqual(1, len(self.rows()))


class RecordResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_responses_and_notifications_follow_write_result(self):
        message = types.SimpleNamespace(answer=AsyncMock(), bot=Mock())
        for start, end in ((0, 60), (20, 70), (40, 100), (0, 100)):
            for result in models.RecordWriteResult:
                with (
                    self.subTest(start=start, end=end, result=result),
                    patch.object(admin, 'get_player_by_id', AsyncMock(return_value=dict(id=1, nickname='Player', platform='pc'))),
                    patch.object(admin, 'get_level_by_id', AsyncMock(return_value=dict(level_id=1, level_name='Level', position=1))),
                    patch.object(admin, 'get_leaderboard', AsyncMock(return_value=[])),
                    patch('services.calculator.calculate_progress_eligibility', AsyncMock(return_value=True)),
                    patch.object(admin, 'add_record', AsyncMock(return_value=result)),
                    patch.object(admin, 'send_record_notification', AsyncMock()) as notify,
                ):
                    await admin.process_record_action(message, 'add', 1, 1, start, end)
                    text = message.answer.await_args.args[0]
                    self.assertEqual(result == models.RecordWriteResult.ADDED, '— записано.' in text)
                    if result != models.RecordWriteResult.ADDED:
                        notify.assert_not_awaited()
                    if result == models.RecordWriteResult.VIDEO_UPDATED:
                        self.assertIn('ссылка на видео обновлена', text)

    async def test_mixed_batch_continues_after_duplicate(self):
        message = Mock(spec=Message)
        message.text = '/r Player: Old Level, New Level'
        message.from_user = types.SimpleNamespace(id=1)
        message.chat = types.SimpleNamespace(id=1)
        message.bot = Mock()
        message.answer = AsyncMock()
        player = dict(id=1, nickname='Player', platform='pc')
        levels = [dict(level_id=i, level_name=name, creator='Author', position=i)
                  for i, name in enumerate(('Old Level', 'New Level'), 1)]
        with (
            patch.object(record_input, 'get_record_catalog', AsyncMock(return_value=RecordCatalog([player], levels))),
            patch.object(admin, 'get_player_by_id', AsyncMock(return_value=player)),
            patch.object(admin, 'get_level_by_id', AsyncMock(side_effect=levels)),
            patch.object(admin, 'get_leaderboard', AsyncMock(return_value=[])),
            patch('services.calculator.calculate_progress_eligibility', AsyncMock(return_value=True)),
            patch.object(admin, 'add_record', AsyncMock(side_effect=[models.RecordWriteResult.ALREADY_EXISTS, models.RecordWriteResult.ADDED])) as write,
            patch.object(admin, 'send_record_notification', AsyncMock()) as notify,
        ):
            await admin.cmd_record(message)
        self.assertEqual(2, write.await_count)
        self.assertIn('уже зачтено', message.answer.await_args_list[0].args[0])
        self.assertIn('— записано.', message.answer.await_args_list[1].args[0])
        notify.assert_awaited_once()


class NeighborTests(unittest.IsolatedAsyncioTestCase):
    async def test_swapped_neighbors_and_boundaries(self):
        leaderboard = [dict(rank=i, player=dict(nickname=name))
                       for i, name in enumerate(('First', 'Player', 'Third'), 1)]
        for nickname, expected, absent in (
            ('Player', ('Выше: Third', 'Ниже: First'), ()),
            ('First', ('Выше: Player',), ('Ниже:',)),
            ('Third', ('Ниже: Player',), ('Выше:',)),
        ):
            bot = types.SimpleNamespace(send_message=AsyncMock())
            with patch('database.models.get_setting', AsyncMock(return_value='true')):
                await notifications.send_record_notification(bot, nickname, 'pc', 'Level', 1, [], leaderboard)
            text = bot.send_message.await_args.args[1]
            for part in expected:
                self.assertIn(part, text)
            for part in absent:
                self.assertNotIn(part, text)


if __name__ == '__main__':
    unittest.main()
