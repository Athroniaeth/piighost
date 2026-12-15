"""PIIGhost exception hierarchy.

Every error the library raises derives from PIIGhostError, so a caller can
catch the whole family with a single except PIIGhostError. Specialized
subclasses let a caller react to one specific failure.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from piighost.models import Detection


class PIIGhostError(Exception):
    """Base class for every error raised by PIIGhost."""


class SpanError(PIIGhostError):
    """Base class for errors raised while constructing a Span.

    Catch this to handle any invalid-span case at once, or catch one of its
    subclasses to react to a specific violation.
    """


class NegativeSpanStartError(SpanError):
    """Raised when a Span is given a negative start offset."""


class SpanOrderingError(SpanError):
    """Raised when a Span's end is not strictly greater than its start.

    Such a span describes an empty range (end equals start) or a reversed one
    (end below start).
    """


class DetectionError(PIIGhostError):
    """Base class for errors raised while constructing a Detection.

    Catch this to handle any invalid-detection case at once, or catch one of
    its subclasses to react to a specific violation.
    """


class ConfidenceError(DetectionError):
    """Raised when a Detection confidence is outside the range [0, 1]."""


class EntityError(PIIGhostError):
    """Base class for errors raised while constructing an Entity.

    Catch this to handle any invalid-entity case at once, or catch one of its
    subclasses to react to a specific violation.
    """


class EmptyEntityError(EntityError):
    """Raised when an Entity is built with no detections."""


class DetectorError(PIIGhostError):
    """Base class for errors raised while constructing a detector.

    Catch this to handle any invalid-detector case at once, or catch one of its
    subclasses to react to a specific violation.
    """


class LabelMappingError(DetectorError):
    """Raised when a detector's label map has an ambiguous reverse lookup.

    Two external labels that map to the same internal label would make the
    internal-to-external lookup ambiguous, so the detector fails closed rather
    than pick one silently.
    """


class ThresholdLabelsError(DetectorError):
    """Raised when a per-label threshold does not match the detector's labels.

    A mapping that names a label the detector never emits holds a typo, and one
    that leaves a label out without the __default key would leave that label
    with no threshold. Both are refused at construction rather than read as a
    silent zero.
    """


class TextTooLongError(DetectorError):
    """Raised when a text exceeds a NER detector's max_chars with chunking off.

    A model that silently truncates a text longer than its context would leave the
    tail unscanned and its PII in clear. With auto_chunk disabled, the detector
    fails closed here rather than scan only a prefix.
    """


class UnreadableOutputError(DetectorError):
    """Raised when an LLM detector cannot read its model's output.

    A broken JSON, a missing field or a result of the wrong shape says nothing
    about the text, so reading it as zero detections would send the message
    unprotected. The detector fails closed here, and the message is refused,
    unless it was built with fail_open=True.
    """


class BridgePayloadError(DetectorError):
    """Raised when a bridged runner returns a span the detector cannot read.

    The runner is foreign code, often reached across a language boundary, so its
    answer is checked rather than trusted. A span missing a field, or carrying
    an offset that is not an integer, a float included, fails here instead of
    producing a detection built on a guess.
    """


class BridgeSpanRangeError(DetectorError):
    """Raised when a bridged runner returns a span that names no run of the text.

    The span is empty or inverted, overruns the text, or, in UTF-16 units, cuts
    a character in two. Any of them would slice other characters than the
    runner meant, so the anonymizer would replace the wrong ones and leave part
    of the value in clear. The detector fails closed rather than trim.
    """


class TextError(PIIGhostError):
    """Base class for errors raised by the text helpers.

    Catch this to handle any text-helper case at once, or catch one of its
    subclasses to react to a specific violation.
    """


class EmptyFragmentError(TextError):
    """Raised when a word-boundary search is given an empty fragment.

    An empty fragment matches at every position of the text, so it would yield
    zero-width spans a Span refuses, and the failure would surface as a
    SpanOrderingError far from its cause. The helpers fail closed here instead.
    """


class HasherError(PIIGhostError):
    """Base class for errors raised while constructing a hasher.

    Catch this to handle any invalid-hasher case at once, or catch one of its
    subclasses to react to a specific violation.
    """


class EmptyPepperError(HasherError):
    """Raised when a hasher is built with an empty pepper.

    Hashing without a secret pepper leaves low-entropy PII brute-forceable, so
    the hasher fails closed rather than accept it.
    """


class CipherError(PIIGhostError):
    """Base class for errors raised while constructing a cipher.

    Catch this to handle any invalid-cipher case at once, or catch one of its
    subclasses to react to a specific violation.
    """


class InvalidKeyLengthError(CipherError):
    """Raised when a cipher is built with a key of an unsupported length."""


class PlaceholderCollisionError(PIIGhostError):
    """Raised before distinct identities can receive the same placeholder.

    The error contains no original values. Use a larger hash or another
    identity-preserving factory when configuring a new pipeline or thread.
    """


class AnonymizerError(PIIGhostError):
    """Base class for errors raised by an anonymizer.

    Catch this to handle any anonymizer failure at once, or catch one of its
    subclasses to react to a specific violation.
    """


class OverlappingSpansError(AnonymizerError):
    """Raised when the anonymizer is handed detections whose spans overlap.

    The span-replacement anonymizer rewrites the text in one left-to-right pass
    and assumes disjoint spans, which the overlap-resolver stage guarantees. If
    two spans still overlap it fails closed here rather than splice a clear
    fragment of one detection into the middle of another.
    """


class GuardError(PIIGhostError):
    """Base class for errors raised by a guard rail.

    Catch this to handle any guard failure at once, or catch one of its
    subclasses to react to a specific violation.
    """


class PIIRemainingError(GuardError):
    """Raised by the pipeline when a guard flags PII left in anonymized text.

    Attributes:
        detections: The residual detections behind the flag, empty when the
            guard is score-based and localizes nothing.
    """

    def __init__(
        self, message: str, detections: "list[Detection] | None" = None
    ) -> None:
        """Carry the residual detections alongside the message, empty when absent."""
        self.detections = detections or []
        super().__init__(message)


class MiddlewareError(PIIGhostError):
    """Base class for errors raised at an integration's text boundary.

    The name predates the Pydantic AI and LlamaIndex integrations. Three of the
    subclasses, UnrecognizableFactoryError, IrreversibleFactoryError and
    InventedPlaceholderError, are raised by the TextDeidentifier those integrations share with the LangChain
    middleware, so they reach any caller that de-identifies text through an
    integration. MissingThreadIdError is raised by the LangChain middleware and
    the Claude Code hooks.

    Catch this to handle any of them at once, or catch one of its subclasses to
    react to a specific violation.
    """


class InventedPlaceholderError(MiddlewareError):
    """Raised when deanonymized text still holds a token the pipeline never issued.

    A model can emit a token that matches the placeholder grammar yet was never
    assigned to any entity, whether hallucinated or injected. Under the RAISE
    strategy the middleware refuses it rather than pass it on unrestored.

    Attributes:
        tokens: The invented tokens found, in order of appearance.
    """

    def __init__(self, message: str, tokens: list[str]) -> None:
        """Carry the invented tokens alongside the message."""
        self.tokens = tokens
        super().__init__(message)


class MissingThreadIdError(MiddlewareError):
    """Raised when an integration receives a turn that names no thread.

    The LangChain middleware raises it for a LangGraph config without a
    thread_id, the Claude Code hooks for an event without a session_id. Neither
    falls back to a shared thread, which would route unrelated conversations
    into one bucket. A caller that needs no separation names DEFAULT_THREAD_ID.
    """


class UnrecognizableFactoryError(MiddlewareError):
    """Raised when the middleware is built on a factory with no re-findable grammar.

    The middleware needs a delimited placeholder factory, whose tokens it can find
    again to detect ones the model invented. A factory without that grammar, such
    as a mask, cannot support it.
    """


class IrreversibleFactoryError(MiddlewareError):
    """Raised when the middleware is built on a factory whose tokens can be shared.

    Restoring maps each token back to one value, so two values must never share a
    token. A redact factory gives every value <<REDACT>>, and a label factory
    gives every person <<PERSON>>. Restoring through them would put one value, a
    secret included, in place of every token that shares it.
    """


class OverrideError(PIIGhostError):
    """Base class for errors raised by a detection override.

    Catch this to handle any override failure at once, or catch one of its
    subclasses to react to a specific violation.
    """


class ConflictingOverrideError(OverrideError):
    """Raised when the deny list and the allow list contradict each other.

    Under the RAISE conflict strategy, a span both forced and cleared is a
    configuration error, refused loudly rather than resolved silently.
    """


class ThreadError(PIIGhostError):
    """Base class for errors raised by the thread pipeline.

    Catch this to handle any thread failure at once, or catch one of its
    subclasses to react to a specific violation.
    """


class StaleCorrectionError(ThreadError):
    """Raised when a correction targets a message that is no longer the thread's last.

    Tokens are numbered over the whole thread in order of first appearance. A
    value removed from or added to an older message would renumber the tokens
    of every later value, so a text already given to the model would restore
    to another value. Correcting the latest message only touches the end of the
    numbering. Two corrections running concurrently, such as two tool results
    anonymized then corrected in parallel, raise it as well: serialize the
    calls, or retry.
    """


class ClientError(PIIGhostError):
    """Base class for errors raised by the remote client.

    Catch this to handle any client failure at once, or catch one of its
    subclasses to react to a specific violation.
    """


class RemoteError(ClientError):
    """Raised when the remote piighost-api returns a non-2xx response.

    Attributes:
        status_code: The HTTP status the server returned.
    """

    def __init__(self, message: str, status_code: int) -> None:
        """Carry the HTTP status the server returned alongside the message."""
        self.status_code = status_code
        super().__init__(message)


class ConfigError(PIIGhostError):
    """Base class for errors raised while loading a configuration.

    Catch this to handle any configuration failure at once, or catch one of its
    subclasses to react to a specific violation.
    """


class ConfigFileError(ConfigError):
    """Raised when a configuration file cannot be read or parsed.

    The file is missing, unreadable, or not valid TOML.
    """


class ConfigValidationError(ConfigError):
    """Raised when a configuration parses but fails schema validation.

    It wraps pydantic's ValidationError in the library's error family, so a
    caller catches ConfigError rather than a pydantic type.
    """


class PIIGhostSecurityWarning(UserWarning):
    """Warned when a setup keeps PII readable where it does not have to be.

    Two situations raise it.

    - A persistent backend built without a hasher and a cipher keeps stored PII
      readable to anyone who reads the store.
    - A pipeline whose tracer is exporting without an observation redactor
      records the clear text and its PII in the span payloads.

    Both warn rather than fail, so a knowing plaintext setup still works while a
    forgotten one is loud. It is a UserWarning, not a PIIGhostError, since it is
    a heads-up and not a failure.
    """
