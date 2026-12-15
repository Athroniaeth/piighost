"""Tests for the SQLAlchemy memory config model."""

import pytest
from pydantic import ValidationError

from piighost.config.models.memory import SqlAlchemyMemoryConfig
from piighost.conversation_memory import SqlAlchemyConversationMemory
from piighost.exceptions import ConfigError


class TestBuild:
    def test_builds_from_the_url_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """build reads the database URL from the configured env var."""
        monkeypatch.setenv("PIIGHOST_DATABASE_URL", "sqlite+aiosqlite:///:memory:")
        config = SqlAlchemyMemoryConfig(type="sqlalchemy")
        memory = config.build()
        assert isinstance(memory, SqlAlchemyConversationMemory)

    def test_missing_url_env_var_raises_config_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing database URL env var is a configuration error."""
        monkeypatch.delenv("PIIGHOST_DATABASE_URL", raising=False)
        config = SqlAlchemyMemoryConfig(type="sqlalchemy")
        with pytest.raises(ConfigError):
            config.build()

    @pytest.mark.parametrize(
        "crypto",
        [
            {"hasher": {"type": "sha256"}},
            {"cipher": {"type": "aesgcm"}},
            {"hasher": None, "cipher": {"type": "aesgcm"}},
            {"hasher": {"type": "sha256"}, "cipher": None},
        ],
    )
    def test_incomplete_crypto_is_rejected_on_parse(
        self, crypto: dict[str, object]
    ) -> None:
        """The database URL is not needed to reject an incomplete pair."""
        with pytest.raises(ValidationError, match="both.*hasher.*cipher"):
            SqlAlchemyMemoryConfig.model_validate({"type": "sqlalchemy", **crypto})

    @pytest.mark.parametrize(
        "crypto",
        [
            {},
            {"hasher": None, "cipher": None},
            {"hasher": {"type": "sha256"}, "cipher": {"type": "aesgcm"}},
        ],
    )
    def test_complete_or_absent_crypto_is_valid(
        self, crypto: dict[str, object]
    ) -> None:
        """A complete pair and an absent pair are both valid without a URL."""
        config = SqlAlchemyMemoryConfig.model_validate({"type": "sqlalchemy", **crypto})
        assert (config.hasher is None) == (config.cipher is None)
