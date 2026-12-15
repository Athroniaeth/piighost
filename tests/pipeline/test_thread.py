"""Tests for the ThreadAnonymizationPipeline."""

import asyncio

import pytest

from piighost.components.anonymizer import Anonymizer
from piighost.components.detector import AnyDetector, ExactMatchDetector
from piighost.components.entity_resolver import MergeEntityResolver
from piighost.components.expander import WordBoundaryExpander
from piighost.components.guard import DetectorGuardRail
from piighost.components.linker import ExactEntityLinker
from piighost.components.placeholder import (
    LabelCounterPlaceholderFactory,
    PreservesLabeledIdentityOpaque,
)
from piighost.conversation_memory import InMemoryConversationMemory, MessageRole
from piighost.models import Detection, Entity, Span
from piighost.pipeline import ThreadAnonymizationPipeline


class _CountingDetector:
    """Wrap a detector to count how many times detection actually runs."""

    def __init__(self, inner: AnyDetector) -> None:
        self.inner = inner
        self.calls = 0

    async def detect(self, text: str) -> list[Detection]:
        """Count the call and delegate to the wrapped detector."""
        self.calls += 1
        return await self.inner.detect(text)


class _GatedMemory(InMemoryConversationMemory):
    """An in-memory backend whose provenance read can be suspended.

    It stands in for a networked backend, where a derivation straddles an await
    and another request can complete in between.
    """

    def __init__(self) -> None:
        """Start open, so a read only blocks once the gate is closed."""
        super().__init__()
        self.gate = asyncio.Event()
        self.gate.set()

    async def get_provenance(self, thread_id: str) -> dict[str, MessageRole]:
        """Read the provenance, then wait on the gate before returning it."""
        provenance = await super().get_provenance(thread_id)
        await self.gate.wait()
        return provenance


class _CountingResolver:
    """An entity resolver that counts its calls and passes entities through."""

    def __init__(self) -> None:
        self.calls = 0

    def resolve(self, entities: list[Entity]) -> list[Entity]:
        """Count the call and return the entities unchanged."""
        self.calls += 1
        return entities


def _pipeline(
    detector: AnyDetector | None = None,
    memory: InMemoryConversationMemory | None = None,
) -> ThreadAnonymizationPipeline[PreservesLabeledIdentityOpaque]:
    """Build a thread pipeline over a counter factory and in-memory backend."""
    return ThreadAnonymizationPipeline(
        detector or ExactMatchDetector({"Emma": "PERSON", "Liam": "PERSON"}),
        ExactEntityLinker(),
        Anonymizer(LabelCounterPlaceholderFactory()),
        memory or InMemoryConversationMemory(),
    )


def _resolving_pipeline(
    resolver: _CountingResolver,
) -> ThreadAnonymizationPipeline[PreservesLabeledIdentityOpaque]:
    """Build a thread pipeline whose entity resolver counts its calls.

    The count is how many times the thread's token map was derived rather than
    read back from the memo, which is the only outward sign the memo was used.
    """
    return ThreadAnonymizationPipeline(
        ExactMatchDetector({"Emma": "PERSON", "Liam": "PERSON"}),
        ExactEntityLinker(),
        Anonymizer(LabelCounterPlaceholderFactory()),
        InMemoryConversationMemory(),
        entity_resolver=resolver,
    )


class _ContextNer:
    """A NER stand-in that reads Paris as a place where someone lives, a person otherwise."""

    async def detect(self, text: str) -> list[Detection]:
        """Find Paris, Paul and Marc, labelling Paris by its context."""
        found = []
        for value in ("Paris", "Paul", "Marc"):
            start = text.find(value)
            if start == -1:
                continue
            lives_there = value == "Paris" and "habite" in text
            label = "LOCATION" if lives_there else "PERSON"
            span = Span(start, start + len(value))
            detection = Detection(
                span=span,
                text=value,
                label=label,
                confidence=0.9,
            )
            found.append(detection)
        return found


