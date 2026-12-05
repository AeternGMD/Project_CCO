import importlib.util
import sys
from types import ModuleType
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiogram.types import CallbackQuery, Message

if 'aiomysql' not in sys.modules and importlib.util.find_spec('aiomysql') is None:
    sys.modules['aiomysql'] = ModuleType('aiomysql')

from handlers import public
from services import calculator


class LeaderboardRankTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.players = self.enterContext(patch.object(calculator, 'get_all_players', AsyncMock()))
        self.scores = self.enterContext(patch.object(calculator, 'get_all_player_scores', AsyncMock()))
        self.enterContext(patch.object(calculator, '_leaderboard_cache', None))
        self.enterContext(patch.object(calculator, 'is_leaderboard_dirty', return_value=False))
        self.enterContext(patch.object(calculator, 'clear_leaderboard_dirty'))
        self.enterContext(patch('database.models.get_ambiguous_level_names', AsyncMock(return_value=set())))
        self.enterContext(patch('database.models.get_players_records', AsyncMock(return_value={})))
        self.bot = Mock()

    def set_leaderboard(self, count, *, mobile=(), city=(), tied_scores=None):
        self.players.return_value = [
            dict(id=i, nickname=f'Игрок {i}', platform='mob' if i in mobile else 'pc',
                 location='Москва' if i in city else 'Казань')
            for i in range(1, count + 1)
        ]
        self.scores.return_value = {i: i for i in range(1, count + 1)}
        if tied_scores is not None:
            self.scores.return_value.update(tied_scores)

    async def command(self, text):
        message = Mock(spec=Message)
        message.text = text
        message.answer = AsyncMock()
        message.edit_text = AsyncMock()
        await public.router.message.trigger(message, bot=self.bot)
        message.answer.assert_awaited_once()
        return message

    async def click(self, message, response):
        keyboard = response.await_args.kwargs['reply_markup'].inline_keyboard
        query = Mock(spec=CallbackQuery)
        query.data = keyboard[0][0].callback_data
        query.message = message
        query.answer = AsyncMock()
        await public.router.callback_query.trigger(query, bot=self.bot)
        query.answer.assert_awaited_once_with()

    @staticmethod
    def rows(response):
        return [line for line in response.await_args.args[0].splitlines() if line[:1].isdigit()]

    async def test_filtered_places_for_both_aliases(self):
        self.set_leaderboard(12, mobile=(1, 5, 12), city=(2, 5, 12))
        for commands, expected in (
            (('/tl Москва', '/top_location Москва'), [
                '1 (2). Игрок 2 | Москва | Ср. балл: 2.00',
                '2 (5). Игрок 5 | Москва | Ср. балл: 5.00',
                '3 (12). Игрок 12 | Москва | Ср. балл: 12.00',
            ]),
            (('/tm', '/top_mobile'), [
                '1 (1). Игрок 1 | Казань | Ср. балл: 1.00',
                '2 (5). Игрок 5 | Москва | Ср. балл: 5.00',
                '3 (12). Игрок 12 | Москва | Ср. балл: 12.00',
            ]),
        ):
            for command in commands:
                with self.subTest(command=command):
                    message = await self.command(command)
                    self.assertEqual(expected, self.rows(message.answer))

    async def test_equal_scores_keep_ordinal_places_and_general_top_has_one_place(self):
        self.set_leaderboard(3, mobile=(2, 3), tied_scores={2: 1, 3: 1})
        filtered = await self.command('/tm')
        self.assertEqual([
            '1 (2). Игрок 2 | Казань | Ср. балл: 1.00',
            '2 (3). Игрок 3 | Казань | Ср. балл: 1.00',
        ], self.rows(filtered.answer))
        for command in ('/top', '/t'):
            with self.subTest(command=command):
                general = await self.command(command)
                self.assertEqual([
                    '1. Игрок 1 | Казань | Ср. балл: 1.00',
                    '2. Игрок 2 | Казань | Ср. балл: 1.00',
                    '3. Игрок 3 | Казань | Ср. балл: 1.00',
                ], self.rows(general.answer))

    async def test_filtered_pagination_keeps_places_forward_and_back(self):
        selected = range(2, 33, 2)
        self.set_leaderboard(32, mobile=selected, city=selected)
        for command in ('/tm', '/tl Москва'):
            with self.subTest(command=command):
                message = await self.command(command)
                first_page = self.rows(message.answer)
                self.assertEqual(15, len(first_page))
                self.assertEqual('1 (2). Игрок 2 | Москва | Ср. балл: 2.00', first_page[0])
                self.assertEqual('15 (30). Игрок 30 | Москва | Ср. балл: 30.00', first_page[-1])

                await self.click(message, message.answer)
                self.assertEqual(['16 (32). Игрок 32 | Москва | Ср. балл: 32.00'],
                                 self.rows(message.edit_text))

                await self.click(message, message.edit_text)
                self.assertEqual(first_page, self.rows(message.edit_text))

    async def test_empty_filters_keep_existing_message(self):
        self.set_leaderboard(1)
        for command, title in (('/tm', 'Рейтинг мобильных игроков'),
                               ('/tl Москва', 'Рейтинг по городу: Москва')):
            with self.subTest(command=command):
                message = await self.command(command)
                message.answer.assert_awaited_once_with(
                    f'{title}\n\nВ этом рейтинге пока нет игроков с прохождениями.'
                )
