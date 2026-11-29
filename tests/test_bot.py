#!/usr/bin/env python3
"""Tests for expense persistence and lifecycle handling."""

import datetime
import os
import tempfile
import threading
import time
import unittest
from collections import Counter
from threading import Lock
from unittest.mock import AsyncMock, Mock, patch

import telegram
from telegram.ext import CommandHandler, MessageHandler

from gspread.exceptions import APIError

from expensebot.bot import (
    CATEGORY_CALLBACK_PREFIX,
    CATEGORY_SELECTION_TTL,
    ExpenseBot,
    SavedExpense,
)


class AddExpenseTest(unittest.TestCase):

    @patch("expensebot.bot.gsheet.get_worksheet")
    @patch("expensebot.bot.gsheet.open_by_key")
    def test_writes_complete_expense_in_one_request(self, open_by_key, get_worksheet):
        bot = ExpenseBot.__new__(ExpenseBot)
        bot._config = {"expenses-sheet": "sheet-id"}
        bot._ref_currency = "CHF"
        bot._history_enabled = False
        bot.parse_expense = Mock(return_value=(
            "Coop", "11.3", "CHF", "Food", datetime.datetime(2026, 8, 24, 18, 22)
        ))

        worksheet = Mock()
        worksheet.acell.return_value.value = "4"
        get_worksheet.return_value = worksheet

        result = bot._save_expense("Coop 11.3")

        self.assertEqual("Coop", result.concept)
        self.assertEqual("11.3 CHF", result.value)
        self.assertEqual("Food", result.category)
        self.assertEqual(datetime.datetime(2026, 8, 24, 18, 22), result.date)
        self.assertEqual("sheet-id", result.spreadsheet_id)
        self.assertEqual("08/2026", result.worksheet_name)
        self.assertEqual(6, result.row)
        open_by_key.assert_called_once_with(bot._config, "sheet-id")
        worksheet.update.assert_called_once_with(
            "A6:F6",
            [["Coop", "24/08/2026 18:22:00", "11.3", "", "=C6", "Food"]],
            raw=False,
        )
        worksheet.update_cell.assert_not_called()

    def test_public_add_expense_keeps_existing_return_tuple(self):
        bot = ExpenseBot.__new__(ExpenseBot)
        saved = SavedExpense(
            concept="Coop",
            value="11.3 CHF",
            category="Food",
            date=datetime.datetime(2026, 8, 24, 18, 22),
            spreadsheet_id="sheet-id",
            worksheet_name="08/2026",
            row=6,
        )
        bot._save_expense = Mock(return_value=saved)

        result = bot.add_expense("Coop 11.3")

        self.assertEqual(
            ("Coop", "11.3 CHF", "Food", datetime.datetime(2026, 8, 24, 18, 22)),
            result,
        )


class ExpenseCategoriesTest(unittest.TestCase):

    @staticmethod
    def make_bot():
        bot = ExpenseBot.__new__(ExpenseBot)
        bot._config = {"nw-sheet": "category-sheet-id"}
        return bot

    @patch("expensebot.bot.gsheet.call_with_retry")
    @patch("expensebot.bot.gsheet.open_by_key")
    def test_stops_at_blank_row_before_totals(
            self, open_by_key, call_with_retry):
        bot = self.make_bot()
        worksheet = Mock()
        open_by_key.return_value = Mock()
        call_with_retry.side_effect = [worksheet, [
            "2026", "Impuestos", "Guardería", "Otros", "",
            "Gastos", "Ingresos", "Ahorro"
        ]]

        categories = bot.get_expense_categories()

        self.assertEqual(
            ["Impuestos", "Guardería", "Otros"], categories
        )
        open_by_key.assert_called_once_with(bot._config, "category-sheet-id")

    @patch("expensebot.bot.gsheet.call_with_retry")
    @patch("expensebot.bot.gsheet.open_by_key")
    def test_gastos_is_a_fallback_boundary(
            self, open_by_key, call_with_retry):
        bot = self.make_bot()
        worksheet = Mock()
        open_by_key.return_value = Mock()
        call_with_retry.side_effect = [worksheet, [
            "2026", " Impuestos ", "Otros", " GASTOS ", "Ingresos"
        ]]

        categories = bot.get_expense_categories()

        self.assertEqual(["Impuestos", "Otros"], categories)


