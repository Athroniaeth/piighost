"""Remote JSON reports describe the same replacements as their returned text."""

import json
from functools import partial

import httpx
import pytest
from typer.testing import CliRunner

from piighost.cli import _build_app

_REPORT_CASES = (
    (
        "Ada and Ada",
        "<<PERSON:1>> and <<PERSON:1>>",
        (("Ada", "<<PERSON:1>>", (0, 8)),),
        ((0, 3), (8, 11)),
    ),
    (
        "Ada met Lin. Ada.",
        "<<PERSON:1>> met <<PERSON:2>>. <<PERSON:1>>.",
        (("Lin", "<<PERSON:2>>", (8,)), ("Ada", "<<PERSON:1>>", (13, 0))),
        ((0, 3), (8, 11), (13, 16)),
    ),
    ("Nothing private", "Nothing private", (), ()),
)
"""Repeated, interleaved and absent replacements in anonymization responses."""


def _wire_entity(
    text: str, placeholder: str, starts: tuple[int, ...]
) -> dict[str, object]:
    """Build the server's entity shape with original text offsets."""
    detections = [
        {
            "text": text,
            "label": "PERSON",
            "start_pos": start,
            "end_pos": start + len(text),
            "confidence": 1.0,
        }
        for start in starts
    ]
    return {"label": "PERSON", "placeholder": placeholder, "detections": detections}


@pytest.mark.parametrize(("text", "anonymized", "entities", "expected"), _REPORT_CASES)
def test_json_uses_all_replacements_from_one_response(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    anonymized: str,
    entities: tuple[tuple[str, str, tuple[int, ...]], ...],
    expected: tuple[tuple[int, int], ...],
) -> None:
    """Remote JSON reports every replaced occurrence in source order with one POST."""
    requests: list[httpx.Request] = []
    wire_entities = [_wire_entity(*entity) for entity in entities]

    def respond(request: httpx.Request) -> httpx.Response:
        """Return replacements while making any detection-preview request fail."""
        requests.append(request)
        assert request.method == "POST"
        assert request.url.path == "/v1/anonymize"
        assert json.loads(request.content) == {
            "text": text,
            "thread_id": "report-thread",
            "role": "user",
        }
        return httpx.Response(
            200,
            json={"anonymized_text": anonymized, "entities": wire_entities},
        )

    transport = httpx.MockTransport(respond)
    client = partial(httpx.AsyncClient, transport=transport)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    app = _build_app()
    args = [
        "anonymize",
        text,
        "--api",
        "https://example.invalid",
        "--json",
        "--thread-id",
        "report-thread",
    ]
    result = CliRunner().invoke(app, args, catch_exceptions=False)
    report = json.loads(result.stdout)

    assert result.exit_code == 0
    assert len(requests) == 1
    assert report["anonymized_text"] == anonymized
    assert [(d["start"], d["end"]) for d in report["detections"]] == list(expected)
    assert [d["text"] for d in report["detections"]] == [text[a:b] for a, b in expected]


def test_plain_remote_output_needs_no_entities(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plain-text remote output preserves the simple client's text-only contract."""
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Return the simple anonymization response without replacement details."""
        requests.append(request.url.path)
        return httpx.Response(200, json={"anonymized_text": "<<PERSON:1>>"})

    transport = httpx.MockTransport(respond)
    client = partial(httpx.AsyncClient, transport=transport)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    app = _build_app()
    result = CliRunner().invoke(
        app, ["anonymize", "Ada", "--api", "https://example.invalid"]
    )
    assert result.exit_code == 0
    assert result.stdout == "<<PERSON:1>>\n"
    assert requests == ["/v1/anonymize"]