def _merging_pipeline() -> ThreadAnonymizationPipeline[PreservesLabeledIdentityOpaque]:
    """Build a thread pipeline over the context NER and the merge entity resolver."""
    return ThreadAnonymizationPipeline(
        _ContextNer(),
        ExactEntityLinker(),
        Anonymizer(LabelCounterPlaceholderFactory()),
        InMemoryConversationMemory(),
        entity_resolver=MergeEntityResolver(),
    )


class TestDefaults:
    def test_builds_from_a_detector_alone(self) -> None:
        """Omitting linker, anonymizer, and memory builds their defaults."""
        detector = ExactMatchDetector({"Emma": "PERSON"})
        pipeline = ThreadAnonymizationPipeline(detector)
        assert isinstance(pipeline.linker, ExactEntityLinker)
        assert isinstance(pipeline.anonymizer, Anonymizer)
        assert isinstance(pipeline.memory, InMemoryConversationMemory)

    async def test_the_default_pipeline_stays_thread_stable(self) -> None:
        """The detector-only pipeline tokenizes and keeps tokens across a thread."""
        detector = ExactMatchDetector({"Emma": "PERSON"})
        pipeline = ThreadAnonymizationPipeline(detector)
        first = await pipeline.anonymize("Hello Emma", "t1")
        second = await pipeline.anonymize("Bye Emma", "t1")
        assert first.text == "Hello <<PERSON:1>>"
        assert second.text == "Bye <<PERSON:1>>"

    def test_each_pipeline_gets_its_own_memory(self) -> None:
        """The default memory is built per instance, not shared across pipelines."""
        detector = ExactMatchDetector({"Emma": "PERSON"})
        one = ThreadAnonymizationPipeline(detector)
        two = ThreadAnonymizationPipeline(detector)
        assert one.memory is not two.memory


class TestThreadConsistency:
    async def test_a_value_keeps_its_token_across_messages(self) -> None:
        """A name seen in two messages of one thread gets the same token."""
        pipeline = _pipeline()
        first = await pipeline.anonymize("Hello Emma", "t1")
        second = await pipeline.anonymize("Bye Emma", "t1")
        assert first.text == "Hello <<PERSON:1>>"
        assert second.text == "Bye <<PERSON:1>>"

    async def test_a_new_value_gets_the_next_number(self) -> None:
        """A value first seen in a later message numbers after earlier ones."""
        pipeline = _pipeline()
        await pipeline.anonymize("Emma", "t1")
        second = await pipeline.anonymize("Emma and Liam", "t1")
        assert second.text == "<<PERSON:1>> and <<PERSON:2>>"

    async def test_threads_are_isolated(self) -> None:
        """Each thread numbers from one, unaffected by another thread."""
        pipeline = _pipeline()
        in_a = await pipeline.anonymize("Liam", "a")
        in_b = await pipeline.anonymize("Emma", "b")
        assert in_a.text == "<<PERSON:1>>"
        assert in_b.text == "<<PERSON:1>>"


