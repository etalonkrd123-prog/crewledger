"""Try the workflow with fictional data, no credentials and no disk database."""

from ledger import Ledger

SCENARIO = (
    "/new 12000 Сборка шкафа",
    "/pay 1 8000 аванс",
    "/cost 1 1500 фурнитура",
    "/wage 1 2500 сборщик",
    "/job 1",
    "/ready 1",
    "/pay 1 4000 расчёт",
    "/close 1",
    "/report",
)


def main():
    print("CrewLedger · пример в памяти\n")
    with Ledger(":memory:") as ledger:
        for index, command in enumerate(SCENARIO, 1):
            print("›", command)
            reply = ledger.handle(index, 1, command)
            if reply.startswith("Ошибка"):
                raise RuntimeError(reply)
            if command in ("/job 1", "/report"):
                print(reply, end="\n\n")


if __name__ == "__main__":
    main()
