"""Discord caps a message at 2000 chars: a long digest goes out as several messages, split at line
breaks, instead of being cut mid-link."""

from __future__ import annotations

import asyncio

import pytest

from cuga.backend.events import discord_direct as dd

pytestmark = pytest.mark.unit


def test_short_text_is_one_message():
    assert dd.split_message("hello") == ["hello"]


def test_long_text_splits_at_line_breaks_and_loses_nothing():
    lines = [f"line {i} · https://example.com/{i}" for i in range(200)]
    parts = dd.split_message("\n".join(lines), limit=500)
    assert len(parts) > 1 and all(len(p) <= 500 for p in parts)
    assert "\n".join(parts).split("\n") == lines  # every line whole, in order


def test_one_line_longer_than_a_message_is_cut_at_a_space():
    words = " ".join(["word"] * 300)
    parts = dd.split_message(words, limit=200)
    assert all(len(p) <= 200 for p in parts) and " ".join(parts).split() == words.split()


def test_send_message_posts_each_part_and_replies_only_with_the_first(monkeypatch):
    sent = []

    class _R:
        status_code = 200
        text = ""

    class _C:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            sent.append(json)
            return _R()

    monkeypatch.setattr(dd, "bot_token", lambda: "tok")
    monkeypatch.setattr(dd.httpx, "AsyncClient", _C)
    text = "\n".join("x" * 100 for _ in range(50))  # ~5000 chars
    assert asyncio.run(dd.send_message("c1", text, reply_to="m1")) == {"ok": True}
    assert len(sent) == 3 and all(len(b["content"]) <= 2000 for b in sent)
    assert "message_reference" in sent[0] and all("message_reference" not in b for b in sent[1:])