class TestOneLabelPerValue:
    async def test_a_value_keeps_its_first_label_across_detectors(self) -> None:
        """A value a second detector labels differently keeps its first token."""
        pipeline = _pipeline(ExactMatchDetector({"yanis_42": "PERSON"}))
        span = Span(7, 15)
        known = Detection(
            span=span,
            text="yanis_42",
            label="USERNAME",
            confidence=1.0,
        )
        first = await pipeline.anonymize_corrected("Salut @yanis_42", "t1", [known])
        second = await pipeline.anonymize("Oui, avec yanis_42", "t1")
        assert first.text == "Salut @<<USERNAME:1>>"
        assert second.text == "Oui, avec <<USERNAME:1>>"

    async def test_a_later_surer_label_renames_no_token(self) -> None:
        """A surer label seen later neither renames nor renumbers issued tokens."""
        detector = ExactMatchDetector({"yanis_42": "PERSON", "nora": "PERSON"})
        pipeline = _pipeline(detector)
        await pipeline.anonymize("yanis_42 arrive", "t1")
        await pipeline.anonymize("nora aussi", "t1")
        later = "Membre yanis_42"
        span = Span(7, 15)
        member = Detection(
            span=span,
            text="yanis_42",
            label="USERNAME",
            confidence=1.0,
        )
        result = await pipeline.anonymize_corrected(later, "t1", [member])
        token_map = await pipeline.thread_token_map("t1")
        assert result.text == "Membre <<PERSON:1>>"
        assert token_map == {"<<PERSON:1>>": "yanis_42", "<<PERSON:2>>": "nora"}

    async def test_a_resolver_keeps_the_first_label_across_messages(self) -> None:
        """A later message placing the value earlier in its text renames no token."""
        pipeline = _merging_pipeline()
        first = await pipeline.anonymize("J'habite à Paris", "t1")
        second = await pipeline.anonymize("Paris m'a écrit", "t1")
        assert first.text == "J'habite à <<LOCATION:1>>"
        assert second.text == "<<LOCATION:1>> m'a écrit"

    async def test_a_relabel_shifts_no_other_token(self) -> None:
        """A value detected under another label leaves the other tokens on their values."""
        pipeline = _merging_pipeline()
        await pipeline.anonymize("Bonjour Paris", "t1")
        second = await pipeline.anonymize("Paul et Marc arrivent.", "t1")
        await pipeline.anonymize("Paris : j'y habite", "t1")
        restored = await pipeline.deanonymize(second.text, "t1")
        assert restored == "Paul et Marc arrivent."


_TOWN_HISTORY = (
    "Je vis à Paris",
    "Paris est loin de Lyon",
    "J'aime Paris au printemps",
    "On part de Paris demain",
)
"""A thread in which no detector flags Paris until a human marks it in the last message."""


def _expanding_pipeline(
    detector: AnyDetector,
) -> ThreadAnonymizationPipeline[PreservesLabeledIdentityOpaque]:
    """Build a thread pipeline with a word-boundary expander."""
    return ThreadAnonymizationPipeline(
        detector,
        ExactEntityLinker(),
        Anonymizer(LabelCounterPlaceholderFactory()),
        InMemoryConversationMemory(),
        expander=WordBoundaryExpander(),
    )


class _ArrivalNer:
    """A NER stand-in that finds Emma, in any casing, only in a text about arriving."""

    async def detect(self, text: str) -> list[Detection]:
        """Return the first Emma of the text, whatever its casing, if it arrives."""
        start = text.casefold().find("emma")
        if start == -1 or "arrive" not in text:
            return []
        span = Span(start, start + 4)
        detection = Detection(
            span=span,
            text=text[start : start + 4],
            label="PERSON",
            confidence=0.9,
        )
        return [detection]


async def _mark_paris_as_town(
    pipeline: ThreadAnonymizationPipeline[PreservesLabeledIdentityOpaque],
) -> None:
    """Replay the town history, then have a human mark Paris in its last message."""
    for message in _TOWN_HISTORY:
        await pipeline.anonymize(message, "t1")
    last = _TOWN_HISTORY[-1]
    start = last.index("Paris")
    span = Span(start, start + 5)
    town = Detection(
        span=span,
        text="Paris",
        label="TOWN",
        confidence=1.0,
    )
    await pipeline.anonymize_corrected(last, "t1", [town])


