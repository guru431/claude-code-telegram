"""Format bot responses for optimal display."""

import re
from dataclasses import dataclass
from typing import List, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from ...config.settings import Settings
from .html_format import (
    escape_html,
    markdown_to_telegram_html,
    split_telegram_html,
    tg_len,
    utf16_cut,
)


@dataclass
class FormattedMessage:
    """Represents a formatted message for Telegram."""

    text: str
    parse_mode: str = "HTML"
    reply_markup: Optional[InlineKeyboardMarkup] = None
    file_markup: Optional[InlineKeyboardMarkup] = None

    def __len__(self) -> int:
        """Return length of message text in Telegram's UTF-16 units."""
        return tg_len(self.text)


class ResponseFormatter:
    """Format Claude responses for Telegram display."""

    def __init__(self, settings: Settings):
        """Initialize formatter with settings."""
        self.settings = settings
        self.max_message_length = 4000  # Telegram limit is 4096, leave some buffer
        self.max_code_block_length = (
            15000  # Max length for individual code blocks before splitting
        )

    def format_claude_response(
        self, text: str, context: Optional[dict] = None
    ) -> List[FormattedMessage]:
        """Convert Claude's markdown to HTML and split tag-safely for Telegram."""
        # Clean and prepare text (markdown -> Telegram HTML)
        text = self._clean_text(text)

        # Truncate oversized code blocks, then split with the tag-aware splitter.
        # Splitting must run on the converted HTML so it never cuts inside a
        # <pre>/<b>/<a> tag (semantic chunking on markers no longer present in
        # the HTML would split mid-tag and trigger Telegram 400s).
        text = self._format_code_blocks(text)
        messages = self._split_message(text)

        # Filter out any empty messages produced by formatting/splitting
        messages = [m for m in messages if m.text and m.text.strip()]

        # Add context-aware quick actions to the last message that is actually
        # sent: attached before the filter, the keyboard went down with a
        # whitespace-only trailing chunk.
        if messages and self.settings.enable_quick_actions:
            messages[-1].reply_markup = self._get_contextual_keyboard(context)

        return (
            messages
            if messages
            else [FormattedMessage("<i>(No content to display)</i>")]
        )

    def format_error_message(
        self, error: str, error_type: str = "Error"
    ) -> FormattedMessage:
        """Format error message with appropriate styling."""
        icon = {
            "Error": "❌",
            "Warning": "⚠️",
            "Info": "ℹ️",
            "Security": "🛡️",
            "Rate Limit": "⏱️",
        }.get(error_type, "❌")

        text = f"{icon} <b>{escape_html(error_type)}</b>\n\n{escape_html(error)}"

        return FormattedMessage(text, parse_mode="HTML")

    def format_success_message(
        self, message: str, title: str = "Success"
    ) -> FormattedMessage:
        """Format success message with appropriate styling."""
        text = f"✅ <b>{escape_html(title)}</b>\n\n{escape_html(message)}"
        return FormattedMessage(text, parse_mode="HTML")

    def format_info_message(
        self, message: str, title: str = "Info"
    ) -> FormattedMessage:
        """Format info message with appropriate styling."""
        text = f"ℹ️ <b>{escape_html(title)}</b>\n\n{escape_html(message)}"
        return FormattedMessage(text, parse_mode="HTML")

    def format_code_output(
        self, output: str, language: str = "", title: str = "Output"
    ) -> List[FormattedMessage]:
        """Format code output with syntax highlighting."""
        if not output.strip():
            return [
                FormattedMessage(
                    f"📄 <b>{escape_html(title)}</b>\n\n<i>(empty output)</i>"
                )
            ]

        escaped_output = escape_html(output)

        # Check if the code block is too long
        if tg_len(escaped_output) > self.max_code_block_length:
            cut = utf16_cut(escaped_output, self.max_code_block_length - 100)
            escaped_output = escaped_output[:cut]
            # Cut the escaped text to budget without leaving a partial entity.
            amp = escaped_output.rfind("&")
            if amp != -1 and ";" not in escaped_output[amp:]:
                escaped_output = escaped_output[:amp]
            escaped_output += "\n... (output truncated)"

        if language:
            code_block = f'<pre><code class="language-{escape_html(language)}">{escaped_output}</code></pre>'
        else:
            code_block = f"<pre><code>{escaped_output}</code></pre>"

        text = f"📄 <b>{escape_html(title)}</b>\n\n{code_block}"

        return self._split_message(text)

    def format_file_list(
        self, files: List[str], directory: str = ""
    ) -> FormattedMessage:
        """Format file listing with appropriate icons."""
        safe_dir = escape_html(directory)
        if not files:
            text = f"📂 <b>{safe_dir}</b>\n\n<i>(empty directory)</i>"
        else:
            file_lines = []
            for file in files[:50]:  # Limit to 50 items
                safe_file = escape_html(file)
                if file.endswith("/"):
                    file_lines.append(f"📁 {safe_file}")
                else:
                    file_lines.append(f"📄 {safe_file}")

            file_text = "\n".join(file_lines)
            if len(files) > 50:
                file_text += f"\n\n<i>... and {len(files) - 50} more items</i>"

            text = f"📂 <b>{safe_dir}</b>\n\n{file_text}"

        return FormattedMessage(text, parse_mode="HTML")

    def format_progress_message(
        self, message: str, percentage: Optional[float] = None
    ) -> FormattedMessage:
        """Format progress message with optional progress bar."""
        safe_msg = escape_html(message)
        if percentage is not None:
            # Create simple progress bar; out-of-range input must not stretch it.
            percentage = min(max(percentage, 0.0), 100.0)
            filled = int(percentage / 10)
            empty = 10 - filled
            progress_bar = "▓" * filled + "░" * empty
            text = f"🔄 <b>{safe_msg}</b>\n\n{progress_bar} {percentage:.0f}%"
        else:
            text = f"🔄 <b>{safe_msg}</b>"

        return FormattedMessage(text, parse_mode="HTML")

    def _get_contextual_keyboard(
        self, context: Optional[dict]
    ) -> Optional[InlineKeyboardMarkup]:
        """Get context-aware quick action keyboard."""
        if not context:
            return self._get_quick_actions_keyboard()

        buttons = []

        # Add context-specific buttons
        if context.get("has_code"):
            buttons.append(
                [InlineKeyboardButton("💾 Save Code", callback_data="save_code")]
            )

        if context.get("has_file_operations"):
            buttons.append(
                [InlineKeyboardButton("📁 Show Files", callback_data="show_files")]
            )

        if context.get("has_errors"):
            buttons.append([InlineKeyboardButton("🔧 Debug", callback_data="debug")])

        # Add default actions
        default_buttons = [
            [InlineKeyboardButton("🔄 Continue", callback_data="continue")],
            [InlineKeyboardButton("💡 Explain", callback_data="explain")],
        ]
        buttons.extend(default_buttons)

        return InlineKeyboardMarkup(buttons) if buttons else None

    def _clean_text(self, text: str) -> str:
        """Clean text for Telegram display."""
        text = markdown_to_telegram_html(text)
        parts = re.split(r"(<pre>.*?</pre>)", text, flags=re.DOTALL)
        for index in range(0, len(parts), 2):
            parts[index] = re.sub(r"\n{3,}", "\n\n", parts[index])
        return "".join(parts).strip()

    def _format_code_blocks(self, text: str) -> str:
        """Ensure code blocks are properly formatted for Telegram.

        With HTML mode, markdown_to_telegram_html already handles code blocks.
        This method now just truncates oversized code blocks.
        """

        def _truncate_code(m: re.Match) -> str:  # type: ignore[type-arg]
            full = m.group(0)
            if tg_len(full) > self.max_code_block_length:
                # Keep the original opening tags so a truncated block keeps the
                # `class="language-..."` hint that short blocks have.
                opening = full[: full.index(">", full.index("<code")) + 1]
                # m.group(1) is the inner content of an ALREADY-escaped <pre><code>
                # block (markdown_to_telegram_html ran first). Do not escape it a
                # second time, and back the cut off so it never lands inside an
                # `&...;` HTML entity.
                inner = m.group(1)
                cut = utf16_cut(inner, self.max_code_block_length - 80)
                truncated = inner[:cut]
                amp = truncated.rfind("&")
                if amp != -1 and ";" not in truncated[amp:]:
                    truncated = truncated[:amp]
                return f"{opening}{truncated}\n... (truncated)</code></pre>"
            return full

        return re.sub(
            r"<pre><code[^>]*>(.*?)</code></pre>",
            _truncate_code,
            text,
            flags=re.DOTALL,
        )

    def _split_message(self, text: str) -> List[FormattedMessage]:
        """Split long messages while preserving formatting.

        Delegates to the shared :func:`split_telegram_html` splitter so classic
        mode and the notification service cut text identically -- previously the
        two had separate implementations that disagreed on whitespace handling
        and on which tags they reopened across a boundary.
        """
        if not text or not text.strip():
            return []
        return [
            FormattedMessage(chunk)
            for chunk in split_telegram_html(text, self.max_message_length)
        ]

    def _get_quick_actions_keyboard(self) -> InlineKeyboardMarkup:
        """Get quick actions inline keyboard.

        Every ``quick:<id>`` here must exist in ``QuickActionManager``: the
        callback handler looks the id up in that registry and fails when it is
        missing. This board previously advertised ``find_todos``, ``build`` and
        ``git_status``, none of which were ever registered -- the buttons were
        dead on arrival. ``tests/unit/test_bot/test_quick_action_contract.py``
        pins the two sides together.
        """
        keyboard = [
            [
                InlineKeyboardButton("🧪 Test", callback_data="quick:test"),
                InlineKeyboardButton("📦 Install", callback_data="quick:install"),
                InlineKeyboardButton("🎨 Format", callback_data="quick:format"),
            ],
            [
                InlineKeyboardButton("🔍 Lint", callback_data="quick:lint"),
                InlineKeyboardButton("🔒 Security", callback_data="quick:security"),
                InlineKeyboardButton("🔧 Refactor", callback_data="quick:refactor"),
            ],
        ]

        return InlineKeyboardMarkup(keyboard)

    def create_confirmation_keyboard(
        self, confirm_data: str, cancel_data: str = "confirm:no"
    ) -> InlineKeyboardMarkup:
        """Create a confirmation keyboard."""
        keyboard = [
            [
                InlineKeyboardButton("✅ Yes", callback_data=confirm_data),
                InlineKeyboardButton("❌ No", callback_data=cancel_data),
            ]
        ]
        return InlineKeyboardMarkup(keyboard)

    def create_navigation_keyboard(self, options: List[tuple]) -> InlineKeyboardMarkup:
        """Create navigation keyboard from options list.

        Args:
            options: List of (text, callback_data) tuples
        """
        keyboard = []
        current_row = []

        for text, callback_data in options:
            current_row.append(InlineKeyboardButton(text, callback_data=callback_data))

            # Create rows of 2 buttons
            if len(current_row) == 2:
                keyboard.append(current_row)
                current_row = []

        # Add remaining button if any
        if current_row:
            keyboard.append(current_row)

        return InlineKeyboardMarkup(keyboard)


