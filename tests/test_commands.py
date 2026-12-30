"""The command list both the "/" menu and /help are built from."""

from __future__ import annotations

from telegram.ext import CommandHandler

from src.bot.commands import COMMANDS, help_lines, menu
from src.main import build_application
from tests.test_main import make_settings


def test_the_menu_hides_editor_commands_from_everyone_else() -> None:
    public = [name for name, _ in menu(editor=False)]
    editor = [name for name, _ in menu(editor=True)]

    assert "timestamps" not in public
    assert editor == [*public, "timestamps"]


def test_help_lists_editor_commands_only_for_editors() -> None:
    assert "/timestamps" not in help_lines(editor=False)
    assert "/timestamps" in help_lines(editor=True)
    assert "/refresh <URL>" in help_lines(editor=False)


def test_every_listed_command_has_a_handler() -> None:
    """A command in the menu that nothing handles would do nothing at all."""
    app = build_application(make_settings())

    handled = {
        name
        for group in app.handlers.values()
        for handler in group
        if isinstance(handler, CommandHandler)
        for name in handler.commands
    }
    assert {command.name for command in COMMANDS} == handled
