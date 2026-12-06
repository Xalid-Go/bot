from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx
import pytest

from bot.config import TARGET_PROFILES, AppConfig
from bot.crypto_store import EncryptedStore
from bot.llm_client import CrowLLMClient, LLMGenerationError, sanitize_reply
from bot.telegram_bot import TelegramBusinessBot, extract_message_text
from main import _handle_health_client


def _make_config(db_path: str, owner_id: int = 1001, debounce_seconds: float = 0.0) -> AppConfig:
    return AppConfig(
        bot_token="999999:TEST_BOT_TOKEN_FOR_UNIT_TESTS",
        data_encryption_key="super-secret-test-master-key-32-chars!!",
        owner_id=owner_id,
        crowllm_base_url="https://crowllm.test/v1",
        db_path=db_path,
        max_history_messages=6,
        debounce_seconds=debounce_seconds,
        llm_timeout_seconds=10.0,
        port=8080,
        api_keys={
            "adriana": "sk-test-adriana-key-00000000000000",
            "ddbb": "sk-test-ddbb-key-1111111111111111",
            "mike": "sk-test-mike-key-2222222222222222",
            "xaiid": "sk-test-ddbb-key-1111111111111111",
        },
        model_cascades={
            "adriana": ["model-a", "model-b"],
            "ddbb": ["model-a", "model-b"],
            "mike": ["model-a", "model-b"],
            "xaiid": ["model-a", "model-b"],
        },
    )


def test_encrypted_store_hides_plaintext_and_isolates_profiles(tmp_path: Path) -> None:
    db_file = tmp_path / "state.db"
    store = EncryptedStore(str(db_file), "my-secret-passphrase", max_history_messages=4)

    store.append_message("adriana", "user", "Секретное сообщение для Лимы")
    store.append_message("ddbb", "user", "Угарное сообщение для друга")
    store.set_kv("custom_prompts", {"adriana": "Секретный промпт Лимы"})

    # Raw SQLite file must not contain plaintext messages, prompts, or profile slugs
    raw_bytes = db_file.read_bytes()
    assert "Секретное сообщение".encode("utf-8") not in raw_bytes
    assert "Угарное сообщение".encode("utf-8") not in raw_bytes
    assert "Секретный промпт".encode("utf-8") not in raw_bytes
    assert b"adriana" not in raw_bytes
    assert b"ddbb" not in raw_bytes

    # Isolation check
    adriana_hist = store.get_history("adriana")
    ddbb_hist = store.get_history("ddbb")
    mike_hist = store.get_history("mike")
    assert len(adriana_hist) == 1
    assert adriana_hist[0]["content"] == "Секретное сообщение для Лимы"
    assert len(ddbb_hist) == 1
    assert ddbb_hist[0]["content"] == "Угарное сообщение для друга"
    assert mike_hist == []

    # History retention limit check (max_history_messages=4)
    for i in range(6):
        store.append_message("mike", "user", f"msg-{i}")
    mike_hist = store.get_history("mike")
    assert [m["content"] for m in mike_hist] == ["msg-2", "msg-3", "msg-4", "msg-5"]

    store.close()

    # Wrong key cannot locate blinded rows AND cannot decrypt raw ciphertext blobs
    wrong_store = EncryptedStore(str(db_file), "wrong-passphrase")
    assert wrong_store.get_history("adriana") == []
    conn = sqlite3.connect(str(db_file))
    row_id, profile_tag, blob = conn.execute(
        "SELECT id, profile_tag, payload FROM messages LIMIT 1"
    ).fetchone()
    conn.close()
    with pytest.raises(Exception):
        wrong_store.crypto.decrypt_json(bytes(blob), aad=f"msg:{profile_tag}:{row_id}")
    wrong_store.close()


