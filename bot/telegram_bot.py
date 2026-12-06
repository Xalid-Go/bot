from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

import httpx

from bot.config import TARGET_PROFILES, AppConfig, TargetProfile
from bot.crypto_store import EncryptedStore
from bot.llm_client import CrowLLMClient, LLMGenerationError

logger = logging.getLogger("rabok.tg")

_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
_LATIN_RE = re.compile(r"[a-zA-Z]")
_TARGETS_PIPE = "adriana|ddbb|mike|xaiid"
_TARGETS_HINT = "adriana, ddbb, mike или xaiid"


@dataclass
class PendingBatch:
    chat_id: int
    business_connection_id: str
    messages: List[str] = field(default_factory=list)
    timer_task: Optional[asyncio.Task[None]] = None


def extract_message_text(msg: Dict[str, Any]) -> Optional[str]:
    """Extract readable text or safe media placeholder from a Telegram message object."""
    text = (msg.get("text") or "").strip()
    if text:
        return text

    caption = (msg.get("caption") or "").strip()
    if msg.get("photo"):
        return f"[Отправил(а) фото с подписью]: {caption}" if caption else "[Отправил(а) фото]"
    if msg.get("voice"):
        return "[Отправил(а) голосовое сообщение]"
    if msg.get("video_note"):
        return "[Отправил(а) видеокружочек]"
    if msg.get("video"):
        return f"[Отправил(а) видео с подписью]: {caption}" if caption else "[Отправил(а) видео]"
    if msg.get("animation"):
        return f"[Отправил(а) гифку]: {caption}" if caption else "[Отправил(а) гифку]"
    if msg.get("sticker"):
        emoji = (msg["sticker"].get("emoji") or "").strip()
        return f"[Отправил(а) стикер {emoji}]".strip()
    if msg.get("document"):
        return f"[Отправил(а) файл]: {caption}" if caption else "[Отправил(а) файл]"
    if caption:
        return caption
    return None


def should_expect_cyrillic(incoming_text: str) -> bool:
    """Require Cyrillic output unless partner explicitly wrote in Latin without Cyrillic."""
    has_cyr = bool(_CYRILLIC_RE.search(incoming_text))
    has_lat = bool(_LATIN_RE.search(incoming_text))
    if has_lat and not has_cyr and not incoming_text.startswith("["):
        return False
    return True