class CategorySelectionTest(unittest.IsolatedAsyncioTestCase):

    def make_bot(self):
        bot = ExpenseBot.__new__(ExpenseBot)
        bot._authorized_ids = [7]
        bot._config = {"expenses-sheet": "sheet-id"}
        bot._history_enabled = True
        bot._category_history = {}
        bot._parser = Mock()
        bot._parser.categories = {"compra": "Compra", "ocio": "Ocio"}
        bot._pending_categories = {}
        bot._pending_categories_lock = Lock()
        return bot

    @staticmethod
    def expense():
        return SavedExpense(
            concept="Amazon",
            value="22.50 CHF",
            category="Undefined",
            date=datetime.datetime(2026, 8, 31, 10, 0),
            spreadsheet_id="sheet-id",
            worksheet_name="08/2026",
            row=42,
        )

    @patch("expensebot.bot.secrets.token_hex", return_value="abcdef123456")
    async def test_prompt_contains_category_buttons_and_safe_callback_data(self, _token):
        bot = self.make_bot()
        telegram_bot = Mock(send_message=AsyncMock())

        await bot.send_category_prompt(telegram_bot, 99, 7, self.expense())

        call = telegram_bot.send_message.call_args
        self.assertEqual(99, call.kwargs["chat_id"])
        keyboard = call.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(["Compra", "Ocio"], [button.text for button in keyboard[0]])
        self.assertEqual("Leave undefined", keyboard[1][0].text)
        callback_values = [
            button.callback_data for row in keyboard for button in row
        ]
        self.assertTrue(all(value.startswith(CATEGORY_CALLBACK_PREFIX)
                            for value in callback_values))
        self.assertTrue(all(len(value.encode("utf-8")) <= 64
                            for value in callback_values))

    @patch("expensebot.bot.gsheet.call_with_retry")
    @patch("expensebot.bot.gsheet.open_by_key")
    @patch("expensebot.bot.secrets.token_hex", return_value="abcdef123456")
    async def test_selection_updates_exact_row_and_teaches_history(
            self, _token, open_by_key, call_with_retry):
        bot = self.make_bot()
        worksheet = Mock()
        spreadsheet = Mock()
        spreadsheet.worksheet.return_value = worksheet
        open_by_key.return_value = spreadsheet
        call_with_retry.side_effect = lambda action, **_kwargs: action()
        token = bot._register_category_selection(self.expense(), 7)
        query = Mock(data="{}{}:1".format(CATEGORY_CALLBACK_PREFIX, token), answer=AsyncMock(), edit_message_text=AsyncMock())
        update = Mock(callback_query=query, effective_user=Mock(id=7))

        await bot.handle_category_callback(update, Mock())

        open_by_key.assert_called_once_with(bot._config, "sheet-id")
        spreadsheet.worksheet.assert_called_once_with("08/2026")
        worksheet.update_cell.assert_called_once_with(42, 6, "Ocio")
        self.assertEqual(Counter({"ocio": 1}), bot._category_history["amazon"])
        self.assertNotIn(token, bot._pending_categories)
        query.answer.assert_called_once_with("Category updated")
        query.edit_message_text.assert_called_once_with(
            "Updated 'Amazon' (22.50 CHF) to category 'Ocio'."
        )

    @patch("expensebot.bot.secrets.token_hex", return_value="abcdef123456")
    async def test_sheets_failure_keeps_selection_available_for_retry(self, _token):
        bot = self.make_bot()
        token = bot._register_category_selection(self.expense(), 7)
        bot.update_expense_category = Mock(side_effect=APIError(FakeResponse()))
        query = Mock(data="{}{}:0".format(CATEGORY_CALLBACK_PREFIX, token), answer=AsyncMock(), edit_message_text=AsyncMock())
        update = Mock(callback_query=query, effective_user=Mock(id=7))

        await bot.handle_category_callback(update, Mock())

        self.assertIn(token, bot._pending_categories)
        query.answer.assert_called_once_with(
            "Google Sheets is temporarily unavailable; please try again.",
            show_alert=True,
        )
        query.edit_message_text.assert_not_called()

    @patch("expensebot.bot.secrets.token_hex", return_value="abcdef123456")
    async def test_leave_undefined_dismisses_selection_without_sheet_write(self, _token):
        bot = self.make_bot()
        token = bot._register_category_selection(self.expense(), 7)
        bot.update_expense_category = Mock()
        query = Mock(data="{}{}:skip".format(CATEGORY_CALLBACK_PREFIX, token), answer=AsyncMock(), edit_message_text=AsyncMock())
        update = Mock(callback_query=query, effective_user=Mock(id=7))

        await bot.handle_category_callback(update, Mock())

        bot.update_expense_category.assert_not_called()
        self.assertNotIn(token, bot._pending_categories)
        query.answer.assert_called_once_with("Expense left undefined")

    @patch("expensebot.bot.secrets.token_hex", return_value="abcdef123456")
    async def test_unauthorized_user_cannot_change_category(self, _token):
        bot = self.make_bot()
        token = bot._register_category_selection(self.expense(), 7)
        bot.update_expense_category = Mock()
        query = Mock(data="{}{}:0".format(CATEGORY_CALLBACK_PREFIX, token), answer=AsyncMock(), edit_message_text=AsyncMock())
        update = Mock(callback_query=query, effective_user=Mock(id=8))

        await bot.handle_category_callback(update, Mock())

        bot.update_expense_category.assert_not_called()
        self.assertIn(token, bot._pending_categories)
        query.answer.assert_called_once_with("Unauthorized user", show_alert=True)

    @patch("expensebot.bot.secrets.token_hex", return_value="abcdef123456")
    async def test_other_authorized_user_can_answer_selection(self, _token):
        bot = self.make_bot()
        bot._authorized_ids = [7, 8]
        bot.update_expense_category = Mock()
        token = bot._register_category_selection(self.expense(), 7)
        query = Mock(data="{}{}:1".format(CATEGORY_CALLBACK_PREFIX, token), answer=AsyncMock(), edit_message_text=AsyncMock())
        update = Mock(callback_query=query, effective_user=Mock(id=8))

        await bot.handle_category_callback(update, Mock())

        bot.update_expense_category.assert_called_once_with(
            self.expense(), "Ocio"
        )
        self.assertNotIn(token, bot._pending_categories)
        query.answer.assert_called_once_with("Category updated")

    @patch("expensebot.bot.secrets.token_hex", return_value="abcdef123456")
    def test_selection_cannot_be_claimed_twice(self, _token):
        bot = self.make_bot()
        token = bot._register_category_selection(self.expense(), 7)

        first = bot._claim_category_selection(token)
        second = bot._claim_category_selection(token)

        self.assertIsNotNone(first)
        self.assertIsNone(second)

    @patch("expensebot.bot.time.monotonic", return_value=10000)
    def test_expired_selection_is_removed(self, _monotonic):
        bot = self.make_bot()
        pending = Mock(user_id=7, created_at=10000 - CATEGORY_SELECTION_TTL)
        bot._pending_categories["expired"] = pending

        result = bot._pending_category_selection("expired")

        self.assertIsNone(result)
        self.assertNotIn("expired", bot._pending_categories)


