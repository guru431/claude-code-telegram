"""
Advanced file handling

Features:
- Multiple file processing
- Zip archive extraction
- Code analysis
- Diff generation
"""

import asyncio
import bz2
import codecs
import gzip
import lzma
import os
import re
import shutil
import sys
import tarfile
import uuid
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List

import structlog
from telegram import Document

from src.bot.utils.upload_limits import exceeds_upload_limit, format_file_size
from src.config import Settings
from src.security.validators import SecurityValidator

logger = structlog.get_logger()


class FileTooLargeError(ValueError):
    """Upload exceeded ``MAX_FILE_UPLOAD_SIZE_MB``.

    Distinct from the generic failures callers fall back to the basic handler
    on: falling back here would download the same over-limit file a second
    time, so the caller reports this one to the user directly.
    """


# Hard limit on number of files in an archive (zip-bomb mitigation).
MAX_ARCHIVE_FILES = 10000

# Cap on total bytes an archive may expand to on disk (zip-bomb mitigation).
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024

# Compressed tarball names, matched against the whole lowercased file name
# (``Path.suffix`` sees only ``.gz`` of ``.tar.gz``). Shared by type detection
# and extraction: with two lists ``.tgz`` was extractable but never detected.
TAR_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tbz", ".tar.xz", ".txz")

# Cap on inlined file content per file (chars) to keep prompts bounded,
# matching the fallback in handlers/message.py.
MAX_INLINE_CONTENT = 50000

# Directory levels shown in an archive's file tree before it is cut off.
MAX_FILE_TREE_DEPTH = 50


@dataclass
class ProcessedFile:
    """Processed file result"""

    type: str
    prompt: str
    metadata: Dict[str, Any]


@dataclass
class CodebaseAnalysis:
    """Codebase analysis result"""

    languages: Dict[str, int]
    frameworks: List[str]
    entry_points: List[str]
    todo_count: int
    test_coverage: bool
    file_stats: Dict[str, int]