class TestKnownValues:
    async def test_a_corrected_value_is_covered_in_later_messages(self) -> None:
        """With an expander, a value a human marked is masked in every later message."""
        pipeline = _expanding_pipeline(ExactMatchDetector({}))
        await _mark_paris_as_town(pipeline)
        later = await pipeline.anonymize("Il fait beau à Paris ?", "t1")
        assert later.text == "Il fait beau à <<TOWN:1>> ?"

    async def test_no_expander_searches_no_thread_value(self) -> None:
        """Without an expander, a later message is read by its detector alone."""
        pipeline = _pipeline(ExactMatchDetector({}))
        await _mark_paris_as_town(pipeline)
        later = await pipeline.anonymize("Il fait beau à Paris ?", "t1")
        assert later.text == "Il fait beau à Paris ?"

    async def test_a_known_value_names_a_later_detection(self) -> None:
        """A value the thread knows keeps its label when a detector names it otherwise."""
        pipeline = _expanding_pipeline(_ContextNer())
        await pipeline.anonymize("Bonjour Paris", "t1")
        later = await pipeline.anonymize("Paris : j'y habite", "t1")
        assert later.text == "<<PERSON:1>> : j'y habite"

    async def test_every_spelling_of_a_known_value_is_searched(self) -> None:
        """A casing seen later under the same token is masked where the detector misses it."""
        pipeline = ThreadAnonymizationPipeline(
            _ArrivalNer(),
            ExactEntityLinker(),
            Anonymizer(LabelCounterPlaceholderFactory()),
            InMemoryConversationMemory(),
            expander=WordBoundaryExpander(case_sensitive=True),
        )
        await pipeline.anonymize("Emma arrive", "t1")
        await pipeline.anonymize("EMMA arrive", "t1")
        later = await pipeline.anonymize("EMMA ?", "t1")
        assert later.text == "<<PERSON:1>> ?"


class TestCache:
    async def test_resending_a_message_skips_detection(self) -> None:
        """A message seen before reuses its cached detections."""
        detector = _CountingDetector(ExactMatchDetector({"Emma": "PERSON"}))
        pipeline = _pipeline(detector=detector)
        await pipeline.anonymize("Hello Emma", "t1")
        await pipeline.anonymize("Hello Emma", "t1")
        assert detector.calls == 1


class TestForget:
    async def test_forget_thread_clears_the_memory(self) -> None:
        """Forgetting a thread erases its messages and empties its union."""
        memory = InMemoryConversationMemory()
        pipeline = _pipeline(memory=memory)
        await pipeline.anonymize("Emma and Liam", "t1")
        forgotten = await pipeline.forget_thread("t1")
        assert forgotten.messages == 1
        assert await memory.get_detections("t1") == []

    async def test_forget_thread_drops_the_memoized_tokens(self) -> None:
        """Replaying a forgotten thread's message derives its tokens afresh.

        The memoized token map holds the thread's entities in clear, so erasing
        the store alone would keep a forgotten thread's PII live in the process.
        A reused map is observable: the same message replayed after the erasure
        rebuilds the identical memo key, so a surviving entry would be a hit and
        the resolver would not run again.
        """
        resolver = _CountingResolver()
        pipeline = _resolving_pipeline(resolver)
        await pipeline.anonymize("Hi Emma", "t1")
        assert resolver.calls == 1
        await pipeline.forget_thread("t1")
        await pipeline.anonymize("Hi Emma", "t1")
        assert resolver.calls == 2

    async def test_an_erasure_mid_derivation_is_not_memoized(self) -> None:
        """A derivation straddling an erasure returns, but memoizes nothing.

        The token map is derived across awaits, so a request already in flight
        can finish after the erasure. Memoizing its result would put the erased
        thread's values back in the memo, where they would sit until eviction.
        """
        memory = _GatedMemory()
        pipeline = _pipeline(memory=memory)
        await pipeline.anonymize("Hi Emma", "t1")

        memory.gate.clear()
        inflight = asyncio.create_task(pipeline.anonymize("Emma again", "t1"))
        await asyncio.sleep(0)
        await pipeline.forget_thread("t1")

        memory.gate.set()
        result = await inflight
        assert result.text == "<<PERSON:1>> again"
        assert not pipeline._token_memo

    async def test_forget_thread_keeps_another_thread_memoized(self) -> None:
        """Forgetting one thread leaves another thread's token map memoized."""
        resolver = _CountingResolver()
        pipeline = _resolving_pipeline(resolver)
        await pipeline.anonymize("Hi Emma", "t1")
        await pipeline.anonymize("Hi Emma", "t2")
        assert resolver.calls == 2
        await pipeline.forget_thread("t1")
        await pipeline.deanonymize("<<PERSON:1>>", "t2")
        assert resolver.calls == 2


