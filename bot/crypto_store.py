from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_VERSION_PREFIX = b"v1"
_NONCE_SIZE = 12


def _derive_master_key(secret: str) -> bytes:
    """Resolve a 256-bit AES key from raw base64/hex or derive via PBKDF2."""
    raw = secret.strip()
    # Try hex (64 hex chars = 32 bytes)
    if len(raw) == 64:
        try:
            decoded_hex = bytes.fromhex(raw)
            if len(decoded_hex) == 32:
                return decoded_hex
        except ValueError:
            pass

    # Try base64 / urlsafe base64 decoding to 32 bytes
    padded = raw + "=" * (-len(raw) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            decoded = decoder(padded.encode("ascii"))
            if len(decoded) == 32:
                return decoded
        except Exception:
            pass

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"rabok-bot-master-kdf-v1",
        iterations=200_000,
    )
    return kdf.derive(raw.encode("utf-8"))


class CryptoBox:
    """Authenticated AES-256-GCM encryption + HMAC-SHA256 blind indexing."""

    def __init__(self, secret: str) -> None:
        master = _derive_master_key(secret)
        self._enc_key = hashlib.sha256(master + b":enc").digest()
        self._hmac_key = hashlib.sha256(master + b":hmac").digest()
        self._aesgcm = AESGCM(self._enc_key)

    def blind_tag(self, value: str) -> str:
        return hmac.new(self._hmac_key, value.encode("utf-8"), hashlib.sha256).hexdigest()

    def encrypt_json(self, payload: Any, aad: str) -> bytes:
        plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        nonce = os.urandom(_NONCE_SIZE)
        ciphertext = self._aesgcm.encrypt(nonce, plaintext, aad.encode("utf-8"))
        return _VERSION_PREFIX + nonce + ciphertext

    def decrypt_json(self, blob: bytes, aad: str) -> Any:
        if len(blob) < len(_VERSION_PREFIX) + _NONCE_SIZE + 16:
            raise ValueError("Corrupted ciphertext blob")
        if blob[: len(_VERSION_PREFIX)] != _VERSION_PREFIX:
            raise ValueError("Unsupported ciphertext version")
        nonce_start = len(_VERSION_PREFIX)
        nonce = blob[nonce_start : nonce_start + _NONCE_SIZE]
        ciphertext = blob[nonce_start + _NONCE_SIZE :]
        plaintext = self._aesgcm.decrypt(nonce, ciphertext, aad.encode("utf-8"))
        return json.loads(plaintext.decode("utf-8"))


class EncryptedStore:
    """Thread-safe SQLite store where all messages, prompts, and metadata are AES-256-GCM encrypted."""

    def __init__(self, db_path: str, secret: str, max_history_messages: int = 30) -> None:
        self.db_path = db_path
        self.max_history_messages = max_history_messages
        self.crypto = CryptoBox(secret)
        self._lock = threading.RLock()

        path_obj = Path(db_path)
        if path_obj.parent and str(path_obj.parent) != ".":
            path_obj.parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=DELETE;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_tag TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    payload BLOB NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_profile_id ON messages(profile_tag, id)"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS kv_store (
                    key_tag TEXT PRIMARY KEY,
                    updated_at INTEGER NOT NULL,
                    payload BLOB NOT NULL
                )
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _msg_aad(self, profile_tag: str, row_id: int) -> str:
        return f"msg:{profile_tag}:{row_id}"

    def _kv_aad(self, key_tag: str) -> str:
        return f"kv:{key_tag}"

    def append_message(
        self, profile_slug: str, role: str, content: str, source: str = "partner"
    ) -> None:
        profile_tag = self.crypto.blind_tag(f"profile:{profile_slug}")
        now = int(time.time())
        record = {"role": role, "content": content, "source": source, "ts": now}

        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO messages (profile_tag, created_at, payload) VALUES (?, ?, ?)",
                (profile_tag, now, b""),
            )
            row_id = int(cur.lastrowid)
            blob = self.crypto.encrypt_json(record, aad=self._msg_aad(profile_tag, row_id))
            self._conn.execute("UPDATE messages SET payload = ? WHERE id = ?", (blob, row_id))

            # Trim oldest rows beyond retention limit
            self._conn.execute(
                """
                DELETE FROM messages
                WHERE profile_tag = ?
                  AND id NOT IN (
                      SELECT id FROM messages
                      WHERE profile_tag = ?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (profile_tag, profile_tag, self.max_history_messages),
            )

    def get_history(self, profile_slug: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        profile_tag = self.crypto.blind_tag(f"profile:{profile_slug}")
        effective_limit = limit if limit is not None else self.max_history_messages
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, payload FROM messages
                WHERE profile_tag = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (profile_tag, effective_limit),
            ).fetchall()

        results: List[Dict[str, Any]] = []
        for row_id, blob in reversed(rows):
            data = self.crypto.decrypt_json(bytes(blob), aad=self._msg_aad(profile_tag, int(row_id)))
            results.append(data)
        return results

    def count_messages(self, profile_slug: str) -> int:
        profile_tag = self.crypto.blind_tag(f"profile:{profile_slug}")
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE profile_tag = ?",
                (profile_tag,),
            ).fetchone()
        return int(row[0]) if row else 0

    def clear_history(self, profile_slug: str) -> int:
        profile_tag = self.crypto.blind_tag(f"profile:{profile_slug}")
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM messages WHERE profile_tag = ?",
                (profile_tag,),
            )
            deleted = int(cur.rowcount or 0)
        return deleted

    def set_kv(self, key: str, value: Any) -> None:
        key_tag = self.crypto.blind_tag(f"kv:{key}")
        blob = self.crypto.encrypt_json(value, aad=self._kv_aad(key_tag))
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO kv_store (key_tag, updated_at, payload)
                VALUES (?, ?, ?)
                ON CONFLICT(key_tag) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    payload = excluded.payload
                """,
                (key_tag, now, blob),
            )

    def get_kv(self, key: str, default: Any = None) -> Any:
        key_tag = self.crypto.blind_tag(f"kv:{key}")
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM kv_store WHERE key_tag = ?",
                (key_tag,),
            ).fetchone()
        if not row:
            return default
        return self.crypto.decrypt_json(bytes(row[0]), aad=self._kv_aad(key_tag))

    def delete_kv(self, key: str) -> None:
        key_tag = self.crypto.blind_tag(f"kv:{key}")
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM kv_store WHERE key_tag = ?", (key_tag,))

    def wipe_sensitive_data(self, keep_owner_and_connection: bool = True) -> None:
        saved_owner = self.get_kv("owner_id") if keep_owner_and_connection else None
        saved_conn = self.get_kv("business_connection") if keep_owner_and_connection else None

        with self._lock, self._conn:
            self._conn.execute("DELETE FROM messages")
            self._conn.execute("DELETE FROM kv_store")

        if keep_owner_and_connection:
            if saved_owner is not None:
                self.set_kv("owner_id", saved_owner)
            if saved_conn is not None:
                self.set_kv("business_connection", saved_conn)

        with self._lock:
            self._conn.execute("VACUUM")
