from unittest.mock import AsyncMock, patch

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from test_public_demonlist import PublicCommandTests
from handlers import public


class TryPositionTests(PublicCommandTests):
    def setUp(self):
        super().setUp()
        self.state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=730, user_id=730))
        self.calculate = self.enterContext(patch(
            'services.calculator.calculate_hypothetical_score', AsyncMock(return_value=4.2),
        ))
        self.enterContext(patch('services.calculator.get_leaderboard', AsyncMock(return_value=[])))

    async def run_try(self, text):
        return await self.command(text, state=self.state, raw_state=await self.state.get_state())

    async def test_one_position_mixed_input_and_nicknames(self):
        self.add_level(801, 'Bloodbath', 12)
        self.add_level(803, 'By position', 42)
        self.add_level(42, 'By internal ID', 777)
        self.db.execute("UPDATE players SET nickname = 'Other Player' WHERE id = 8")
        for cmd, player_id, levels in [
            ('/try me Bloodbath, 42', 9, [801, 803]),
            ('/try "Other Player" 12, 42', 8, [801, 803]),
            ('/try 12, 42', 9, [801, 803]),
            ('/try 42', 9, [803]),
        ]:
            with self.subTest(cmd=cmd):
                self.calculate.reset_mock()
                message = await self.run_try(cmd)
                self.calculate.assert_awaited_once_with(player_id, levels)
                text = self.texts(message.answer)[0]
                self.assertIn('By position (Топ-42)', text)
                self.assertIn('4.20', text)

    async def test_candidates_use_ids_and_continue_remaining_list(self):
        self.add_level(101, '42', 81, 'Alpha')
        self.add_level(109, 'Placed', 42, 'Gamma')
        self.add_level(111, 'Theory of Everything 2', 17)
        for level_id, label in ((101, '42'), (109, 'Placed')):
            with self.subTest(level_id=level_id):
                self.calculate.reset_mock()
                message = await self.run_try('/try me 42, Theory of Everything 2')
                markup = message.answer.await_args.kwargs.get('reply_markup')
                self.assertIsNotNone(markup, 'Both interpretations should be offered')
                by_id = {public.TryResolveCallback.unpack(b.callback_data).level_id: b
                         for row in markup.inline_keyboard for b in row}
                self.assertEqual({101, 109}, set(by_id))
                for candidate, fields in ((101, ('42', '81', 'Alpha')), (109, ('Placed', '42', 'Gamma'))):
                    for field in fields:
                        self.assertIn(field, by_id[candidate].text)
                self.calculate.assert_not_awaited()
                await self.click(by_id[level_id].callback_data, message, state=self.state,
                                 raw_state=await self.state.get_state())
                self.calculate.assert_awaited_once_with(9, [level_id, 111])
                self.assertIn(label, self.texts(message.edit_text)[0])
                self.assertIsNone(await self.state.get_state())

    async def test_same_level_and_repeats_are_counted_once(self):
        self.add_level(101, '42', 42)
        self.add_level(102, 'Completed', 12)
        self.db.execute('INSERT INTO records VALUES (102, 9, 0, 100)')
        self.db.execute('PRAGMA query_only=ON')
        message = await self.run_try('/try me 42, 042, 12, Completed')
        self.calculate.assert_awaited_once_with(9, [101])
        self.assertIsNone(message.answer.await_args.kwargs.get('reply_markup'))
        self.assertEqual(1, self.texts(message.answer)[0].count('42 (Топ-42)'))

    async def test_button_keeps_its_level_after_position_change(self):
        self.add_level(101, '42', 81, 'Alpha')
        self.add_level(109, 'Placed', 42, 'Gamma')
        message = await self.run_try('/try me 42')
        buttons = message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        selected = next(b for row in buttons for b in row
                        if public.TryResolveCallback.unpack(b.callback_data).level_id == 109)
        self.db.execute('UPDATE levels_cache SET position = 43 WHERE level_id = 109')
        self.add_level(150, 'New occupant', 42)
        await self.click(selected.callback_data, message, state=self.state,
                         raw_state=await self.state.get_state())
        self.calculate.assert_awaited_once_with(9, [109])
        self.assertIn('Placed (Топ-43)', self.texts(message.edit_text)[0])

    async def test_removed_level_and_old_button_give_retry_message(self):
        self.add_level(101, '42', 81, 'Alpha')
        self.add_level(109, 'Placed', 42, 'Gamma')
        message = await self.run_try('/try me 42')
        buttons = message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        selected = next(b for row in buttons for b in row
                        if public.TryResolveCallback.unpack(b.callback_data).level_id == 109)
        self.db.execute('DELETE FROM levels_cache WHERE level_id = 109')
        for _ in range(2):
            query = await self.click(selected.callback_data, message, state=self.state,
                                     raw_state=await self.state.get_state())
            self.assertIn('/try', query.answer.await_args.args[0])
            self.assertIsNone(await self.state.get_state())
        self.calculate.assert_not_awaited()

    async def test_missing_position_does_not_run_partial_calculation(self):
        self.add_level(88, 'Known', 12)
        self.add_level(166, 'Internal ID match', 3)
        message = await self.run_try('/try me Known, 166')
        self.calculate.assert_not_awaited()
        text = self.texts(message.answer)[0]
        self.assertIn('166', text)
        self.assertRegex(text, r'не найден|нет уровня')

    async def test_old_button_cannot_complete_a_new_players_choice(self):
        self.add_level(101, '42', 81, 'Alpha')
        self.add_level(109, 'Placed', 42, 'Gamma')
        self.db.execute("UPDATE players SET nickname = 'Other Player' WHERE id = 8")
        old_message = await self.run_try('/try me 42')
        new_message = await self.run_try('/try "Other Player" 42')

        old_button, new_button = [
            next(b for row in message.answer.await_args.kwargs['reply_markup'].inline_keyboard for b in row
                 if public.TryResolveCallback.unpack(b.callback_data).level_id == 109)
            for message in (old_message, new_message)
        ]
        for stale_data in (old_button.callback_data, 'tryres:109'):
            query = await self.click(stale_data, old_message, state=self.state,
                                     raw_state=await self.state.get_state())
            self.assertIn('/try', query.answer.await_args.args[0])
            self.calculate.assert_not_awaited()

        await self.click(new_button.callback_data, new_message, state=self.state,
                         raw_state=await self.state.get_state())
        self.calculate.assert_awaited_once_with(8, [109])

    async def test_old_names_and_numeric_exact_name_still_work(self):
        self.add_level(101, 'Theory of Everything 2', 13)
        self.add_level(102, '42', 14)
        await self.run_try('/try me Theory of Everything 2, 42')
        self.calculate.assert_awaited_once_with(9, [101, 102])

    async def test_missing_arguments_show_syntax_for_positions(self):
        message = await self.run_try('/try')
        self.assertRegex(self.texts(message.answer)[0], r'/try\s+(?:me\s+)?\d+')
        self.calculate.assert_not_awaited()
