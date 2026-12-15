"""Placeholder factory port: the contract for turning entities into tokens."""

import re
from abc import abstractmethod
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from typing import Protocol, runtime_checkable

from piighost.components.placeholder.streaming import (
    DEFAULT_INNER,
    DEFAULT_PREFIX,
    DEFAULT_SUFFIX,
    IDENTIFIED_INNER,
    MAX_TOKEN_LENGTH,
    AsyncPlaceholderStreamDecoder,
    PlaceholderStreamDecoder,
    compile_token_pattern,
)
from piighost.components.placeholder.tags import (
    PreservationT_co,
    PreservesLabeledIdentityOpaque,
)
from piighost.models import Entity


@runtime_checkable
class AnyPlaceholderFactory(Protocol[PreservationT_co]):
    """A component that turns entities into their replacement tokens.

    The phantom type parameter declares what the tokens preserve, per the tags
    module, letting a consumer such as the middleware reject an incompatible
    factory at type-check time, for instance a label-only factory where a unique
    identity is required.
    """

    def create(self, entities: list[Entity]) -> Mapping[Entity, PreservationT_co]:
        """Return a replacement token for each entity.

        Each token is an instance of the factory's preservation tag, so its type
        states what it preserves. The return is a Mapping rather than a dict
        because the tag parameter is covariant, which a dict value could not be.

        Must be deterministic: the same entities yield the same tokens on every
        call, because the pipeline calls it more than once per run, once to
        render the anonymized text and once to collect the tokens handed to the
        guard rail. A factory that drifts between calls desynchronizes the two.

        Args:
            entities: The entities to build tokens for.

        Returns:
            A mapping from each entity to its token.
        """
        ...


class BaseDelimitedPlaceholderFactory:
    """Template for factories whose tokens wrap an inner form in delimiters.

    A delimited factory renders each token as prefix + inner + suffix, such as
    <<PERSON>> or <<PERSON:1>>, where the subclass decides the inner form. The
    delimiters default to << and >> but are configurable, so tokens can be shaped
    to what a downstream model or parser recognizes and later found again. Only
    the delimiters live here; the inner form and the preservation tag belong to
    the subclass, so this class is a mixin, incomplete on its own.

    Attributes:
        prefix: The opening delimiter wrapped around every token.
        suffix: The closing delimiter wrapped around every token.
    """

    _inner_pattern: str = DEFAULT_INNER
    """Regex for the inner form this factory's tokens carry between delimiters.

    Defaults to a label with an optional identifier. A subclass whose tokens take
    a narrower shape overrides it, so recognition matches only what it emits and
    rejects arbitrary delimited content.
    """

    def __init__(
        self, prefix: str = DEFAULT_PREFIX, suffix: str = DEFAULT_SUFFIX
    ) -> None:
        """Store the opening and closing delimiters wrapped around every token."""
        self.prefix = prefix
        self.suffix = suffix

    def _wrap(self, inner: str) -> str:
        """Return a token that the matching streaming decoder can recognize.

        Reject invalid inner forms and tokens beyond the decoder's character
        bound before emitting them. Errors never include the original value.
        """
        if re.fullmatch(self._inner_pattern, inner) is None:
            raise ValueError(
                "Placeholder inner form does not match its factory grammar"
            )
        token = f"{self.prefix}{inner}{self.suffix}"
        if len(token) > MAX_TOKEN_LENGTH:
            raise ValueError("Placeholder exceeds the 128-character streaming limit")
        return token

    @property
    def token_pattern(self) -> re.Pattern[str]:
        """A regex matching this factory's tokens, capturing the inner form.

        It follows the current delimiters and the factory's inner grammar, so a
        factory built with custom delimiters finds exactly the tokens it emits and
        does not match arbitrary delimited content.
        """
        return compile_token_pattern(self.prefix, self.suffix, self._inner_pattern)

    def find_tokens(self, text: str) -> list[str]:
        """Return every placeholder token occurring in the text, in order."""
        return [match.group() for match in self.token_pattern.finditer(text)]

    def stream_decoder(self, replace: Callable[[str], str]) -> PlaceholderStreamDecoder:
        """Return a decoder that rewrites this factory's tokens over a stream.

        The decoder keeps tokens whole across streamed fragments and rewrites
        each with replace, a plain callback for a synchronous stream.
        """
        return PlaceholderStreamDecoder(
            replace, self.prefix, self.suffix, self._inner_pattern
        )

    def async_stream_decoder(
        self, replace: Callable[[str], Awaitable[str]]
    ) -> AsyncPlaceholderStreamDecoder:
        """Return an async decoder that rewrites this factory's tokens over a stream.

        The async twin of stream_decoder: it keeps tokens whole across streamed
        fragments and awaits replace for each completed token, so a coroutine
        deanonymization, local or remote, can drive streaming restoration.
        """
        return AsyncPlaceholderStreamDecoder(
            replace, self.prefix, self.suffix, self._inner_pattern
        )


class BaseCounterPlaceholderFactory(
    BaseDelimitedPlaceholderFactory,
    AnyPlaceholderFactory[PreservesLabeledIdentityOpaque],
):
    """Number each entity within its label, rendering the count through a hook.

    The skeleton lives here: number the entities per label in order, so the
    first person becomes ordinal 1, the second 2, while an email starts its own
    count at 1, then hand each label and its ordinal to the subclass to render
    into a token. A subclass defines _token, the only step that varies, whether
    the ordinal shows as a plain number or an opaque hash. Every entity gets a
    distinct token, hence the shared tag PreservesLabeledIdentityOpaque.
    """

    _inner_pattern: str = IDENTIFIED_INNER
    """These tokens always carry a label and a colon-separated identifier."""

    def create(
        self, entities: list[Entity]
    ) -> dict[Entity, PreservesLabeledIdentityOpaque]:
        """Return a per-label numbered token for every entity, in order."""
        counters: dict[str, int] = defaultdict(int)
        tokens: dict[Entity, PreservesLabeledIdentityOpaque] = {}

        for entity in entities:
            counters[entity.label] += 1
            tokens[entity] = self._token(entity.label, counters[entity.label])

        return tokens

    @abstractmethod
    def _token(self, label: str, number: int) -> PreservesLabeledIdentityOpaque:
        """Render one label and its per-label ordinal as a token."""
        ...
