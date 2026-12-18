"""Tests for the SQLAlchemy conversation memory backend."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.util.concurrency import await_only

from piighost.components.detector import ExactMatchDetector
from piighost.conversation_memory import (
    AnyConversationMemory,
    SqlAlchemyConversationMemory,
)
from piighost.conversation_memory.base import MessageRole
from piighost.exceptions import PIIGhostSecurityWarning
from piighost.pipeline import ThreadAnonymizationPipeline

_AES_KEY = b"0123456789abcdef0123456789abcdef"
"""A 32-byte key, the AES-256 size."""


@pytest_asyncio.fixture
async def memory(tmp_path: Path) -> AsyncIterator[SqlAlchemyConversationMemory]:
    """Build a schema-created sqlite-backed memory over a temp file database."""
    url = f"sqlite+aiosqlite:///{tmp_path / 'memory.db'}"
    engine = create_async_engine(url)
    store = SqlAlchemyConversationMemory(engine)
    await store.create_schema()
    yield store
    await engine.dispose()


class TestConformance:
    def test_satisfies_the_port(self, memory: SqlAlchemyConversationMemory) -> None:
        """The backend is an AnyConversationMemory."""
        assert isinstance(memory, AnyConversationMemory)


class TestRoundTrip:
    async def test_remembers_and_returns_a_message(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """A remembered message's detections come back for that message."""
        detections = await ExactMatchDetector({"Emma": "PERSON"}).detect("Hi Emma")
        await memory.remember("t1", "Hi Emma", detections)
        assert await memory.get_detections("t1", "Hi Emma") == detections

    async def test_unseen_message_returns_none(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """A message never remembered returns None so detection runs."""
        assert await memory.get_detections("t1", "never") is None

    async def test_whole_thread_unions_in_first_seen_order(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """With no message, the union of every message's detections is returned."""
        first = await ExactMatchDetector({"Emma": "PERSON"}).detect("Hi Emma")
        second = await ExactMatchDetector({"Liam": "PERSON"}).detect("and Liam")
        await memory.remember("t1", "Hi Emma", first)
        await memory.remember("t1", "and Liam", second)
        assert await memory.get_detections("t1") == first + second

    async def test_clean_message_is_a_hit_with_no_detections(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """A remembered clean message is a hit returning an empty list, not None."""
        await memory.remember("t1", "nothing here", [])
        assert await memory.get_detections("t1", "nothing here") == []
        assert await memory.get_detections("t1", "unseen") is None

    async def test_rewriting_a_message_keeps_first_seen_order(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """Re-remembering a message updates it in place without reordering."""
        emma = await ExactMatchDetector({"Emma": "PERSON"}).detect("Hi Emma")
        liam = await ExactMatchDetector({"Liam": "PERSON"}).detect("and Liam")
        await memory.remember("t1", "Hi Emma", emma)
        await memory.remember("t1", "and Liam", liam)
        await memory.remember("t1", "Hi Emma", emma)  # rewrite
        assert await memory.get_detections("t1") == emma + liam


class TestProvenance:
    async def test_first_occurrence_role_wins(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """A value keeps the role of its earliest message."""
        detections = await ExactMatchDetector({"Emma": "PERSON"}).detect("Emma")
        await memory.remember("t1", "Emma", detections, role=MessageRole.ASSISTANT)
        await memory.remember("t1", "Emma again", detections, role=MessageRole.USER)
        assert (await memory.get_provenance("t1"))["emma"] is MessageRole.ASSISTANT


class TestForget:
    async def test_forget_reports_and_erases(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """Forgetting a thread erases it and reports the counts dropped."""
        detections = await ExactMatchDetector({"Emma": "PERSON"}).detect("Hi Emma")
        await memory.remember("t1", "Hi Emma", detections)
        forgotten = await memory.forget("t1")
        assert forgotten.messages == 1
        assert forgotten.detections == 1
        assert await memory.get_detections("t1") == []

    async def test_forget_unknown_thread_reports_zero(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """Forgetting a thread never written drops nothing."""
        forgotten = await memory.forget("ghost")
        assert forgotten.messages == 0
        assert forgotten.detections == 0


class TestCrypto:
    async def test_exactly_one_of_hasher_cipher_is_refused(
        self, tmp_path: Path
    ) -> None:
        """Providing only a hasher, or only a cipher, is a misuse."""
        from piighost.crypto.hasher import Sha256Hasher

        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'x.db'}")
        with pytest.raises(ValueError):
            SqlAlchemyConversationMemory(engine, hasher=Sha256Hasher("pepper"))
        await engine.dispose()

    async def test_encrypted_round_trip(self, tmp_path: Path) -> None:
        """With a hasher and cipher, detections still round-trip through crypto."""
        from piighost.crypto.cipher import AesGcmCipher
        from piighost.crypto.hasher import Sha256Hasher

        url = f"sqlite+aiosqlite:///{tmp_path / 'secure.db'}"
        engine = create_async_engine(url)
        hasher = Sha256Hasher("pepper")
        cipher = AesGcmCipher(_AES_KEY)
        store = SqlAlchemyConversationMemory(engine, hasher=hasher, cipher=cipher)
        await store.create_schema()
        detections = await ExactMatchDetector({"Emma": "PERSON"}).detect("Hi Emma")
        await store.remember("t1", "Hi Emma", detections)
        assert await store.get_detections("t1", "Hi Emma") == detections
        await engine.dispose()


class TestWarning:
    async def test_networked_dialect_without_crypto_warns(self) -> None:
        """A postgres engine with no crypto warns; building it does not connect."""
        engine = create_async_engine("postgresql+asyncpg://u:p@localhost/db")
        with pytest.warns(PIIGhostSecurityWarning):
            SqlAlchemyConversationMemory(engine)
        await engine.dispose()

    def test_sqlite_without_crypto_is_silent(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """A sqlite backend without crypto does not warn (local dev)."""
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("error", PIIGhostSecurityWarning)
            assert isinstance(memory, SqlAlchemyConversationMemory)


LATEST_CASES: dict[str, tuple[tuple[str, ...], str, bool]] = {
    "the last new message": (("m1", "m2"), "m2", True),
    "an earlier message": (("m1", "m2"), "m1", False),
    "a rewritten earlier message": (("m1", "m2", "m1"), "m1", False),
    "a message never written": (("m1",), "m9", False),
}
"""Messages written in order, the message probed, and whether it is the latest."""


class TestIsLatest:
    @pytest.mark.parametrize(
        ("written", "probed", "latest"),
        LATEST_CASES.values(),
        ids=LATEST_CASES.keys(),
    )
    async def test_only_the_last_new_message_is_latest(
        self,
        memory: SqlAlchemyConversationMemory,
        written: tuple[str, ...],
        probed: str,
        latest: bool,
    ) -> None:
        """A message is the latest until another is first written after it."""
        detections = await ExactMatchDetector({"Emma": "PERSON"}).detect("Emma")
        for message in written:
            await memory.remember("t1", message, detections)
        assert await memory.is_latest("t1", probed) is latest

    async def test_an_unknown_thread_has_no_latest_message(
        self, memory: SqlAlchemyConversationMemory
    ) -> None:
        """A thread never written to holds no latest message."""
        assert await memory.is_latest("never", "m1") is False


class TestConcurrency:
    async def test_concurrent_identical_first_writes_both_succeed(
        self, tmp_path: Path
    ) -> None:
        """Two simultaneous first writes share one row and return one token."""
        url = f"sqlite+aiosqlite:///{tmp_path / 'threads.db'}"
        engine = create_async_engine(url)
        try:
            memory = SqlAlchemyConversationMemory(engine)
            await memory.create_schema()
            detector = ExactMatchDetector({"R01": "REF"})
            pipes = [
                ThreadAnonymizationPipeline(detector, memory=memory) for _ in range(2)
            ]
            gate = asyncio.Barrier(2)

            @event.listens_for(engine.sync_engine, "after_cursor_execute")
            def align(
                conn: Any,
                cursor: Any,
                statement: str,
                params: Any,
                context: Any,
                many: bool,
            ) -> None:
                """Align the old check-then-write schedule without changing SQL."""
                if statement.startswith("SELECT piighost_conversation_messages.id "):
                    await_only(asyncio.wait_for(gate.wait(), timeout=5))

            results = await asyncio.gather(
                *(pipe.anonymize("R01", "t") for pipe in pipes)
            )
            assert [result.text for result in results] == ["<<REF:1>>", "<<REF:1>>"]
            assert len(await memory.get_detections("t")) == 1
            assert await pipes[0].deanonymize("<<REF:1>>", "t") == "R01"
        finally:
            await engine.dispose()