class AddCommandTest(unittest.IsolatedAsyncioTestCase):

    def make_bot(self):
        bot = ExpenseBot.__new__(ExpenseBot)
        bot._authorized_ids = [7]
        bot._config = {
            "credentials": {"telegram": {"token": "123:abc"}},
            "investment-sheet": "left-over-key",
        }
        return bot

    @staticmethod
    def handlers(bot):
        application = bot.create_bot()
        return list(application.handlers[0])

    def add_callback(self, bot):
        for handler in self.handlers(bot):
            if "add" in getattr(handler, "commands", []):
                return handler.callback
        self.fail("No /add handler registered")

    @staticmethod
    def saved(concept, category="Food"):
        return SavedExpense(
            concept=concept,
            value="12.50 CHF",
            category=category,
            date=datetime.datetime(2026, 8, 24, 18, 22),
            spreadsheet_id="sheet-id",
            worksheet_name="08/2026",
            row=5,
        )

    @staticmethod
    def update(text, user_id=7):
        return Mock(
            message=Mock(text=text, chat_id=99),
            effective_user=Mock(id=user_id),
        )

    @staticmethod
    def context():
        return Mock(bot=Mock(send_message=AsyncMock()))

    def test_invest_command_is_gone_and_add_is_registered(self):
        commands = [
            command
            for handler in self.handlers(self.make_bot())
            for command in getattr(handler, "commands", [])
        ]
        self.assertIn("add", commands)
        self.assertNotIn("invest", commands)
        self.assertFalse(hasattr(ExpenseBot, "add_investment"))

    async def test_single_line_with_bot_suffix(self):
        bot = self.make_bot()
        bot._save_expense = Mock(return_value=self.saved("Coop"))
        context = self.context()

        await self.add_callback(bot)(
            self.update("/add@expenser_bot Coop 12.50CHF"), context
        )

        bot._save_expense.assert_called_once_with("Coop 12.50CHF")
        call = context.bot.send_message.call_args
        self.assertEqual(99, call.kwargs["chat_id"])
        self.assertEqual(
            "Added expense of 12.50 CHF in 'Coop' in category 'Food' on 24/08/2026",
            call.kwargs["text"],
        )

    async def test_several_lines_keep_one_expense_per_line(self):
        bot = self.make_bot()
        bot._save_expense = Mock(
            side_effect=[self.saved("Coop"), self.saved("Migros")]
        )
        context = self.context()

        await self.add_callback(bot)(
            self.update("/add@expenser_bot Coop 12.50CHF\nMigros 5CHF"), context
        )

        self.assertEqual(
            [("Coop 12.50CHF",), ("Migros 5CHF",)],
            [call.args for call in bot._save_expense.call_args_list],
        )
        text = context.bot.send_message.call_args.kwargs["text"]
        self.assertEqual(2, len(text.split("\n")))

    async def test_failed_line_gets_its_own_reply_line(self):
        bot = self.make_bot()
        bot._save_expense = Mock(
            side_effect=[self.saved("Coop"), ValueError("no amount")]
        )
        context = self.context()

        await self.add_callback(bot)(
            self.update("/add@expenser_bot Coop 12.50CHF\nMigros"), context
        )

        text = context.bot.send_message.call_args.kwargs["text"]
        self.assertEqual(
            [
                "Added expense of 12.50 CHF in 'Coop' in category 'Food' on 24/08/2026",
                "Adding expense failed -> no amount",
            ],
            text.split("\n"),
        )

    async def test_add_without_bot_suffix_and_undefined_category_prompts(self):
        bot = self.make_bot()
        expense = self.saved("Amazon", category="Undefined")
        bot._save_expense = Mock(return_value=expense)
        bot.send_category_prompt = AsyncMock()
        context = self.context()

        await self.add_callback(bot)(self.update("/add Amazon 22CHF", user_id=7), context)

        bot._save_expense.assert_called_once_with("Amazon 22CHF")
        bot.send_category_prompt.assert_called_once_with(
            context.bot, 99, 7, expense
        )

    async def test_unauthorized_user_cannot_add(self):
        bot = self.make_bot()
        bot._save_expense = Mock()
        context = self.context()

        await self.add_callback(bot)(self.update("/add Coop 5CHF", user_id=8), context)

        bot._save_expense.assert_not_called()
        self.assertEqual(
            "Unauthorized user", context.bot.send_message.call_args.kwargs["text"]
        )

    @staticmethod
    def text_update(text):
        entities = []
        if text.startswith("/"):
            command = text.split()[0]
            entities = [telegram.MessageEntity(
                type=telegram.constants.MessageEntityType.BOT_COMMAND,
                offset=0,
                length=len(command),
            )]
        message = telegram.Message(
            message_id=1,
            date=datetime.datetime(2026, 8, 24),
            chat=telegram.Chat(id=99, type="private"),
            from_user=telegram.User(id=7, first_name="A", is_bot=False),
            text=text,
            entities=entities,
        )
        return telegram.Update(update_id=1, message=message)

    def routed_handler(self, text):
        """Return the first handler that accepts the message, as PTB does."""
        update = self.text_update(text)
        application = self.make_bot().create_bot()
        update.message.set_bot(Mock(username="expenser_bot"))
        for handler in application.handlers[0]:
            if handler.check_update(update):
                return handler
        return None

    def test_known_commands_go_to_command_handlers(self):
        for text, command in [("/ping", "ping"), ("/add Coop 5CHF", "add"),
                              ("/setCurrency EUR", "setcurrency")]:
            handler = self.routed_handler(text)
            self.assertIsInstance(handler, CommandHandler)
            self.assertIn(command, handler.commands)

    def test_plain_and_unknown_command_text_go_to_message_handler(self):
        for text in ["Coop 12.50", "/unknown Coop 12.50"]:
            self.assertIsInstance(self.routed_handler(text), MessageHandler)

    async def test_sheets_work_runs_off_the_event_loop(self):
        bot = self.make_bot()
        loop_thread = threading.get_ident()
        threads = []

        def save(expense_text):
            threads.append(threading.get_ident())
            return self.saved("Coop")

        bot._save_expense = save
        context = self.context()

        await self.add_callback(bot)(self.update("/add Coop 12.50CHF"), context)

        self.assertEqual(1, len(threads))
        self.assertNotEqual(loop_thread, threads[0])
        context.bot.send_message.assert_awaited_once()

    def test_command_argument_text(self):
        extract = ExpenseBot.command_argument_text
        self.assertEqual("a 1\nb 2", extract("/add@expenser_bot a 1\nb 2"))
        self.assertEqual("a 1", extract("/add a 1"))
        self.assertEqual("", extract("/add"))


