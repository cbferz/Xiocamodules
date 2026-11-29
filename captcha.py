# XiocaModules — CAPTCHA для новых участников
# Совместимо с API модулей Xioca UserBot.
# Важно: для обработки callback от обычных участников требуется узкое разрешение
# префикса xcap: в xioca/bot/events.py (см. README.md).

import asyncio
import html
import logging
import random
import time
import uuid

from pyrogram import Client, types

from .. import loader


@loader.module(author="cbferz", version=1)
class CaptchaMod(loader.Module):
    """Капча для новых участников групп и супергрупп."""

    NAMESPACE = "xiocamodules.captcha"
    RETRY_SECONDS = 600
    MAX_ERRORS = 3
    CALLBACK_PREFIX = "xcap:"

    def __init__(self):
        self.app = None
        self._lock = asyncio.Lock()

    def _sessions(self):
        return self.db.get(self.NAMESPACE, "sessions", {}) or {}

    def _save_sessions(self, sessions):
        self.db.set(self.NAMESPACE, "sessions", sessions)

    @staticmethod
    def _key(chat_id, user_id):
        return f"{chat_id}:{user_id}"

    async def on_load(self, app: Client):
        self.app = app
        self.start_loop("captcha_retry_worker")
        logging.info("CaptchaMod загружен")

    async def on_unload(self):
        self.stop_loop("captcha_retry_worker")
        logging.info("CaptchaMod выгружен")

    async def watcher_captcha_new_members(self, app: Client, message: types.Message):
        if not message or not message.new_chat_members:
            return
        if message.chat.type not in ("group", "supergroup"):
            return

        for member in message.new_chat_members:
            if member.is_bot or member.is_self:
                continue
            try:
                await self._begin_challenge(
                    app,
                    message.chat.id,
                    member.id,
                    reply_to_message_id=message.id,
                )
            except Exception:
                logging.exception("Не удалось запустить капчу для %s", member.id)

    async def _begin_challenge(self, app, chat_id, user_id, reply_to_message_id=None):
        # Ограничиваем участника до прохождения проверки.
        await app.restrict_chat_member(
            chat_id,
            user_id,
            permissions=types.ChatPermissions(
                can_send_messages=False,
                can_send_media_messages=False,
                can_send_polls=False,
                can_send_other_messages=False,
                can_add_web_page_previews=False,
                can_change_info=False,
                can_invite_users=False,
                can_pin_messages=False,
            ),
        )

        sessions = self._sessions()
        key = self._key(chat_id, user_id)
        previous = sessions.get(key, {})
        session = {
            "chat_id": int(chat_id),
            "user_id": int(user_id),
            "errors": int(previous.get("errors", 0)),
            "nonce": uuid.uuid4().hex[:10],
            "correct": random.randrange(8),
            "retry_at": 0,
            "created_at": int(time.time()),
        }
        sessions[key] = session
        self._save_sessions(sessions)
        await self._send_challenge(app, session, reply_to_message_id)

    async def _send_challenge(self, app, session, reply_to_message_id=None):
        chat_id = int(session["chat_id"])
        user_id = int(session["user_id"])
        mention = f'<a href="tg://user?id={user_id}">участник</a>'
        text = (
            f"🛡 <b>Проверка нового участника</b>\n\n"
            f"{mention}, чтобы получить возможность писать в чат, "
            f"нажмите правильную кнопку из восьми.\n"
            f"Ошибок: <b>{session['errors']}/{self.MAX_ERRORS}</b>."
        )
        buttons = []
        for row_start in range(0, 8, 4):
            row = []
            for index in range(row_start, row_start + 4):
                row.append({
                    "text": str(index + 1),
                    "callback": (
                        f"{self.CALLBACK_PREFIX}{chat_id}:"
                        f"{user_id}:{session['nonce']}:{index}"
                    ),
                })
            buttons.append(row)

        sent = await app.send_message(
            chat_id,
            text,
            reply_to_message_id=reply_to_message_id,
            parse_mode="html",
            disable_web_page_preview=True,
        )
        await self.inline_form(sent, text=text, buttons=buttons, title="Проверка участника")

    @loader.on_bot(lambda self, app, call: bool(
        getattr(call, "data", None)
        and call.data.startswith("xcap:")
    ))
    async def captcha_callback_handler(self, app: Client, call):
        try:
            _, chat_id, user_id, nonce, selected = call.data.split(":", 4)
            chat_id, user_id, selected = int(chat_id), int(user_id), int(selected)
        except (ValueError, AttributeError):
            return await call.answer("Кнопка проверки недействительна.", show_alert=True)

        if not call.from_user or call.from_user.id != user_id:
            return await call.answer("Эта проверка предназначена другому участнику.", show_alert=True)

        async with self._lock:
            sessions = self._sessions()
            key = self._key(chat_id, user_id)
            session = sessions.get(key)
            if not session or session.get("nonce") != nonce:
                return await call.answer("Эта капча уже неактуальна. Дождитесь нового сообщения.", show_alert=True)

            if int(session.get("retry_at", 0)) > int(time.time()):
                left = int(session["retry_at"]) - int(time.time())
                return await call.answer(
                    f"Новая попытка будет доступна через {max(1, (left + 59) // 60)} мин.",
                    show_alert=True,
                )

            if selected == int(session["correct"]):
                sessions.pop(key, None)
                self._save_sessions(sessions)
                chat = await self.app.get_chat(chat_id)
                await self.app.restrict_chat_member(
                    chat_id,
                    user_id,
                    permissions=chat.permissions or types.ChatPermissions(),
                )
                try:
                    await call.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
                return await call.answer("Проверка пройдена. Теперь вы можете писать в чат.")

            session["errors"] = int(session.get("errors", 0)) + 1
            if session["errors"] >= self.MAX_ERRORS:
                sessions.pop(key, None)
                self._save_sessions(sessions)
                await self.app.ban_chat_member(chat_id, user_id)
                try:
                    await call.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
                await call.answer("Три ошибки. Вы заблокированы в этом чате.", show_alert=True)
                return

            session["retry_at"] = int(time.time()) + self.RETRY_SECONDS
            # Инвалидируем старые кнопки до следующего сообщения.
            session["nonce"] = uuid.uuid4().hex[:10]
            self._save_sessions(sessions)
            try:
                await call.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await call.answer(
                f"Неверный ответ. Попытка {session['errors']}/{self.MAX_ERRORS}. "
                "Следующая капча придёт через 10 минут.",
                show_alert=True,
            )

    @loader.loop(interval=15, autostart=True)
    async def captcha_retry_worker(self):
        if not self.app:
            return
        now = int(time.time())
        sessions = self._sessions()
        changed = False

        for key, session in list(sessions.items()):
            retry_at = int(session.get("retry_at", 0))
            if not retry_at or retry_at > now:
                continue

            # Сразу переносим срок, чтобы параллельный проход не создал дубликат.
            session["retry_at"] = 0
            session["nonce"] = uuid.uuid4().hex[:10]
            session["correct"] = random.randrange(8)
            sessions[key] = session
            changed = True
            try:
                await self._send_challenge(self.app, session)
            except Exception:
                logging.exception("Не удалось отправить повторную капчу для %s", key)
                session["retry_at"] = int(time.time()) + 60

        if changed:
            self._save_sessions(sessions)
