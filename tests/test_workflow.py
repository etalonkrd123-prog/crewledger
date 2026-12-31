"""End-to-end ledger checks using synthetic orders and a fresh database."""

import unittest
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory

from ledger import Ledger


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "test.db")
        self.updates = count(1)

    def send(self, book, command, *, invalid=False):
        reply = book.handle(next(self.updates), 1, command)
        self.assertTrue(reply, command)
        self.assertEqual(reply.startswith("Ошибка"), invalid, (command, reply))
        return reply

    def test_partial_payment_and_closed_profit(self):
        with Ledger(self.path) as book:
            self.send(book, "/new 12000 Тестовая сборка")
            self.send(book, "/pay 1 8000")
            self.send(book, "/cost 1 1500 детали")
            self.send(book, "/wage 1 2500 мастер")
            self.assertIn("Остаток 4 000,00 ₽", self.send(book, "/job 1"))
            self.send(book, "/ready 1")
            self.send(book, "/close 1", invalid=True)
            self.send(book, "/pay 1 4000")
            self.send(book, "/close 1")
            self.send(book, "/new 6000 Незавершённый монтаж")
            self.send(book, "/cost 2 300 крепёж")
            for command in ("/job 1", "/report"):
                result = self.send(book, command)
                self.assertIn("Прибыль 8 000,00 ₽", result)
                self.assertIn("Резерв 800,00 ₽", result)

    def test_full_payment_alone_does_not_close_a_job(self):
        with Ledger(self.path) as book:
            self.send(book, "/new 100 Ремонт")
            self.send(book, "/pay 1 100")
            self.send(book, "/close 1", invalid=True)
            self.send(book, "/ready 1")
            self.send(book, "/close 1")
            for command in ("/cost 1 50 детали", "/wage 1 1 мастер", "/void 1"):
                self.send(book, command, invalid=True)
            self.assertIn("Прибыль 100,00 ₽", self.send(book, "/job 1"))

    def test_void_only_once_and_only_the_selected_transaction(self):
        with Ledger(self.path) as book:
            self.send(book, "/new 500 Монтаж")
            self.send(book, "/pay 1 200")
            self.send(book, "/pay 1 200")
            self.send(book, "/void 2")
            self.send(book, "/void 2", invalid=True)
            self.assertIn("Остаток 300,00 ₽", self.send(book, "/job 1"))

    def test_redelivery_after_restart_does_not_double_count(self):
        with Ledger(self.path) as book:
            self.send(book, "/new 100 Осмотр")
            update = next(self.updates)
            self.assertTrue(book.handle(update, 1, "/pay 1 25"))
        with Ledger(self.path) as book:
            self.assertEqual(book.handle(update, 1, "/pay 1 25"), "")
            self.assertIn("Остаток 75,00 ₽", self.send(book, "/job 1"))

    def test_rejected_entries_leave_the_job_unchanged(self):
        with Ledger(self.path) as book:
            self.send(book, "/new 100 Сборка")
            before = self.send(book, "/job 1")
            for command in (
                "/pay 1 -50",
                "/pay 1 101",
                "/cost 1 NaN детали",
                "/wage 1",
                "/pay 999 10",
                "/void 999",
            ):
                with self.subTest(command=command):
                    self.send(book, command, invalid=True)
                    self.assertEqual(self.send(book, "/job 1"), before)


if __name__ == "__main__":
    unittest.main()
