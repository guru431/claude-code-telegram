"""HTML formatting utilities for Telegram messages.

Telegram's HTML mode only requires escaping 3 characters (<, >, &) vs the many
ambiguous Markdown v1 metacharacters, making it far more robust for rendering
Claude's output which contains underscores, asterisks, brackets, etc.
"""

import re
from collections import deque
from html import unescape
from typing import Deque, Dict, FrozenSet, Iterator, List, Optional, Tuple

import structlog

from ...utils.constants import TELEGRAM_MAX_MESSAGE_LENGTH

logger = structlog.get_logger()

__all__ = [
    "TELEGRAM_MAX_MESSAGE_LENGTH",
    "escape_html",
    "html_to_plain_text",
    "markdown_to_telegram_html",
    "split_telegram_html",
    "tg_len",
    "utf16_cut",
]

# The complete set of tags Telegram accepts in HTML parse mode (Bot API,
# "HTML style"). Anything outside this set is not a formatting entity, so the
# splitter treats it as literal text and never pushes it onto the open-tag
# stack — which also makes void elements (<br>, <img>) harmless.
_ALLOWED_HTML_TAGS: FrozenSet[str] = frozenset(
    {
        "b",
        "strong",
        "i",
        "em",
        "u",
        "ins",
        "s",
        "strike",
        "del",
        "a",
        "span",
        "tg-spoiler",
        "tg-emoji",
        "code",
        "pre",
        "blockquote",
    }
)

# One token = a whole HTML tag, a whole character entity, or a run of literal
# text. Tags and entities are atomic: a cut is never allowed inside them. A
# quoted attribute value may contain ">" (``<a href="x?a>b">``); without the
# quote alternatives the tag ended there and the splitter emitted a truncated
# opening tag that Telegram rejects.
_TOKEN_RE = re.compile(
    r"(?P<tag></?[a-zA-Z][a-zA-Z0-9-]*"
    r"""(?:\s(?:[^<>"']|"[^"<]*"|'[^'<]*')*)?>)"""
    r"|(?P<entity>&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[a-zA-Z][a-zA-Z0-9]{1,31});)"
)

_TAG_NAME_RE = re.compile(r"</?([a-zA-Z][a-zA-Z0-9-]*)")

# Placeholder keys markdown_to_telegram_html substitutes for extracted spans.
_PLACEHOLDER_RE = re.compile(r"\x00PH\d+\x00")


def escape_html(text: str) -> str:
    """Escape the 3 HTML-special characters for Telegram.

    This replaces all 3 _escape_markdown functions previously scattered
    across the codebase.
    """
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def code_block_html(escaped_code: str, language: str = "") -> str:
    """Wrap already escaped code, accepting only a language identifier."""
    if re.fullmatch(r"[a-zA-Z0-9_+#.-]+", language):
        return f'<pre><code class="language-{language}">{escaped_code}</code></pre>'
    return f"<pre><code>{escaped_code}</code></pre>"


def tg_len(text: str) -> int:
    """Length as Telegram counts it: UTF-16 code units, not code points.

    Telegram measures message length in UTF-16 units, so any astral character
    (most emoji) counts as 2. Use this for length checks against the 4096 limit.
    """
    return len(text.encode("utf-16-le")) // 2


def utf16_cut(text: str, max_length: int) -> int:
    """Largest code-point index whose UTF-16 length is <= *max_length*.

    Telegram counts message length in UTF-16 units (most emoji count as 2), so
    slicing by code points can overshoot the budget. Surrogate pairs are never
    broken: an astral character is either wholly included or wholly excluded.
    """
    if tg_len(text) <= max_length:
        return len(text)
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > max_length:
            return i
    return len(text)


def _tokenize_html(text: str) -> Iterator[Tuple[str, str]]:
    """Yield ``(kind, token)`` pairs; kind is ``tag``, ``entity`` or ``text``."""
    pos = 0
    for m in _TOKEN_RE.finditer(text):
        if m.start() > pos:
            yield "text", text[pos : m.start()]
        yield ("tag" if m.group("tag") else "entity"), m.group(0)
        pos = m.end()
    if pos < len(text):
        yield "text", text[pos:]


