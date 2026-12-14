"""Tests for the observation seam."""

import asyncio
import importlib.util
import time
from typing import Any

import opentelemetry.sdk.trace as sdk_trace
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import StatusCode

from piighost.observation import AnyObservationTracer, NoOpTracer, get_tracer
from piighost.observation.otel import OtelTracer


class TestGetTracer:
    def test_returns_the_otel_tracer_when_available(self) -> None:
        """With opentelemetry importable, the seam is OTel-backed."""
        assert isinstance(get_tracer(), OtelTracer)

    def test_falls_back_to_noop_without_opentelemetry(self, monkeypatch: Any) -> None:
        """Without opentelemetry, the seam degrades silently to a no-op."""
        real_find_spec = importlib.util.find_spec

        def find_spec(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "opentelemetry":
                return None
            return real_find_spec(name, *args, **kwargs)

        monkeypatch.setattr(importlib.util, "find_spec", find_spec)
        assert isinstance(get_tracer(), NoOpTracer)


class TestNoOpTracer:
    def test_satisfies_the_tracer_protocol(self) -> None:
        """The no-op tracer honors the seam surface."""
        assert isinstance(NoOpTracer(), AnyObservationTracer)

    def test_span_yields_an_inert_handle(self) -> None:
        """The inert handle absorbs every call without effect."""
        with NoOpTracer().span("piighost.test") as span:
            span.set_input("in")
            span.set_output("out")
            span.set_attribute("count", 1)


class TestOtelTracer:
    def test_satisfies_the_tracer_protocol(self) -> None:
        """The OTel tracer honors the seam surface."""
        assert isinstance(OtelTracer(), AnyObservationTracer)

    def test_records_payloads_as_langfuse_attributes(
        self, exporter: InMemorySpanExporter
    ) -> None:
        """Payloads land as JSON under the Langfuse-mapped attribute keys."""
        with get_tracer().span("piighost.test") as span:
            span.set_input({"text": "hello"})
            span.set_output("world")
            span.set_attribute("count", 2)

        (recorded,) = exporter.get_finished_spans()
        assert recorded.name == "piighost.test"
        assert recorded.attributes is not None
        assert recorded.attributes["langfuse.observation.input"] == '{"text": "hello"}'
        assert recorded.attributes["langfuse.observation.output"] == "world"
        assert recorded.attributes["count"] == 2

    def test_root_spans_carry_the_trace_name(
        self, exporter: InMemorySpanExporter
    ) -> None:
        """A parentless span names its trace; a child span never does."""
        tracer = get_tracer()
        with tracer.span("piighost.root"), tracer.span("piighost.child"):
            pass

        spans = {span.name: span for span in exporter.get_finished_spans()}
        root_attributes = spans["piighost.root"].attributes
        child_attributes = spans["piighost.child"].attributes
        assert root_attributes is not None
        assert child_attributes is not None
        assert root_attributes["langfuse.trace.name"] == "piighost.root"
        assert "langfuse.trace.name" not in child_attributes

    def test_short_nested_spans_keep_native_times(
        self, exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Short stages retain real times without accumulating a display floor."""
        now = [1_800_000_000_000_000_000]
        monkeypatch.setattr(time, "time_ns", lambda: now[0])
        monkeypatch.setattr(sdk_trace, "time_ns", lambda: now[0])
        tracer = get_tracer()
        for index in range(3):
            start = now[0]
            with tracer.span(f"piighost.root.{index}"):
                now[0] += 100
                with tracer.span(f"piighost.child.{index}"):
                    now[0] += 100
                now[0] += 100
            now[0] += 100
            spans = {span.name: span for span in exporter.get_finished_spans()}
            root = spans[f"piighost.root.{index}"]
            child = spans[f"piighost.child.{index}"]
            assert (root.start_time, root.end_time) == (start, start + 300)
            assert (child.start_time, child.end_time) == (start + 100, start + 200)
            assert root.context is not None and child.parent is not None
            assert child.parent.span_id == root.context.span_id
            assert root.end_time is not None
            assert root.end_time <= now[0]

    async def test_concurrent_roots_keep_independent_native_times_and_errors(
        self, exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Overlapping traces do not shift one another and preserve error status."""
        start = 1_800_000_000_000_000_000
        now = [start]
        monkeypatch.setattr(time, "time_ns", lambda: now[0])
        monkeypatch.setattr(sdk_trace, "time_ns", lambda: now[0])
        tracer = get_tracer()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def first_trace() -> None:
            """Hold the first root while the second trace starts and fails."""
            with tracer.span("piighost.first"):
                entered.set()
                await release.wait()

        task = asyncio.create_task(first_trace())
        await entered.wait()
        try:
            now[0] = start + 100
            with (
                pytest.raises(ValueError, match="synthetic"),
                tracer.span("piighost.second"),
            ):
                now[0] = start + 200
                raise ValueError("synthetic")
        finally:
            now[0] = start + 300
            release.set()
            await task
        spans = {span.name: span for span in exporter.get_finished_spans()}
        first, second = spans["piighost.first"], spans["piighost.second"]
        assert (first.start_time, first.end_time) == (start, start + 300)
        assert (second.start_time, second.end_time) == (start + 100, start + 200)
        assert first.parent is None and second.parent is None
        assert first.context is not None and second.context is not None
        assert first.context.trace_id != second.context.trace_id
        assert second.status.status_code is StatusCode.ERROR
        assert len(second.events) == 1
        assert second.events[0].name == "exception"
