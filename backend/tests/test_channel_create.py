"""New channels start immediately and retain actionable startup failures."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from agent_platform.interface.routes import channels


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["websocket", "webhook"])
@pytest.mark.parametrize("startup_error", [None, "transport unavailable"])
async def test_create_starts_saved_channel(monkeypatch, mode, startup_error):
    user = SimpleNamespace(id=uuid4(), tenant_id=uuid4())
    req = channels.ChannelCreate(
        name="test channel", agent_id=uuid4(), app_id="test_app",
        app_secret="test_secret", mode=mode, verification_token="test-token",
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=MagicMock())
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    manager = SimpleNamespace(start_channel=AsyncMock())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        channel_connection_manager=manager,
    )))
    monkeypatch.setattr(channels, "_verify_channel_credentials", AsyncMock())

    async def start(channel):
        db.commit.assert_awaited_once()
        assert channel.status == "enabled"
        assert channel.tenant_id == user.tenant_id
        if startup_error:
            raise RuntimeError(startup_error)

    manager.start_channel.side_effect = start
    result = await channels.create_channel(req, request, user, db)
    saved = db.add.call_args_list[0].args[0]
    manager.start_channel.assert_awaited_once_with(saved)
    assert result["status"] == ("error" if startup_error else "enabled")
    if startup_error:
        assert "重新启用" in result["last_error"] and startup_error not in str(result)
    else:
        assert result["last_error"] is None
    if mode == "webhook" and not startup_error:
        assert result["webhook_url"].endswith(f"/api/channels/webhook/{saved.channel_key}")
    else:
        assert "webhook_url" not in result
    assert db.commit.await_count == (2 if startup_error else 1)


@pytest.mark.asyncio
async def test_create_without_manager_does_not_save():
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    db = MagicMock()
    req = channels.ChannelCreate(
        name="test channel", agent_id=uuid4(), app_id="test_app",
        app_secret="test_secret", mode="websocket",
    )
    with pytest.raises(HTTPException) as exc:
        await channels.create_channel(req, request, SimpleNamespace(), db)
    assert exc.value.status_code == 503
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_feishu_webhook_without_auth_does_not_save(monkeypatch):
    user = SimpleNamespace(id=uuid4(), tenant_id=uuid4())
    req = channels.ChannelCreate(name="unsafe", agent_id=uuid4(), app_id="test_app", app_secret="test_secret", mode="webhook")
    db = MagicMock(execute=AsyncMock(return_value=MagicMock()))
    manager = SimpleNamespace(start_channel=AsyncMock())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(channel_connection_manager=manager)))
    verify = AsyncMock()
    monkeypatch.setattr(channels, "_verify_channel_credentials", verify)
    with pytest.raises(HTTPException) as exc:
        await channels.create_channel(req, request, user, db)
    assert exc.value.status_code == 400
    db.add.assert_not_called()
    verify.assert_not_called()
    manager.start_channel.assert_not_called()


@pytest.mark.asyncio
async def test_enable_feishu_webhook_without_auth_does_not_start(monkeypatch):
    channel = SimpleNamespace(
        channel_type="feishu", mode="webhook",
        verification_token_encrypted=None, encrypt_key_encrypted=None,
        verification_token=None, encrypt_key=None, app_secret="", is_suspended=False,
    )
    row = MagicMock()
    row.scalar_one_or_none.return_value = channel
    db = MagicMock(execute=AsyncMock(return_value=row))
    manager = SimpleNamespace(start_channel=AsyncMock())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(channel_connection_manager=manager)))
    verify = AsyncMock()
    monkeypatch.setattr(channels, "_verify_channel_credentials", verify)
    with pytest.raises(HTTPException) as exc:
        await channels.enable_channel(uuid4(), request, SimpleNamespace(tenant_id=uuid4(), id=uuid4()), db)
    assert exc.value.status_code == 400
    verify.assert_not_called()
    manager.start_channel.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_update_cannot_clear_last_webhook_credential():
    channel = SimpleNamespace(
        channel_type="feishu", mode="webhook",
        verification_token_encrypted="token", encrypt_key_encrypted=None,
        verification_token="token", encrypt_key=None, app_secret="",
    )
    row = MagicMock()
    row.scalar_one_or_none.return_value = channel
    db = MagicMock(execute=AsyncMock(return_value=row))
    with pytest.raises(HTTPException) as exc:
        await channels.update_channel(uuid4(), channels.ChannelUpdate(verification_token=""), SimpleNamespace(tenant_id=uuid4(), id=uuid4()), db, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())))
    assert exc.value.status_code == 400
    assert channel.verification_token_encrypted == "token"
    db.commit.assert_not_called()