class TelegramBusinessBot:
    """Telegram Business AI bot with strict 3-user whitelist, AES-256-GCM memory, and DM controls."""

    def __init__(
        self,
        config: AppConfig,
        store: EncryptedStore,
        llm: CrowLLMClient,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.config = config
        self.store = store
        self.llm = llm
        self._owns_client = http_client is None
        self._tg_client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(45.0, connect=10.0)
        )
        self._api_base = f"https://api.telegram.org/bot{config.bot_token}"
        self._chat_locks: Dict[str, asyncio.Lock] = {
            p.slug: asyncio.Lock() for p in TARGET_PROFILES
        }
        self._pending: Dict[str, PendingBatch] = {}
        self._sent_ids: Deque[Tuple[int, int]] = deque(maxlen=250)
        self._sent_ids_set: Set[Tuple[int, int]] = set()
        self._offset: int = 0
        self._running: bool = False

    async def close(self) -> None:
        self._running = False
        for batch in list(self._pending.values()):
            if batch.timer_task and not batch.timer_task.done():
                batch.timer_task.cancel()
        self._pending.clear()
        if self._owns_client:
            await self._tg_client.aclose()

    def _remember_sent_id(self, chat_id: int, message_id: Optional[int]) -> None:
        if message_id is None:
            return
        key = (int(chat_id), int(message_id))
        if len(self._sent_ids) == self._sent_ids.maxlen:
            oldest = self._sent_ids.popleft()
            self._sent_ids_set.discard(oldest)
        self._sent_ids.append(key)
        self._sent_ids_set.add(key)

    def _consume_sent_id(self, chat_id: int, message_id: Optional[int]) -> bool:
        if message_id is None:
            return False
        key = (int(chat_id), int(message_id))
        if key in self._sent_ids_set:
            self._sent_ids_set.discard(key)
            return True
        return False

    def _get_owner_id(self) -> Optional[int]:
        if self.config.owner_id is not None:
            return self.config.owner_id
        stored = self.store.get_kv("owner_id")
        return int(stored) if stored is not None else None

    async def tg_call(self, method: str, payload: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self._api_base}/{method}"
        resp = await self._tg_client.post(url, json=payload or {})
        data = resp.json()
        if not data.get("ok"):
            desc = data.get("description", "unknown Telegram error")
            raise RuntimeError(f"Telegram API {method} failed: {desc}")
        return data.get("result")

    async def send_dm(self, chat_id: int, text: str) -> None:
        try:
            await self.tg_call("sendMessage", {"chat_id": chat_id, "text": text})
        except Exception as exc:
            logger.warning("Failed to send owner DM: %s", type(exc).__name__)

    async def send_business_reply(
        self, chat_id: int, business_connection_id: str, text: str
    ) -> Optional[int]:
        result = await self.tg_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "business_connection_id": business_connection_id,
                "text": text,
            },
        )
        message_id = result.get("message_id") if isinstance(result, dict) else None
        self._remember_sent_id(chat_id, message_id)
        return message_id

    def _get_paused_set(self) -> Set[str]:
        raw = self.store.get_kv("paused_profiles", default=[])
        return set(raw) if isinstance(raw, list) else set()

    def _set_paused_set(self, paused: Set[str]) -> None:
        self.store.set_kv("paused_profiles", sorted(paused))

    def _is_paused(self, slug: str) -> bool:
        paused = self._get_paused_set()
        return "all" in paused or slug in paused

    def _get_effective_prompt(self, profile: TargetProfile) -> str:
        custom_prompts = self.store.get_kv("custom_prompts", default={}) or {}
        base = custom_prompts.get(profile.slug) or profile.default_prompt
        custom_rules = self.store.get_kv("custom_rules", default={}) or {}
        rules = custom_rules.get(profile.slug) or []
        if not rules:
            return base
        rules_block = "\n".join(f"- {r}" for r in rules)
        return f"{base}\n\nДополнительные обязательные указания владельца:\n{rules_block}"

    def _get_effective_models(self, profile: TargetProfile) -> List[str]:
        custom_models = self.store.get_kv("custom_models", default={}) or {}
        override = custom_models.get(profile.slug)
        defaults = list(self.config.model_cascades[profile.slug])
        if not override:
            return defaults
        deduped = [override] + [m for m in defaults if m != override]
        return deduped

    async def process_update(self, update: Dict[str, Any]) -> None:
        if "business_connection" in update:
            await self._handle_business_connection(update["business_connection"])
            return
        if "business_message" in update:
            await self._handle_business_message(update["business_message"])
            return
        if "message" in update:
            await self._handle_direct_message(update["message"])

    async def _handle_business_connection(self, conn: Dict[str, Any]) -> None:
        user = conn.get("user") or {}
        user_id = user.get("id")
        if user_id is None:
            return

        current_owner = self._get_owner_id()
        if current_owner is not None and int(user_id) != current_owner:
            logger.warning("Ignored unauthorized business_connection attempt")
            return

        if current_owner is None and self.config.owner_id is None:
            self.store.set_kv("owner_id", int(user_id))
            logger.info("Bound owner_id from initial business_connection")

        rights = conn.get("rights") or {}
        can_reply = rights.get("can_reply")
        if can_reply is None:
            can_reply = conn.get("can_reply", True)
        can_read = bool(rights.get("can_read_messages", False))
        is_enabled = bool(conn.get("is_enabled", True))

        conn_info = {
            "id": conn.get("id"),
            "user_id": int(user_id),
            "user_chat_id": conn.get("user_chat_id"),
            "is_enabled": is_enabled,
            "can_reply": bool(can_reply),
            "can_read_messages": can_read,
        }
        self.store.set_kv("business_connection", conn_info)
        logger.info("Updated business_connection enabled=%s can_reply=%s", is_enabled, can_reply)

        notify_chat_id = conn.get("user_chat_id") or int(user_id)
        if is_enabled and can_reply:
            targets_bullets = "\n".join(f"• {p.display_name}" for p in TARGET_PROFILES)
            await self.send_dm(
                notify_chat_id,
                f"✅ Telegram Business подключён! Работаю строго с белым списком:\n"
                f"{targets_bullets}\n\n"
                "Команды управления: /status, /help",
            )
        elif is_enabled and not can_reply:
            await self.send_dm(
                notify_chat_id,
                "⚠️ Business подключён, но у бота нет права отвечать (can_reply=false). "
                "Разреши отправку сообщений в настройках Telegram Business → Чат-боты.",
            )
        else:
            await self.send_dm(notify_chat_id, "⏸ Telegram Business подключение отключено.")

    async def _handle_business_message(self, msg: Dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return

        business_connection_id = msg.get("business_connection_id")
        if not business_connection_id:
            return

        sender = msg.get("from") or {}
        sender_id = sender.get("id")
        chat_id = chat.get("id")
        message_id = msg.get("message_id")
        if sender_id is None or chat_id is None:
            return

        owner_id = self._get_owner_id()
        chat_username = (chat.get("username") or "").lstrip("@").lower()
        sender_username = (sender.get("username") or "").lstrip("@").lower()

        # Case A: Outgoing message from the business account owner
        is_from_owner = (
            owner_id is not None and int(sender_id) == owner_id
        ) or (int(sender_id) != int(chat_id))
        if is_from_owner:
            if self._consume_sent_id(int(chat_id), message_id):
                return
            profile = self.config.profiles_by_username.get(chat_username)
            if profile is None:
                return
            text = extract_message_text(msg)
            if text:
                self.store.append_message(profile.slug, "assistant", text, source="owner_manual")
                logger.info("Recorded manual owner message for profile=%s", profile.slug)
            return

        # Case B: Incoming message from chat partner -> STRICT WHITELIST ONLY
        lookup_username = sender_username or chat_username
        profile = self.config.profiles_by_username.get(lookup_username)
        if profile is None:
            return

        conn_info = self.store.get_kv("business_connection") or {}
        if conn_info and conn_info.get("id") == business_connection_id:
            if not conn_info.get("is_enabled", True) or not conn_info.get("can_reply", True):
                logger.warning("Skipping reply for profile=%s: business rights disabled", profile.slug)
                return

        if self._is_paused(profile.slug):
            logger.info("Ignored incoming message while paused for profile=%s", profile.slug)
            return

        text = extract_message_text(msg)
        if not text:
            return

        # Remember latest chat_id + connection_id for /say command
        known_chats = self.store.get_kv("known_chats", default={}) or {}
        known_chats[profile.slug] = {
            "chat_id": int(chat_id),
            "business_connection_id": business_connection_id,
            "last_message_id": message_id,
        }
        self.store.set_kv("known_chats", known_chats)

        # Mark incoming message read if allowed (best effort)
        if conn_info.get("can_read_messages") and message_id is not None:
            try:
                await self.tg_call(
                    "readBusinessMessage",
                    {
                        "business_connection_id": business_connection_id,
                        "chat_id": int(chat_id),
                        "message_id": int(message_id),
                    },
                )
            except Exception:
                pass

        await self._enqueue_debounced(profile, int(chat_id), business_connection_id, text)

    async def _enqueue_debounced(
        self,
        profile: TargetProfile,
        chat_id: int,
        business_connection_id: str,
        text: str,
    ) -> None:
        batch = self._pending.get(profile.slug)
        if batch is None:
            batch = PendingBatch(
                chat_id=chat_id,
                business_connection_id=business_connection_id,
            )
            self._pending[profile.slug] = batch

        batch.chat_id = chat_id
        batch.business_connection_id = business_connection_id
        batch.messages.append(text)

        if batch.timer_task and not batch.timer_task.done():
            batch.timer_task.cancel()

        if self.config.debounce_seconds <= 0:
            await self._flush_profile_batch(profile)
            return

        async def _delayed() -> None:
            try:
                await asyncio.sleep(self.config.debounce_seconds)
                await self._flush_profile_batch(profile)
            except asyncio.CancelledError:
                return

        batch.timer_task = asyncio.create_task(_delayed())

    async def _flush_profile_batch(self, profile: TargetProfile) -> None:
        lock = self._chat_locks[profile.slug]
        async with lock:
            batch = self._pending.pop(profile.slug, None)
            if not batch or not batch.messages:
                return

            if self._is_paused(profile.slug):
                return

            combined_text = "\n".join(batch.messages).strip()
            if not combined_text:
                return

            self.store.append_message(profile.slug, "user", combined_text, source="partner")

            try:
                await self.tg_call(
                    "sendChatAction",
                    {
                        "chat_id": batch.chat_id,
                        "business_connection_id": batch.business_connection_id,
                        "action": "typing",
                    },
                )
            except Exception:
                pass

            history = self.store.get_history(profile.slug)
            system_prompt = self._get_effective_prompt(profile)
            models = self._get_effective_models(profile)
            api_key = self.config.api_keys[profile.slug]
            temperature = 0.8 if profile.slug == "adriana" else 0.95
            expect_cyrillic = should_expect_cyrillic(combined_text)

            try:
                result = await self.llm.generate_reply(
                    api_key=api_key,
                    models=models,
                    system_prompt=system_prompt,
                    history=history,
                    temperature=temperature,
                    expect_cyrillic=expect_cyrillic,
                )
            except LLMGenerationError as exc:
                logger.error("LLM failed for profile=%s: %s", profile.slug, exc)
                return

            try:
                await self.send_business_reply(
                    chat_id=batch.chat_id,
                    business_connection_id=batch.business_connection_id,
                    text=result.text,
                )
                self.store.append_message(profile.slug, "assistant", result.text, source="bot")
                logger.info("Replied profile=%s model=%s", profile.slug, result.model_used)
            except Exception as exc:
                logger.error("Failed to send business reply for profile=%s: %s", profile.slug, exc)

    async def _handle_direct_message(self, msg: Dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            return

        sender = msg.get("from") or {}
        sender_id = sender.get("id")
        chat_id = chat.get("id")
        text = (msg.get("text") or "").strip()
        if sender_id is None or chat_id is None or not text:
            return

        owner_id = self._get_owner_id()
        if owner_id is None:
            if text.startswith("/start") or text.startswith("/id"):
                await self.send_dm(
                    int(chat_id),
                    f"Твой Telegram ID: {sender_id}\n\n"
                    "Чтобы защитить панель управления:\n"
                    f"1) Пропиши OWNER_ID={sender_id} в переменных окружения (на Infrlo / в .env), ИЛИ\n"
                    "2) Просто подключи бота в Настройки → Telegram Business → Чат-боты — владелец привяжется автоматически.",
                )
            return

        if int(sender_id) != owner_id:
            return

        parts = text.split(maxsplit=2)
        cmd = parts[0].split("@")[0].lower()

        if cmd in ("/start", "/help"):
            await self.send_dm(int(chat_id), self._format_help())
        elif cmd == "/id":
            await self.send_dm(int(chat_id), f"Твой OWNER_ID: {owner_id}")
        elif cmd == "/status":
            await self.send_dm(int(chat_id), self._format_status())
        elif cmd == "/pause":
            await self._cmd_pause(int(chat_id), parts[1] if len(parts) > 1 else "all", pause=True)
        elif cmd == "/resume":
            await self._cmd_pause(int(chat_id), parts[1] if len(parts) > 1 else "all", pause=False)
        elif cmd == "/clear":
            await self._cmd_clear(int(chat_id), parts[1] if len(parts) > 1 else "")
        elif cmd == "/wipe":
            self.store.wipe_sensitive_data(keep_owner_and_connection=True)
            await self.send_dm(
                int(chat_id),
                "🧹 Все зашифрованные переписки, кастомные промпты, правила и модели полностью удалены (SQLite VACUUM выполнен).",
            )
        elif cmd == "/prompt":
            await self._cmd_prompt(int(chat_id), parts)
        elif cmd == "/rule":
            await self._cmd_rule(int(chat_id), parts)
        elif cmd == "/model":
            await self._cmd_model(int(chat_id), parts)
        elif cmd == "/say":
            await self._cmd_say(int(chat_id), parts)
        else:
            await self.send_dm(
                int(chat_id),
                "Неизвестная команда. Нажми /help чтобы увидеть список команд.",
            )

    def _format_help(self) -> str:
        targets = ", ".join(f"{p.slug} ({p.display_name})" for p in TARGET_PROFILES)
        return (
            "🤖 Панель управления ботом (только для тебя)\n"
            f"Собеседники: {targets}\n\n"
            "• /status — статус Business, памяти, моделей и пауз\n"
            f"• /pause <{_TARGETS_PIPE}|all> — поставить на паузу\n"
            f"• /resume <{_TARGETS_PIPE}|all> — снять с паузы\n"
            f"• /clear <{_TARGETS_PIPE}|all> — очистить память диалога\n"
            "• /wipe — стереть вообще всё из базы + VACUUM\n"
            "• /prompt <target> — показать промпт\n"
            "• /prompt <target> <текст|reset> — заменить или сбросить промпт\n"
            "• /rule <target> <правило|clear> — добавить указание поверх промпта\n"
            "• /model <target> <model_id|reset> — сменить основную модель\n"
            "• /say <target> <текст> — отправить сообщение от твоего имени"
        )

    def _format_status(self) -> str:
        conn = self.store.get_kv("business_connection") or {}
        if conn:
            conn_str = (
                f"подключён (enabled={conn.get('is_enabled')}, "
                f"can_reply={conn.get('can_reply')}, can_read={conn.get('can_read_messages')})"
            )
        else:
            conn_str = "ещё не подключён в Telegram Business"

        paused = self._get_paused_set()
        lines = [
            f"🔐 Шифрование БД: AES-256-GCM",
            f"💼 Business: {conn_str}",
            f"⏸ Глобальная пауза: {'ДА' if 'all' in paused else 'нет'}",
            "",
        ]
        custom_rules = self.store.get_kv("custom_rules", default={}) or {}
        for p in TARGET_PROFILES:
            state = "⏸ пауза" if self._is_paused(p.slug) else "🟢 активен"
            count = self.store.count_messages(p.slug)
            models = self._get_effective_models(p)
            rules_cnt = len(custom_rules.get(p.slug) or [])
            lines.append(
                f"• {p.slug} ({p.display_name}): {state} | память: {count} сообщ. | "
                f"правил: {rules_cnt} | модель: {models[0]}"
            )
        return "\n".join(lines)

    async def _cmd_pause(self, chat_id: int, raw_target: str, pause: bool) -> None:
        token = raw_target.strip().lower()
        paused = self._get_paused_set()
        if token == "all":
            if pause:
                paused.add("all")
            else:
                paused.clear()
            self._set_paused_set(paused)
            await self.send_dm(chat_id, "⏸ Все чаты на паузе." if pause else "▶️ Все чаты снова активны.")
            return

        profile = self.config.resolve_target(token)
        if not profile:
            await self.send_dm(chat_id, f"Укажи цель: {_TARGETS_HINT} или all")
            return
        if pause:
            paused.add(profile.slug)
        else:
            paused.discard(profile.slug)
            paused.discard("all")
        self._set_paused_set(paused)
        msg = f"⏸ Пауза включена для {profile.display_name}." if pause else f"▶️ Автоответы возобновлены для {profile.display_name}."
        await self.send_dm(chat_id, msg)

    async def _cmd_clear(self, chat_id: int, raw_target: str) -> None:
        token = raw_target.strip().lower()
        if token == "all":
            total = sum(self.store.clear_history(p.slug) for p in TARGET_PROFILES)
            await self.send_dm(chat_id, f"🧹 Память очищена для всех чатов (удалено записей: {total}).")
            return
        profile = self.config.resolve_target(token)
        if not profile:
            await self.send_dm(chat_id, f"Укажи кого очистить: /clear {_TARGETS_PIPE} | all")
            return
        removed = self.store.clear_history(profile.slug)
        await self.send_dm(chat_id, f"🧹 Память для {profile.display_name} очищена ({removed} записей).")

    async def _cmd_prompt(self, chat_id: int, parts: List[str]) -> None:
        if len(parts) < 2:
            await self.send_dm(chat_id, f"Формат: /prompt <{_TARGETS_PIPE}> [новый текст|reset]")
            return
        profile = self.config.resolve_target(parts[1])
        if not profile:
            await self.send_dm(chat_id, f"Неизвестная цель. Используй: {_TARGETS_HINT}")
            return
        if len(parts) == 2:
            current = self._get_effective_prompt(profile)
            await self.send_dm(chat_id, f"Текущий промпт для {profile.display_name}:\n\n{current}")
            return

        arg = parts[2].strip()
        custom_prompts = self.store.get_kv("custom_prompts", default={}) or {}
        if arg.lower() == "reset":
            custom_prompts.pop(profile.slug, None)
            self.store.set_kv("custom_prompts", custom_prompts)
            await self.send_dm(chat_id, f"♻️ Промпт для {profile.display_name} сброшен на стандартный.")
            return

        custom_prompts[profile.slug] = arg
        self.store.set_kv("custom_prompts", custom_prompts)
        await self.send_dm(chat_id, f"✅ Промпт для {profile.display_name} обновлён и зашифрован.")

    async def _cmd_rule(self, chat_id: int, parts: List[str]) -> None:
        if len(parts) < 2:
            await self.send_dm(chat_id, f"Формат: /rule <{_TARGETS_PIPE}> <указание|clear>")
            return
        profile = self.config.resolve_target(parts[1])
        if not profile:
            await self.send_dm(chat_id, f"Неизвестная цель. Используй: {_TARGETS_HINT}")
            return

        custom_rules = self.store.get_kv("custom_rules", default={}) or {}
        if len(parts) == 2:
            rules = custom_rules.get(profile.slug) or []
            if not rules:
                await self.send_dm(chat_id, f"Для {profile.display_name} пока нет доп. указаний.")
            else:
                formatted = "\n".join(f"{idx + 1}. {r}" for idx, r in enumerate(rules))
                await self.send_dm(chat_id, f"Указания для {profile.display_name}:\n{formatted}")
            return

        arg = parts[2].strip()
        if arg.lower() == "clear":
            custom_rules.pop(profile.slug, None)
            self.store.set_kv("custom_rules", custom_rules)
            await self.send_dm(chat_id, f"🧹 Доп. указания для {profile.display_name} очищены.")
            return

        rules = list(custom_rules.get(profile.slug) or [])
        rules.append(arg)
        custom_rules[profile.slug] = rules
        self.store.set_kv("custom_rules", custom_rules)
        await self.send_dm(chat_id, f"✅ Добавлено указание для {profile.display_name} (всего: {len(rules)}).")

    async def _cmd_model(self, chat_id: int, parts: List[str]) -> None:
        if len(parts) < 2:
            await self.send_dm(chat_id, f"Формат: /model <{_TARGETS_PIPE}> <model_id|reset>")
            return
        profile = self.config.resolve_target(parts[1])
        if not profile:
            await self.send_dm(chat_id, f"Неизвестная цель. Используй: {_TARGETS_HINT}")
            return
        if len(parts) == 2:
            models = self._get_effective_models(profile)
            await self.send_dm(
                chat_id,
                f"Модели для {profile.display_name}:\nОсновная: {models[0]}\nФоллбэк: {', '.join(models[1:]) or 'нет'}",
            )
            return

        arg = parts[2].strip()
        custom_models = self.store.get_kv("custom_models", default={}) or {}
        if arg.lower() == "reset":
            custom_models.pop(profile.slug, None)
            self.store.set_kv("custom_models", custom_models)
            await self.send_dm(chat_id, f"♻️ Модель для {profile.display_name} сброшена на стандартную.")
            return

        custom_models[profile.slug] = arg
        self.store.set_kv("custom_models", custom_models)
        await self.send_dm(chat_id, f"✅ Основная модель для {profile.display_name}: {arg}")

    async def _cmd_say(self, chat_id: int, parts: List[str]) -> None:
        if len(parts) < 3 or not parts[2].strip():
            await self.send_dm(chat_id, f"Формат: /say <{_TARGETS_PIPE}> <текст>")
            return
        profile = self.config.resolve_target(parts[1])
        if not profile:
            await self.send_dm(chat_id, f"Неизвестная цель. Используй: {_TARGETS_HINT}")
            return

        known_chats = self.store.get_kv("known_chats", default={}) or {}
        target_info = known_chats.get(profile.slug)
        if not target_info:
            await self.send_dm(
                chat_id,
                f"Чат с {profile.display_name} ещё не инициализирован — этот человек должен сначала прислать хотя бы 1 сообщение после подключения Business.",
            )
            return

        text = parts[2].strip()
        try:
            await self.send_business_reply(
                chat_id=int(target_info["chat_id"]),
                business_connection_id=target_info["business_connection_id"],
                text=text,
            )
            self.store.append_message(profile.slug, "assistant", text, source="owner_via_bot")
            await self.send_dm(chat_id, f"✉️ Отправлено в чат {profile.display_name}.")
        except Exception as exc:
            await self.send_dm(chat_id, f"❌ Ошибка отправки: {exc}")

    async def run_polling(self) -> None:
        self._running = True
        me = await self.tg_call("getMe")
        can_business = me.get("can_connect_to_business", False)
        logger.info(
            "Bot started: @%s | can_connect_to_business=%s",
            me.get("username"),
            can_business,
        )
        if not can_business:
            logger.warning(
                "Business Mode is DISABLED in @BotFather! Enable Bot Settings -> Business Mode -> Turn on."
            )

        # Ensure polling works even if a webhook was previously attached
        await self.tg_call("deleteWebhook", {"drop_pending_updates": False})

        allowed_updates = [
            "message",
            "business_connection",
            "business_message",
            "edited_business_message",
        ]

        while self._running:
            try:
                updates = await self.tg_call(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": allowed_updates,
                    },
                )
                for upd in updates or []:
                    upd_id = upd.get("update_id")
                    if upd_id is not None:
                        self._offset = int(upd_id) + 1
                    try:
                        await self.process_update(upd)
                    except Exception as exc:
                        logger.exception("Error processing update: %s", type(exc).__name__)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Polling error (%s), retrying in 3s", type(exc).__name__)
                await asyncio.sleep(3.0)