class LifecycleTest(unittest.TestCase):

    def test_start_runs_polling_and_logs_lifecycle(self):
        bot = ExpenseBot.__new__(ExpenseBot)
        bot._application = Mock()

        with self.assertLogs(level="INFO") as logs:
            bot.start()

        bot._application.run_polling.assert_called_once_with()
        self.assertIn("Starting Telegram polling", logs.output[0])
        self.assertIn("ready and polling", logs.output[1])
        self.assertIn("Expense bot stopped", logs.output[2])


class CurrencyStateTest(unittest.TestCase):

    def test_missing_state_is_initialized_from_configured_default(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "state.yaml")
            bot = ExpenseBot.__new__(ExpenseBot)
            bot._state_path = state_path

            self.assertEqual("EUR", bot.load_default_currency("eur"))

            restarted_bot = ExpenseBot.__new__(ExpenseBot)
            restarted_bot._state_path = state_path
            self.assertEqual("EUR", restarted_bot.load_default_currency("CHF"))

    def test_currency_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "state.yaml")
            bot = ExpenseBot.__new__(ExpenseBot)
            bot._state_path = state_path
            bot._default_currency = "CHF"

            bot.set_default_currency("eur")

            restarted_bot = ExpenseBot.__new__(ExpenseBot)
            restarted_bot._state_path = state_path
            self.assertEqual("EUR", restarted_bot.load_default_currency("CHF"))

    def test_invalid_persisted_currency_uses_configured_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = os.path.join(directory, "state.yaml")
            with open(state_path, "w") as state_stream:
                state_stream.write("default_currency: USD\n")
            bot = ExpenseBot.__new__(ExpenseBot)
            bot._state_path = state_path

            self.assertEqual("CHF", bot.load_default_currency("CHF"))

    def test_currency_is_unchanged_when_persistence_fails(self):
        bot = ExpenseBot.__new__(ExpenseBot)
        bot._state_path = "/unwritable/state.yaml"
        bot._default_currency = "CHF"
        bot._save_default_currency = Mock(side_effect=OSError("read-only"))

        with self.assertRaises(OSError):
            bot.set_default_currency("EUR")

        self.assertEqual("CHF", bot._default_currency)