def _classify_tag(tag: str) -> Tuple[str, Optional[str]]:
    """Classify a raw ``<...>`` token as ``open``/``close``/``text``.

    Self-closing tags and any tag outside Telegram's supported set are reported
    as ``text``: they carry no entity state, so tracking them would corrupt the
    open-tag stack (and never being closed, they would leak into every chunk).
    """
    m = _TAG_NAME_RE.match(tag)
    if not m:
        return "text", None
    name = m.group(1).lower()
    if name not in _ALLOWED_HTML_TAGS:
        return "text", None
    if tag.startswith("</"):
        return "close", name
    if tag.rstrip(">").rstrip().endswith("/"):
        return "text", None
    return "open", name


def html_to_plain_text(text: str) -> str:
    """Drop Telegram formatting tags and decode entities, for a plain-text send.

    The fallback after Telegram rejects a message's HTML resent the same string
    without ``parse_mode``, so the user read raw ``<b>`` tags and ``&lt;``
    entities. Only tags Telegram would interpret are removed; anything else is
    already literal text and stays.
    """
    parts: List[str] = []
    for kind, token in _tokenize_html(text):
        if kind == "tag" and _classify_tag(token)[0] != "text":
            continue
        parts.append(unescape(token) if kind == "entity" else token)
    return "".join(parts)


def _preferred_cut(run: str, hard_cut: int) -> int:
    """Move a hard cut back to the nearest paragraph/line/word boundary.

    The separator stays at the *end* of the current chunk rather than being
    stripped, so concatenating the chunks reproduces the source whitespace
    exactly. A boundary is only accepted in the second half of the window, so a
    single early space cannot collapse chunking into tiny messages.
    """
    window = run[:hard_cut]
    floor = hard_cut // 2
    for sep in ("\n\n", "\n", " "):
        idx = window.rfind(sep)
        if idx != -1 and idx + len(sep) > floor:
            return idx + len(sep)
    return hard_cut


