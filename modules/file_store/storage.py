"""文件模块存储层：SHA256 内容寻址去重 + 引用计数 + 工作区路径沙盒。"""

from __future__ import annotations

import hashlib
import io
import logging
import mimetypes
import sqlite3
import threading
import time
import textwrap
from pathlib import Path
from typing import Any

from common.path_utils import (
    normalize_rel_path,
    read_bytes,
    safe_resolve_path,
    write_text_utf8,
)

LOGGER = logging.getLogger("file_store.storage")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS file_blobs (
    handle TEXT PRIMARY KEY,
    sha256 TEXT UNIQUE NOT NULL,
    category TEXT NOT NULL,
    original_name TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    blob_rel_path TEXT NOT NULL,
    ref_count INTEGER NOT NULL DEFAULT 1,
    created_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_files (
    rel_path TEXT PRIMARY KEY,
    handle TEXT NOT NULL REFERENCES file_blobs(handle) ON DELETE CASCADE,
    category TEXT NOT NULL,
    updated_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workspace_handle ON workspace_files(handle);
"""

CATEGORIES = ("image", "audio", "video", "document")
TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".csv",
    ".log",
    ".py",
    ".js",
    ".ts",
    ".html",
    ".css",
    ".xml",
    ".sql",
    ".sh",
    ".bat",
    ".ps1",
}


class FileStoreError(ValueError):
    """文件模块入参或状态错误。"""


def open_database(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


def _detect_mime(name: str, category: str) -> str:
    guessed, _ = mimetypes.guess_type(name)
    if guessed:
        return guessed
    return {
        "image": "image/png",
        "audio": "audio/mpeg",
        "video": "video/mp4",
        "document": "application/octet-stream",
    }[category]


def _is_text(category: str, mime: str, name: str) -> bool:
    if mime.startswith("text/"):
        return True
    if mime in ("application/json", "application/xml", "application/javascript", "application/x-yaml"):
        return True
    return category == "document" and Path(name).suffix.lower() in TEXT_EXTENSIONS


class FileStore:
    def __init__(self, root_dir: Path) -> None:
        self.root = Path(root_dir)
        self.blobs_dir = self.root / "blobs"
        self.workspace_dir = self.root / "workspace"
        self.db_path = self.root / "files.db"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as connection:
            connection.executescript(SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        return open_database(self.db_path)

    # ------------------------------------------------------------------
    # 内部：blob 引用
    # ------------------------------------------------------------------

    @staticmethod
    def _handle_for(sha256: str) -> str:
        return f"sha256:{sha256}"

    def _blob_rel_path(self, sha256: str) -> str:
        return f"blobs/{sha256[:2]}/{sha256}"

    def _bump_ref(self, connection: sqlite3.Connection, handle: str, delta: int) -> None:
        row = connection.execute("SELECT ref_count, blob_rel_path FROM file_blobs WHERE handle = ?", (handle,)).fetchone()
        if row is None:
            raise FileStoreError(f"文件句柄不存在: {handle}")
        new_count = int(row["ref_count"]) + delta
        if new_count > 0:
            connection.execute("UPDATE file_blobs SET ref_count = ? WHERE handle = ?", (new_count, handle))
            return
        connection.execute("DELETE FROM file_blobs WHERE handle = ?", (handle,))
        blob_path = self.root / row["blob_rel_path"]
        try:
            blob_path.unlink(missing_ok=True)
        except OSError as exc:
            LOGGER.warning("引用归零但物理文件删除失败: %s (%s)", blob_path, exc)

    def _ensure_blob(
        self,
        connection: sqlite3.Connection,
        data: bytes,
        category: str,
        name: str,
        *,
        reference_delta: int = 1,
    ) -> str:
        sha256 = hashlib.sha256(data).hexdigest()
        handle = self._handle_for(sha256)
        row = connection.execute("SELECT handle FROM file_blobs WHERE handle = ?", (handle,)).fetchone()
        if row is not None:
            self._bump_ref(connection, handle, reference_delta)
            return handle
        rel_path = self._blob_rel_path(sha256)
        blob_path = self.root / rel_path
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        if not blob_path.exists():
            blob_path.write_bytes(data)
        elif blob_path.stat().st_size != len(data):
            raise FileStoreError(f"内容哈希与磁盘文件大小不一致: {handle}")
        connection.execute(
            "INSERT INTO file_blobs(handle, sha256, category, original_name, mime_type, size_bytes, blob_rel_path, ref_count, created_ts) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                handle,
                sha256,
                category,
                name,
                _detect_mime(name, category),
                len(data),
                rel_path,
                max(0, reference_delta),
                time.time(),
            ),
        )
        return handle

    @staticmethod
    def _decode_content(value: Any) -> bytes:
        import base64
        import binascii

        if not isinstance(value, str) or value == "":
            raise FileStoreError("content 必须是非空 base64 字符串")
        try:
            return base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise FileStoreError("content 不是合法的 base64") from exc

    @staticmethod
    def _check_category(category: str) -> str:
        if category not in CATEGORIES:
            raise FileStoreError(f"type 必须是 {CATEGORIES} 之一: {category!r}")
        return category

    # ------------------------------------------------------------------
    # 对外动作
    # ------------------------------------------------------------------

    def store(self, content: str, category: str, name: str) -> dict[str, Any]:
        self._check_category(category)
        if not isinstance(name, str) or name == "":
            raise FileStoreError("name 不能为空")
        data = self._decode_content(content)
        with self._lock, self._connect() as connection:
            handle = self._ensure_blob(connection, data, category, name)
            connection.commit()
        return {"handle": handle}

    def fetch_bytes(self, data: bytes, category: str, name: str) -> str:
        """把已经下载好的字节入库（供 file.fetch 复用）。"""

        self._check_category(category)
        with self._lock, self._connect() as connection:
            handle = self._ensure_blob(connection, data, category, name)
            connection.commit()
        return handle

    def info(self, handle: str) -> dict[str, Any]:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM file_blobs WHERE handle = ?", (handle,)
            ).fetchone()
            if row is None:
                raise FileStoreError(f"文件句柄不存在: {handle}")
            workspace = connection.execute(
                "SELECT rel_path FROM workspace_files WHERE handle = ? ORDER BY updated_ts DESC LIMIT 1",
                (handle,),
            ).fetchone()
        local_path = (self.root / row["blob_rel_path"]).resolve()
        return {
            "handle": row["handle"],
            "sha256": row["sha256"],
            "type": row["category"],
            "category": row["category"],
            "name": row["original_name"],
            "mime": row["mime_type"],
            "size": row["size_bytes"],
            "size_bytes": row["size_bytes"],
            "ref_count": row["ref_count"],
            "local_path": str(local_path),
            "workspace_path": workspace["rel_path"] if workspace is not None else None,
            "created_ts": row["created_ts"],
        }

    def read(self, handle: str, offset: int | None = None, length: int | None = None) -> dict[str, Any]:
        if offset is not None and offset < 0:
            raise FileStoreError("offset 必须 >= 0")
        if length is not None and length <= 0:
            raise FileStoreError("length 必须 > 0")
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT * FROM file_blobs WHERE handle = ?", (handle,)).fetchone()
        if row is None:
            raise FileStoreError(f"文件句柄不存在: {handle}")
        blob_path = self.root / row["blob_rel_path"]
        data = read_bytes(blob_path)
        is_text = _is_text(row["category"], row["mime_type"], row["original_name"])
        if is_text:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise FileStoreError(f"文本文件不是合法 UTF-8: {handle}") from exc
            start = int(offset or 0)
            if length is None:
                chunk = text[start:]
            else:
                chunk = text[start : start + int(length)]
            return {
                "content": chunk,
                "type": "text",
                "name": row["original_name"],
                "size": row["size_bytes"],
                "category": row["category"],
            }

        import base64

        start = int(offset or 0)
        end = None if length is None else start + int(length)
        chunk = data[start:end]
        return {
            "content": base64.b64encode(chunk).decode("ascii"),
            "type": "base64",
            "name": row["original_name"],
            "size": row["size_bytes"],
            "category": row["category"],
        }

    def _replace_content(
        self,
        connection: sqlite3.Connection,
        old_handle: str,
        data: bytes,
        category: str,
        name: str,
    ) -> str:
        """把旧句柄承载的全部引用迁移到新内容，返回新句柄。

        工作区行本身就是引用；若旧句柄不在工作区，则调用方持有的那次引用发生迁移。
        """

        new_handle = self._ensure_blob(connection, data, category, name, reference_delta=0)
        rows = connection.execute("SELECT rel_path FROM workspace_files WHERE handle = ?", (old_handle,)).fetchall()
        if not rows:
            self._bump_ref(connection, new_handle, 1)
            self._bump_ref(connection, old_handle, -1)
            return new_handle
        for row in rows:
            connection.execute(
                "UPDATE workspace_files SET handle = ?, updated_ts = ? WHERE rel_path = ?",
                (new_handle, time.time(), row["rel_path"]),
            )
            self._bump_ref(connection, new_handle, 1)
            self._bump_ref(connection, old_handle, -1)
        return new_handle

    @staticmethod
    def _render_pdf(text: str) -> bytes:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.pdfgen import canvas

        font_name = "STSong-Light"
        try:
            pdfmetrics.getFont(font_name)
        except Exception:  # noqa: BLE001 - first use needs registration
            pdfmetrics.registerFont(UnicodeCIDFont(font_name))
        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer, pagesize=A4)
        pdf.setFont(font_name, 11)
        y = A4[1] - 55
        for raw_line in (text.splitlines() or [""]):
            wrapped = textwrap.wrap(
                raw_line,
                width=44,
                replace_whitespace=False,
                drop_whitespace=False,
            ) or [""]
            for line in wrapped:
                if y < 55:
                    pdf.showPage()
                    pdf.setFont(font_name, 11)
                    y = A4[1] - 55
                pdf.drawString(50, y, line)
                y -= 16
        pdf.save()
        return buffer.getvalue()

    @staticmethod
    def _render_docx(text: str) -> bytes:
        from docx import Document

        document = Document()
        for raw_line in (text.splitlines() or [""]):
            document.add_paragraph(raw_line)
        buffer = io.BytesIO()
        document.save(buffer)
        return buffer.getvalue()

    @staticmethod
    def _render_docx_pdf(source: bytes) -> bytes:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT, TA_RIGHT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import cm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
        from xml.sax.saxutils import escape

        font_name = "STSong-Light"
        try:
            pdfmetrics.getFont(font_name)
        except Exception:  # noqa: BLE001 - first use needs registration
            pdfmetrics.registerFont(UnicodeCIDFont(font_name))

        document = Document(io.BytesIO(source))
        flow: list[Any] = []
        for paragraph in document.paragraphs:
            text = paragraph.text
            if not text.strip():
                flow.append(Spacer(1, 10))
                continue
            alignment = TA_LEFT
            if paragraph.alignment == WD_ALIGN_PARAGRAPH.CENTER:
                alignment = TA_CENTER
            elif paragraph.alignment == WD_ALIGN_PARAGRAPH.RIGHT:
                alignment = TA_RIGHT
            elif paragraph.alignment == WD_ALIGN_PARAGRAPH.JUSTIFY:
                alignment = TA_JUSTIFY
            sizes = [
                float(run.font.size.pt)
                for run in paragraph.runs
                if run.font.size is not None and run.font.size.pt > 0
            ]
            size = sizes[0] if sizes else 12.0
            indent = paragraph.paragraph_format.first_line_indent
            style = ParagraphStyle(
                f"docx-{id(paragraph)}",
                fontName=font_name,
                fontSize=size,
                leading=size * 1.65,
                alignment=alignment,
                firstLineIndent=float(indent.pt) if indent is not None else 0,
                spaceBefore=0,
                spaceAfter=0,
                textColor=colors.black,
                wordWrap="CJK",
            )
            safe_text = escape(text).replace("\n", "<br/>")
            if any(bool(run.bold) for run in paragraph.runs):
                safe_text = f"<b>{safe_text}</b>"
            flow.append(Paragraph(safe_text, style))

        buffer = io.BytesIO()
        pdf = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            leftMargin=2.4 * cm,
            rightMargin=2.4 * cm,
            topMargin=2.4 * cm,
            bottomMargin=2.4 * cm,
            title="文档转换",
        )
        pdf.build(flow or [Spacer(1, 1)])
        return buffer.getvalue()

    def _write_workspace_bytes(self, path: str, data: bytes) -> dict[str, Any]:
        normalized = normalize_rel_path(path)
        if normalized.startswith("blobs/"):
            raise FileStoreError("工作区路径不允许占用系统 blobs 目录")
        name = normalized.rsplit("/", 1)[-1]
        with self._lock, self._connect() as connection:
            old_row = connection.execute(
                "SELECT handle FROM workspace_files WHERE rel_path = ?", (normalized,)
            ).fetchone()
            new_handle = self._ensure_blob(connection, data, "document", name)
            connection.execute(
                "INSERT INTO workspace_files(rel_path, handle, category, updated_ts) VALUES (?,?,?,?) "
                "ON CONFLICT(rel_path) DO UPDATE SET handle = excluded.handle, category = excluded.category, "
                "updated_ts = excluded.updated_ts",
                (normalized, new_handle, "document", time.time()),
            )
            if old_row is not None:
                if old_row["handle"] == new_handle:
                    self._bump_ref(connection, new_handle, -1)
                else:
                    self._bump_ref(connection, old_row["handle"], -1)
            connection.commit()
        target = safe_resolve_path(self.workspace_dir, normalized)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {"handle": new_handle, "path": normalized}

    def convert(self, handle: str, path: str | None = None, format: str = "pdf") -> dict[str, Any]:
        target_format = str(format or "pdf").strip().lower()
        if target_format != "pdf":
            raise FileStoreError("file.convert 当前只支持转换为 pdf")
        info = self.info(handle)
        if not str(info.get("name", "")).lower().endswith(".docx"):
            raise FileStoreError("file.convert 当前只支持把 .docx 转换为 .pdf")
        source = read_bytes(info["local_path"])
        data = self._render_docx_pdf(source)
        if not path:
            path = Path(str(info.get("workspace_path") or info.get("name") or "document.docx")).with_suffix(".pdf")
        return self._write_workspace_bytes(str(path), data)

    def format_docx(
        self,
        handle: str,
        path: str | None = None,
        *,
        title_center: bool = True,
        first_line_indent_chars: float = 2,
        title_font_size: float = 16,
        body_font_size: float = 12,
        line_spacing: float = 1.5,
    ) -> dict[str, Any]:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml.ns import qn
        from docx.shared import Pt

        info = self.info(handle)
        if not str(info.get("name", "")).lower().endswith(".docx"):
            raise FileStoreError("file.format_docx 当前只支持 .docx 文档")
        source = Document(io.BytesIO(read_bytes(info["local_path"])))
        paragraphs = [paragraph for paragraph in source.paragraphs if paragraph.text.strip()]
        if not paragraphs:
            raise FileStoreError("文档没有可格式化的段落")

        document = Document()
        if source.sections:
            src_section = source.sections[0]
            section = document.sections[0]
            for attr in ("page_width", "page_height", "top_margin", "bottom_margin", "left_margin", "right_margin"):
                value = getattr(src_section, attr, None)
                if value is not None:
                    setattr(section, attr, value)

        for index, paragraph in enumerate(paragraphs):
            target = document.add_paragraph()
            run = target.add_run(paragraph.text)
            run.font.name = "宋体"
            run._element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "宋体")
            is_title = index == 0
            if is_title:
                run.bold = True
                run.font.size = Pt(title_font_size)
                target.alignment = (
                    WD_ALIGN_PARAGRAPH.CENTER if title_center else paragraph.alignment
                )
                target.paragraph_format.first_line_indent = Pt(0)
            else:
                run.bold = False
                run.font.size = Pt(body_font_size)
                target.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
                target.paragraph_format.first_line_indent = Pt(body_font_size * max(0, first_line_indent_chars))
            target.paragraph_format.line_spacing = line_spacing
            target.paragraph_format.space_after = Pt(0)

        buffer = io.BytesIO()
        document.save(buffer)
        if not path:
            path = str(info.get("workspace_path") or info.get("name") or "document.docx")
        return self._write_workspace_bytes(path, buffer.getvalue())

    def write(
        self,
        content: str,
        path: str | None = None,
        handle: str | None = None,
        format: str = "text",
    ) -> dict[str, Any]:
        if not isinstance(content, str):
            raise FileStoreError("content 必须是字符串")
        if not path and not handle:
            raise FileStoreError("path 与 handle 至少提供一个")
        fmt = str(format or "text").strip().lower()
        if fmt not in ("text", "pdf", "docx"):
            raise FileStoreError("format 必须是 text、pdf 或 docx")
        if fmt != "text" and handle:
            raise FileStoreError("pdf/docx 格式不支持覆盖已有句柄")
        data = content.encode("utf-8") if fmt == "text" else (
            self._render_pdf(content) if fmt == "pdf" else self._render_docx(content)
        )
        effective_path = path
        with self._lock, self._connect() as connection:
            if handle:
                old = connection.execute("SELECT * FROM file_blobs WHERE handle = ?", (handle,)).fetchone()
                if old is None:
                    raise FileStoreError(f"文件句柄不存在: {handle}")
                new_handle = self._replace_content(
                    connection, handle, data, old["category"], old["original_name"]
                )
            else:
                normalized = normalize_rel_path(path or "")
                if normalized.startswith("blobs/"):
                    raise FileStoreError("工作区路径不允许占用系统 blobs 目录")
                if fmt != "text" and not normalized.lower().endswith(f".{fmt}"):
                    normalized = f"{normalized}.{fmt}"
                old_row = connection.execute(
                    "SELECT handle FROM workspace_files WHERE rel_path = ?", (normalized,)
                ).fetchone()
                name = normalized.rsplit("/", 1)[-1]
                category = "document"
                new_handle = self._ensure_blob(connection, data, category, name)
                connection.execute(
                    "INSERT INTO workspace_files(rel_path, handle, category, updated_ts) VALUES (?,?,?,?) "
                    "ON CONFLICT(rel_path) DO UPDATE SET handle = excluded.handle, category = excluded.category, updated_ts = excluded.updated_ts",
                    (normalized, new_handle, category, time.time()),
                )
                if old_row is not None:
                    if old_row["handle"] == new_handle:
                        self._bump_ref(connection, new_handle, -1)
                    else:
                        self._bump_ref(connection, old_row["handle"], -1)
                connection.commit()
        effective_path = normalized if not handle else effective_path
        if effective_path:
            target = safe_resolve_path(self.workspace_dir, effective_path)
            if fmt == "text":
                write_text_utf8(target, content)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        return {"handle": new_handle}

    def edit(self, handle: str, old_text: str, new_text: str) -> dict[str, Any]:
        if not isinstance(old_text, str) or old_text == "":
            raise FileStoreError("old_text 不能为空")
        if not isinstance(new_text, str):
            raise FileStoreError("new_text 必须是字符串")
        info = self.info(handle)
        if not _is_text(info["category"], info["mime"], info["name"]):
            raise FileStoreError(f"只能编辑文本文件: {handle}")
        # 直接按 blob 相对路径读取，避免路径字符串转换歧义。
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT blob_rel_path FROM file_blobs WHERE handle = ?", (handle,)).fetchone()
        assert row is not None
        text = read_bytes(self.root / row["blob_rel_path"]).decode("utf-8")
        occurrences = text.count(old_text)
        if occurrences != 1:
            raise FileStoreError(f"old_text 必须精确出现一次，实际出现 {occurrences} 次")
        updated = text.replace(old_text, new_text, 1)
        with self._lock, self._connect() as connection:
            new_handle = self._replace_content(
                connection, handle, updated.encode("utf-8"), info["category"], info["name"]
            )
            connection.commit()
            workspace = connection.execute(
                "SELECT rel_path FROM workspace_files WHERE handle = ?", (new_handle,)
            ).fetchone()
        if workspace is not None:
            safe_resolve_path(self.workspace_dir, workspace["rel_path"]).write_text(updated, encoding="utf-8")
        return {"status": "ok", "handle": new_handle}

    def list_dir(self, path: str | None = None) -> dict[str, Any]:
        raw_path = "" if path is None else str(path).strip()
        if raw_path in ("", ".", "/", "\\"):
            rel_dir = ""
            self.workspace_dir.resolve()
        else:
            rel_dir = normalize_rel_path(raw_path)
            safe_resolve_path(self.workspace_dir, rel_dir)
        prefix = f"{rel_dir}/" if rel_dir else ""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT w.rel_path, w.handle, w.category, w.updated_ts, b.size_bytes, b.original_name "
                "FROM workspace_files w JOIN file_blobs b ON b.handle = w.handle "
                "WHERE w.rel_path LIKE ? ORDER BY w.rel_path",
                (f"{prefix}%",),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            remainder = row["rel_path"][len(prefix) :]
            if "/" in remainder:
                continue
            items.append(
                {
                    "handle": row["handle"],
                    "name": remainder,
                    "type": row["category"],
                    "size": row["size_bytes"],
                    "updated_ts": row["updated_ts"],
                }
            )
        return {"files": items}

    def delete(self, handle: str) -> dict[str, Any]:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT handle FROM file_blobs WHERE handle = ?", (handle,)).fetchone()
            if row is None:
                raise FileStoreError(f"文件句柄不存在: {handle}")
            self._bump_ref(connection, handle, -1)
            connection.commit()
        return {"status": "ok"}


__all__ = [
    "CATEGORIES",
    "FileStore",
    "FileStoreError",
    "open_database",
]
