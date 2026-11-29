# XiocaModules — CAPTCHA для новых участников
# Весь код модуля и его callback-маршрутизация находятся в этом репозитории.
# Модуль не требует правок исходников Xioca.

import asyncio
import copy
import logging
import random
import time
import uuid

from aiogram import F
from aiogram.types import CallbackQuery as AiogramCallbackQuery
from pyrogram import Client, enums, types

from .. import loader


@loader.module(author="cbferz", version=2)
class CaptchaMod(loader.Module):
    """Капча для новых участников групп и супергрупп."""

    NAMESPACE = "xiocamodules.captcha"
    RETRY_SECONDS = 600
    MAX_ERRORS = 3
    CALLBACK_PREFIX = "xcap:"
    PERMISSION_FIELDS = (
        "can_send_messages",
        "can_send_media_messages",
        "can_send_polls",
        "can_send_other_messages",
        "can_add_web_page_previews",
        "can_change_info",
        "can_invite_users",
        "can_pin_messages",
    )

    def __init__(self):
        self.app = None
        self._lock = asyncio.Lock()
        self._callback_observer = None
        self._callback_handler_ref = None

    def _sessions(self):
        return copy.deepcopy(
            self.db.get(self.NAMESPACE, "sessions", {}) or {}
        )

    def _save_sessions(self, sessions):
        self.db.set(self.NAMESPACE, "sessions", sessions)

    @staticmethod
    def _key(chat_id, user_id):
        return f"{chat_id}:{user_id}"

    @classmethod
    def _permissions_to_data(cls, permissions):
        # Если в чате не заданы отдельные ограничения по умолчанию,
        # Telegram трактует это как разрешённые обычные действия участников.
        if permissions is None:
            return {field: True for field in cls.PERMISSION_FIELDS}
        return {
            field: bool(getattr(permissions, field, False))
            for field in cls.PERMISSION_FIELDS
        }

    @classmethod
    def _permissions_from_data(cls, data):
        values = data or {field: True for field in cls.PERMISSION_FIELDS}
        return types.ChatPermissions(**{
            field: bool(values.get(field, False))
            for field in cls.PERMISSION_FIELDS
        })

    async def on_load(self, app: Client):
        self.app = app

        # В Xioca общий callback-хендлер отклоняет callback от неразрешённых
        # пользователей. Ставим собственный узкий обработчик xcap: перед ним,
        # не меняя ни одного файла или настройки самой Xioca.
        manager = getattr(getattr(self, "all_modules", None), "bot_manager", None)
        dispatcher = getattr(manager, "_dp", None)
        observer = getattr(dispatcher, "callback_query", None)
        if observer is None:
            raise RuntimeError(
                "Не найден callback-диспетчер Xioca. "
                "Проверьте совместимость версии Xioca."
            )

        self._callback_observer = observer
        self._callback_handler_ref = self._handle_captcha_update
        observer.register(
            self._callback_handler_ref,
            F.data.startswith(self.CALLBACK_PREFIX),
        )
        # Aiogram вызывает первый совпавший обработчик; переносим наш фильтр
        # перед общим обработчиком доступа Xioca.
        registered = observer.handlers.pop()
        observer.handlers.insert(0, registered)

        self.start_loop("captcha_retry_worker")
        logging.info("CaptchaMod v2 загружен; callback xcap: зарегистрирован")

    async def on_unload(self):
        self.stop_loop("captcha_retry_worker")
        if self._callback_observer and self._callback_handler_ref:
            self._callback_observer.handlers[:] = [
                handler for handler in self._callback_observer.handlers
                if handler.callback != self._callback_handler_ref
            ]
        self._callback_observer = None
        self._callback_handler_ref = None
        logging.info("CaptchaMod выгружен")

    async def watcher_captcha_new_members(self, app: Client, message: types.Message):
        if not message or not message.new_chat_members:
            return
        if message.chat.type not in (enums.ChatType.GROUP, enums.ChatType.SUPERGROUP):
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
        # Сохраняем именно стандартные разрешения чата до ограничения участника.
        chat = await app.get_chat(chat_id)
        default_permissions = self._permissions_to_data(chat.permissions)

        await app.restrict_chat_member(
            chat_id,
            user_id,
            permissions=types.ChatPermissions(**{
                field: False for field in self.PERMISSION_FIELDS
            }),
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
            "default_permissions": default_permissions,
        }
        sessions[key] = session
        self._save_sessions(sessions)
        await self._send_challenge(app, session, reply_to_message_id)

    async def _send_challenge(self, app, session, reply_to_message_id=None):
        chat_id = int(session["chat_id"])
        user_id = int(session["user_id"])
        mention = f'<a href="tg://user?id={user_id}">участник</a>'
        text = (
            "🛡 <b>Проверка нового участника</b>\n\n"
            f"{mention}, чтобы получить возможность писать в чат, "
            "нажмите правильную кнопку из восьми.\n"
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
            parse_mode=enums.ParseMode.HTML,
            disable_web_page_preview=True,
        )
        await self.inline_form(
            sent,
            text=text,
            buttons=buttons,
            title="Проверка участника",
            alert=False,
        )

    async def _handle_captcha_update(self, call: AiogramCallbackQuery):
        """Прямой aiogram callback-хендлер для кнопок xcap:."""
        try:
            _, chat_id, user_id, nonce, selected = call.data.split(":", 4)
            chat_id, user_id, selected = int(chat_id), int(user_id), int(selected)
            if selected not in range(8):
                raise ValueError("invalid button index")
        except (ValueError, AttributeError):
            await call.answer("Кнопка проверки недействительна.", show_alert=True)
            return

        if not call.from_user or call.from_user.id != user_id:
            await call.answer(
                "Эта проверка предназначена другому участнику.",
                show_alert=True,
            )
            return

        async with self._lock:
            sessions = self._sessions()
            key = self._key(chat_id, user_id)
            session = sessions.get(key)
            if not session or session.get("nonce") != nonce:
                await call.answer(
                    "Эта капча уже неактуальна. Дождитесь нового сообщения.",
                    show_alert=True,
                )
                return

            now = int(time.time())
            retry_at = int(session.get("retry_at", 0))
            if retry_at > now:
                left = retry_at - now
                await call.answer(
                    f"Новая попытка будет доступна через {max(1, (left + 59) // 60)} мин.",
                    show_alert=True,
                )
                return

            if selected == int(session["correct"]):
                # Сначала возвращаем стандартные разрешения чата, и только
                # после успешного API-вызова удаляем сессию проверки.
                await self.app.restrict_chat_member(
                    chat_id,
                    user_id,
                    permissions=self._permissions_from_data(
                        session.get("default_permissions")
                    ),
                )
                sessions.pop(key, None)
                self._save_sessions(sessions)
                try:
                    if call.message:
                        await call.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    logging.debug("Не удалось убрать клавиатуру пройденной капчи", exc_info=True)
                await call.answer("Проверка пройдена. Теперь вы можете писать в чат.")
                return

            session["errors"] = int(session.get("errors", 0)) + 1
            if session["errors"] >= self.MAX_ERRORS:
                await self.app.ban_chat_member(chat_id, user_id)
                sessions.pop(key, None)
                self._save_sessions(sessions)
                try:
                    if call.message:
                        await call.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    logging.debug("Не удалось убрать клавиатуру после блокировки", exc_info=True)
                await call.answer(
                    "Три ошибки. Вы заблокированы в этом чате.",
                    show_alert=True,
                )
                return

            session["retry_at"] = now + self.RETRY_SECONDS
            # Сразу делаем предыдущие кнопки недействительными.
            session["nonce"] = uuid.uuid4().hex[:10]
            sessions[key] = session
            self._save_sessions(sessions)
            try:
                if call.message:
                    await call.message.edit_reply_markup(reply_markup=None)
            except Exception:
                logging.debug("Не удалось убрать клавиатуру после ошибки", exc_info=True)
            await call.answer(
                f"Неверный ответ. Попытка {session['errors']}/{self.MAX_ERRORS}. "
                "Следующая капча придёт через 10 минут.",
                show_alert=True,
            )

    @loader.loop(interval=10, autostart=True)
    async def captcha_retry_worker(self):
        if not self.app:
            return

        async with self._lock:
            now = int(time.time())
            sessions = self._sessions()
            due = [
                (key, session)
                for key, session in sessions.items()
                if int(session.get("retry_at", 0)) and int(session["retry_at"]) <= now
            ]

            for key, session in due:
                # Обновляем nonce и сохраняем до отправки: повторный проход
                # не сможет создать вторую копию одной и той же капчи.
                session["retry_at"] = 0
                session["nonce"] = uuid.uuid4().hex[:10]
                session["correct"] = random.randrange(8)
                sessions[key] = session
                self._save_sessions(sessions)

                try:
                    await self._send_challenge(self.app, session)
                except Exception:
                    logging.exception("Не удалось отправить повторную капчу для %s", key)
                    session["retry_at"] = int(time.time()) + 60
                    sessions[key] = session
                    self._save_sessions(sessions)
