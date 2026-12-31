"""Accounting invariants, local storage boundaries and transport integration."""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from unittest.mock import Mock

from ledger import Ledger, allocation
from telegram_bot import poll, private_message, split_settings


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.book = Ledger(":memory:")
        self.addCleanup(self.book.db.close)
        self.numbers = count(1)

    def send(self, command):
        return self.book.handle(next(self.numbers), 1, command)

    def test_rounding_conserves_money(self):
        for profit in (-1001, -3, -1, 0, 1, 17, 1003, 10**12 + 19):
            for rate in (0, 1, 10, 99, 100):
                for partners in range(1, 11):
                    r = allocation(profit, rate, partners)
                    self.assertEqual(r.reserve, max(profit, 0) * rate // 100)
                    self.assertEqual(sum(r.shares) + r.reserve, profit)
                    self.assertLessEqual(max(r.shares) - min(r.shares), 1)
        self.assertEqual(allocation(101, 0, 2).shares, (50, 51))

    def test_pasted_amount_is_never_silently_truncated(self):
        self.send("/new 5000 Заказ")
        before = self.send("/job 1")
        for cmd in ("/pay 1 1 000", "/cost 1 1\u202f000,10 товар", "/wage 1 1\xa0000 мастер",
                    "/new 12 300 Заказ", "/pay 1 500.001", "/pay 1 1e3", "/pay 1 1\n/pay 1 2"):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.send(cmd).startswith("Ошибка"))
        self.assertEqual(before, self.send("/job 1"))
        self.assertTrue(self.send("/job 2").startswith("Ошибка"))

    def test_loss_does_not_consume_reserve(self):
        for cmd in ("/new 12,25 Монтаж", "/pay 1 12.25", "/wage 1 13,26 сборка",
                    "/ready 1", "/close 1"):
            self.assertFalse(self.send(cmd).startswith("Ошибка"))
        report = self.send("/report")
        for line in ("Прибыль -1,01 ₽", "Резерв 0,00 ₽", "Доля 1 · -0,50 ₽", "Доля 2 · -0,51 ₽"):
            self.assertIn(line, report)

    def test_history_does_not_destroy_voided_entries(self):
        self.send("/new 20 Работа")
        self.send("/pay 1 20")
        self.assertTrue(self.send("/cancel 1").startswith("Ошибка"))
        self.send("/void 1")
        self.assertIn("ОТМЕНА", self.send("/history 1"))
        self.assertIn("Отменена", self.send("/cancel 1"))
        self.assertTrue(self.send("/pay 1 20").startswith("Ошибка"))
        self.assertIn("Закрыто заявок · 0", self.send("/report"))

    def test_two_subscribers_see_one_set_of_operations(self):
        self.send("/new 25 Сборка")
        for _ in range(11):
            self.send("/pay 1 1")
        reply = self.book.handle(next(self.numbers), 2, "/history 1 2")
        self.assertIn("№1 ·", reply)
        self.assertNotIn("№2 ·", reply)
        self.assertIn("Остаток 14,00 ₽", self.send("/job 1"))
        self.assertIn("В работе", self.send("/jobs"))

    def test_month_uses_closing_time(self):
        for cmd in ("/new 80 Сборка", "/ready 1", "/work 1", "/pay 1 80", "/ready 1", "/close 1"):
            self.assertFalse(self.send(cmd).startswith("Ошибка"))
        month = self.book.db.execute("SELECT substr(closed,1,7) FROM jobs").fetchone()[0]
        self.assertIn("Прибыль 80,00 ₽", self.send("/report " + month))
        self.assertIn("Закрыто заявок · 0", self.send("/report 2000-01"))
        self.assertTrue(self.send("/report 2000-13").startswith("Ошибка"))

    def test_settings_are_stored_per_job(self):
        self.assertEqual(split_settings({}), (10, 2))
        for bad in ({"PARTNERS": "0"}, {"RESERVE_PCT": "101"}, {"PARTNERS": "1.5"}):
            with self.assertRaises(ValueError):
                split_settings(bad)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.db"
            with Ledger(path, rate=5, partners=1) as first:
                first.handle(1, 1, "/new 100 Работа")
            with Ledger(path, rate=20, partners=3) as second:
                second.handle(2, 1, "/pay 1 100")
                second.handle(3, 1, "/ready 1")
                reply = second.handle(4, 1, "/close 1")
                self.assertIn("Доля 1 · 95,00 ₽", reply)
                self.assertNotIn("Доля 2", reply)
                self.assertIn("20%, долей 3", second.handle(5, 1, "/new 80 Проект"))

    def test_refuses_unrelated_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "other.db"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE unrelated(n)")
            db.close()
            before = path.read_bytes()
            with self.assertRaises(ValueError):
                Ledger(path)
            self.assertEqual(before, path.read_bytes())

    def test_concurrent_payments_cannot_overpay(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shared.db"
            with Ledger(path) as book:
                book.handle(1, 1, "/new 100 Монтаж")

            def pay(i):
                with Ledger(path) as connection:
                    return connection.handle(i, i, "/pay 1 80")

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(pay, (2, 3)))
            self.assertEqual(sum(text.startswith("Ошибка") for text in results), 1)
            with Ledger(path) as book:
                self.assertIn("Остаток 20,00 ₽", book.handle(4, 1, "/job 1"))

    def test_poll_to_ledger_and_back(self):
        message = {"chat": {"type": "private", "id": 1}, "from": {"id": 1, "is_bot": False},
                   "text": "/new 90 Сборка"}
        for field in ("forward_origin", "forward_date", "via_bot"):
            self.assertIsNone(private_message({"message": {**message, field: {}}}, {1}))
        item = {"update_id": 1, "message": message}
        api = Mock(side_effect=[[item], {}, [item], KeyboardInterrupt])
        with self.assertRaises(KeyboardInterrupt):
            poll(api, self.book, {1})
        self.assertIn("Сборка", api.call_args_list[1].kwargs["text"])
        self.assertEqual(api.call_count, 4)
        self.assertTrue(self.book.handle(2, 1, "/job 2").startswith("Ошибка"))
