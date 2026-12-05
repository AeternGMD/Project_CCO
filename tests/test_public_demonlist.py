import importlib.util
import re
import sqlite3
import sys
import types
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from aiogram.types import CallbackQuery, Message

if 'aiomysql' not in sys.modules and importlib.util.find_spec('aiomysql') is None:
    sys.modules['aiomysql'] = types.ModuleType('aiomysql')

from handlers import public

from services import demonlist_api as api


class PublicCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = lambda cursor, row: dict(zip(
            (column[0] for column in cursor.description), row
        ))
        self.db.executescript("""
            CREATE TABLE levels_cache(level_id INTEGER, level_name TEXT, position INTEGER,
                                      creator TEXT, ingame_id INTEGER);
            CREATE TABLE players(id INTEGER, nickname TEXT, tg_id INTEGER,
                                 demonlist_id TEXT, api_sync INTEGER);
            CREATE TABLE records(level_id INTEGER, player_id INTEGER,
                                 progress_start INTEGER, progress_end INTEGER);
            INSERT INTO players VALUES (9, 'Mr Spaced', 730, '880', 0),
                                       (8, 'Unlinked', NULL, '-', 1);
        """)

        async def execute(sql, args=()):
            cursor = self.db.execute(sql, args)
            return SimpleNamespace(fetchall=AsyncMock(side_effect=cursor.fetchall),
                                   fetchone=AsyncMock(side_effect=cursor.fetchone))

        @asynccontextmanager
        async def connect():
            yield SimpleNamespace(execute=execute)

        for module in ('database.models', 'database.connection'):
            self.enterContext(patch(module + '.get_db_connection', connect))
        self.bot = Mock()

    async def command(self, text, **context):
        message = Mock(spec=Message)
        message.text = text
        message.answer = AsyncMock()
        message.from_user = SimpleNamespace(id=730)
        await public.router.message.trigger(message, bot=self.bot, **context)
        return message

    def add_level(self, level_id, name, position, creator='Author'):
        self.db.execute('INSERT INTO levels_cache VALUES (?, ?, ?, ?, NULL)',
                        (level_id, name, position, creator))

    async def click(self, data, message, **context):
        query = Mock(spec=CallbackQuery)
        query.data = data
        query.message = message
        query.from_user = message.from_user
        query.answer = AsyncMock()
        message.edit_text = AsyncMock()
        message.edit_reply_markup = AsyncMock()
        await public.router.callback_query.trigger(query, bot=self.bot, **context)
        return query

    @staticmethod
    def texts(method):
        return [c.args[0] if c.args else c.kwargs['text'] for c in method.await_args_list]


