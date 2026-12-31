"""One crew, one SQLite ledger. All money is stored in integer kopecks."""

import re
import sqlite3
from dataclasses import dataclass

HELP = """CrewLedger · журнал бригады
Отправляйте по одной команде. Суммы в рублях без пробелов.

/new 12000 Сборка — создать заявку
/jobs — все заявки, /jobs 2 — вторая страница
/job 1 — карточка заявки №1
/pay 1 8000 аванс — получено от клиента
/cost 1 1500 детали — расход
/wage 1 2500 мастер — начислить зарплату
/history 1 — операции заявки №1
/void 2 — отменить операцию №2

/ready 1 — работа выполнена
/work 1 — вернуть в работу
/close 1 — закрыть после полной оплаты
/cancel 1 — отменить заявку без операций
/report — итоги закрытых работ за всё время
/report ГГГГ-ММ — итоги за месяц по UTC

Закрытие и отмена заявки окончательны. Сначала проверьте /job и /history.
Доступ общий для всех владельцев. Не вводите телефоны и другие личные данные."""

STATES = {"work": "В работе", "ready": "Готова", "closed": "Закрыта",
          "cancelled": "Отменена"}
TYPES = {"pay": "Оплата", "cost": "Расход", "wage": "Зарплата"}
PAGE = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS updates (
    id INTEGER PRIMARY KEY,
    actor INTEGER NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    price INTEGER NOT NULL CHECK(price > 0),
    rate INTEGER NOT NULL CHECK(rate BETWEEN 0 AND 100),
    partners INTEGER NOT NULL CHECK(partners BETWEEN 1 AND 10),
    state TEXT NOT NULL DEFAULT 'work'
        CHECK(state IN ('work','ready','closed','cancelled')),
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed TEXT,
    CHECK((state='closed') = (closed IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    job INTEGER NOT NULL REFERENCES jobs(id),
    kind TEXT NOT NULL CHECK(kind IN ('pay','cost','wage')),
    amount INTEGER NOT NULL CHECK(amount > 0),
    note TEXT NOT NULL,
    created_by INTEGER NOT NULL UNIQUE REFERENCES updates(id),
    voided_by INTEGER UNIQUE REFERENCES updates(id)
);
CREATE INDEX IF NOT EXISTS entries_job ON entries(job, id);
CREATE INDEX IF NOT EXISTS jobs_closed ON jobs(closed);
CREATE VIEW IF NOT EXISTS cards AS
SELECT j.*,
    SUM(CASE WHEN e.kind='pay'  THEN e.amount ELSE 0 END) AS paid,
    SUM(CASE WHEN e.kind='cost' THEN e.amount ELSE 0 END) AS costs,
    SUM(CASE WHEN e.kind='wage' THEN e.amount ELSE 0 END) AS wages
FROM jobs j LEFT JOIN entries e ON e.job=j.id AND e.voided_by IS NULL
GROUP BY j.id;
"""


class InvalidCommand(Exception):
    """Expected input error that is safe to show in a chat."""


def money(value):
    rubles, cents = divmod(abs(value), 100)
    number = f"{rubles:,}".replace(",", " ")
    return f"{'-' if value < 0 else ''}{number},{cents:02d} ₽"


def amount(text, following):
    # A pasted sum like "1 000,50" must never become 1 and a numeric note.
    if following and re.match(r"[0-9.,]", following[0]):
        raise InvalidCommand("сумму пишите слитно, а пояснение начинайте со слова.")
    if not re.fullmatch(r"[0-9]{1,9}([.,][0-9]{1,2})?", text):
        raise InvalidCommand("укажите сумму без пробелов, например 1250,50.")
    rubles, _, cents = text.replace(",", ".").partition(".")
    value = int(rubles) * 100 + int(cents.ljust(2, "0"))
    if value == 0:
        raise InvalidCommand("нужна сумма больше нуля.")
    return value


def number(text):
    if not re.fullmatch(r"[1-9][0-9]{0,8}", text):
        raise InvalidCommand("укажите положительный целый номер.")
    return int(text)


def label(text):
    if not 1 <= len(text) <= 100 or not text.isprintable():
        raise InvalidCommand("нужно название или пояснение до 100 печатных знаков.")
    return text


def require(condition, example):
    if not condition:
        raise InvalidCommand("пример команды — " + example)


@dataclass(frozen=True)
class Result:
    profit: int
    reserve: int
    shares: tuple[int, ...]


def allocation(profit, rate, partners):
    reserve = max(0, profit) * rate // 100
    net = profit - reserve
    # Allocate whole kopecks. Distribute the remainder to the last shares.
    base, extra = divmod(abs(net), partners)
    sign = -1 if net < 0 else 1
    shares = tuple(sign * (base + (i >= partners - extra)) for i in range(partners))
    return Result(profit, reserve, shares)


def result(row):
    return allocation(row["paid"] - row["costs"] - row["wages"],
                      row["rate"], row["partners"])


def breakdown(values):
    lines = ["Прибыль " + money(values.profit), "Резерв " + money(values.reserve)]
    lines.extend(f"Доля {i} · {money(v)}" for i, v in enumerate(values.shares, 1))
    return lines


def card(row):
    job = row["id"]
    lines = [f"№{job} · {row['title']} · {STATES[row['state']]}"]
    if row["state"] == "cancelled":
        return "\n".join(lines)
    lines += ["Стоимость " + money(row["price"]), "Получено " + money(row["paid"]),
              "Остаток " + money(row["price"] - row["paid"]),
              "Расходы " + money(row["costs"]), "Зарплата " + money(row["wages"])]
    if row["state"] == "closed":
        lines.append(f"Закрыта {row['closed']} UTC")
        lines.extend(breakdown(result(row)))
    else:
        lines.append(f"При закрытии · резерв {row['rate']}%, долей {row['partners']}")
        lines.append(f"Операции /history {job}")
    return "\n".join(lines)


class Ledger:
    def __init__(self, path, *, rate=10, partners=2):
        if type(rate) is not int or not 0 <= rate <= 100:
            raise ValueError("RESERVE_PCT должен быть целым числом от 0 до 100.")
        if type(partners) is not int or not 1 <= partners <= 10:
            raise ValueError("PARTNERS должен быть целым числом от 1 до 10.")
        self.rate = rate
        self.partners = partners
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys = ON")
            # Refuse to write to a database belonging to another application.
            app_id = self.db.execute("PRAGMA application_id").fetchone()[0]
            has_tables = self.db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            if app_id != 0x43525731 and (app_id or has_tables):
                raise ValueError("Для CrewLedger нужна отдельная база.")
            self.db.executescript("BEGIN IMMEDIATE; PRAGMA application_id=0x43525731;"
                                  + SCHEMA + "COMMIT;")
        except Exception:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def handle(self, update_id: int, user_id: int, text: str) -> str:
        """Process an authorized message exactly once in this bot's database."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            receipt = self.db.execute(
                "INSERT INTO updates(id, actor) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
                (update_id, user_id))
            if not receipt.rowcount:
                return ""
            self.db.execute("SAVEPOINT command")
            try:
                reply = self._dispatch(update_id, text)
            except InvalidCommand as error:
                self.db.execute("ROLLBACK TO command")
                reply = "Ошибка · " + str(error)
            self.db.execute("RELEASE command")
            return reply

    def _job(self, job, *, editable=False):
        row = self.db.execute("SELECT * FROM cards WHERE id=?", (job,)).fetchone()
        if row is None:
            raise InvalidCommand("заявка не найдена. См. /jobs.")
        if editable and row["state"] in ("closed", "cancelled"):
            raise InvalidCommand("закрытую или отменённую заявку менять нельзя.")
        return row

    def _dispatch(self, update, text):
        if len(text.strip().splitlines()) > 1:
            raise InvalidCommand("отправляйте по одной команде в строке.")
        words = text.split()
        cmd = words[0].lower() if words else ""
        args = words[1:]
        if cmd in ("/start", "/help"):
            return HELP
        if cmd == "/new":
            require(len(args) >= 2, "/new 12000 Сборка")
            price = amount(args[0], args[1:])
            title = label(" ".join(args[1:]))
            job = self.db.execute(
                "INSERT INTO jobs(title,price,rate,partners) VALUES(?,?,?,?)",
                (title, price, self.rate, self.partners)).lastrowid
            return card(self._job(job))
        if cmd == "/jobs":
            require(len(args) <= 1, "/jobs 1")
            return self._list(number(args[0]) if args else 1)
        if cmd == "/history":
            require(1 <= len(args) <= 2, "/history 1")
            return self._history(number(args[0]), number(args[1]) if len(args) == 2 else 1)
        if cmd == "/report":
            require(len(args) <= 1, "/report ГГГГ-ММ")
            return self._report(args[0] if args else None)
        if cmd in ("/pay", "/cost", "/wage"):
            return self._entry(update, cmd[1:], args)
        if cmd == "/void":
            require(len(args) == 1, "/void 2")
            return self._void(update, number(args[0]))
        if cmd in ("/job", "/ready", "/work", "/close", "/cancel"):
            require(len(args) == 1, cmd + " 1")
            job = number(args[0])
            if cmd == "/job":
                return card(self._job(job))
            return self._change(job, cmd)
        raise InvalidCommand("неизвестная команда. Список — /help.")

    def _entry(self, update, kind, args):
        require(len(args) >= (2 if kind == "pay" else 3),
                f"/{kind} 1 500 пояснение")
        job, value = number(args[0]), amount(args[1], args[2:])
        row = self._job(job, editable=True)
        note = label(" ".join(args[2:])) if len(args) > 2 else ""
        if kind == "pay" and value > row["price"] - row["paid"]:
            raise InvalidCommand("платёж больше остатка по заявке.")
        entry = self.db.execute(
            "INSERT INTO entries(job,kind,amount,note,created_by) VALUES(?,?,?,?,?)",
            (job, kind, value, note, update)).lastrowid
        return f"Операция №{entry} · {TYPES[kind]} {money(value)}\n" + card(self._job(job))

    def _void(self, update, entry):
        row = self.db.execute("SELECT job FROM entries WHERE id=? AND voided_by IS NULL",
                              (entry,)).fetchone()
        if not row:
            raise InvalidCommand("операция не найдена или уже отменена.")
        job = row["job"]
        self._job(job, editable=True)
        self.db.execute("UPDATE entries SET voided_by=? WHERE id=?", (update, entry))
        return f"Операция №{entry} отменена.\n" + card(self._job(job))

    def _change(self, job, cmd):
        row = self._job(job, editable=True)
        if cmd == "/close":
            if row["state"] != "ready" or row["paid"] != row["price"]:
                raise InvalidCommand("для закрытия нужны /ready и полная оплата.")
            self.db.execute("UPDATE jobs SET state='closed',closed=CURRENT_TIMESTAMP WHERE id=?",
                            (job,))
        else:
            if cmd == "/cancel" and any(row[key] for key in ("paid", "costs", "wages")):
                raise InvalidCommand("есть действующие операции. Проверьте /history.")
            state = {"/ready": "ready", "/work": "work", "/cancel": "cancelled"}[cmd]
            if row["state"] == state:
                raise InvalidCommand("этот статус уже установлен.")
            self.db.execute("UPDATE jobs SET state=? WHERE id=?", (state, job))
        return card(self._job(job))

    def _list(self, page):
        rows = self.db.execute(
            """SELECT * FROM cards ORDER BY CASE state
               WHEN 'ready' THEN 0 WHEN 'work' THEN 1 WHEN 'closed' THEN 2 ELSE 3 END,
               id DESC LIMIT ? OFFSET ?""", (PAGE + 1, PAGE * (page - 1))).fetchall()
        if not rows:
            return "На этой странице нет заявок. Создать — /new 12000 Сборка."
        lines = [f"Заявки · стр. {page}"]
        for row in rows[:PAGE]:
            line = f"№{row['id']} · {STATES[row['state']]} · {row['title']}"
            if row["state"] in ("work", "ready"):
                line += " · остаток " + money(row["price"] - row["paid"])
            lines.append(line)
        if len(rows) > PAGE:
            lines.append(f"Далее /jobs {page + 1}")
        return "\n".join(lines)

    def _history(self, job, page):
        self._job(job)
        rows = self.db.execute(
            """SELECT e.*,u.created FROM entries e JOIN updates u ON e.created_by=u.id
               WHERE e.job=? ORDER BY e.id DESC LIMIT ? OFFSET ?""",
            (job, PAGE + 1, PAGE * (page - 1))).fetchall()
        if not rows:
            return "На этой странице нет операций."
        lines = [f"Операции по заявке №{job} · UTC · стр. {page}"]
        for row in rows[:PAGE]:
            state = "ОТМЕНА · " if row["voided_by"] is not None else ""
            lines.append(f"№{row['id']} · {row['created']} · {state}{TYPES[row['kind']]} "
                         f"{money(row['amount'])} {row['note']}".rstrip())
        if len(rows) > PAGE:
            lines.append(f"Далее /history {job} {page + 1}")
        return "\n".join(lines)

    def _report(self, month):
        if month and not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month):
            raise InvalidCommand("месяц укажите в формате ГГГГ-ММ.")
        query = "SELECT * FROM cards WHERE state='closed'"
        if month:
            query += " AND substr(closed,1,7)=?"
        totals = dict(paid=0, costs=0, wages=0)
        count = profit = reserve = 0
        shares = []
        for row in self.db.execute(query, (month,) if month else ()):
            count += 1
            for key in totals:
                totals[key] += row[key]
            split = result(row)
            profit += split.profit
            reserve += split.reserve
            for i, part in enumerate(split.shares):
                if i == len(shares):
                    shares.append(0)
                shares[i] += part
        lines = [f"Закрыто заявок · {count} · {month or 'всё время'}",
                 "Получено " + money(totals["paid"]),
                 "Расходы " + money(totals["costs"]),
                 "Зарплата " + money(totals["wages"])]
        lines.extend(breakdown(Result(profit, reserve, tuple(shares))))
        return "\n".join(lines)