def test_encrypted_store_aad_tamper_and_wipe(tmp_path: Path) -> None:
    db_file = tmp_path / "tamper.db"
    store = EncryptedStore(str(db_file), "tamper-test-key", max_history_messages=10)
    store.set_kv("owner_id", 777)
    store.set_kv("business_connection", {"id": "bc_1", "is_enabled": True})
    store.set_kv("custom_prompts", {"ddbb": "hello"})
    store.append_message("adriana", "user", "hi")
    store.append_message("ddbb", "user", "yo")
    store.close()

    # Copy ciphertext blob from row 1 to row 2 -> AAD mismatch must reject!
    conn = sqlite3.connect(str(db_file))
    rows = conn.execute("SELECT id, payload FROM messages ORDER BY id").fetchall()
    conn.execute("UPDATE messages SET payload = ? WHERE id = ?", (rows[0][1], rows[1][0]))
    conn.commit()
    conn.close()

    store2 = EncryptedStore(str(db_file), "tamper-test-key", max_history_messages=10)
    with pytest.raises(Exception):
        store2.get_history("ddbb")

    # Wipe preserves owner_id & business_connection, deletes everything else
    store2.wipe_sensitive_data(keep_owner_and_connection=True)
    assert store2.get_kv("owner_id") == 777
    assert store2.get_kv("business_connection") == {"id": "bc_1", "is_enabled": True}
    assert store2.get_kv("custom_prompts") is None
    assert store2.get_history("adriana") == []
    assert store2.get_history("ddbb") == []
    store2.close()


def test_sanitize_reply_filters_leaks_and_tags() -> None:
    assert sanitize_reply("\n[Crow] Привет, как ты?") == "Привет, как ты?"
    assert sanitize_reply("[ Crow ] Не сплю)") == "Не сплю)"
    assert sanitize_reply("<think>hidden plan</think>\nДа норм всё") == "Да норм всё"
    assert sanitize_reply("[Crow] привет\n[Toilet] Crystal clear, comrade.") is None
    assert sanitize_reply("rsona and constraints.\n2. **Determine the Persona and Vibe:**") is None
    assert sanitize_reply("мой ключ sk-FakeTestKey1234567890abcdef123456") is None
    assert sanitize_reply("токен 1234567890:AAFakeBotTokenForSanitizerUnitTest123") is None
    assert sanitize_reply("Hello there!", require_cyrillic=True) is None
    assert sanitize_reply("передаёт в 总部", require_cyrillic=True) is None
    assert sanitize_reply("Hello there!", require_cyrillic=False) == "Hello there!"


def test_llm_client_fallback_and_key_isolation() -> None:
    seen_requests: List[Tuple[str, Dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        auth = request.headers.get("Authorization", "")
        seen_requests.append((auth, body))

        if body["model"] == "bad-429":
            return httpx.Response(429, json={"error": {"type": "rate_limit_exceeded"}})
        if body["model"] == "bad-cot":
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": "1. Analyze the User's Input: english leak"}}
                    ]
                },
            )
        if body["model"] == "good-model":
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "[Crow] Да всё чётко!"}}]},
            )
        return httpx.Response(524, text="timeout")

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            llm = CrowLLMClient("https://crowllm.test/v1", http_client=client)
            res = await llm.generate_reply(
                api_key="sk-key-123",
                models=["bad-429", "bad-cot", "good-model"],
                system_prompt="sys",
                history=[
                    {"role": "user", "content": "эй"},
                    {"role": "user", "content": "ты тут?"},
                ],
                expect_cyrillic=True,
            )
            assert res.model_used == "good-model"
            assert res.text == "Да всё чётко!"

            # Consecutive user turns should be merged into 1 user message
            assert len(seen_requests) == 3
            assert seen_requests[0][0] == "Bearer sk-key-123"
            assert seen_requests[2][1]["messages"] == [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "эй\nты тут?"},
            ]

            with pytest.raises(LLMGenerationError):
                await llm.generate_reply(
                    api_key="sk-key-123",
                    models=["bad-429"],
                    system_prompt="sys",
                    history=[{"role": "user", "content": "привет"}],
                )

    asyncio.run(_run())