class LevelTests(PublicCommandTests):
    async def test_position_is_supported_by_lp_and_not_by_lvl(self):
        self.add_level(600, 'By position', 42)
        self.add_level(42, 'By internal ID', 777)
        for alias in ('lvl', 'level'):
            with self.subTest(alias=alias):
                m = await self.command('/' + alias + ' 42')
                self.assertIn('/lp', self.texts(m.answer)[0])
                self.assertNotIn('By position', self.texts(m.answer)[0])
        m = await self.command('/lp 42')
        self.assertIn('By position', self.texts(m.answer)[0])

    async def test_exact_names_and_unique_match(self):
        for level_id, name, pos in [(5, 'Theory of Everything 2', 17), (8, '0', 9),
                                    (4, '007', 7), (3, '908', 8)]:
            self.add_level(level_id, name, pos)
            with self.subTest(name=name):
                m = await self.command('/lvl ' + name)
                self.assertIn(f'{name} [Author]', self.texts(m.answer)[0])
                self.assertIsNone(m.answer.await_args.kwargs.get('reply_markup'))

    async def test_numeric_name_takes_precedence_over_position(self):
        self.add_level(8, 'Positional', 7)
        self.add_level(9, '007', 90)
        m = await self.command('/lvl   007   ')
        self.assertIn('007 [Author]', self.texts(m.answer)[0])

    async def test_conflict_buttons_select_stable_ids(self):
        self.add_level(101, '42', 81, 'Alpha')
        self.add_level(102, '42', 91, 'Beta')
        self.add_level(109, 'Placed', 42, 'Gamma')
        m = await self.command('/lvl 42')
        keyboard = m.answer.await_args.kwargs['reply_markup'].inline_keyboard
        buttons = [b for row in keyboard for b in row]
        self.assertEqual(2, len(buttons))
        by_id = {public.LvlCallback.unpack(b.callback_data).level_id: b for b in buttons}
        self.assertEqual({101, 102}, set(by_id))
        self.db.execute('UPDATE levels_cache SET position = position + 1')
        for level_id, name, pos, author in [(101, '42', 81, 'Alpha'),
                                            (102, '42', 91, 'Beta')]:
            button = by_id[level_id]
            for field in (name, str(pos), author):
                self.assertIn(field, button.text)
            await self.click(button.callback_data, m)
            self.assertIn(f'{name} [{author}]', self.texts(m.edit_text)[0])

    async def test_stale_button_explains_how_to_repeat_search(self):
        m = Mock(spec=Message)
        m.from_user = SimpleNamespace(id=730)
        m.answer = AsyncMock()
        q = await self.click(public.LvlCallback(level_id=101).pack(), m)
        replies = self.texts(m.edit_text) + self.texts(m.answer)
        replies += [c.args[0] if c.args else c.kwargs.get('text', '') for c in q.answer.await_args_list]
        self.assertRegex(' '.join(replies).lower(), r'повтор|заново|/lvl|снова')

    async def test_missing_level_and_range_regression(self):
        self.add_level(600, 'Range member', 3)
        m = await self.command('/lvl 600')
        self.assertIn('не найден', self.texts(m.answer)[0].lower())
        m = await self.command('/lp 2-4')
        self.assertIn('Range member', self.texts(m.answer)[0])

    async def test_usage_points_to_lp_for_position(self):
        m = await self.command('/lvl')
        text = self.texts(m.answer)[0]
        self.assertRegex(text, r'/l(?:p|vlp)\s+\d+\b')
        self.assertRegex(text, r'/l(?:vl|evel)\s+[^\W\d_]')


def record(index, status, percent=100, name='Listed level'):
    return dict(id=index, status=status, percent=percent,
                level=dict(id=55, name=name, placement=317),
                video_url=f'https://youtu.be/{index:011d}')


