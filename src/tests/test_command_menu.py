"""
The bot registers its own command menu at startup (issue #6).

The menu used to be edited by hand in BotFather, separately for the dev and prod
bots, so it could drift from what the bot handles. Registering it from code at
every start keeps both bots advertising exactly what they answer.
"""

import pytest

from tests.telegram_harness import FakeTelegramApi, start_bot, write_schedule_file


@pytest.fixture
def bot(tmp_path, mocker):
    api = FakeTelegramApi()
    return start_bot(write_schedule_file(tmp_path), mocker, api), api


async def _run_startup_hook(application) -> None:
    """What run_polling does before it starts polling."""
    await application.initialize()
    await application.post_init(application)


@pytest.mark.asyncio
async def test_startup_registers_the_four_commands_in_menu_order(bot):
    wiring, api = bot

    await _run_startup_hook(wiring.application)

    menus = [params for method, params in api.calls if method == "setMyCommands"]
    assert len(menus) == 1
    assert menus[0]["commands"] == [
        {"command": "add", "description": "Schedule a class booking"},
        {"command": "cancel", "description": "Stop an unfinished /add"},
        {"command": "schedule", "description": "List your scheduled bookings"},
        {"command": "remove", "description": "Remove a scheduled booking"},
    ]


@pytest.mark.asyncio
async def test_the_menu_replaces_the_default_list_botfather_edits(bot):
    """No scope or language: the list /setcommands writes, so nothing is left over."""
    wiring, api = bot

    await _run_startup_hook(wiring.application)

    [menu] = [params for method, params in api.calls if method == "setMyCommands"]
    assert "scope" not in menu
    assert "language_code" not in menu