class FileHandler:
    """Handle various file operations"""

    def __init__(self, config: Settings, security: SecurityValidator):
        self.config = config
        self.security = security
        self.temp_dir = Path(__file__).resolve().parents[3] / ".tmp" / "uploads"
        self.temp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            self.temp_dir.chmod(0o700)

        # Supported code extensions
        self.code_extensions = {
            ".py",
            ".js",
            ".ts",
            ".jsx",
            ".tsx",
            ".java",
            ".cpp",
            ".c",
            ".h",
            ".go",
            ".rs",
            ".rb",
            ".php",
            ".swift",
            ".kt",
            ".scala",
            ".r",
            ".jl",
            ".lua",
            ".pl",
            ".sh",
            ".bash",
            ".zsh",
            ".fish",
            ".ps1",
            ".sql",
            ".html",
            ".css",
            ".scss",
            ".sass",
            ".less",
            ".vue",
            ".yaml",
            ".yml",
            ".json",
            ".xml",
            ".toml",
            ".ini",
            ".cfg",
            ".dockerfile",
            ".makefile",
            ".cmake",
            ".gradle",
            ".maven",
        }

        # Language mapping
        self.language_map = {
            ".py": "Python",
            ".js": "JavaScript",
            ".ts": "TypeScript",
            ".java": "Java",
            ".cpp": "C++",
            ".c": "C",
            ".go": "Go",
            ".rs": "Rust",
            ".rb": "Ruby",
            ".php": "PHP",
            ".swift": "Swift",
            ".kt": "Kotlin",
            ".scala": "Scala",
            ".r": "R",
            ".jl": "Julia",
            ".lua": "Lua",
            ".pl": "Perl",
            ".sh": "Shell",
            ".sql": "SQL",
            ".html": "HTML",
            ".css": "CSS",
            ".vue": "Vue",
            ".yaml": "YAML",
            ".json": "JSON",
            ".xml": "XML",
        }

    async def handle_document_upload(
        self, document: Document, user_id: int, context: str = ""
    ) -> ProcessedFile:
        """Process uploaded document"""

        # Download file into a per-request subdir
        file_path = await self._download_file(document)
        download_dir = file_path.parent

        try:
            # Detect file type
            file_type = self._detect_file_type(file_path)

            # Process based on type
            if file_type == "archive":
                return await self._process_archive(file_path, context)
            elif file_type == "code":
                return await self._process_code_file(file_path, context)
            elif file_type == "text":
                return await self._process_text_file(file_path, context)
            else:
                raise ValueError(f"Unsupported file type: {file_type}")

        finally:
            # Cleanup the whole per-request subdir so concurrent uploads of a
            # same-named file never delete each other's bytes mid-flight.
            shutil.rmtree(download_dir, ignore_errors=True)

    async def _download_file(self, document: Document) -> Path:
        """Download file from Telegram into a unique per-request subdir.

        Each download gets its own ``self.temp_dir / <uuid4>`` directory so two
        concurrent uploads of an identically named file (PTB dispatches updates
        concurrently) cannot collide on the same path or unlink each other's
        bytes mid-flight. The sanitized filename is joined inside that subdir.

        Enforces ``MAX_FILE_UPLOAD_SIZE_MB`` on both the resolved Telegram
        metadata and the bytes actually written. ``Document.file_size`` is
        optional and attacker-influenced, so a missing or understated value
        must not let an over-limit payload reach the analysis path — this
        handler processes the file straight off disk and used to check no size
        at all (archives were bounded only by their own 100MB decompressed cap).
        """
        max_bytes = self.config.max_file_upload_size_bytes
        max_mb = self.config.max_file_upload_size_mb

        # Get file
        file = await document.get_file()
        if exceeds_upload_limit(getattr(file, "file_size", None), max_bytes):
            raise FileTooLargeError(
                f"File too large ({getattr(file, 'file_size') / 1024 / 1024:.1f}MB). "
                f"Max: {max_mb}MB."
            )

        # Per-request directory isolates this download from every other. Both
        # it and the project-local upload parent are private on POSIX hosts.
        download_dir = self.temp_dir / str(uuid.uuid4())
        download_dir.mkdir(mode=0o700)

        # Sanitize the user-controlled filename to a bare name within the subdir
        file_name = document.file_name or f"file_{uuid.uuid4()}"
        file_name = Path(file_name).name or f"file_{uuid.uuid4()}"
        file_path = download_dir / file_name

        # Download to path. The caller's ``finally`` only cleans up once this
        # returns a path, so a failed download (network, disk) has to remove its
        # own directory or the partial file leaks for the life of the host.
        try:
            await file.download_to_drive(str(file_path))

            actual_size = file_path.stat().st_size
            if actual_size > max_bytes:
                raise FileTooLargeError(
                    f"File too large ({actual_size / 1024 / 1024:.1f}MB). "
                    f"Max: {max_mb}MB."
                )
        except BaseException:
            shutil.rmtree(download_dir, ignore_errors=True)
            raise

        return file_path

    def _detect_file_type(self, file_path: Path) -> str:
        """Detect file type based on extension and content"""
        ext = file_path.suffix.lower()

        # Check if archive
        if ext in {".zip", ".tar", ".gz", ".bz2", ".xz", ".7z"} or (
            file_path.name.lower().endswith(TAR_SUFFIXES)
        ):
            return "archive"

        # Check if code
        if ext in self.code_extensions:
            return "code"

        return "text" if self._text_encoding(file_path) is not None else "binary"

    @staticmethod
    def _text_encoding(file_path: Path) -> str | None:
        """Detect BOM-marked Unicode or printable UTF-8/Latin-1 from a sample."""
        try:
            with file_path.open("rb") as stream:
                sample = stream.read(4096)
        except OSError:
            return None
        # UTF-32 LE starts with the UTF-16 LE BOM, so check it first.
        if sample.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            encoding = "utf-32"
        elif sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            encoding = "utf-16"
        else:
            encoding = "utf-8-sig"
        try:
            text = codecs.getincrementaldecoder(encoding)().decode(sample, final=False)
        except UnicodeDecodeError:
            if encoding != "utf-8-sig":
                return None
            encoding = "latin-1"
            text = sample.decode(encoding)
        if "\x00" in text or (
            text
            and sum(not (char.isprintable() or char in "\t\n\r") for char in text)
            / len(text)
            > 0.05
        ):
            return None
        return encoding

    async def _process_archive(self, archive_path: Path, context: str) -> ProcessedFile:
        """Extract and analyze archive contents.

        The extraction/analysis is CPU- and IO-bound (up to 100MB, multiple
        rglob passes, per-file reads), so run it off the event loop to avoid
        freezing the typing heartbeat and other users.
        """
        return await asyncio.to_thread(
            self._process_archive_sync, archive_path, context
        )

    def _process_archive_sync(self, archive_path: Path, context: str) -> ProcessedFile:
        """Extract and analyze archive contents (synchronous worker)."""

        # Create extraction directory
        extract_dir = self.temp_dir / f"extract_{uuid.uuid4()}"
        extract_dir.mkdir(mode=0o700)  # private, as the download dir

        try:
            extract_dir_resolved = extract_dir.resolve()

            # Lowercased name so the tar-compressed vs standalone-compressed
            # distinction (e.g. ".tar.gz" vs a bare ".gz") works regardless of
            # case. ``suffix`` only sees the last component, so a standalone
            # ".gz" and a tar ".tar.gz" share the same suffix.
            name_lower = archive_path.name.lower()
            ext = archive_path.suffix.lower()

            # Extract based on type
            if ext == ".zip":
                with zipfile.ZipFile(archive_path) as zf:
                    # Security check - prevent zip bombs
                    if len(zf.filelist) > MAX_ARCHIVE_FILES:
                        raise ValueError(
                            f"Archive contains too many files "
                            f"(>{MAX_ARCHIVE_FILES})"
                        )
                    total_size = sum(f.file_size for f in zf.filelist)
                    if total_size > MAX_ARCHIVE_BYTES:
                        raise ValueError("Archive too large")

                    # The check above trusts the central-directory metadata,
                    # which an attacker writes. Count the bytes actually landing
                    # on disk as well and stop at the same cap.
                    written_total = 0

                    # Extract with security checks
                    for file_info in zf.filelist:
                        # Skip directory entries — they are written as files
                        # otherwise, which collides with later members nested
                        # under them (FileExistsError on parent mkdir).
                        if file_info.is_dir():
                            continue

                        # Prevent path traversal
                        file_path = Path(file_info.filename)
                        if file_path.is_absolute() or ".." in file_path.parts:
                            continue

                        # Defense-in-depth: resolve and verify boundary so
                        # exotic Windows drive prefixes and symlink targets
                        # cannot escape extract_dir. Resolve the *parent*
                        # rather than the target itself, then re-join, so we
                        # write through the verified parent and avoid any
                        # TOCTOU between resolve() and open().
                        target_path = extract_dir / file_path
                        try:
                            resolved_parent = target_path.parent.resolve()
                            resolved_parent.relative_to(extract_dir_resolved)
                            resolved_parent.mkdir(parents=True, exist_ok=True)
                        except ValueError:
                            continue
                        except (FileExistsError, NotADirectoryError):
                            logger.warning(
                                "Skipping ZIP member with conflicting parent"
                            )
                            continue

                        # Now build the write path using the resolved parent
                        # so the open() can't follow a symlink outside.
                        safe_target = resolved_parent / target_path.name
                        if safe_target.is_dir():
                            logger.warning("Skipping ZIP member that names a directory")
                            continue

                        with (
                            zf.open(file_info) as source,
                            open(safe_target, "wb") as target,
                        ):
                            while True:
                                chunk = source.read(1024 * 1024)
                                if not chunk:
                                    break
                                written_total += len(chunk)
                                if written_total > MAX_ARCHIVE_BYTES:
                                    raise ValueError("Archive too large")
                                target.write(chunk)

            elif ext == ".tar" or name_lower.endswith(TAR_SUFFIXES):
                with tarfile.open(archive_path) as tf:
                    members = tf.getmembers()
                    if len(members) > MAX_ARCHIVE_FILES:
                        raise ValueError(
                            f"Archive contains too many files "
                            f"(>{MAX_ARCHIVE_FILES})"
                        )
                    # Security checks
                    total_size = sum(member.size for member in members)
                    if total_size > MAX_ARCHIVE_BYTES:
                        raise ValueError("Archive too large")

                    # Extract with security checks. PEP 706 added the
                    # ``filter='data'`` argument in Python 3.12 — use it
                    # when available; otherwise manually reject absolute
                    # paths, parent-directory escapes and symlinks (where
                    # linkname could point outside the extraction dir),
                    # AND verify post-extract that resolved path is inside
                    # extract_dir (catches paths like 'foo/../../etc' that
                    # the substring check misses).
                    use_data_filter = sys.version_info >= (3, 12)
                    for member in members:
                        # Prevent path traversal via name
                        if member.name.startswith("/") or ".." in member.name:
                            continue
                        # Manually validate link targets for sym/hard links
                        if member.issym() or member.islnk():
                            linkname = member.linkname or ""
                            if (
                                not linkname
                                or linkname.startswith("/")
                                or ".." in linkname.split("/")
                            ):
                                continue
                            if not use_data_filter:
                                # Without filter='data' we cannot safely
                                # extract a link — skip rather than risk
                                # escape on older Python.
                                continue

                        if use_data_filter:
                            tf.extract(member, extract_dir, filter="data")
                        else:
                            # Defense-in-depth path resolution before extract
                            # to defeat 'foo/../../etc' style traversal that
                            # naive substring checks miss. Also guards against
                            # symlinks pre-existing in extract_dir (we created
                            # it fresh, so this is belt-and-braces).
                            target_path = (extract_dir / member.name).resolve()
                            try:
                                target_path.relative_to(extract_dir_resolved)
                            except ValueError:
                                continue
                            tf.extract(member, extract_dir)
                            # Post-extract check: confirm the just-written file
                            # still lives inside extract_dir (re-resolves to
                            # catch any race with concurrent symlink creation).
                            try:
                                extracted = (extract_dir / member.name).resolve()
                                extracted.relative_to(extract_dir_resolved)
                            except (ValueError, OSError):
                                # Suspicious — try to remove and skip.
                                try:
                                    (extract_dir / member.name).unlink(missing_ok=True)
                                except OSError:
                                    pass
                                continue

            elif ext in {".gz", ".bz2", ".xz"}:
                # Standalone single-file compression (not a tar archive).
                # tarfile.open would raise ReadError on these, so decompress
                # the single member directly. The output name is the archive
                # name with the compression suffix stripped.
                if ext == ".gz":
                    source = gzip.open(archive_path, "rb")
                elif ext == ".bz2":
                    source = bz2.open(archive_path, "rb")
                else:
                    source = lzma.open(archive_path, "rb")
                out_name = archive_path.stem or f"file_{uuid.uuid4()}"
                # Bare filename inside extract_dir (defense-in-depth; stem of a
                # sanitized download is already a single component).
                out_path = extract_dir / Path(out_name).name
                limit = MAX_ARCHIVE_BYTES
                written = 0
                with source, open(out_path, "wb") as target:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > limit:
                            raise ValueError("Archive too large")
                        target.write(chunk)

            elif ext == ".7z":
                # No bundled 7z extractor and adding a dependency is out of
                # scope; reject explicitly rather than silently analyzing an
                # empty extraction directory.
                raise ValueError("7z archives are not supported")

            else:
                raise ValueError(f"Unsupported archive type: {ext}")

            # Analyze contents
            file_tree = self._build_file_tree(extract_dir)
            code_files = self._find_code_files(extract_dir)

            # Create analysis prompt
            prompt = f"{context}\n\nProject structure:\n{file_tree}\n\n"

            # Add key files. Only the first 1000 characters are shown, so read
            # just enough bytes for them (UTF-8 is at most 4 per character)
            # instead of a file that may be tens of megabytes.
            for file_path in code_files[:5]:  # Limit to 5 files
                with open(file_path, "rb") as fh:
                    content = fh.read(4000).decode("utf-8", errors="ignore")
                prompt += f"\nFile: {file_path.relative_to(extract_dir)}\n```\n{content[:1000]}...\n```\n"

            return ProcessedFile(
                type="archive",
                prompt=prompt,
                metadata={
                    "file_count": sum(1 for _ in extract_dir.rglob("*")),
                    "code_files": len(code_files),
                },
            )

        finally:
            # Cleanup
            shutil.rmtree(extract_dir, ignore_errors=True)

    async def _process_code_file(self, file_path: Path, context: str) -> ProcessedFile:
        """Process single code file.

        Read off the event loop for the same reason as ``_process_archive``: an
        upload may be as large as MAX_FILE_UPLOAD_SIZE_MB.
        """
        return await asyncio.to_thread(self._process_code_file_sync, file_path, context)

    def _process_code_file_sync(self, file_path: Path, context: str) -> ProcessedFile:
        """Process single code file (synchronous worker)."""
        content = self._read_inline(file_path)

        # Detect language
        language = self._detect_language(file_path.suffix)

        # Create prompt
        prompt = f"{context}\n\nFile: {file_path.name}\nLanguage: {language}\n\n```{language.lower()}\n{content}\n```"

        return ProcessedFile(
            type="code",
            prompt=prompt,
            metadata={
                "language": language,
                "lines": len(content.splitlines()),
                "size": file_path.stat().st_size,
            },
        )

    async def _process_text_file(self, file_path: Path, context: str) -> ProcessedFile:
        """Process text file (off the event loop, as ``_process_code_file``)."""
        return await asyncio.to_thread(self._process_text_file_sync, file_path, context)

    def _process_text_file_sync(self, file_path: Path, context: str) -> ProcessedFile:
        """Process text file (synchronous worker)."""
        content = self._read_inline(file_path)

        # Create prompt
        prompt = f"{context}\n\nFile: {file_path.name}\n\n{content}"

        return ProcessedFile(
            type="text",
            prompt=prompt,
            metadata={
                "lines": len(content.splitlines()),
                "size": file_path.stat().st_size,
            },
        )

    @staticmethod
    def _read_inline(file_path: Path) -> str:
        """Read the part of an upload that goes into the prompt.

        Only ``MAX_INLINE_CONTENT`` characters are kept, so only that many (and
        one more, to tell whether anything was cut) are read: an upload may be
        as large as MAX_FILE_UPLOAD_SIZE_MB.
        """
        encoding = FileHandler._text_encoding(file_path) or "utf-8"
        with open(file_path, encoding=encoding, errors="replace") as fh:
            content = fh.read(MAX_INLINE_CONTENT + 1)
        if len(content) > MAX_INLINE_CONTENT:
            content = content[:MAX_INLINE_CONTENT] + "\n...[truncated]"
        return content

    def _build_file_tree(
        self, directory: Path, prefix: str = "", depth: int = 0
    ) -> str:
        """Build visual file tree"""
        # An archive entry can nest far deeper than Python's recursion limit
        # while staying within MAX_ARCHIVE_FILES; cut the tree off instead.
        if depth >= MAX_FILE_TREE_DEPTH:
            return f"{prefix}└── ... (deeper levels omitted)"
        items = sorted(directory.iterdir(), key=lambda x: (x.is_file(), x.name))
        tree_lines = []

        for i, item in enumerate(items):
            is_last = i == len(items) - 1
            current_prefix = "└── " if is_last else "├── "

            if item.is_dir():
                tree_lines.append(f"{prefix}{current_prefix}{item.name}/")
                # Recursive call with updated prefix
                sub_prefix = prefix + ("    " if is_last else "│   ")
                tree_lines.append(self._build_file_tree(item, sub_prefix, depth + 1))
            else:
                size = item.stat().st_size
                tree_lines.append(
                    f"{prefix}{current_prefix}{item.name} ({self._format_size(size)})"
                )

        return "\n".join(filter(None, tree_lines))

    def _format_size(self, size: int) -> str:
        """Format file size for display"""
        return format_file_size(size)

    def _find_code_files(self, directory: Path) -> List[Path]:
        """Find all code files in directory"""
        code_files = []

        for file_path in directory.rglob("*"):
            if file_path.is_file() and file_path.suffix.lower() in self.code_extensions:
                # Skip common non-code directories
                if any(
                    part in file_path.parts
                    for part in ["node_modules", "__pycache__", ".git", "dist", "build"]
                ):
                    continue
                code_files.append(file_path)

        # Sort by importance (main files first, then by name)
        def sort_key(path: Path) -> tuple:
            name = path.name.lower()
            # Prioritize main/index files
            if name in [
                "main.py",
                "index.js",
                "app.py",
                "server.py",
                "main.go",
                "main.rs",
            ]:
                return (0, name)
            elif name.startswith("index."):
                return (1, name)
            elif name.startswith("main."):
                return (2, name)
            else:
                return (3, name)

        code_files.sort(key=sort_key)
        return code_files

    def _detect_language(self, extension: str) -> str:
        """Detect programming language from extension"""
        return self.language_map.get(extension.lower(), "text")

    async def analyze_codebase(self, directory: Path) -> CodebaseAnalysis:
        """Analyze entire codebase.

        The scan is a full ``rglob`` + ``read_text`` walk of the tree, so it
        runs in a worker thread for the same reason ``_process_archive`` does:
        on the event loop it freezes the typing heartbeat and every other
        chat the bot is serving.
        """
        return await asyncio.to_thread(self._analyze_codebase_sync, directory)

    def _analyze_codebase_sync(self, directory: Path) -> CodebaseAnalysis:
        """Blocking body of :meth:`analyze_codebase` (worker thread)."""
        analysis = CodebaseAnalysis(
            languages={},
            frameworks=[],
            entry_points=[],
            todo_count=0,
            test_coverage=False,
            file_stats={},
        )

        # Language detection
        language_stats = defaultdict(int)
        file_extensions = defaultdict(int)

        for file_path in directory.rglob("*"):
            if file_path.is_file():
                ext = file_path.suffix.lower()
                file_extensions[ext] += 1

                language = self._detect_language(ext)
                if language and language != "text":
                    language_stats[language] += 1

        analysis.languages = dict(language_stats)
        analysis.file_stats = dict(file_extensions)

        # Find entry points
        analysis.entry_points = self._find_entry_points(directory)

        # Detect frameworks
        analysis.frameworks = self._detect_frameworks(directory)

        # Find TODOs and FIXMEs
        analysis.todo_count = self._find_todos(directory)

        # Check for tests
        test_files = self._find_test_files(directory)
        analysis.test_coverage = len(test_files) > 0

        return analysis

    def _find_entry_points(self, directory: Path) -> List[str]:
        """Find likely entry points in the codebase"""
        entry_points = []

        # Common entry point patterns
        patterns = [
            "main.py",
            "app.py",
            "server.py",
            "__main__.py",
            "index.js",
            "app.js",
            "server.js",
            "main.js",
            "main.go",
            "main.rs",
            "main.cpp",
            "main.c",
            "Main.java",
            "App.java",
            "index.php",
            "index.html",
        ]

        for pattern in patterns:
            for file_path in directory.rglob(pattern):
                if file_path.is_file():
                    entry_points.append(str(file_path.relative_to(directory)))

        return entry_points

    def _detect_frameworks(self, directory: Path) -> List[str]:
        """Detect frameworks and libraries used"""
        frameworks = []

        # Framework indicators
        indicators = {
            "package.json": ["React", "Vue", "Angular", "Express", "Next.js"],
            "requirements.txt": ["Django", "Flask", "FastAPI", "PyTorch", "TensorFlow"],
            "Cargo.toml": ["Tokio", "Actix", "Rocket"],
            "go.mod": ["Gin", "Echo", "Fiber"],
            "pom.xml": ["Spring", "Maven"],
            "build.gradle": ["Spring", "Gradle"],
            "composer.json": ["Laravel", "Symfony"],
            "Gemfile": ["Rails", "Sinatra"],
        }

        for indicator_file, possible_frameworks in indicators.items():
            file_path = directory / indicator_file
            if file_path.exists():
                content = file_path.read_text(encoding="utf-8", errors="ignore").lower()
                for framework in possible_frameworks:
                    if framework.lower() in content:
                        frameworks.append(framework)

        # Check for specific framework files
        if (directory / "manage.py").exists():
            frameworks.append("Django")
        if (directory / "artisan").exists():
            frameworks.append("Laravel")
        if (directory / "next.config.js").exists():
            frameworks.append("Next.js")

        return list(set(frameworks))  # Remove duplicates

    def _find_todos(self, directory: Path) -> int:
        """Count explicit TODO:/FIXME: markers in the analyzed source files."""
        todo_count = 0

        for file_path in self._find_code_files(directory):
            try:
                content = file_path.read_text(encoding="utf-8", errors="ignore")
                todo_count += len(re.findall(r"\b(?:TODO|FIXME)\b\s*:", content, re.I))
            except OSError:
                continue

        return todo_count

    def _find_test_files(self, directory: Path) -> List[Path]:
        """Find test files in the codebase"""
        test_files = []

        # Common test patterns
        test_patterns = [
            "test_*.py",
            "*_test.py",
            "*_test.go",
            "*.test.js",
            "*.spec.js",
            "*.test.ts",
            "*.spec.ts",
        ]

        for pattern in test_patterns:
            test_files.extend(directory.rglob(pattern))

        # Check test directories
        for test_dir_name in ["test", "tests", "__tests__", "spec"]:
            test_dir = directory / test_dir_name
            if test_dir.exists() and test_dir.is_dir():
                test_files.extend(test_dir.rglob("*"))

        return [f for f in test_files if f.is_file()]
