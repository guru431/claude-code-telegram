"""Tests for response formatting utilities."""

import re
from unittest.mock import Mock

import pytest

from src.bot.utils.formatting import (
    CodeHighlighter,
    FormattedMessage,
    ProgressIndicator,
    ResponseFormatter,
)
from src.bot.utils.html_format import escape_html, markdown_to_telegram_html, tg_len
from src.config.settings import Settings


@pytest.fixture
def mock_settings():
    """Mock settings for testing."""
    settings = Mock(spec=Settings)
    settings.enable_quick_actions = True
    return settings


@pytest.fixture
def formatter(mock_settings):
    """Create response formatter."""
    return ResponseFormatter(mock_settings)


class TestFormattedMessage:
    """Test FormattedMessage dataclass."""

    def test_formatted_message_creation(self):
        """Test FormattedMessage creation."""
        msg = FormattedMessage("Test message")
        assert msg.text == "Test message"
        assert msg.parse_mode == "HTML"
        assert msg.reply_markup is None

    def test_formatted_message_length(self):
        """Test FormattedMessage length calculation."""
        msg = FormattedMessage("Hello, world!")
        assert len(msg) == 13


class TestResponseFormatter:
    """Test ResponseFormatter functionality."""

    def test_formatter_initialization(self, mock_settings):
        """Test formatter initialization."""
        formatter = ResponseFormatter(mock_settings)
        assert formatter.settings == mock_settings
        assert formatter.max_message_length == 4000
        assert formatter.max_code_block_length == 15000

    def test_format_simple_message(self, formatter):
        """Test formatting simple message."""
        text = "Hello, world!"
        messages = formatter.format_claude_response(text)

        assert len(messages) == 1
        assert messages[0].text == text
        assert messages[0].parse_mode == "HTML"

    def test_format_code_blocks(self, formatter):
        """Test code block formatting."""
        text = "Here's some code:\n```python\nprint('hello')\n```"
        messages = formatter.format_claude_response(text)

        assert len(messages) == 1
        assert "<pre>" in messages[0].text
        assert "<code" in messages[0].text
        assert (
            "print(&#x27;hello&#x27;)" in messages[0].text
            or "print('hello')" in messages[0].text
        )

    def test_split_long_message(self, formatter):
        """Test splitting long messages."""
        # Create a message longer than max_message_length
        long_text = "A" * 5000
        messages = formatter.format_claude_response(long_text)

        # Should be split into multiple messages
        assert len(messages) > 1

        # Each message should be under the limit
        for msg in messages:
            assert len(msg.text) <= formatter.max_message_length

    def test_format_error_message(self, formatter):
        """Test error message formatting."""
        error_msg = formatter.format_error_message("Something went wrong", "Error")

        assert "❌" in error_msg.text
        assert "Error" in error_msg.text
        assert "Something went wrong" in error_msg.text
        assert error_msg.parse_mode == "HTML"

    def test_format_success_message(self, formatter):
        """Test success message formatting."""
        success_msg = formatter.format_success_message("Operation completed")

        assert "✅" in success_msg.text
        assert "Success" in success_msg.text
        assert "Operation completed" in success_msg.text

    def test_format_code_output(self, formatter):
        """Test code output formatting."""
        output = "Hello, world!\nThis is output."
        messages = formatter.format_code_output(output, "python", "Test Output")

        assert len(messages) >= 1
        assert "📄" in messages[0].text
        assert "Test Output" in messages[0].text
        assert "<pre>" in messages[0].text
        assert "<code" in messages[0].text

    def test_format_empty_code_output(self, formatter):
        """Test formatting empty code output."""
        messages = formatter.format_code_output("", "python", "Empty Output")

        assert len(messages) == 1
        assert "empty output" in messages[0].text

    @pytest.mark.parametrize(
        "output", ["😀" * 120, "&<😀>" * 80], ids=["emoji", "escaped"]
    )
    def test_code_output_truncates_by_escaped_utf16_units(self, formatter, output):
        formatter.max_code_block_length = 200

        messages = formatter.format_code_output(output)
        content = "".join(
            re.findall(r"<code[^>]*>(.*?)</code>", message.text, flags=re.DOTALL)[0]
            for message in messages
        )

        assert "output truncated" in content
        assert tg_len(content) <= formatter.max_code_block_length
        assert not re.search(r"&(?!amp;|lt;|gt;)", content)

    def test_code_output_at_utf16_limit_keeps_all_content(self, formatter):
        formatter.max_code_block_length = 200
        output = "😀" * 100

        messages = formatter.format_code_output(output)

        assert f"<code>{output}</code>" in messages[0].text

    def test_response_code_block_truncates_by_utf16_units(self, formatter):
        formatter.max_code_block_length = 200

        result = formatter._format_code_blocks(
            "<pre><code>" + "😀" * 100 + "</code></pre>"
        )

        assert "truncated" in result
        assert tg_len(result) <= formatter.max_code_block_length

    def test_format_file_list(self, formatter):
        """Test file list formatting."""
        files = ["file1.py", "file2.js", "directory/"]
        msg = formatter.format_file_list(files, "test_dir")

        assert "📂" in msg.text
        assert "test_dir" in msg.text
        assert "📄 file1.py" in msg.text
        assert "📄 file2.js" in msg.text
        assert "📁 directory/" in msg.text

    def test_format_empty_file_list(self, formatter):
        """Test formatting empty file list."""
        msg = formatter.format_file_list([], "empty_dir")

        assert "📂" in msg.text
        assert "empty_dir" in msg.text
        assert "empty directory" in msg.text

    def test_format_progress_message(self, formatter):
        """Test progress message formatting."""
        msg = formatter.format_progress_message("Processing", 50.0)

        assert "🔄" in msg.text
        assert "Processing" in msg.text
        assert "50%" in msg.text
        assert "▓" in msg.text  # Progress bar

    @pytest.mark.parametrize("percentage", [-20.0, 150.0])
    def test_format_progress_message_bar_stays_ten_cells(self, formatter, percentage):
        """Out-of-range percentages are clamped, not drawn as a longer bar."""
        msg = formatter.format_progress_message("Processing", percentage)

        assert msg.text.count("▓") + msg.text.count("░") == 10

    @pytest.mark.parametrize("percentage", [None, float("nan")])
    def test_format_progress_message_no_percentage(self, formatter, percentage):
        """Test progress message without percentage."""
        msg = formatter.format_progress_message("Loading", percentage)

        assert "🔄" in msg.text
        assert "Loading" in msg.text
        assert "%" not in msg.text

    def test_clean_text(self, formatter):
        """Test text cleaning."""
        messy_text = "Hello\n\n\n\nWorld"
        cleaned = formatter._clean_text(messy_text)

        # Should reduce multiple newlines
        assert "\n\n\n" not in cleaned

    def test_clean_text_converts_markdown_to_html(self, formatter):
        """Test that _clean_text converts markdown bold to HTML."""
        text = "This is **bold** text"
        cleaned = formatter._clean_text(text)
        assert "<b>bold</b>" in cleaned

    def test_code_block_preservation(self, formatter):
        """Test that code blocks preserve special characters."""
        text = "Normal text\n```\ncode_with_underscores\n```"
        cleaned = formatter._clean_text(text)

        # Code block content should be inside <pre><code> tags
        assert "<pre><code>" in cleaned
        assert "code_with_underscores" in cleaned

    def test_truncate_long_code_block(self, formatter):
        """Test truncation of very long code blocks via _format_code_blocks."""
        long_code = "x" * 20000
        # Test _format_code_blocks directly with pre-converted HTML
        html_block = f'<pre><code class="language-python">{long_code}</code></pre>'

        result = formatter._format_code_blocks(html_block)

        # Should be truncated (code block exceeds 15000-char limit)
        assert "truncated" in result.lower()

    def test_long_code_block_split_not_truncated(self, formatter):
        """Test that moderately long code blocks are split, not truncated."""
        long_code = "x" * 5000
        text = f"```python\n{long_code}\n```"

        messages = formatter.format_claude_response(text)

        # Should be split across messages, not truncated
        assert len(messages) >= 1
        full_text = "".join(m.text for m in messages)
        assert "truncated" not in full_text.lower()

    def test_truncated_long_code_block_not_double_escaped(self, formatter):
        """A >15000-char code block with <, >, & must not be double-escaped.

        _clean_text escapes the code once; the truncation path in
        _format_code_blocks must not escape it a second time (&lt; -> &amp;lt;)
        nor leave a sliced HTML entity dangling at the cut.
        """
        # >15000 chars of code containing all three special characters
        line = "if (a < b && c > d) { x = a & b; }\n"
        text = "```c\n" + line * 600 + "```"

        messages = formatter.format_claude_response(text)
        full = "".join(m.text for m in messages)

        # Truncation happened
        assert "truncated" in full.lower()
        # No double-escaping of the already-escaped entities
        assert "&amp;lt;" not in full
        assert "&amp;gt;" not in full
        assert "&amp;amp;" not in full
        # The original characters were escaped exactly once
        assert "&lt;" in full
        assert "&gt;" in full
        assert "&amp;" in full
        # No truncated/sliced entity left dangling (e.g. a trailing "&am")
        for msg in messages:
            assert not re.search(r"&[a-z]*$", msg.text)

    def test_quick_actions_keyboard(self, formatter):
        """Test quick actions keyboard generation."""
        keyboard = formatter._get_quick_actions_keyboard()

        assert keyboard is not None
        assert len(keyboard.inline_keyboard) > 0

        # Check that buttons have callback data
        for row in keyboard.inline_keyboard:
            for button in row:
                assert button.callback_data.startswith("quick:")

    def test_confirmation_keyboard(self, formatter):
        """Test confirmation keyboard creation."""
        keyboard = formatter.create_confirmation_keyboard("confirm:yes")

        assert len(keyboard.inline_keyboard) == 1
        assert len(keyboard.inline_keyboard[0]) == 2

        yes_button, no_button = keyboard.inline_keyboard[0]
        assert "Yes" in yes_button.text
        assert "No" in no_button.text

    def test_navigation_keyboard(self, formatter):
        """Test navigation keyboard creation."""
        options = [
            ("Option 1", "action:1"),
            ("Option 2", "action:2"),
            ("Option 3", "action:3"),
        ]

        keyboard = formatter.create_navigation_keyboard(options)

        # Should create 2 rows (2 buttons per row, plus 1 remaining)
        assert len(keyboard.inline_keyboard) == 2
        assert len(keyboard.inline_keyboard[0]) == 2
        assert len(keyboard.inline_keyboard[1]) == 1

    def test_message_splitting_preserves_code_blocks(self, formatter):
        """Test that message splitting properly handles HTML code blocks."""
        # Create a message with HTML code block that would be split
        code = "x" * 2000
        text = f"Some text\n<pre><code>{code}</code></pre>\nMore text"

        messages = formatter._split_message(text)

        # Should properly close and reopen code blocks across splits
        for msg in messages:
            opening_count = msg.text.count("<pre><code>")
            closing_count = msg.text.count("</code></pre>")

            # Should be balanced or have one extra opening (continued in next message)
            assert abs(opening_count - closing_count) <= 1

    def test_quick_actions_go_on_the_last_message_that_is_sent(
        self, formatter, monkeypatch
    ):
        """The keyboard was attached before empty chunks were dropped, so a
        whitespace-only trailing chunk took it down with it."""
        monkeypatch.setattr(
            formatter,
            "_split_message",
            lambda text: [FormattedMessage("answer"), FormattedMessage(" \n")],
        )

        messages = formatter.format_claude_response("answer")

        assert [m.text for m in messages] == ["answer"]
        assert messages[-1].reply_markup is not None

    def test_long_response_not_split_inside_pre_tag(self, formatter):
        """A long HTML response with a <pre> block must not be cut mid-tag.

        Goes through the full pipeline: every chunk must have balanced/continued
        <pre><code> tags and must never contain a truncated opening/closing tag.
        """
        # ~6000 chars of code in one fenced block -> forces a split
        code = "\n".join(f"line_{i} = compute({i})" for i in range(300))
        text = f"Here is the code:\n```python\n{code}\n```\nDone."

        messages = formatter.format_claude_response(text)

        assert len(messages) > 1
        for msg in messages:
            t = msg.text
            # No truncated tag fragments left dangling at the boundaries.
            assert "<pre" not in t or "<pre><code" in t
            opening = t.count("<pre><code")
            closing = t.count("</code></pre>")
            # Balanced, or one extra opening that continues in the next message.
            assert abs(opening - closing) <= 1
            # The split must not land in the middle of a <...> tag.
            assert t.count("<") == t.count(">")


