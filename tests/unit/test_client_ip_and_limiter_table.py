"""The per-IP limit must not be bypassable by a header, nor reset for everyone when the table fills."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.api.routers import reviews as reviews_module
from src.api.routers.reviews import MAX_TRACKED_IPS, _client_ip, _enforce_limits


def req(forwarded=None, ip="10.0.0.1"):
    headers = {"x-forwarded-for": forwarded} if forwarded else {}
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=ip) if ip else None)


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    reviews_module._ip_hits.clear()
    reviews_module._daily.update(day="", count=0)
    monkeypatch.setattr(reviews_module, "DAILY_REVIEW_LIMIT", 10**6)
    yield
    reviews_module._ip_hits.clear()
    reviews_module._daily.update(day="", count=0)


# ---- client address -------------------------------------------------------------------

def test_default_keeps_the_first_forwarded_entry(monkeypatch):
    monkeypatch.setattr(reviews_module, "TRUSTED_PROXY_HOPS", 0)
    assert _client_ip(req("203.0.113.9, 10.1.1.1")) == "203.0.113.9"


@pytest.mark.parametrize("hops,header,expected", [
    (1, "6.6.6.6, 203.0.113.9", "203.0.113.9"),                   # one proxy appended the client
    (2, "6.6.6.6, 203.0.113.9, 172.70.1.1", "203.0.113.9"),       # client, then a CDN edge appended
    (1, " 203.0.113.9 ", "203.0.113.9"),
    (1, "203.0.113.9,", "203.0.113.9"),                           # trailing empty entry ignored
])
def test_with_trusted_hops_the_nth_entry_from_the_right_is_used(monkeypatch, hops, header, expected):
    monkeypatch.setattr(reviews_module, "TRUSTED_PROXY_HOPS", hops)
    assert _client_ip(req(header)) == expected


def test_fewer_entries_than_hops_falls_back_to_the_socket_address(monkeypatch):
    monkeypatch.setattr(reviews_module, "TRUSTED_PROXY_HOPS", 2)
    assert _client_ip(req("6.6.6.6", ip="192.0.2.7")) == "192.0.2.7"
    assert _client_ip(req("", ip="192.0.2.7")) == "192.0.2.7"
    assert _client_ip(req("6.6.6.6", ip=None)) == "unknown"


def test_a_spoofed_leading_entry_no_longer_buys_a_fresh_allowance(monkeypatch):
    monkeypatch.setattr(reviews_module, "TRUSTED_PROXY_HOPS", 1)
    monkeypatch.setattr(reviews_module, "PER_IP_HOURLY_LIMIT", 3)
    for i in range(3):
        _enforce_limits(req(f"1.1.1.{i}, 203.0.113.9"))      # same real client, different forgeries
    with pytest.raises(HTTPException) as exc:
        _enforce_limits(req("1.1.1.99, 203.0.113.9"))
    assert exc.value.status_code == 429


# ---- the table ------------------------------------------------------------------------

def test_a_full_table_does_not_reset_clients_who_are_at_their_limit(monkeypatch):
    monkeypatch.setattr(reviews_module, "PER_IP_HOURLY_LIMIT", 3)
    for _ in range(3):
        _enforce_limits(req(ip="198.51.100.1"))               # at the limit
    now = reviews_module.time.time()
    for i in range(MAX_TRACKED_IPS + 10):                     # a flood of other addresses
        reviews_module._ip_hits[f"x{i}"].append(now)
    with pytest.raises(HTTPException) as exc:
        _enforce_limits(req(ip="198.51.100.1"))
    assert exc.value.status_code == 429
    assert len(reviews_module._ip_hits) <= MAX_TRACKED_IPS + 1


def test_expired_entries_are_dropped_first(monkeypatch):
    now = reviews_module.time.time()
    for i in range(MAX_TRACKED_IPS + 5):
        reviews_module._ip_hits[f"old{i}"].append(now - 7200)
    reviews_module._ip_hits["recent"].extend([now, now])
    _enforce_limits(req(ip="198.51.100.2"))
    assert "recent" in reviews_module._ip_hits
    assert not any(k.startswith("old") for k in reviews_module._ip_hits)


def test_the_table_stays_bounded(monkeypatch):
    now = reviews_module.time.time()
    for i in range(MAX_TRACKED_IPS * 2):
        reviews_module._ip_hits[f"x{i}"].append(now)
    _enforce_limits(req(ip="198.51.100.3"))
    assert len(reviews_module._ip_hits) <= MAX_TRACKED_IPS + 1