def test_telegram_business_bot_whitelist_and_commands(tmp_path: Path) -> None:
    db_file = tmp_path / "bot.db"
    cfg = _make_config(str(db_file), owner_id=1001, debounce_seconds=0.0)
    store = EncryptedStore(str(db_file), cfg.data_encryption_key, cfg.max_history_messages)

    tg_calls: List[Tuple[str, Dict[str, Any]]] = []
    llm_calls: List[Tuple[str, List[Dict[str, str]]]] = []
    next_msg_id = 500

    def tg_handler(request: httpx.Request) -> httpx.Response:
        nonlocal next_msg_id
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content.decode("utf-8"))
        tg_calls.append((method, payload))
        if method == "sendMessage":
            next_msg_id += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": next_msg_id}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        auth = request.headers.get("Authorization", "")
        llm_calls.append((auth, body["messages"]))
        if "Adriana" in auth or "adriana" in auth:
            return httpx.Response(200, json={"choices": [{"message": {"content": "Не сплю, думаю о тебе)"}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Кот угнал микроволновку"}}]})

    async def _run() -> None:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
            httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)) as llm_http,
        ):
            llm = CrowLLMClient(cfg.crowllm_base_url, http_client=llm_http)
            bot = TelegramBusinessBot(cfg, store, llm, http_client=tg_http)

            # 1. Connect Business
            await bot.process_update(
                {
                    "business_connection": {
                        "id": "bc_999",
                        "user": {"id": 1001},
                        "user_chat_id": 1001,
                        "is_enabled": True,
                        "rights": {"can_reply": True, "can_read_messages": True},
                    }
                }
            )
            assert any(m == "sendMessage" and p["chat_id"] == 1001 for m, p in tg_calls)
            tg_calls.clear()

            # 2. Stranger in business_message MUST be completely ignored
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_999",
                        "message_id": 10,
                        "chat": {"id": 8888, "type": "private", "username": "random_stranger"},
                        "from": {"id": 8888, "username": "random_stranger"},
                        "text": "Привет!",
                    }
                }
            )
            assert tg_calls == []
            assert llm_calls == []

            # 3. Group chat even with whitelisted username MUST be ignored
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_999",
                        "message_id": 11,
                        "chat": {"id": -100123, "type": "supergroup"},
                        "from": {"id": 2002, "username": "ddbbkkkk"},
                        "text": "ку",
                    }
                }
            )
            assert tg_calls == []
            assert llm_calls == []

            # 4. Whitelisted Adriana (case-insensitive) gets reply with HER key
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_999",
                        "message_id": 12,
                        "chat": {"id": 2001, "type": "private", "username": "MYLOVEADRIANALIMA_PLAYER"},
                        "from": {"id": 2001, "username": "MYLOVEADRIANALIMA_PLAYER"},
                        "text": "ты не спишь?",
                    }
                }
            )
            assert len(llm_calls) == 1
            assert llm_calls[0][0] == "Bearer sk-test-adriana-key-00000000000000"
            assert any(
                m == "sendMessage"
                and p.get("business_connection_id") == "bc_999"
                and p["chat_id"] == 2001
                and p["text"] == "Не сплю, думаю о тебе)"
                for m, p in tg_calls
            )
            assert any(m == "readBusinessMessage" for m, _ in tg_calls)
            assert any(m == "sendChatAction" for m, _ in tg_calls)

            # 5. Bot's own message echo (id=502) MUST NOT double-record
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_999",
                        "message_id": 502,
                        "chat": {"id": 2001, "type": "private", "username": "MyloveAdrianaLima_Player"},
                        "from": {"id": 1001},
                        "text": "Не сплю, думаю о тебе)",
                    }
                }
            )
            assert len(store.get_history("adriana")) == 2

            # 6. Manual owner message in chat gets saved without triggering AI reply
            tg_calls.clear()
            llm_calls.clear()
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_999",
                        "message_id": 999,
                        "chat": {"id": 2001, "type": "private", "username": "MyloveAdrianaLima_Player"},
                        "from": {"id": 1001},
                        "text": "Я сам дописал это сообщение",
                    }
                }
            )
            assert tg_calls == []
            assert llm_calls == []
            assert store.get_history("adriana")[-1]["content"] == "Я сам дописал это сообщение"

            # 7. Stranger in DM trying /wipe MUST be ignored
            await bot.process_update(
                {
                    "message": {
                        "message_id": 50,
                        "chat": {"id": 7777, "type": "private"},
                        "from": {"id": 7777},
                        "text": "/wipe",
                    }
                }
            )
            assert len(store.get_history("adriana")) == 3

            # 8. Owner pause/resume + /rule + /say in DM
            await bot.process_update(
                {
                    "message": {
                        "message_id": 51,
                        "chat": {"id": 1001, "type": "private"},
                        "from": {"id": 1001},
                        "text": "/pause ddbb",
                    }
                }
            )
            tg_calls.clear()
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_999",
                        "message_id": 20,
                        "chat": {"id": 2002, "type": "private", "username": "ddbbkkkk"},
                        "from": {"id": 2002, "username": "ddbbkkkk"},
                        "text": "алло",
                    }
                }
            )
            assert llm_calls == []

            await bot.process_update(
                {
                    "message": {
                        "message_id": 52,
                        "chat": {"id": 1001, "type": "private"},
                        "from": {"id": 1001},
                        "text": "/resume ddbb",
                    }
                }
            )
            await bot.process_update(
                {
                    "message": {
                        "message_id": 53,
                        "chat": {"id": 1001, "type": "private"},
                        "from": {"id": 1001},
                        "text": "/rule ddbb скажи про голубей",
                    }
                }
            )
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_999",
                        "message_id": 21,
                        "chat": {"id": 2002, "type": "private", "username": "ddbbkkkk"},
                        "from": {"id": 2002, "username": "ddbbkkkk"},
                        "text": "как дела",
                    }
                }
            )
            assert len(llm_calls) == 1
            assert llm_calls[0][0] == "Bearer sk-test-ddbb-key-1111111111111111"
            assert "скажи про голубей" in llm_calls[0][1][0]["content"]
            # Adriana history must NEVER appear in ddbb's LLM request!
            assert "Секретное" not in json.dumps(llm_calls[0][1], ensure_ascii=False)
            assert "Не сплю" not in json.dumps(llm_calls[0][1], ensure_ascii=False)

            await bot.close()

    asyncio.run(_run())
    store.close()