class TestEscapeHtml:
    """Test HTML escaping utility."""

    def test_escape_ampersand(self):
        assert escape_html("a & b") == "a &amp; b"

    def test_escape_angle_brackets(self):
        assert escape_html("<script>") == "&lt;script&gt;"

    def test_no_change_for_safe_text(self):
        assert escape_html("hello world") == "hello world"

    def test_escape_all_three(self):
        assert escape_html("a & <b> & c") == "a &amp; &lt;b&gt; &amp; c"


class TestMarkdownToTelegramHtml:
    """Test markdown to HTML conversion."""

    def test_bold(self):
        assert "<b>bold</b>" in markdown_to_telegram_html("**bold**")

    def test_italic_asterisk(self):
        assert "<i>italic</i>" in markdown_to_telegram_html("*italic*")

    def test_italic_underscore_word_boundary(self):
        result = markdown_to_telegram_html("_italic_")
        assert "<i>italic</i>" in result

    def test_underscore_in_identifier_not_converted(self):
        result = markdown_to_telegram_html("my_var_name")
        # Should NOT wrap in <i> tags since underscores are inside a word
        assert "<i>" not in result

    def test_inline_code(self):
        result = markdown_to_telegram_html("`code here`")
        assert "<code>code here</code>" in result

    def test_fenced_code_block(self):
        result = markdown_to_telegram_html("```python\nprint('hi')\n```")
        assert "<pre>" in result
        assert "<code" in result
        assert "print" in result

    def test_single_line_fence_preserves_literal_markup(self):
        result = markdown_to_telegram_html("```*literal* <x>```")
        assert result == "<pre><code>*literal* &lt;x&gt;</code></pre>"

    def test_invalid_fence_language_has_no_attributes(self):
        result = markdown_to_telegram_html('```py" title="other\ncheck()```')
        assert result == "<pre><code>check()</code></pre>"

    def test_fenced_code_block_escapes_html(self):
        result = markdown_to_telegram_html("```\n<script>alert(1)</script>\n```")
        assert "&lt;script&gt;" in result

    def test_link(self):
        result = markdown_to_telegram_html("[text](https://example.com)")
        assert '<a href="https://example.com">text</a>' in result

    @pytest.mark.parametrize(
        ("label", "url", "rendered_label"),
        [
            ("page", "https://example.com/wiki/Page_(1)", "page"),
            ("a [b] c", "https://example.com", "a [b] c"),
            ("a (b)", "https://example.com", "a (b)"),
            (
                "a [**b**] `c`",
                "https://example.com/(a_(b))",
                "a [<b>b</b>] <code>c</code>",
            ),
        ],
    )
    def test_link_balances_label_and_destination_delimiters(
        self, label, url, rendered_label
    ):
        result = markdown_to_telegram_html(f"before [{label}]({url}) after")

        assert result == f'before <a href="{url}">{rendered_label}</a> after'

    def test_link_deep_balanced_delimiters(self):
        label = "[" * 32 + "label" + "]" * 32
        url = "https://example.com/" + "(" * 32 + "page" + ")" * 32

        assert markdown_to_telegram_html(f"[{label}]({url})") == (
            f'<a href="{url}">{label}</a>'
        )

    def test_malformed_link_prefix_does_not_hide_later_valid_link(self):
        prefix = "[label](" * 2000

        assert markdown_to_telegram_html(prefix + "[ok](https://example.com)") == (
            prefix + '<a href="https://example.com">ok</a>'
        )

    @pytest.mark.parametrize("url", ["javascript:alert(1)", "data:text/plain,(x)"])
    def test_balanced_unsafe_link_keeps_only_escaped_label(self, url):
        assert markdown_to_telegram_html(f"[a [<b>]]({url})") == "a [&lt;b&gt;]"

    def test_link_url_with_quote_escaped(self):
        result = markdown_to_telegram_html('[text](https://x.com/a?q="b")')
        # The double-quote in the URL must be escaped so the href stays valid
        assert '<a href="https://x.com/a?q=&quot;b&quot;">text</a>' in result

    @pytest.mark.parametrize(
        "url",
        [
            "http://a/`b`",
            "https://e.com/_init_",
            "https://e.com/__init__.py",
            "https://e.com/a*b*c",
        ],
    )
    def test_link_url_is_not_reformatted(self, url):
        """Code spans and emphasis markers in a URL stay literal, never tags."""
        result = markdown_to_telegram_html(f"see [x]({url}) ok")
        assert result == f'see <a href="{url}">x</a> ok'

    def test_link_label_keeps_formatting(self):
        result = markdown_to_telegram_html("[**bold** `code`](https://e.com)")
        assert result == '<a href="https://e.com"><b>bold</b> <code>code</code></a>'

    def test_link_syntax_inside_code_span_stays_code(self):
        result = markdown_to_telegram_html("`arr[0](x)`")
        assert result == "<code>arr[0](x)</code>"

    def test_fenced_code_block_non_word_language(self):
        # Languages with non-word chars (c++, objective-c) must still extract
        result = markdown_to_telegram_html("```c++\nint a = 1 < 2;\n```")
        assert "<pre>" in result
        assert 'class="language-c++"' in result
        # Content escaped, not mangled by italic/bold conversion
        assert "&lt;" in result

    def test_header(self):
        result = markdown_to_telegram_html("# My Header")
        assert "<b>My Header</b>" in result

    def test_strikethrough(self):
        result = markdown_to_telegram_html("~~deleted~~")
        assert "<s>deleted</s>" in result

    def test_angle_brackets_escaped_in_text(self):
        result = markdown_to_telegram_html("x < y > z")
        assert "&lt;" in result
        assert "&gt;" in result

    def test_mixed_content(self):
        text = "**Bold** and `code` and *italic*"
        result = markdown_to_telegram_html(text)
        assert "<b>Bold</b>" in result
        assert "<code>code</code>" in result
        assert "<i>italic</i>" in result


