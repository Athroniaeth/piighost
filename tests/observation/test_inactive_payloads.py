"""Inactive tracing leaves all trace-only payload work unperformed."""

import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal, NoReturn

import pytest

from piighost.components.anonymizer import Anonymizer
from piighost.components.detector import ExactMatchDetector
from piighost.components.guard import DetectorGuardRail
from piighost.components.placeholder import LabelCounterPlaceholderFactory
from piighost.components.placeholder.tags import PreservesLabeledIdentityOpaque
from piighost.exceptions import PIIRemainingError
from piighost.models import Entity
from piighost.observation import AnyObservationSpan, NoOpSpan
from piighost.pipeline import AnonymizationPipeline, ThreadAnonymizationPipeline

_KINDS = ("single", "thread")
"""The two pipeline entry points that construct trace payloads."""


class _CountingRedactor(LabelCounterPlaceholderFactory):
    """A separate trace renderer whose calls expose otherwise discarded work."""

    def __init__(self) -> None:
        super().__init__(prefix="[", suffix="]")
        self.calls = 0

    def create(
        self, entities: list[Entity]
    ) -> dict[Entity, PreservesLabeledIdentityOpaque]:
        """Count each trace-only token allocation."""
        self.calls += 1
        return super().create(entities)


class _CapturedSpan(NoOpSpan):
    """An active custom span that records its input and output payloads."""

    def __init__(self, values: list[Any]) -> None:
        self.values = values

    def set_input(self, value: Any) -> None:
        """Keep an input exactly as passed by the pipeline."""
        self.values.append(value)

    def set_output(self, value: Any) -> None:
        """Keep an output exactly as passed by the pipeline."""
        self.values.append(value)


class _InactiveSpan(NoOpSpan):
    """An inactive custom span refuses newly allocated structured payloads."""

    def set_output(self, value: Any) -> None:
        """An already-rendered output text is cheap, a list or dict is not."""
        assert not isinstance(value, (list, dict))


class _ToggleTracer:
    """A custom tracer can start consuming spans after pipeline construction."""

    def __init__(self) -> None:
        self.active = False
        self.values: list[Any] = []
        self.inactive_span: AnyObservationSpan = NoOpSpan()

    def is_active(self) -> bool:
        """Activity follows the current consumer rather than construction time."""
        return self.active

    @contextmanager
    def span(self, name: str) -> Iterator[AnyObservationSpan]:
        """Capture active payloads or yield the configured inactive handle."""
        if self.active:
            yield _CapturedSpan(self.values)
        else:
            yield self.inactive_span


def _pipeline(
    kind: Literal["single", "thread"],
    tracer: _ToggleTracer,
    redactor: _CountingRedactor | None = None,
    guard: DetectorGuardRail | None = None,
) -> (
    AnonymizationPipeline[PreservesLabeledIdentityOpaque]
    | ThreadAnonymizationPipeline[PreservesLabeledIdentityOpaque]
):
    """Build one concrete pipeline with an observable trace consumer."""
    detector = ExactMatchDetector({"Ada": "PERSON", "Lin": "PERSON"})
    factory = LabelCounterPlaceholderFactory()
    anonymizer = Anonymizer(factory)
    cls = AnonymizationPipeline if kind == "single" else ThreadAnonymizationPipeline
    pipeline = cls(
        detector,
        anonymizer=anonymizer,
        observation_redactor=redactor,
        trace_clear_text=True,
        guard=guard,
    )
    pipeline._tracer = tracer
    return pipeline


async def _run(
    pipeline: AnonymizationPipeline[PreservesLabeledIdentityOpaque]
    | ThreadAnonymizationPipeline[PreservesLabeledIdentityOpaque],
) -> str:
    """Run either public entry point on the same two-value message."""
    text = "Ada met Lin"
    if isinstance(pipeline, ThreadAnonymizationPipeline):
        result = await pipeline.anonymize(text, "demo")
    else:
        result = await pipeline.anonymize(text)
    return result.text


@pytest.mark.parametrize("kind", _KINDS)
async def test_inactive_redactor_work_is_skipped_until_tracing_activates(
    kind: Literal["single", "thread"],
) -> None:
    """Trace redactors are unused while inactive and work after late activation."""
    tracer = _ToggleTracer()
    redactor = _CountingRedactor()
    pipeline = _pipeline(kind, tracer, redactor)
    first = await _run(pipeline)
    assert redactor.calls == 0
    assert first == "<<PERSON:1>> met <<PERSON:2>>"

    tracer.active = True
    second = await _run(pipeline)
    assert second == first
    assert redactor.calls == 3
    assert "[PERSON:1] met [PERSON:2]" in tracer.values
    assert "Ada" not in str(tracer.values)
    assert "Lin" not in str(tracer.values)


@pytest.mark.parametrize("kind", _KINDS)
async def test_inactive_without_redactor_does_not_build_payloads(
    kind: Literal["single", "thread"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inactive tracing skips raw payload builders and a clean guard's report."""
    tracer = _ToggleTracer()
    tracer.inactive_span = _InactiveSpan()
    guard_detector = ExactMatchDetector({})
    guard = DetectorGuardRail(guard_detector)
    pipeline = _pipeline(kind, tracer, guard=guard)

    def payload_not_needed(*args: object) -> NoReturn:
        """Fail if a trace-only builder runs without a consumer."""
        pytest.fail("inactive tracing constructed a payload")

    for name in ("_payload_text", "_payload_detections", "_payload_entities"):
        monkeypatch.setattr(pipeline, name, payload_not_needed)
    assert await _run(pipeline) == "<<PERSON:1>> met <<PERSON:2>>"


@pytest.mark.parametrize("kind", _KINDS)
async def test_inactive_tracing_still_runs_a_failing_guard(
    kind: Literal["single", "thread"],
) -> None:
    """An inactive trace consumer never suppresses a guard failure."""
    tracer = _ToggleTracer()
    redactor = _CountingRedactor()
    guard_detector = ExactMatchDetector({"met": "SECRET"})
    guard = DetectorGuardRail(guard_detector)
    pipeline = _pipeline(kind, tracer, redactor, guard)
    with pytest.raises(PIIRemainingError):
        await _run(pipeline)
    assert redactor.calls == 0


def test_real_provider_enabled_after_pipeline_construction() -> None:
    """A late SDK provider records redacted inputs on both existing pipelines."""
    script = """
import asyncio
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from piighost import AnonymizationPipeline, ThreadAnonymizationPipeline, ExactMatchDetector, LabelCounterPlaceholderFactory
from piighost.observation import get_tracer

async def main():
    detector = ExactMatchDetector({"Ada": "PERSON", "Lin": "PERSON"})
    redactor = LabelCounterPlaceholderFactory(prefix="[", suffix="]")
    single = AnonymizationPipeline(detector, observation_redactor=redactor)
    thread = ThreadAnonymizationPipeline(detector, observation_redactor=redactor)
    assert not get_tracer().is_active()
    first = await single.anonymize("Ada met Lin")
    second = await thread.anonymize("Ada met Lin", "demo")
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    assert get_tracer().is_active()
    assert await single.anonymize("Ada met Lin") == first
    assert await thread.anonymize("Ada met Lin", "demo") == second
    roots = [s for s in exporter.get_finished_spans() if s.name == "piighost.anonymize"]
    assert len(roots) == 2
    assert all(s.attributes["langfuse.observation.input"] == "[PERSON:1] met [PERSON:2]" for s in roots)
    provider.shutdown()

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