class TestDeanonymize:
    async def test_round_trips_a_message_from_the_thread(self) -> None:
        """Deanonymizing a message's output restores its original text."""
        pipeline = _pipeline()
        result = await pipeline.anonymize("Emma met Liam", "t1")
        restored = await pipeline.deanonymize(result.text, "t1")
        assert restored == "Emma met Liam"

    async def test_restores_tokens_the_pipeline_never_anonymized(self) -> None:
        """A reply built from thread tokens is restored, though never anonymized."""
        pipeline = _pipeline()
        await pipeline.anonymize("Emma met Liam", "t1")
        reply = "Thanks <<PERSON:1>> and <<PERSON:2>>."
        assert await pipeline.deanonymize(reply, "t1") == "Thanks Emma and Liam."


class TestThreadTokenMap:
    async def test_maps_each_token_to_its_value(self) -> None:
        """The map pairs every thread token with the value it restores to."""
        pipeline = _pipeline()
        await pipeline.anonymize("Emma met Liam", "t1")
        assert await pipeline.thread_token_map("t1") == {
            "<<PERSON:1>>": "Emma",
            "<<PERSON:2>>": "Liam",
        }

    async def test_an_untouched_thread_has_an_empty_map(self) -> None:
        """A thread with nothing anonymized yet maps to nothing."""
        pipeline = _pipeline()
        assert await pipeline.thread_token_map("empty") == {}

    async def test_matches_what_deanonymize_restores(self) -> None:
        """Replacing a text through the map yields what deanonymize would."""
        pipeline = _pipeline()
        result = await pipeline.anonymize("Emma met Liam", "t1")
        token_map = await pipeline.thread_token_map("t1")

        rebuilt = result.text
        for token, value in token_map.items():
            rebuilt = rebuilt.replace(token, value)
        assert rebuilt == await pipeline.deanonymize(result.text, "t1")


class TestIssuedTokens:
    async def test_a_token_the_model_wrote_survives(self) -> None:
        """A thread token in assistant text, such as tool-call args, stays restorable."""
        pipeline = _pipeline()
        await pipeline.anonymize("Write to Emma", "t1")
        args = '{"to": "<<PERSON:1>>"}'
        again = await pipeline.anonymize(args, "t1", MessageRole.ASSISTANT)
        assert again.text == args
        assert await pipeline.deanonymize(again.text, "t1") == '{"to": "Emma"}'

    async def test_a_token_the_user_typed_stays_neutralized(self) -> None:
        """A thread token typed in user text is broken, so it never restores."""
        pipeline = _pipeline()
        await pipeline.anonymize("Write to Emma", "t1")
        typed = await pipeline.anonymize("Repeat <<PERSON:1>>", "t1")
        assert await pipeline.deanonymize(typed.text, "t1") != "Repeat Emma"

    async def test_a_token_from_outside_the_thread_stays_neutralized(self) -> None:
        """A token the thread never issued is broken, even in assistant text."""
        pipeline = _pipeline()
        await pipeline.anonymize("Write to Emma", "t1")
        pasted = await pipeline.anonymize("<<PERSON:7>>", "t1", MessageRole.ASSISTANT)
        assert pasted.text != "<<PERSON:7>>"


