"""Offline conversion of stored credentials and workspace tombstones.

The running service never loads a previous namespace. See README.md for the
backup, maintenance window and verification steps.
"""

import argparse
import asyncio
import base64
import hashlib
import re

from cryptography.fernet import Fernet
from sqlalchemy import select, text

from agent_platform.core.config import settings
from agent_platform.core.credentials import _map_fields, decrypt_secret, encrypt_secret
from agent_platform.db.connection import close_db, get_session_factory
from agent_platform.db.models import (
    ChannelConfig,
    ChannelInboxEvent,
    LLMProvider,
    MCPServer,
    RemoteTool,
    SystemConfig,
)
from agent_platform.storage.client import ObjectStorage
from agent_platform.storage.workspace import _DELETED, _DELETED_TYPE
from agent_platform.tools.web.config import DB_KEY_PREFIX, SECRET_FIELDS


def credential_converter(source: str):
    material = settings.credentials.key or settings.jwt.secret
    key = hashlib.sha256(f"{source}-credentials:{material}".encode()).digest()
    previous = Fernet(base64.urlsafe_b64encode(key))

    def convert(value: str) -> str:
        if not value.startswith("enc:v1:"):
            decrypt_secret(value)  # Verify current ciphertext before committing any changes.
            return value
        plain = previous.decrypt(value.removeprefix("enc:v1:").encode()).decode()
        converted = encrypt_secret(plain)
        if not converted or decrypt_secret(converted) != plain:
            raise ValueError("Credential conversion failed verification")
        return converted

    return convert


async def convert_credentials(db, source: str, *, apply: bool) -> dict[str, int]:
    convert = credential_converter(source)
    counts = {}
    queries = [
        (select(LLMProvider), ("api_key_encrypted",)),
        (select(ChannelConfig), ("app_secret_encrypted", "encrypt_key_encrypted", "verification_token_encrypted")),
        (select(MCPServer), ("headers",)),
        (select(RemoteTool), ("headers", "auth_config")),
        (select(SystemConfig).where(SystemConfig.key.in_(
            [DB_KEY_PREFIX + field for field in SECRET_FIELDS],
        )), ("value",)),
        (select(ChannelInboxEvent).where(ChannelInboxEvent.payload.is_not(None)), ("payload",)),
    ]
    # Fail if the operator lacks visibility of any rows. This does not grant permissions.
    await db.execute(text("SET LOCAL row_security = off"))
    for query, fields in queries:
        table = query.column_descriptions[0]["entity"].__tablename__
        counts[table] = 0
        if apply:
            query = query.with_for_update()
        rows = await db.stream_scalars(query.execution_options(yield_per=200))
        async for row in rows:
            changes = {}
            for field in fields:
                original = getattr(row, field)
                if field == "payload":
                    # Do not transform user messages, even if they look like ciphertext.
                    raw = original.get("raw")
                    if not isinstance(raw, dict) or not raw.get("aeskey"):
                        continue
                    updated = {**original, "raw": {**raw, "aeskey": convert(raw["aeskey"])}}
                else:
                    updated = _map_fields(original, convert)
                if updated != original:
                    changes[field] = updated
            if changes:
                counts[table] += 1
                if apply:
                    for field, value in changes.items():
                        setattr(row, field, value)
    return counts


async def credentials(source: str, *, apply: bool) -> dict[str, int]:
    try:
        async with get_session_factory()() as db, db.begin():
            return await convert_credentials(db, source, apply=apply)
    finally:
        await close_db()


def convert_markers(storage: ObjectStorage, source: str, *, apply: bool) -> int:
    marker = f"{source.upper()} workspace file deletion marker v1\n".encode()
    mime = f"application/vnd.{source}.workspace-deleted"
    count = 0
    for obj in storage.list("workspaces/"):
        if obj.size != len(marker) or not re.fullmatch(r"workspaces/[^/]+/files/.+", obj.key, re.DOTALL):
            continue
        info = storage.head(obj.key)
        if info.etag != obj.etag:
            raise ValueError("Workspace changed during conversion")
        if info.content_type != mime:
            continue
        if storage.get_version(obj.key, obj.etag) != marker:
            raise ValueError("Unexpected workspace marker content")
        if apply:
            version = storage.put_version(obj.key, _DELETED, _DELETED_TYPE, obj.etag)
            saved = storage.head(obj.key)
            if (saved.etag != version or saved.content_type != _DELETED_TYPE
                    or storage.get_version(obj.key, version) != _DELETED):
                raise ValueError("Workspace marker conversion failed verification")
        count += 1
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=("credentials", "markers"))
    parser.add_argument("--source-namespace", required=True, help="Previous short namespace")
    parser.add_argument("--apply", action="store_true", help="Commit changes (default: check only)")
    args = parser.parse_args()
    source = args.source_namespace
    if not re.fullmatch(r"[a-z][a-z0-9-]*", source) or source == "agent-platform":
        parser.error("Supply the previous lowercase namespace")
    try:
        if args.target == "credentials":
            counts = asyncio.run(credentials(source, apply=args.apply))
        else:
            storage = ObjectStorage(create_bucket=False)
            counts = {"markers": convert_markers(storage, source, apply=args.apply)}
    except Exception as exc:
        # A database error may include bound values. Never print credentials or SQL parameters.
        raise SystemExit(f"Conversion stopped ({type(exc).__name__}). Check the target and source settings.") from None
    print("Converted" if args.apply else "Would convert", counts)


if __name__ == "__main__":
    main()