class TestProgressIndicator:
    """Test ProgressIndicator utility functions."""

    def test_create_progress_bar(self):
        """Test progress bar creation."""
        bar = ProgressIndicator.create_bar(50, 10)

        assert len(bar) == 10
        assert "▓" in bar
        assert "░" in bar

    def test_create_progress_bar_full(self):
        """Test full progress bar."""
        bar = ProgressIndicator.create_bar(100, 10)

        assert bar == "▓" * 10

    def test_create_progress_bar_empty(self):
        """Test empty progress bar."""
        bar = ProgressIndicator.create_bar(0, 10)

        assert bar == "░" * 10

    def test_create_progress_bar_clamps_out_of_range(self):
        """Regression: 150% and -10% both gave bars longer than ``length``."""
        assert ProgressIndicator.create_bar(150, 10) == "▓" * 10
        assert ProgressIndicator.create_bar(-10, 10) == "░" * 10

    def test_create_spinner(self):
        """Test spinner creation."""
        spinner1 = ProgressIndicator.create_spinner(0)
        spinner2 = ProgressIndicator.create_spinner(1)

        assert len(spinner1) == 1
        assert len(spinner2) == 1
        assert spinner1 != spinner2

    def test_create_dots(self):
        """Test dots indicator."""
        dots0 = ProgressIndicator.create_dots(0)
        dots1 = ProgressIndicator.create_dots(1)
        dots3 = ProgressIndicator.create_dots(3)

        assert dots0 == ""
        assert dots1 == "."
        assert dots3 == "..."