class PendingTests(PublicCommandTests):
    def setUp(self):
        super().setUp()
        # The public view must work with a read-only database and api_sync disabled.
        self.db.execute('PRAGMA query_only=ON')
        self.records = []
        self.broken_offset = None
        self.requests = []
        self.enterContext(patch.object(api, 'PAGE_SIZE', 3))
        session = MagicMock()
        session.get.side_effect = self.get_page
        self.enterContext(patch.object(api.aiohttp, 'ClientSession')).return_value.__aenter__.return_value = session

    def get_page(self, url, params):
        self.assertEqual(api.PLAYER_ENDPOINT, url)
        self.assertEqual('880', str(params['user_id']))
        start, size = params['offset'], params['limit']
        self.assertGreater(size, 0)
        self.requests.append(start)
        entries = self.records[start:start + size]
        payload = {'data': {'records': entries, 'total_count': len(self.records)}}
        if start == self.broken_offset:
            payload = {'message': 'invalid response'}
        response = MagicMock()
        response.__aenter__.return_value = SimpleNamespace(
            json=AsyncMock(return_value=payload), raise_for_status=Mock(),
        )
        return response

    async def test_second_page_and_distinct_requests_on_same_level(self):
        self.records = [record(1, 'accepted', name='Approved'), record(2, 'rejected', name='Denied'),
                        record(3, None, name='Unknown'), record(4, 'waiting', 71), record(5, 'waiting')]
        del self.records[2]['status']
        m = await self.command('/pending Mr Spaced')
        self.assertEqual([0, 3], self.requests)
        text = '\n'.join(self.texts(m.answer))
        for value in ('Mr Spaced', 'Listed level', '317', '71%', '100%'):
            self.assertIn(value, text)
        self.assertRegex(text, r'(?<!\d)2(?!\d)')
        for hidden in ('Approved', 'Denied', 'Unknown'):
            self.assertNotIn(hidden, text)
        links = text + ' '.join(e.url or '' for c in m.answer.await_args_list
                                for e in c.kwargs.get('entities') or [])
        for row in self.records[3:]:
            self.assertIn(row['video_url'], links)

    async def test_linked_self_and_empty_visible_results(self):
        for cmd in ('/pending', '/pending me'):
            with self.subTest(cmd=cmd):
                self.requests.clear()
                m = await self.command(cmd)
                self.assertEqual([0], self.requests)
                text = ' '.join(self.texts(m.answer)).lower()
                self.assertIn('mr spaced', text)
                self.assertRegex(text, r'доступн|видим')
                self.assertRegex(text, r'нет|не найден|\b0\b')

    async def test_pd_matches_pending_for_nick_and_own_profile(self):
        self.records = [record(1, 'waiting', 71)]
        for args in (' Mr Spaced', ' me', ''):
            with self.subTest(args=args):
                full = await self.command('/pending' + args)
                short = await self.command('/pd' + args)
                self.assertEqual(self.texts(full.answer), self.texts(short.answer))
                self.assertIn('71%', self.texts(short.answer)[0])

    async def test_profile_errors_are_distinguishable(self):
        for cmd, pattern in [('/pending Missing', r'игрок|ник'),
                             ('/pending Unlinked', r'demonlist|демонлист')]:
            with self.subTest(cmd=cmd):
                m = await self.command(cmd)
                self.assertRegex(self.texts(m.answer)[0].lower(), pattern)
        m = Mock(spec=Message)
        m.text, m.from_user, m.answer = '/pending me', SimpleNamespace(id=999), AsyncMock()
        await public.router.message.trigger(m, bot=self.bot)
        self.assertRegex(self.texts(m.answer)[0].lower(), r'привяз|связан')
        self.assertEqual([], self.requests)

    async def test_broken_second_page_does_not_report_success(self):
        self.records = [record(i, 'waiting') for i in range(4)]
        self.broken_offset = 3
        m = await self.command('/pending Mr Spaced')
        self.assertIn(3, self.requests)
        text = ' '.join(self.texts(m.answer)).lower()
        self.assertRegex(text, r'ошиб|не удалось|недоступ|сбой')
        self.assertNotIn('listed level', text)

    async def test_long_list_reachable_in_telegram_sized_messages(self):
        self.records = [record(i, 'waiting', name=f'Level_{i:03d}_' + '😀' * 40) for i in range(90)]
        m = await self.command('/pending Mr Spaced')
        seen_buttons = set()
        replies = list(m.answer.await_args_list)
        seen_names = set()
        while replies:
            reply = replies.pop(0)
            text = reply.args[0] if reply.args else reply.kwargs['text']
            self.assertLessEqual(len(text.encode('utf-16-le')) // 2, 4096)
            seen_names.update(re.findall(r'Level_\d{3}_', text))
            markup = reply.kwargs.get('reply_markup')
            if markup and len(seen_names) < len(self.records):
                for row in markup.inline_keyboard:
                    for b in row:
                        if b.callback_data and b.callback_data not in seen_buttons:
                            seen_buttons.add(b.callback_data)
                            self.assertLessEqual(len(seen_buttons), 3 * len(self.records))
                            m.answer.reset_mock()
                            await self.click(b.callback_data, m)
                            replies.extend(m.edit_text.await_args_list + m.answer.await_args_list)
        self.assertEqual({f'Level_{i:03d}_' for i in range(90)}, seen_names)
