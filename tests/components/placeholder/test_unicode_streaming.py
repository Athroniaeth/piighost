"""Issued Unicode tokens use the same grammar in full text and streams."""

import pytest

from piighost.components.placeholder import (
    LabelCounterPlaceholderFactory,
    LabelHashPlaceholderFactory,
    LabelPlaceholderFactory,
)
from piighost.models import Detection, Entity, Span


def _entity(label: str) -> Entity:
    return Entity((Detection(Span(0, 4), "Emma", label, 1.0),))


@pytest.mark.parametrize(
    "label", ["PRENOM", "PRÉNOM", "PRE\u0301NOM", "名", "क\u093f", "A\u1ab0"]
)
@pytest.mark.parametrize(
    ("prefix", "suffix"), [("<<", ">>"), ("[[", "]]"), ("<|", "|>")]
)
@pytest.mark.parametrize(
    "kind",
    [
        LabelCounterPlaceholderFactory,
        LabelHashPlaceholderFactory,
        LabelPlaceholderFactory,
    ],
)
async def test_issued_unicode_tokens_restore_at_every_cut(
    label: str,
    prefix: str,
    suffix: str,
    kind: type[
        LabelCounterPlaceholderFactory
        | LabelHashPlaceholderFactory
        | LabelPlaceholderFactory
    ],
) -> None:
    """Every fragment boundary restores adjacent Unicode tokens in both decoders."""
    factory = kind(prefix=prefix, suffix=suffix)
    entity = _entity(label)
    token = factory.create([entity])[entity]
    text = "hello " + token + token + "!"
    assert factory.find_tokens(text) == [token, token]
    assert factory.token_pattern.fullmatch(token)

    async def replace(value: str) -> str:
        assert value == token
        return "Emma"

    for cut in range(1, len(text)):
        sync = factory.stream_decoder(lambda value: "Emma" if value == token else value)
        assert (
            sync.feed(text[:cut]) + sync.feed(text[cut:]) + sync.flush()
            == "hello EmmaEmma!"
        )
        asynchronous = factory.async_stream_decoder(replace)
        first = await asynchronous.feed(text[:cut])
        second = await asynchronous.feed(text[cut:])
        assert first + second + asynchronous.flush() == "hello EmmaEmma!"


@pytest.mark.parametrize("length", [127, 128])
async def test_maximum_issued_length_is_safe_at_every_cut(length: int) -> None:
    """Tokens at the buffer boundary survive all fragment positions."""
    factory = LabelCounterPlaceholderFactory()
    token = next(iter(factory.create([_entity("É" * (length - 6))]).values()))
    assert len(token) == length
    for cut in range(1, length):
        decoder = factory.stream_decoder(lambda value: "Emma")
        assert (
            decoder.feed(token[:cut]) + decoder.feed(token[cut:]) + decoder.flush()
            == "Emma"
        )

        async def restore(value: str) -> str:
            return "Emma"

        asynchronous = factory.async_stream_decoder(restore)
        assert (
            await asynchronous.feed(token[:cut])
            + await asynchronous.feed(token[cut:])
            + asynchronous.flush()
            == "Emma"
        )


@pytest.mark.parametrize(
    "label", ["", "1NAME", "C++", "BAD:LABEL", "A\nB", "😀", "\u0301A", "A" * 123]
)
def test_factory_refuses_unrecognizable_or_oversize_tokens(label: str) -> None:
    """A factory fails explicitly rather than issuing an unreadable token."""
    with pytest.raises(ValueError):
        LabelCounterPlaceholderFactory().create([_entity(label)])


def test_unrelated_delimited_text_is_unchanged() -> None:
    """Punctuation and invalid label starts never become placeholder matches."""
    factory = LabelCounterPlaceholderFactory()
    text = "cout << x + 1 >>; <<C++:1>>; <<😀:1>>; <<1NAME:1>>"
    assert factory.find_tokens(text) == []
    decoder = factory.stream_decoder(lambda value: "unexpected")
    assert "".join(decoder.feed(c) for c in text) + decoder.flush() == text


@pytest.mark.parametrize(
    ("prefix", "suffix"), [("[" * 64, "]" * 64), ("<<", ">" * 125)]
)
def test_length_bound_includes_custom_delimiters(prefix: str, suffix: str) -> None:
    """Even a short label must fit the streaming limit with its delimiters."""
    with pytest.raises(ValueError, match="128-character"):
        LabelCounterPlaceholderFactory(prefix, suffix).create([_entity("A")])