def test_debounce_merges_rapid_messages(tmp_path: Path) -> None:
    db_file = tmp_path / "debounce.db"
    cfg = _make_config(str(db_file), owner_id=1001, debounce_seconds=0.05)
    store = EncryptedStore(str(db_file), cfg.data_encryption_key, cfg.max_history_messages)

    llm_inputs: List[str] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 700}})

    def llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        llm_inputs.append(body["messages"][-1]["content"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "Понял принял"}}]})

    async def _run() -> None:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
            httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)) as llm_http,
        ):
            llm = CrowLLMClient(cfg.crowllm_base_url, http_client=llm_http)
            bot = TelegramBusinessBot(cfg, store, llm, http_client=tg_http)

            for idx, txt in enumerate(("брат", "ты тут?", "ответь")):
                await bot.process_update(
                    {
                        "business_message": {
                            "business_connection_id": "bc_1",
                            "message_id": idx + 1,
                            "chat": {"id": 3003, "type": "private", "username": "whymikedevil"},
                            "from": {"id": 3003, "username": "whymikedevil"},
                            "text": txt,
                        }
                    }
                )
            await asyncio.sleep(0.15)
            assert llm_inputs == ["брат\nты тут?\nответь"]
            await bot.close()

    asyncio.run(_run())
    store.close()


def test_extract_message_text_media_placeholders() -> None:
    assert extract_message_text({"text": "привет"}) == "привет"
    assert extract_message_text({"voice": {"file_id": "x"}}) == "[Отправил(а) голосовое сообщение]"
    assert extract_message_text({"video_note": {"file_id": "x"}}) == "[Отправил(а) видеокружочек]"
    assert extract_message_text({"sticker": {"emoji": "🔥"}}) == "[Отправил(а) стикер 🔥]"
    assert extract_message_text({"photo": [{}], "caption": "смотри"}) == "[Отправил(а) фото с подписью]: смотри"


def test_healthcheck_server_responds_200() -> None:
    async def _run() -> None:
        server = await asyncio.start_server(_handle_health_client, host="127.0.0.1", port=0)
        port = server.sockets[0].getsockname()[1]
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                resp = await client.get(f"http://127.0.0.1:{port}/health")
                assert resp.status_code == 200
                assert resp.json() == {"status": "ok"}
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(_run())


