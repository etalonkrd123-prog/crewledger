"""Private Telegram interface for a single shared CrewLedger database."""

import json
import os
import re
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


def configuration(env):
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"[1-9][0-9]*:[A-Za-z0-9_-]+", token):
        raise ValueError("Проверьте TELEGRAM_BOT_TOKEN.")
    ids = [part.strip() for part in env.get("OWNER_IDS", "").split(",")]
    if not all(re.fullmatch(r"[1-9][0-9]{0,18}", part) for part in ids):
        raise ValueError("Укажите в OWNER_IDS положительные числовые ID через запятую.")
    path = env.get("DB_PATH", "").strip() or "data/crewledger.db"
    return token, {int(part) for part in ids}, Path(path)


def split_settings(env):
    def setting(key, default, low, high):
        raw = env.get(key, str(default)).strip()
        if not re.fullmatch(r"[0-9]{1,3}", raw) or not low <= int(raw) <= high:
            raise ValueError(f"{key} — целое число от {low} до {high}.")
        return int(raw)

    return setting("RESERVE_PCT", 10, 0, 100), setting("PARTNERS", 2, 1, 10)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class TelegramError(Exception):
    """Contains no request URL, message text, recipient ID or error body."""

    def __init__(self, status, delay=0):
        super().__init__(status)
        self.status = status
        self.delay = delay

    @property
    def transient(self):
        return self.status in (408, 429) or 500 <= self.status < 600


class Telegram:
    def __init__(self, token):
        self._url = f"https://api.telegram.org/bot{token}/"
        self._opener = build_opener(NoRedirect())

    def __call__(self, method, **params):
        request = Request(self._url + method, data=json.dumps(params).encode(),
                          headers={"Content-Type": "application/json"})
        try:
            try:
                response = self._opener.open(request, timeout=45)
            except HTTPError as exc:
                response = exc
            with response:
                status = response.code
                try:
                    body = json.load(response)
                except ValueError:
                    raise TelegramError(status if status >= 400 else 502) from None
        except (OSError, HTTPException):
            raise TelegramError(503) from None
        if not isinstance(body, dict):
            raise TelegramError(502)
        if status != 200 or body.get("ok") is not True:
            delay = body.get("parameters", {}).get("retry_after", 0)
            raise TelegramError(body.get("error_code", status), delay)
        return body["result"]


def private_message(update, owners):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    user = sender.get("id")
    text = message.get("text")
    if (chat.get("type") == "private" and type(user) is int and user in owners
            and chat.get("id") == user and sender.get("is_bot") is False
            and not any(k in message for k in (
                "sender_chat", "forward_origin", "forward_date", "via_bot", "business_connection_id"))
            and isinstance(text, str) and text.strip()):
        return user, text
    return None


def send_reply(api, user, text):
    # Even supplementary Unicode characters fit the Telegram length limit.
    if len(text) > 8000:
        text = text[:7950] + "\n… Ответ сокращён. Уточните запрос."
    for start in range(0, len(text), 2000):
        part = text[start:start + 2000]
        if not part.strip():
            continue
        for attempt in range(3):
            try:
                api("sendMessage", chat_id=user, text=part, protect_content=True,
                    link_preview_options={"is_disabled": True})
                break
            except TelegramError as exc:
                if exc.status in (401, 404):
                    raise
                if exc.transient:
                    time.sleep(max(exc.delay, 2 ** attempt))
                    if attempt < 2:
                        continue
                print("Ответ не доставлен. Проверьте записи в журнале.", file=sys.stderr)
                return


def poll(api, ledger, owners):
    offset = None
    backoff = 1
    while True:
        params = {"timeout": 30, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        try:
            updates = api("getUpdates", **params)
        except TelegramError as exc:
            if not exc.transient:
                raise
            time.sleep(max(backoff, exc.delay))
            backoff = min(60, backoff * 2)
            continue

        backoff = 1
        # The successful poll acknowledged the previous batch. After a long
        # idle period Telegram may start a new sequence of update IDs.
        offset = None
        for update in updates:
            uid = update["update_id"]
            if offset is not None and uid < offset:
                continue
            message = private_message(update, owners)
            if message:
                user, text = message
                reply = ledger.handle(uid, user, text)
                if reply:
                    send_reply(api, user, reply)
            # Never acknowledge a command before its database transaction.
            offset = uid + 1


def main():
    from ledger import Ledger

    try:
        token, owners, path = configuration(os.environ)
        rate, partners = split_settings(os.environ)
    except ValueError as exc:
        sys.exit(str(exc))
    os.umask(0o077)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with Ledger(str(path), rate=rate, partners=partners) as ledger:
            poll(Telegram(token), ledger, owners)
    except KeyboardInterrupt:
        return
    except TelegramError:
        sys.exit("Telegram отклонил запрос. Проверьте токен, webhook и другие копии бота.")
    except Exception:
        sys.exit("Бот остановлен. Проверьте базу данных и настройки запуска.")


if __name__ == "__main__":
    main()