class TestCodeHighlighter:
    """Test CodeHighlighter utility functions."""

    def test_detect_language_python(self):
        """Test Python language detection."""
        lang = CodeHighlighter.detect_language("test.py")
        assert lang == "python"

    def test_detect_language_javascript(self):
        """Test JavaScript language detection."""
        lang = CodeHighlighter.detect_language("test.js")
        assert lang == "javascript"

    def test_detect_language_unknown(self):
        """Test unknown file extension."""
        lang = CodeHighlighter.detect_language("test.unknown")
        assert lang == ""

    def test_format_code_with_language(self):
        """Test code formatting with language."""
        code = "print('hello')"
        formatted = CodeHighlighter.format_code(code, "python")

        assert formatted.startswith('<pre><code class="language-python">')
        assert formatted.endswith("</code></pre>")
        assert "print" in formatted

    def test_format_code_without_language(self):
        """Test code formatting without language."""
        code = "some code"
        formatted = CodeHighlighter.format_code(code)

        assert formatted.startswith("<pre><code>")
        assert formatted.endswith("</code></pre>")
        assert code in formatted

    def test_format_code_with_filename(self):
        """Test code formatting with filename detection."""
        code = "console.log('hello')"
        formatted = CodeHighlighter.format_code(code, filename="test.js")

        assert 'class="language-javascript"' in formatted

    def test_format_code_escapes_html(self):
        """Test that code formatting escapes HTML characters."""
        code = "if (a < b && c > d) {}"
        formatted = CodeHighlighter.format_code(code, "javascript")
        assert "&lt;" in formatted
        assert "&gt;" in formatted
        assert "&amp;" in formatted

    def test_language_extensions_coverage(self):
        """Test that language extensions are properly mapped."""
        # Test a few key extensions
        assert CodeHighlighter.detect_language("test.py") == "python"
        assert CodeHighlighter.detect_language("test.js") == "javascript"
        assert CodeHighlighter.detect_language("test.ts") == "typescript"
        assert CodeHighlighter.detect_language("test.java") == "java"
        assert CodeHighlighter.detect_language("test.cpp") == "cpp"
        assert CodeHighlighter.detect_language("test.go") == "go"
        assert CodeHighlighter.detect_language("test.rs") == "rust"