def split_telegram_html(
    text: str, max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH
) -> List[str]:
    """Split Telegram HTML into chunks that are individually well-formed.

    This is the single splitter used for every outbound message. It walks the
    text as tags/entities/text runs rather than by position, keeping a stack of
    the formatting tags currently open. At a cut, every open tag is closed at
    the end of the chunk and reopened verbatim (preserving attributes such as an
    anchor's ``href`` or a code block's ``class="language-..."``) at the start
    of the next one.

    Guarantees for every returned chunk:

    * ``tg_len(chunk) <= max_length`` -- length in Telegram's UTF-16 units;
    * supported tags are balanced within the chunk;
    * no cut lands inside a ``<...>`` tag, an ``&...;`` entity, or a surrogate
      pair;
    * concatenating the chunks and removing all tags reproduces the source text
      character for character, whitespace included (nothing is stripped).

    The sole exception is a pathological single token (a malformed tag) longer
    than *max_length*, which cannot be represented at all and is emitted as its
    own oversized chunk with a warning.
    """
    if max_length <= 0:
        raise ValueError("max_length must be positive")
    if tg_len(text) <= max_length:
        return [text]

    chunks: List[str] = []
    stack: List[Tuple[str, str]] = []  # (verbatim opening tag, tag name)
    chunk_prefix = ""  # tags reopened at the start of the current chunk
    prefix_len = 0
    buf: List[str] = []
    body_len = 0
    has_content = False  # buffer holds text/entity content, not just tags
    dropped: List[str] = []  # names of opening tags dropped from the stack

    def closing_len() -> int:
        # "</name>" is pure ASCII, so its UTF-16 length is len(name) + 3.
        return sum(len(name) + 3 for _, name in stack)

    def flush() -> None:
        nonlocal chunk_prefix, prefix_len, body_len, has_content
        if has_content:
            # Skip a chunk that would carry only tags: it renders as nothing in
            # Telegram, and emitting it would waste a message (or, right after
            # an opening tag, spin without making progress).
            closing = "".join(f"</{name}>" for _, name in reversed(stack))
            chunks.append(chunk_prefix + "".join(buf) + closing)
        chunk_prefix = "".join(tag for tag, _ in stack)
        prefix_len = tg_len(chunk_prefix)
        buf.clear()
        body_len = 0
        has_content = False

    def drop_carried() -> None:
        # Only called with an empty buffer, so every tag on the stack lives in
        # chunk_prefix. Their closing tags are dropped later (see ``dropped``).
        nonlocal chunk_prefix, prefix_len
        logger.warning(
            "Dropping carried HTML formatting: reopened tags exceed the "
            "message budget",
            open_tags=[n for _, n in stack],
            max_length=max_length,
        )
        dropped.extend(n for _, n in stack)
        stack.clear()
        chunk_prefix = ""
        prefix_len = 0

    pending: Deque[Tuple[str, str]] = deque(_tokenize_html(text))

    while pending:
        kind, token = pending.popleft()
        tag_kind, name = _classify_tag(token) if kind == "tag" else ("text", None)
        token_len = tg_len(token)

        if tag_kind == "close" and name is not None:
            # Pop the nearest matching open tag. A stray close tag (no matching
            # open) is literal text, so fall through to the atomic branch.
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][1] == name:
                    # Closing shrinks the required suffix, so it always fits.
                    buf.append(token)
                    body_len += token_len
                    del stack[i]
                    break
            else:
                if name in dropped:
                    # Its opening tag was dropped with the carried formatting:
                    # emitting it would leave a stray "</b>" Telegram rejects.
                    dropped.remove(name)
                    continue
                tag_kind = "text"
            if tag_kind == "close":
                continue

        if tag_kind == "open" and name is not None:
            # An opening tag must leave room for its own closing tag too.
            need = prefix_len + body_len + token_len + closing_len() + len(name) + 3
            if need <= max_length:
                buf.append(token)
                body_len += token_len
                stack.append((token, name))
                continue
            if buf:
                pending.appendleft((kind, token))
                flush()
                continue
            if stack:
                # The carried-over tags leave no room to open this one. Emitting
                # it as text here would leave it unclosed in this chunk.
                drop_carried()
                pending.appendleft((kind, token))
                continue
            # Cannot open the tag even on a fresh chunk: emit it as literal
            # text instead of tracking an entity we can never close.
            tag_kind = "text"

        available = max_length - prefix_len - body_len - closing_len()

        if token_len <= available:
            buf.append(token)
            body_len += token_len
            has_content = True
            continue

        cut = 0
        if kind == "text" and available > 0:
            cut = _preferred_cut(token, utf16_cut(token, available))
        if cut > 0:
            # Fill the current chunk to the brim, then continue with the rest.
            # Cutting here (rather than flushing first) matters: flushing with
            # only a just-opened tag buffered would emit an empty "<b></b>".
            # A zero cut (one unit left, an astral first character) falls
            # through instead: appending "" would flush a tags-only chunk and
            # retry in the same state forever.
            buf.append(token[:cut])
            body_len += tg_len(token[:cut])
            has_content = True
            flush()
            pending.appendleft(("text", token[cut:]))
            continue

        if buf:
            pending.appendleft((kind, token))
            flush()
            continue

        if stack:
            # Nothing buffered yet and the carried-over tags already consume the
            # whole budget. Drop the carried formatting rather than spin.
            drop_carried()
            pending.appendleft((kind, token))
            continue

        if kind == "text":
            # Only possible with max_length == 1 and an astral character, which
            # fits no chunk: emit that one character alone and move on.
            chunks.append(token[0])
            if len(token) > 1:
                pending.appendleft(("text", token[1:]))
            continue

        # A single atomic token (a malformed or absurdly long tag) longer than
        # the whole limit, on an otherwise empty chunk. It cannot be split
        # without corrupting it, so emit it alone and move on.
        logger.warning(
            "Emitting oversized atomic HTML token as its own chunk",
            token_length=token_len,
            max_length=max_length,
        )
        chunks.append(token)

    if buf:
        flush()

    return chunks


def _markdown_link_spans(text: str) -> Iterator[Tuple[int, int, int]]:
    """Yield link start, label end and destination end with balanced delimiters.

    Match delimiters once before scanning links, so deeply nested or unfinished
    destinations do not trigger repeated scans of the remaining text.
    """
    openings: Dict[str, List[int]] = {"[": [], "(": []}
    closing_to_opening = {"]": "[", ")": "("}
    matches: Dict[int, int] = {}
    escaped = False
    for position, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
        elif char in openings:
            openings[char].append(position)
        elif char in closing_to_opening:
            stack = openings[closing_to_opening[char]]
            if stack:
                matches[stack.pop()] = position

    position = 0
    while position < len(text):
        label_end = matches.get(position) if text[position] == "[" else None
        if label_end is not None and label_end > position + 1:
            destination_start = label_end + 1
            destination_end = matches.get(destination_start)
            if (
                text[destination_start : destination_start + 1] == "("
                and destination_end is not None
                and destination_end > destination_start + 1
            ):
                yield position, label_end, destination_end
                position = destination_end + 1
                continue
        position += 1