class FakeResponse:

    status_code = 503
    text = "Unavailable"

    @staticmethod
    def json():
        return {"error": {"code": 503, "message": "Unavailable"}}


class HistoricalCategoryTest(unittest.TestCase):

    def make_bot(self):
        bot = ExpenseBot.__new__(ExpenseBot)
        bot._history_enabled = True
        bot._history_months = 6
        bot._history_min_occurrences = 2
        bot._history_ttl = 6 * 60 * 60
        bot._history_retry_delay = 15 * 60
        bot._history_refreshed_at = time.monotonic()
        bot._history_refresh_attempted_at = bot._history_refreshed_at
        bot._category_history = {}
        bot._parser = Mock()
        bot._parser.categories = {"compra": "Compra", "ocio": "Ocio"}
        return bot

    def test_reuses_unanimous_category_with_enough_history(self):
        bot = self.make_bot()
        bot._category_history = {"coop": Counter({"compra": 3})}

        self.assertEqual("Compra", bot.discover_category("  COOP "))

    def test_rejects_inconsistent_history(self):
        bot = self.make_bot()
        bot._category_history = {
            "amazon": Counter({"compra": 3, "ocio": 1})
        }

        self.assertIsNone(bot.discover_category("Amazon"))

    def test_rejects_single_occurrence(self):
        bot = self.make_bot()
        bot._category_history = {"coop": Counter({"compra": 1})}

        self.assertIsNone(bot.discover_category("Coop"))

    def test_parse_uses_history_only_after_normal_matching_fails(self):
        bot = self.make_bot()
        bot._default_currency = "CHF"
        bot._parser.parse.return_value = ("Coop", "12", None, None, None)
        bot.discover_category = Mock(return_value="Compra")

        parsed = bot.parse_expense("Coop 12")

        self.assertEqual("Compra", parsed[3])
        bot.discover_category.assert_called_once_with("Coop")

    @patch("expensebot.bot.time.monotonic", return_value=10000)
    def test_refreshes_only_when_stale(self, monotonic):
        bot = self.make_bot()
        bot._history_refreshed_at = 10000 - bot._history_ttl - 1
        bot._history_refresh_attempted_at = 10000 - bot._history_retry_delay - 1
        bot.refresh_category_history = Mock(return_value=True)

        bot.ensure_category_history_fresh()

        bot.refresh_category_history.assert_called_once_with()

    @patch("expensebot.bot.time.monotonic", return_value=10000)
    def test_refresh_cooldown_avoids_repeated_failed_requests(self, monotonic):
        bot = self.make_bot()
        bot._history_refreshed_at = 100
        bot._history_refresh_attempted_at = 10000 - bot._history_retry_delay + 1
        bot.refresh_category_history = Mock(return_value=False)

        bot.ensure_category_history_fresh()

        bot.refresh_category_history.assert_not_called()

    @patch("expensebot.bot.time.monotonic", return_value=10000)
    def test_failed_refresh_keeps_stale_history(self, monotonic):
        bot = self.make_bot()
        stale_history = {"coop": Counter({"compra": 2})}
        bot._category_history = stale_history
        bot._history_refreshed_at = 100
        bot._load_category_history = Mock(
            side_effect=APIError(FakeResponse())
        )

        self.assertFalse(bot.refresh_category_history())
        self.assertIs(stale_history, bot._category_history)
        self.assertEqual(100, bot._history_refreshed_at)
        self.assertEqual(10000, bot._history_refresh_attempted_at)

    def test_records_successful_defined_expense(self):
        bot = self.make_bot()

        bot.record_category_history("Coop", "Compra")

        self.assertEqual(
            Counter({"compra": 1}), bot._category_history["coop"]
        )

    def test_month_window_crosses_year_boundary(self):
        bot = self.make_bot()
        bot._history_months = 2

        names = bot._history_worksheet_names(datetime.datetime(2026, 1, 15))

        self.assertEqual(["01/2026", "12/2025", "11/2025"], names)

    @patch("expensebot.bot.gsheet.call_with_retry")
    @patch("expensebot.bot.gsheet.open_by_key")
    def test_builds_history_from_recent_sheets(self, open_by_key, call_with_retry):
        bot = self.make_bot()
        bot._config = {"expenses-sheet": "sheet-id"}
        bot._history_worksheet_names = Mock(return_value=["08/2026"])
        worksheet = Mock(title="08/2026")
        worksheet.get.return_value = [
            ["Coop", "date", "12", "", "=C2", "Compra"],
            ["COOP ", "date", "8", "", "=C3", "Compra"],
            ["Other", "date", "3", "", "=C4", "Undefined"],
        ]
        spreadsheet = Mock()
        spreadsheet.worksheets.return_value = [worksheet]
        open_by_key.return_value = spreadsheet
        call_with_retry.side_effect = lambda action, **_kwargs: action()

        history = bot._load_category_history()

        self.assertEqual(Counter({"compra": 2}), history["coop"])
        self.assertNotIn("other", history)


if __name__ == "__main__":
    unittest.main()