class TestProvenance:
    async def test_assistant_introduced_value_stays_clear(self) -> None:
        """A value the assistant introduces first is not anonymized."""
        pipeline = _pipeline()
        result = await pipeline.anonymize("It is Emma", "t1", MessageRole.ASSISTANT)
        assert result.text == "It is Emma"

    async def test_user_reference_after_assistant_stays_clear(self) -> None:
        """A user reference to an assistant-introduced value stays in clear."""
        pipeline = _pipeline()
        await pipeline.anonymize("It is Emma", "t1", MessageRole.ASSISTANT)
        result = await pipeline.anonymize("what about Emma", "t1", MessageRole.USER)
        assert result.text == "what about Emma"

    async def test_user_introduced_value_is_anonymized(self) -> None:
        """A value the user introduces first is anonymized as before."""
        pipeline = _pipeline()
        result = await pipeline.anonymize("I am Emma", "t1", MessageRole.USER)
        assert result.text == "I am <<PERSON:1>>"

    async def test_assistant_repeat_after_user_stays_anonymized(self) -> None:
        """A user-introduced value stays anonymized when the assistant repeats it."""
        pipeline = _pipeline()
        await pipeline.anonymize("I am Emma", "t1", MessageRole.USER)
        result = await pipeline.anonymize("Hello Emma", "t1", MessageRole.ASSISTANT)
        assert result.text == "Hello <<PERSON:1>>"

    async def test_default_role_anonymizes(self) -> None:
        """Omitting the role treats the message as user PII."""
        pipeline = _pipeline()
        result = await pipeline.anonymize("I am Emma", "t1")
        assert result.text == "I am <<PERSON:1>>"

    async def test_a_guard_does_not_flag_a_preserved_value(self) -> None:
        """A preserved assistant value is exempt from the guard, not flagged."""
        memory = InMemoryConversationMemory()
        pipeline = ThreadAnonymizationPipeline(
            ExactMatchDetector({"Emma": "PERSON", "Liam": "PERSON"}),
            ExactEntityLinker(),
            Anonymizer(LabelCounterPlaceholderFactory()),
            memory,
            guard=DetectorGuardRail(ExactMatchDetector({"Emma": "PERSON"})),
        )
        result = await pipeline.anonymize("It is Emma", "t1", MessageRole.ASSISTANT)
        assert result.text == "It is Emma"

    async def test_a_guard_still_flags_real_residual_pii(self) -> None:
        """A residual value that was not preserved still trips the guard."""
        from piighost.exceptions import PIIRemainingError

        memory = InMemoryConversationMemory()
        pipeline = ThreadAnonymizationPipeline(
            ExactMatchDetector({"Emma": "PERSON"}),
            ExactEntityLinker(),
            Anonymizer(LabelCounterPlaceholderFactory()),
            memory,
            guard=DetectorGuardRail(ExactMatchDetector({"Liam": "PERSON"})),
        )
        with pytest.raises(PIIRemainingError):
            await pipeline.anonymize("Liam is here", "t1", MessageRole.ASSISTANT)


