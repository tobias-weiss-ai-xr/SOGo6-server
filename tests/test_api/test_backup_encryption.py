"""GDPR Art. 32 regression: backup artifacts must be encrypted at rest.

Backups contain personal data (Redis sessions/API-token hashes, LDAP dump,
Postgres rows). With SOGO_AES_ENC_KEY set, artifacts on disk must be
AES-256-GCM ciphertext (no gzip magic, no plaintext), dir 0700 / files 0600,
and restore must transparently decrypt; legacy plaintext backups must still
restore (backward compatibility).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import stat

import pytest

from app.service import sogo_cache
from app.service.backup.BackupService import BackupService
from app.utils.maths import crypto_utils as cu


@pytest.fixture()
def svc(tmp_path, monkeypatch):
    cache = sogo_cache()
    cache.delete("backup:history", "backup:config")
    cache.set("gdpr:probe", "personal-data", ttl=3600)
    monkeypatch.setenv("SOGO_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("SOGO_AES_ENC_KEY", "test-only-aes256-key-32-bytes!!!")
    cu.SOGO_AES_ENC_KEY = "test-only-aes256-key-32-bytes!!!"
    return BackupService(cache=cache, backup_dir=tmp_path)


def _latest_dir(tmp_path):
    return sorted(p for p in tmp_path.iterdir() if p.is_dir())[-1]


def test_artifacts_encrypted_at_rest(svc, tmp_path):
    entry = svc.run_backup()
    bdir = _latest_dir(tmp_path)

    # dir + file permissions
    assert stat.S_IMODE(bdir.stat().st_mode) == 0o700
    manifest = json.loads((bdir / "manifest.json").read_bytes())
    assert stat.S_IMODE((bdir / "manifest.json").stat().st_mode) == 0o600

    src = manifest["sources"]["redis"]
    assert src["encrypted"] is True
    raw = (bdir / src["artifact"]).read_bytes()
    assert stat.S_IMODE((bdir / src["artifact"]).stat().st_mode) == 0o600
    # not gzip, no plaintext leak
    assert not raw.startswith(b"\x1f\x8b")
    assert b"personal-data" not in raw
    # manifest checksum matches stored (encrypted) bytes
    assert hashlib.sha256(raw).hexdigest() == src["sha256"]
    # and decrypts back to the gzip payload
    assert gzip.decompress(cu.decrypt_bytes(raw, "backup")).find(b"personal-data") != -1
    assert entry["status"] in ("completed", "degraded")  # ldap/pg may skip in tests


def test_restore_decrypts_and_tamper_is_refused(svc, tmp_path):
    entry = svc.run_backup()
    bid = entry["id"]
    res = svc.restore(bid)
    assert res["restored"] is True

    # tamper one byte -> verify flags it, restore refuses
    art = _latest_dir(tmp_path) / "redis_snapshot.json.gz"
    data = bytearray(art.read_bytes())
    data[-1] ^= 0xFF
    art.write_bytes(bytes(data))
    assert svc.verify(bid)["checksum_mismatch"]
    assert svc.restore(bid)["restored"] is False


def test_legacy_plaintext_backup_still_restores(tmp_path, monkeypatch):
    cache = sogo_cache()
    cache.delete("backup:history", "backup:config")
    monkeypatch.setenv("SOGO_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("SOGO_BACKUP_ENCRYPT", "0")
    svc = BackupService(cache=cache, backup_dir=tmp_path)
    assert svc.encrypt_backups is False
    entry = svc.run_backup()
    bdir = _latest_dir(tmp_path)
    src = json.loads((bdir / "manifest.json").read_bytes())["sources"]["redis"]
    assert src["encrypted"] is False
    assert (bdir / src["artifact"]).read_bytes().startswith(b"\x1f\x8b")  # plaintext gzip
    assert svc.restore(entry["id"])["restored"] is True