class ProgressIndicator:
    """Helper for creating progress indicators."""

    @staticmethod
    def create_bar(
        percentage: float,
        length: int = 10,
        filled_char: str = "▓",
        empty_char: str = "░",
    ) -> str:
        """Create a progress bar."""
        # Clamped like format_progress_message: outside 0-100% the bar came
        # out longer than ``length``.
        percentage = min(max(percentage, 0.0), 100.0)
        filled = int((percentage / 100) * length)
        empty = length - filled
        return filled_char * filled + empty_char * empty

    @staticmethod
    def create_spinner(step: int) -> str:
        """Create a spinning indicator."""
        spinners = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        return spinners[step % len(spinners)]

    @staticmethod
    def create_dots(step: int) -> str:
        """Create a dots indicator."""
        dots = ["", ".", "..", "..."]
        return dots[step % len(dots)]


class CodeHighlighter:
    """Simple code highlighting for common languages."""

    # Language file extensions mapping
    LANGUAGE_EXTENSIONS = {
        ".py": "python",
        ".js": "javascript",
        ".ts": "typescript",
        ".jsx": "javascript",
        ".tsx": "typescript",
        ".java": "java",
        ".cpp": "cpp",
        ".c": "c",
        ".cs": "csharp",
        ".go": "go",
        ".rs": "rust",
        ".rb": "ruby",
        ".php": "php",
        ".swift": "swift",
        ".kt": "kotlin",
        ".scala": "scala",
        ".sh": "bash",
        ".bash": "bash",
        ".zsh": "bash",
        ".sql": "sql",
        ".json": "json",
        ".xml": "xml",
        ".html": "html",
        ".css": "css",
        ".scss": "scss",
        ".yaml": "yaml",
        ".yml": "yaml",
        ".toml": "toml",
        ".md": "markdown",
    }

    @classmethod
    def detect_language(cls, filename: str) -> str:
        """Detect programming language from filename."""
        from pathlib import Path

        ext = Path(filename).suffix.lower()
        return cls.LANGUAGE_EXTENSIONS.get(ext, "")

    @classmethod
    def format_code(cls, code: str, language: str = "", filename: str = "") -> str:
        """Format code with language detection, using HTML tags."""
        if not language and filename:
            language = cls.detect_language(filename)

        escaped_code = escape_html(code)
        if language:
            return f'<pre><code class="language-{escape_html(language)}">{escaped_code}</code></pre>'
        else:
            return f"<pre><code>{escaped_code}</code></pre>"