def markdown_to_telegram_html(text: str) -> str:
    """Convert Claude's markdown output to Telegram-compatible HTML.

    Telegram supports a narrow HTML subset: <b>, <i>, <code>, <pre>,
    <a href>, <s>, <u>. This function converts common markdown patterns
    to that subset while preserving code blocks verbatim.

    Order of operations:
    1. Extract fenced code blocks -> placeholders
    2. Extract inline code -> placeholders
    3. Convert links [text](url): the <a> tags become placeholders, the label
       stays in the text and is formatted by the steps below
    4. HTML-escape remaining text
    5. Convert bold (**text** / __text__)
    6. Convert italic (*text*, _text_ with word boundaries)
    7. Convert headers (# Header -> <b>Header</b>)
    8. Convert strikethrough (~~text~~)
    9. Restore placeholders
    """
    placeholders: List[Tuple[str, str]] = []
    # Markdown each placeholder replaced, to put back where it is literal text.
    sources: Dict[str, str] = {}
    placeholder_counter = 0

    def _make_placeholder(html_content: str, source: str = "") -> str:
        nonlocal placeholder_counter
        key = f"\x00PH{placeholder_counter}\x00"
        placeholder_counter += 1
        placeholders.append((key, html_content))
        sources[key] = source
        return key

    # --- 1. Extract fenced code blocks ---
    def _replace_fenced(m: re.Match) -> str:  # type: ignore[type-arg]
        lang = (m.group(1) or "").strip()
        html = code_block_html(escape_html(m.group(2)), lang)
        return _make_placeholder(html, m.group(0))

    text = re.sub(
        r"```(?:([^\n`]*)\n)?(.*?)```",
        _replace_fenced,
        text,
        flags=re.DOTALL,
    )

    # --- 2. Extract inline code ---
    def _replace_inline_code(m: re.Match) -> str:  # type: ignore[type-arg]
        code = m.group(1)
        escaped_code = escape_html(code)
        return _make_placeholder(f"<code>{escaped_code}</code>", m.group(0))

    text = re.sub(r"`([^`\n]+)`", _replace_inline_code, text)

    # --- 3. Links: [text](url) ---
    # Before escaping and emphasis: run later, they rewrote the URL itself, so
    # ``https://x/__init__.py`` or a backtick in the URL put <b>/<code> tags
    # inside href. The URL is final here; only the label goes on.
    def _replace_link(label: str, destination: str) -> str:
        # A code-span placeholder inside the URL stands for characters that
        # are literal in a link destination: put the original back.
        url = _PLACEHOLDER_RE.sub(
            lambda p: sources.get(p.group(0), p.group(0)), destination
        )
        # Allowlist URL schemes: only http(s) and tg are clickable.
        # Reject javascript:, data:, etc. to prevent unsafe href injection.
        scheme = url.split(":", 1)[0].strip().lower() if ":" in url else ""
        if scheme not in ("http", "https", "tg"):
            # Disallowed/relative scheme: keep only the label, as text.
            return str(label)
        href = escape_html(url).replace('"', "&quot;")
        return (
            _make_placeholder(f'<a href="{href}">') + label + _make_placeholder("</a>")
        )

    link_parts: List[str] = []
    link_end = 0
    for start, label_end, destination_end in _markdown_link_spans(text):
        link_parts.append(text[link_end:start])
        link_parts.append(
            _replace_link(
                text[start + 1 : label_end], text[label_end + 2 : destination_end]
            )
        )
        link_end = destination_end + 1
    link_parts.append(text[link_end:])
    text = "".join(link_parts)

    # --- 4. HTML-escape remaining text ---
    text = escape_html(text)

    # --- 5. Bold: **text** or __text__ ---
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    # __text__ only at word boundaries (avoid some_var__thing__more)
    text = re.sub(r"(?<!\w)__(\S.*?\S|\S)__(?!\w)", r"<b>\1</b>", text)

    # --- 6. Italic: *text* (require non-space after/before) ---
    text = re.sub(r"\*(\S.*?\S|\S)\*", r"<i>\1</i>", text)
    # _text_ only at word boundaries (avoid my_var_name)
    text = re.sub(r"(?<!\w)_(\S.*?\S|\S)_(?!\w)", r"<i>\1</i>", text)

    # --- 7. Headers: # Header -> <b>Header</b> ---
    text = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)

    # --- 8. Strikethrough: ~~text~~ ---
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)

    # --- 9. Restore placeholders ---
    for key, html_content in placeholders:
        text = text.replace(key, html_content)

    return text
