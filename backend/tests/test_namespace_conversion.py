"""Exercise the offline namespace conversion against a disposable database."""

import base64
import hashlib
from unittest.mock import Mock
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet, InvalidToken

from agent_platform.core.config import settings
from agent_platform.core.credentials import decrypt_secret, encrypt_secret
from agent_platform.db.models import (
    ChannelConfig,
    ChannelInboxEvent,
    LLMProvider,
    MCPServer,
    RemoteTool,
    SystemConfig,
)
from agent_platform.storage.client import ObjectInfo, ObjectStorage
from agent_platform.storage.workspace import _DELETED, _DELETED_TYPE
from ops.namespace.convert import convert_credentials, convert_markers


def old_secret(value: str) -> str:
    material = settings.credentials.key or settings.jwt.secret
    key = hashlib.sha256(f"sample-credentials:{material}".encode()).digest()
    return "enc:v1:" + Fernet(base64.urlsafe_b64encode(key)).encrypt(value.encode()).decode()


async def test_offline_conversion_is_scoped_verified_and_repeatable(db_session):
    db = db_session
    old = old_secret("original")
    current = encrypt_secret("unchanged")
    provider = LLMProvider(name="test", provider_type="openai", api_key_encrypted=old)
    channel = ChannelConfig(
        name="test", agent_id=uuid4(), app_id="test", channel_key="test", mode="webhook",
        created_by=uuid4(), app_secret_encrypted=old, verification_token_encrypted=current,
    )
    mcp = MCPServer(name="test", transport_type="sse", url="https://example.test", headers={"X": old})
    remote = RemoteTool(
        name="test", label="test", description="test", method="GET", url_template="https://example.test",
        parameters_schema={}, headers={"X": "plain"}, auth_config={"nested": [{"token": old}]},
    )
    key = SystemConfig(key="web_brave_api_key", value=old)
    untouched = SystemConfig(key="unrelated", value=old)
    event = ChannelInboxEvent(
        channel_id=uuid4(), event_id="1", chat_id="2", external_id="3", kind="message",
        payload={"text": "enc:v1:not-a-secret", "raw": {"aeskey": old}},
    )
    db.add_all([provider, channel, mcp, remote, key, untouched, event])
    await db.commit()
    async with db.begin():
        preview = await convert_credentials(db, "sample", apply=False)
    assert sum(preview.values()) == 6
    assert provider.api_key_encrypted == old and key.value == old
    async with db.begin():
        assert await convert_credentials(db, "sample", apply=True) == preview
    async with db.begin():
        db.expire_all()
        assert not any((await convert_credentials(db, "sample", apply=True)).values())
        assert channel.verification_token_encrypted == current
        assert remote.headers == {"X": "plain"}
        assert event.payload["text"] == "enc:v1:not-a-secret"
        await db.refresh(untouched)
        assert untouched.value == old
        for value in [provider.api_key_encrypted, channel.app_secret_encrypted, mcp.headers["X"],
                      remote.auth_config["nested"][0]["token"], key.value, event.payload["raw"]["aeskey"]]:
            assert value.startswith("enc:v2:")
            assert decrypt_secret(value) == "original"


async def test_invalid_source_rolls_back_the_entire_conversion(db_session):
    db = db_session
    original = old_secret("secret")
    provider = LLMProvider(name="test", provider_type="openai", api_key_encrypted=original)
    db.add_all([provider, SystemConfig(key="web_brave_api_key", value="enc:v1:invalid")])
    await db.commit()
    with pytest.raises(InvalidToken):
        async with db.begin():
            await convert_credentials(db, "sample", apply=True)
    await db.refresh(provider)
    assert provider.api_key_encrypted == original


def test_workspace_marker_conversion_checks_path_mime_body_and_etag():
    data = b"SAMPLE workspace file deletion marker v1\n"
    mime = "application/vnd.sample.workspace-deleted"
    key = "workspaces/123/files/deleted.txt"
    objects = [
        ObjectInfo(key, len(data), "old", mime),
        ObjectInfo("workspaces/123/files/real.txt", len(data), "ordinary", "text/plain"),
        ObjectInfo("workspaces/123/meta.json", len(data), "meta", mime),
    ]
    storage = Mock(spec=ObjectStorage)
    storage.list.return_value = objects
    inventory = {obj.key: obj for obj in objects}
    storage.head.side_effect = inventory.__getitem__
    storage.get_version.side_effect = lambda _, etag: data if etag == "old" else _DELETED
    def write(path, value, content_type, etag):
        assert inventory[path].etag == etag
        inventory[path] = ObjectInfo(path, len(value), "new", content_type)
        return "new"

    storage.put_version.side_effect = write
    assert convert_markers(storage, "sample", apply=False) == 1
    storage.put_version.assert_not_called()
    assert convert_markers(storage, "sample", apply=True) == 1
    storage.put_version.assert_called_once_with(key, _DELETED, _DELETED_TYPE, "old")
    inventory[key] = objects[0]
    storage.get_version.side_effect = None
    storage.get_version.return_value = b"not a marker"
    with pytest.raises(ValueError, match="Unexpected"):
        convert_markers(storage, "sample", apply=True)
    storage.put_version.assert_called_once()
