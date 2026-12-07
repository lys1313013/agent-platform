"""Regression coverage for node-only encrypted browser profiles."""

import base64
import importlib
import io
import shutil
import tarfile
from pathlib import Path
from uuid import uuid4

import pytest

NODE_DIR = Path(__file__).resolve().parents[1] / "cloud-browser" / "node"
COOKIE_BYTES = b"synthetic authenticated website cookie"


@pytest.fixture
def profile_store(monkeypatch):
    monkeypatch.syspath_prepend(str(NODE_DIR))
    return importlib.import_module("profile_store")


def archive(*, unsafe_type=None):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        root = tarfile.TarInfo("chromium-profile")
        root.type = tarfile.DIRTYPE
        tar.addfile(root)

        cookies = tarfile.TarInfo("chromium-profile/Cookies")
        cookies.mode = 0o777
        cookies.size = len(COOKIE_BYTES)
        tar.addfile(cookies, io.BytesIO(COOKIE_BYTES))
        if unsafe_type is not None:
            malicious = tarfile.TarInfo("chromium-profile/escape")
            malicious.type = unsafe_type
            malicious.linkname = "../../../secret"
            tar.addfile(malicious)
    return stream.getvalue()


def test_saved_identity_is_encrypted_and_restores_after_restart(tmp_path, profile_store):
    module = profile_store
    key = b"k" * 32
    owner = module.ProfileIdentity(uuid4(), uuid4(), uuid4())
    service = module.ProfileStore(tmp_path, key)
    assert service.restore(owner) is None
    service.save(owner, archive())

    profile_dir = tmp_path / owner.path
    assert {item.name for item in profile_dir.iterdir()} == {"key", "snapshot"}
    for item in profile_dir.iterdir():
        assert COOKIE_BYTES not in item.read_bytes()
        assert item.stat().st_mode & 0o777 == 0o600

    restarted = module.ProfileStore(tmp_path, key)
    restored = restarted.restore(owner)
    assert restored is not None
    with tarfile.open(fileobj=io.BytesIO(restored), mode="r:") as tar:
        cookies = tar.getmember("chromium-profile/Cookies")
        assert (cookies.uid, cookies.gid, cookies.mode) == (10001, 10001, 0o600)
        assert tar.extractfile(cookies).read() == COOKIE_BYTES

    for wrong_owner in (
        module.ProfileIdentity(uuid4(), owner.user_id, owner.profile_id),
        module.ProfileIdentity(owner.tenant_id, uuid4(), owner.profile_id),
    ):
        assert restarted.restore(wrong_owner) is None
        shutil.copytree(profile_dir, tmp_path / wrong_owner.path)
        with pytest.raises(module.ProfileStoreError, match="restore_failed"):
            restarted.restore(wrong_owner)

    wrong_master_key = module.ProfileStore(tmp_path, b"r" * 32)
    with pytest.raises(module.ProfileStoreError, match="restore_failed"):
        wrong_master_key.restore(owner)

    restarted.delete(owner)
    restarted.delete(owner)
    assert not profile_dir.exists()
    assert restarted.restore(owner) is None


@pytest.mark.parametrize("unsafe_type", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_unsafe_archive_preserves_previous_snapshot(tmp_path, profile_store, unsafe_type):
    module = profile_store
    owner = module.ProfileIdentity(uuid4(), uuid4(), uuid4())
    service = module.ProfileStore(tmp_path, b"k" * 32)
    service.save(owner, archive())
    original = service.restore(owner)

    with pytest.raises(module.ProfileStoreError, match="invalid_archive"):
        service.save(owner, archive(unsafe_type=unsafe_type))

    assert service.restore(owner) == original


def test_corruption_cannot_restore(tmp_path, profile_store):
    module = profile_store
    owner = module.ProfileIdentity(uuid4(), uuid4(), uuid4())
    service = module.ProfileStore(tmp_path, b"k" * 32)
    service.save(owner, archive())
    snapshot = tmp_path / owner.path / "snapshot"
    corrupted = bytearray(snapshot.read_bytes())
    corrupted[-1] ^= 1
    snapshot.write_bytes(corrupted)

    with pytest.raises(module.ProfileStoreError, match="restore_failed"):
        service.restore(owner)


def test_storage_is_enabled_only_with_independent_key(tmp_path, monkeypatch, profile_store):
    directory = tmp_path / "profiles"
    token = base64.b64encode(b"t" * 32).decode()
    monkeypatch.setenv("CLOUD_BROWSER_PROFILE_STORE_DIR", str(directory))
    monkeypatch.setenv("CLOUD_BROWSER_NODE_TOKEN", token)
    monkeypatch.setenv("CLOUD_BROWSER_PROFILE_STORE_KEY", token)
    assert profile_store.ProfileStore.from_env() is None
    assert not directory.exists()

    key = base64.b64encode(b"k" * 32).decode()
    monkeypatch.setenv("CLOUD_BROWSER_PROFILE_STORE_KEY", key)
    assert profile_store.ProfileStore.from_env() is not None
    assert directory.stat().st_mode & 0o777 == 0o700


def test_missing_store_after_start_cannot_restore_a_fresh_identity(tmp_path, profile_store):
    directory = tmp_path / "profiles"
    directory.mkdir()
    store = profile_store.ProfileStore(directory, b"k" * 32)
    owner = profile_store.ProfileIdentity(uuid4(), uuid4(), uuid4())
    assert store.available()
    directory.rename(tmp_path / "offline")

    assert not store.available()
    with pytest.raises(profile_store.ProfileStoreError, match="storage_unavailable"):
        store.restore(owner)
