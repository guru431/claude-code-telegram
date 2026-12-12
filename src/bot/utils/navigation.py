"""Telegram directory buttons and message pages."""

from hashlib import sha256
from pathlib import Path
from typing import Iterable, Iterator

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from ...utils.constants import TELEGRAM_MAX_MESSAGE_LENGTH
from .html_format import tg_len


def directory_button(name: str, label: str | None = None) -> InlineKeyboardButton:
    data = f"cd:{name}"
    if len(data.encode("utf-8")) > 64:
        data = "cdh:" + sha256(name.encode("utf-8")).hexdigest()[:32]
    return InlineKeyboardButton(label or name, callback_data=data)


def find_directory_name(root: Path, token: str) -> str | None:
    for path in root.iterdir():
        if (
            not path.name.startswith(".")
            and path.is_dir()
            and directory_button(path.name).callback_data == f"cdh:{token}"
        ):
            return path.name
    return None


def listing_pages(
    header: str,
    entries: Iterable[tuple[str, InlineKeyboardButton | None]],
    *,
    columns: int = 1,
    controls: list[InlineKeyboardButton] | None = None,
) -> Iterator[tuple[str, InlineKeyboardMarkup | None]]:
    """Keep the text and buttons for each row in the same Telegram message."""
    header += "\n\n"
    lines: list[str] = []
    buttons: list[InlineKeyboardButton] = []
    length = tg_len(header)

    def page() -> tuple[str, InlineKeyboardMarkup | None]:
        keyboard = [buttons[i : i + columns] for i in range(0, len(buttons), columns)]
        if controls:
            keyboard.append(controls)
        return header + "\n".join(lines), (
            InlineKeyboardMarkup(keyboard) if keyboard else None
        )

    for line, button in entries:
        size = tg_len(line) + 1
        if lines and (length + size > TELEGRAM_MAX_MESSAGE_LENGTH or len(lines) >= 50):
            yield page()
            lines.clear()
            buttons.clear()
            length = tg_len(header)
        lines.append(line)
        length += size
        if button:
            buttons.append(button)
    if lines:
        yield page()
