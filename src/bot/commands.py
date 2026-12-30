"""The bot's slash commands, listed once.

Two places describe them: the "/" menu Telegram shows (published from
``main.py``) and the /help reply (``handlers.py``). Both are built from
:data:`COMMANDS`, so a new command, or a reworded one, is one edit here.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Command:
    """One slash command and how each list describes it."""

    name: str
    # The "/" menu entry, for someone who has never read the help text.
    menu: str
    # The /help line after "/name", or None for a command /help leaves out.
    help: str | None = None
    # Shown only to TIMESTAMP_EDITOR_IDS. The handler refuses everyone else,
    # and offering a command that always says no is worse than hiding it.
    editor_only: bool = False


COMMANDS: tuple[Command, ...] = (
    Command("start", "What this bot does"),
    Command("help", "Supported links and commands"),
    Command(
        "refresh",
        "Re-check chapters for a track and resend it",
        "<URL> — re-check chapters/metadata and resend (useful when the "
        "author added timestamps after upload).",
    ),
    Command(
        "redownload",
        "Drop the cached copy and download again",
        "<URL> — evict the cached copy and download again from scratch.",
    ),
    Command(
        "chapters",
        "Browse a cached track's chapters",
        "<URL> — browse a cached track's chapters as paginated captions with "
        "navigation buttons.",
    ),
    Command(
        "timestamps",
        "Set chapter timestamps by hand",
        "<URL> — followed by a pasted timestamp list, sets the chapters "
        "yourself when the uploader never published any. You can also reply "
        "to an audio message with /timestamps and the list to add them to "
        "that message in place.",
        editor_only=True,
    ),
)


def menu(*, editor: bool) -> tuple[tuple[str, str], ...]:
    """``(name, description)`` pairs for the "/" menu, editor commands last."""
    return tuple(
        (command.name, command.menu)
        for command in COMMANDS
        if editor or not command.editor_only
    )


def help_lines(*, editor: bool) -> str:
    """The commands section of /help: one bullet per command it lists."""
    return "".join(
        f"• /{command.name} {command.help}\n"
        for command in COMMANDS
        if command.help is not None and (editor or not command.editor_only)
    )
