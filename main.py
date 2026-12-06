from __future__ import annotations

import asyncio
import logging
import os
import signal
from typing import Optional

from dotenv import load_dotenv

from bot.config import load_config
from bot.crypto_store import EncryptedStore
from bot.llm_client import CrowLLMClient
from bot.telegram_bot import TelegramBusinessBot

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent httpx from logging full Telegram bot token URLs at INFO level
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger("rabok.main")


async def _handle_health_client(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        try:
            await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
        except asyncio.IncompleteReadError:
            pass
        body = b'{"status":"ok"}'
        response = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + body
        )
        writer.write(response)
        await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def run_app() -> None:
    load_dotenv()
    config = load_config()

    store = EncryptedStore(
        db_path=config.db_path,
        secret=config.data_encryption_key,
        max_history_messages=config.max_history_messages,
    )
    llm = CrowLLMClient(
        base_url=config.crowllm_base_url,
        timeout_seconds=config.llm_timeout_seconds,
    )
    bot = TelegramBusinessBot(config=config, store=store, llm=llm)

    server: Optional[asyncio.AbstractServer] = None
    try:
        server = await asyncio.start_server(
            _handle_health_client,
            host="0.0.0.0",
            port=config.port,
            reuse_address=True,
        )
        logger.info("Healthcheck HTTP server listening on 0.0.0.0:%d", config.port)
    except OSError as exc:
        logger.warning("Could not bind healthcheck port %d: %s", config.port, exc)

    loop = asyncio.get_running_loop()
    polling_task = asyncio.create_task(bot.run_polling())

    def _request_stop() -> None:
        logger.info("Shutdown signal received")
        bot._running = False
        polling_task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            pass

    try:
        await polling_task
    except asyncio.CancelledError:
        pass
    finally:
        await bot.close()
        await llm.close()
        if server is not None:
            server.close()
            await server.wait_closed()
        store.close()
        logger.info("Shutdown complete")


if __name__ == "__main__":
    asyncio.run(run_app())
