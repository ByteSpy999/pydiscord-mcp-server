"""Guild settings editing."""

import pytest

from pydiscord_mcp_server.models.management import GuildUpdate


def test_guild_update_rejects_unknown_fields() -> None:
    with pytest.raises(ValueError):
        GuildUpdate(**{"nope": 1})


def test_guild_update_accepts_name_and_description() -> None:
    update = GuildUpdate(name="Vexa Test", description="test server")
    assert update.model_dump(exclude_none=True) == {
        "name": "Vexa Test",
        "description": "test server",
    }


def test_guild_update_validates_verification_level() -> None:
    with pytest.raises(ValueError):
        GuildUpdate(verification_level="extreme")
    assert GuildUpdate(verification_level="high").verification_level == "high"


def test_guild_update_bounds_afk_timeout() -> None:
    with pytest.raises(ValueError):
        GuildUpdate(afk_timeout=5)
