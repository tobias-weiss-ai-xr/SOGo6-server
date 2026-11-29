"""GDPR Art. 5(1)(e) storage-limitation regression for the audit log.

The tamper-evident audit log stores IP addresses and actor/target
identifiers. When SOGO_AUDIT_RETENTION_DAYS is set, entries older than the
window must be removed on write.
"""
from __future__ import annotations

import json
import time

import pytest

from app.api.v1.admin import ApiAuditLog as aud


@pytest.fixture()
def cache(monkeypatch):
    from app.service import sogo_cache

    c = sogo_cache()
    c.delete(aud._AUDIT_ZSET, aud._AUDIT_SEQ_KEY)
    monkeypatch.setattr(aud, "sogo_cache", lambda: c)
    monkeypatch.setenv("SOGO_AUDIT_RETENTION_DAYS", "")
    aud._MAX_ENTRIES = 10000
    return c


def _write_entry(cache, ts: int, action: str) -> None:
    seq = cache.incr(aud._AUDIT_SEQ_KEY)
    entry = {
        "timestamp": ts, "action": action, "actor": "u", "target": "",
        "detail": "", "ip": "10.0.0.1", "seq": seq, "prev_seq": seq - 1,
    }
    entry["hash"] = aud._entry_hash(entry)
    cache.zset_add(aud._AUDIT_ZSET, json.dumps(entry, sort_keys=True), float(seq))


def test_retention_removes_stale_entries(cache, monkeypatch):
    now = int(time.time())
    _write_entry(cache, now - 3 * 86400, "old-login")
    _write_entry(cache, now - 3600, "recent-login")
    cache.delete(aud._AUDIT_SEQ_KEY)

    monkeypatch.setenv("SOGO_AUDIT_RETENTION_DAYS", "1")
    aud.audit("fresh", actor="u", target="", ip="10.0.0.2")

    actions = [e["action"] for e in aud._all_entries()]
    assert "old-login" not in actions  # >1d -> purged
    assert "recent-login" in actions
    assert "fresh" in actions


def test_no_retention_keeps_entries(cache, monkeypatch):
    now = int(time.time())
    _write_entry(cache, now - 90 * 86400, "ancient-login")
    cache.delete(aud._AUDIT_SEQ_KEY)

    aud.audit("fresh2", actor="u", target="", ip="10.0.0.2")

    actions = [e["action"] for e in aud._all_entries()]
    assert "ancient-login" in actions  # config off -> retained (size cap only)