TELEGRAM_HARD_LIMIT = 4096


class TestOversizedResponseIntegration:
    """End-to-end tests ensuring no formatted chunk exceeds Telegram's 4096-char limit.

    These exercise the full format_claude_response pipeline: markdown→HTML
    conversion, HTML escaping, code block handling, and tag-aware message
    splitting.
    """

    def test_large_plain_text_stays_under_limit(self, formatter):
        """Plain text response much larger than one message."""
        # 12 000 chars of prose-like text with paragraph breaks
        paragraph = "The quick brown fox jumps over the lazy dog. " * 10 + "\n\n"
        text = paragraph * 30  # ~13 500 chars

        messages = formatter.format_claude_response(text)

        assert len(messages) > 1
        for i, msg in enumerate(messages):
            assert (
                len(msg.text) <= TELEGRAM_HARD_LIMIT
            ), f"Chunk {i} is {len(msg.text)} chars (limit {TELEGRAM_HARD_LIMIT})"

    def test_large_code_block_stays_under_limit(self, formatter):
        """A single huge code block must be split, not just truncated."""
        # 10 000 chars of code — well above one message but below truncation
        code_lines = [f"    result += process(item_{i})" for i in range(500)]
        text = "```python\ndef big_function():\n" + "\n".join(code_lines) + "\n```"

        messages = formatter.format_claude_response(text)

        assert len(messages) > 1
        for i, msg in enumerate(messages):
            assert (
                len(msg.text) <= TELEGRAM_HARD_LIMIT
            ), f"Chunk {i} is {len(msg.text)} chars (limit {TELEGRAM_HARD_LIMIT})"

    def test_html_entity_expansion_stays_under_limit(self, formatter):
        """Characters that expand during HTML escaping (& → &amp; etc.)."""
        # Each '&' becomes '&amp;' (5 chars), '<' becomes '&lt;' (4 chars)
        # Build a response heavy with these characters
        line = "if (a < b && c > d) { e &= f; }\n"
        text = "```go\n" + line * 200 + "```"

        messages = formatter.format_claude_response(text)

        for i, msg in enumerate(messages):
            assert len(msg.text) <= TELEGRAM_HARD_LIMIT, (
                f"Chunk {i} is {len(msg.text)} chars after HTML escaping "
                f"(limit {TELEGRAM_HARD_LIMIT})"
            )

    def test_mixed_content_stays_under_limit(self, formatter):
        """Mixed markdown: headings, bold, code blocks, file-op lines."""
        sections = []
        for n in range(5):
            sections.append(f"## Section {n}\n\n")
            sections.append(f"Here is an **explanation** of step {n}.\n\n")
            code = "\n".join([f'    print("step {n} line {j}")' for j in range(60)])
            sections.append(f"```python\n{code}\n```\n\n")
            sections.append(f"Creating file `output_{n}.py`\n\n")

        text = "".join(sections)

        messages = formatter.format_claude_response(text)

        assert len(messages) > 1
        for i, msg in enumerate(messages):
            assert (
                len(msg.text) <= TELEGRAM_HARD_LIMIT
            ), f"Chunk {i} is {len(msg.text)} chars (limit {TELEGRAM_HARD_LIMIT})"
        # All content should be present (not silently truncated)
        full = "".join(m.text for m in messages)
        assert "Section 0" in full
        assert "Section 4" in full

    def test_format_code_output_stays_under_limit(self, formatter):
        """format_code_output (used for tool output) must also respect limit."""
        output = "x = 1\n" * 2000  # ~12 000 chars

        messages = formatter.format_code_output(output, "python", "Build Output")

        for i, msg in enumerate(messages):
            assert (
                len(msg.text) <= TELEGRAM_HARD_LIMIT
            ), f"Chunk {i} is {len(msg.text)} chars (limit {TELEGRAM_HARD_LIMIT})"