def test_owner_dm_prompt_model_say_status_and_wipe(tmp_path: Path) -> None:
    db_file = tmp_path / "dm.db"
    cfg = _make_config(str(db_file), owner_id=1001, debounce_seconds=0.0)
    store = EncryptedStore(str(db_file), cfg.data_encryption_key, cfg.max_history_messages)
    tg_calls: List[Tuple[str, Dict[str, Any]]] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content.decode("utf-8"))
        tg_calls.append((method, payload))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 900}})

    def llm_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ок"}}]})

    async def _run() -> None:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
            httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)) as llm_http,
        ):
            llm = CrowLLMClient(cfg.crowllm_base_url, http_client=llm_http)
            bot = TelegramBusinessBot(cfg, store, llm, http_client=tg_http)

            # Seed known chat for mike via incoming message
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_55",
                        "message_id": 1,
                        "chat": {"id": 4004, "type": "private", "username": "whymikedevil"},
                        "from": {"id": 4004, "username": "whymikedevil"},
                        "text": "йоу",
                    }
                }
            )

            for cmd in (
                "/prompt mike Новый супер промпт",
                "/model mike ernie-5.5-flash-preview:free",
                "/say mike привет из панели",
                "/status",
                "/clear mike",
                "/prompt mike reset",
                "/model mike reset",
                "/wipe",
            ):
                await bot.process_update(
                    {
                        "message": {
                            "message_id": 100,
                            "chat": {"id": 1001, "type": "private"},
                            "from": {"id": 1001},
                            "text": cmd,
                        }
                    }
                )

            assert any(
                m == "sendMessage"
                and p.get("business_connection_id") == "bc_55"
                and p["chat_id"] == 4004
                and p["text"] == "привет из панели"
                for m, p in tg_calls
            )
            assert any(
                m == "sendMessage" and "AES-256-GCM" in p.get("text", "")
                for m, p in tg_calls
            )
            assert store.get_history("mike") == []
            assert store.get_kv("custom_prompts") is None
            await bot.close()

    asyncio.run(_run())
    store.close()


def test_xaiid77_key_fallback_mixed_prompt_and_unbound_owner_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bot.config import load_config

    monkeypatch.setenv("BOT_TOKEN", "123456:TEST")
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "unit-test-encryption-key-material")
    monkeypatch.setenv("KEY_ADRIANA", "sk-key-adriana")
    monkeypatch.setenv("KEY_DDBB", "sk-key-ddbb-shared")
    monkeypatch.setenv("KEY_MIKE", "sk-key-mike")
    monkeypatch.delenv("KEY_XAIID", raising=False)
    monkeypatch.delenv("OWNER_ID", raising=False)
    monkeypatch.setenv("DB_PATH", str(tmp_path / "xaiid.db"))
    monkeypatch.setenv("DEBOUNCE_SECONDS", "0")

    cfg = load_config()
    assert cfg.api_keys["xaiid"] == "sk-key-ddbb-shared"
    assert cfg.resolve_target("@xaiid77").slug == "xaiid"

    store = EncryptedStore(cfg.db_path, cfg.data_encryption_key, cfg.max_history_messages)
    tg_calls: List[Tuple[str, Dict[str, Any]]] = []
    llm_auths: List[str] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content.decode("utf-8"))
        tg_calls.append((method, payload))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 808}})

    def llm_handler(request: httpx.Request) -> httpx.Response:
        llm_auths.append(request.headers.get("Authorization", ""))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ты милая, но чайник шпионит за нами"}}]})

    async def _run() -> None:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as tg_http,
            httpx.AsyncClient(transport=httpx.MockTransport(llm_handler)) as llm_http,
        ):
            llm = CrowLLMClient(cfg.crowllm_base_url, http_client=llm_http)
            bot = TelegramBusinessBot(cfg, store, llm, http_client=tg_http)

            # Even with owner_id=None and owner having NO username, sender_id != chat_id must NOT trigger AI reply
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_x",
                        "message_id": 1,
                        "chat": {"id": 5005, "type": "private", "username": "xaiid77"},
                        "from": {"id": 9999},
                        "text": "Моё ручное сообщение",
                    }
                }
            )
            assert llm_auths == []
            assert store.get_history("xaiid")[-1]["content"] == "Моё ручное сообщение"

            # Incoming from @xaiid77 triggers reply using KEY_DDBB fallback
            await bot.process_update(
                {
                    "business_message": {
                        "business_connection_id": "bc_x",
                        "message_id": 2,
                        "chat": {"id": 5005, "type": "private", "username": "xaiid77"},
                        "from": {"id": 5005, "username": "xaiid77"},
                        "text": "че делаешь?",
                    }
                }
            )
            assert llm_auths == ["Bearer sk-key-ddbb-shared"]
            assert any(
                m == "sendMessage"
                and p.get("business_connection_id") == "bc_x"
                and p["chat_id"] == 5005
                for m, p in tg_calls
            )
            await bot.close()

    asyncio.run(_run())
    store.close()