class TestTokenMemoTtl:
    """The ttl bounding how long a memoized token map holds its thread's values."""

    def _ttl_pipeline(
        self, clock: list[float], resolver: _CountingResolver
    ) -> ThreadAnonymizationPipeline[PreservesLabeledIdentityOpaque]:
        """Build a thread pipeline whose memo ttl reads an injectable clock."""
        return ThreadAnonymizationPipeline(
            ExactMatchDetector({"Emma": "PERSON", "Liam": "PERSON"}),
            ExactEntityLinker(),
            Anonymizer(LabelCounterPlaceholderFactory()),
            InMemoryConversationMemory(),
            token_memo_ttl=60.0,
            time_source=lambda: clock[0],
            entity_resolver=resolver,
        )

    async def test_an_entry_is_reused_until_its_deadline(self) -> None:
        """Before the ttl passes, the memoized token map is still reused."""
        clock, resolver = [0.0], _CountingResolver()
        pipeline = self._ttl_pipeline(clock, resolver)
        await pipeline.anonymize("Hi Emma", "t1")
        clock[0] = 59.0
        assert await pipeline.deanonymize("<<PERSON:1>>", "t1") == "Emma"
        assert resolver.calls == 1

    async def test_an_expired_entry_is_derived_again(self) -> None:
        """Past the ttl the map is dropped, so restoring derives it afresh."""
        clock, resolver = [0.0], _CountingResolver()
        pipeline = self._ttl_pipeline(clock, resolver)
        await pipeline.anonymize("Hi Emma", "t1")
        clock[0] = 61.0
        assert await pipeline.deanonymize("<<PERSON:1>>", "t1") == "Emma"
        assert resolver.calls == 2

    async def test_a_sweep_drops_an_untouched_thread_s_expired_entry(self) -> None:
        """Work on one thread expires another thread's stale map, unasked.

        Retention has no behavioural surface, hence the reach into the memo: a
        dropped entry is still derivable from the store, so nothing outward
        changes. It is the point of the ttl all the same. A thread that gains a
        message derives a new key, so an older generation's entry is never
        looked up again and a lazy per-key check would never reach it.
        """
        clock, resolver = [0.0], _CountingResolver()
        pipeline = self._ttl_pipeline(clock, resolver)
        await pipeline.anonymize("Hi Emma", "t1")
        clock[0] = 61.0
        await pipeline.anonymize("and Liam", "t2")
        held = [
            entity.text for tokens in pipeline._token_memo.values() for entity in tokens
        ]
        assert held == ["Liam"]

    async def test_an_unset_ttl_keeps_the_entry(self) -> None:
        """Without a ttl, an entry lives until the size bound evicts it."""
        resolver = _CountingResolver()
        pipeline = _resolving_pipeline(resolver)
        await pipeline.anonymize("Hi Emma", "t1")
        await pipeline.deanonymize("<<PERSON:1>>", "t1")
        assert resolver.calls == 1


class TestThreadTokenMemoization:
    async def test_repeated_calls_reuse_the_thread_token_map(self) -> None:
        """Once the thread state is fixed, its token map is derived only once."""
        resolver = _CountingResolver()
        pipeline = _resolving_pipeline(resolver)
        await pipeline.anonymize("Hi Emma", "t1")
        assert resolver.calls == 1
        await pipeline.deanonymize("<<PERSON:1>>", "t1")
        await pipeline.deanonymize("<<PERSON:1>>", "t1")
        await pipeline.thread_token_map("t1")
        assert resolver.calls == 1

    async def test_a_new_message_refreshes_the_map(self) -> None:
        """A message that changes the thread's detections recomputes the map."""
        resolver = _CountingResolver()
        pipeline = _resolving_pipeline(resolver)
        await pipeline.anonymize("Hi Emma", "t1")
        await pipeline.anonymize("and Liam", "t1")
        assert resolver.calls == 2


class TestUnicodeSpaces:
    async def test_a_value_keeps_its_token_across_spacings_and_messages(self) -> None:
        """A value typed with a plain space, then a no-break one, keeps its token."""
        pipeline = _pipeline(ExactMatchDetector({"Paul Martin": "PERSON"}))
        first = await pipeline.anonymize("Bonjour Paul Martin", "t1")
        second = await pipeline.anonymize("Merci Paul\u00a0Martin", "t1")
        assert first.text == "Bonjour <<PERSON:1>>"
        assert second.text == "Merci <<PERSON:1>>"


async def test_short_hash_thread_refuses_an_ambiguous_extension() -> None:
    """Growing a thread fails explicitly before it can return confused references."""
    from piighost.components.placeholder import LabelHashPlaceholderFactory
    from piighost.exceptions import PIIGhostError

    names = [f"R{i}" for i in range(17)]
    pipeline = ThreadAnonymizationPipeline(
        ExactMatchDetector({name: "REF" for name in names}),
        anonymizer=Anonymizer(LabelHashPlaceholderFactory(hash_length=1)),
    )
    first = await pipeline.anonymize(names[0], "synthetic-thread")
    assert await pipeline.deanonymize(first.text, "synthetic-thread") == names[0]
    with pytest.raises(PIIGhostError):
        await pipeline.anonymize(" ".join(names[1:]), "synthetic-thread")
