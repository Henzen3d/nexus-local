from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Optional

import docx
import pandas as pd
import pdfplumber
import pypdf
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph

from backend.logging_config import get_logger

logger = get_logger(__name__)

_PDF_VISION_PAGES = 8
EXTRACTOR_VERSION = "2.0.0"
_CSV_PREVIEW_ROW_LIMIT = 100
_CSV_BATCH_ROWS = 40


class ExtractionError(Exception):
    pass


@dataclass
class ExtractedUnit:
    unit_index: int
    locator: str
    unit_type: str
    content: str


@dataclass
class StructuredExtractionResult:
    text: str
    preview_text: str
    units: list[ExtractedUnit] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)
    extractor_version: str = EXTRACTOR_VERSION


def _pdf_pages_native_text(filepath: str) -> tuple[int, list[str]]:
    """Extrai texto nativo página a página (pypdf com fallback por página para pdfplumber)."""
    page_texts: list[str] = []
    total_pages = 0
    try:
        with open(filepath, "rb") as f:
            reader = pypdf.PdfReader(f)
            total_pages = len(reader.pages)
            for page in reader.pages:
                page_texts.append((page.extract_text() or "").strip())
    except Exception as e:
        logger.error("pypdf extraction failed:", exc_info=e)

    if total_pages == 0 or any(not t for t in page_texts):
        try:
            with pdfplumber.open(filepath) as pdf:
                if total_pages == 0:
                    total_pages = len(pdf.pages)
                    page_texts = [""] * total_pages
                for idx, page in enumerate(pdf.pages):
                    if idx < len(page_texts) and not page_texts[idx]:
                        page_texts[idx] = (page.extract_text() or "").strip()
        except Exception as e:
            logger.error("pdfplumber extraction failed:", exc_info=e)

    return total_pages, page_texts


def _pdf_native_text(filepath: str) -> str:
    _total, pages = _pdf_pages_native_text(filepath)
    return "\n".join(p for p in pages if p)


def _render_pdf_page(filepath: str, page_index: int) -> bytes:
    import fitz  # PyMuPDF — render only, no Tesseract

    doc = fitz.open(filepath)
    try:
        matrix = fitz.Matrix(1.5, 1.5)
        pix = doc[page_index].get_pixmap(matrix=matrix, alpha=False)
        return pix.tobytes("png")
    finally:
        doc.close()


def _render_pdf_pages(filepath: str, max_pages: int = _PDF_VISION_PAGES) -> list[bytes]:
    import fitz  # PyMuPDF — render only, no Tesseract

    doc = fitz.open(filepath)
    try:
        n = min(max_pages, doc.page_count)
        matrix = fitz.Matrix(1.5, 1.5)
        pages: list[bytes] = []
        for i in range(n):
            pix = doc[i].get_pixmap(matrix=matrix, alpha=False)
            pages.append(pix.tobytes("png"))
        return pages
    finally:
        doc.close()


async def _vision_relay_enabled() -> bool:
    from backend.vision_relay.relay import get_db, get_vision_relay_config

    db = await get_db()
    try:
        config = await get_vision_relay_config(db)
        return bool(config and config.get("enabled"))
    finally:
        await db.close()


async def _cached_pdf_text(file_hash: str) -> str | None:
    if not file_hash:
        return None
    from backend.vision_relay.relay import (
        get_cached_description,
        get_db,
        get_vision_relay_config,
    )

    db = await get_db()
    try:
        config = await get_vision_relay_config(db)
        if not config or not config.get("cache_descriptions"):
            return None
        return await get_cached_description(file_hash, config.get("relay_model_id", ""), db)
    finally:
        await db.close()


async def _save_pdf_text_cache(file_hash: str, text: str, relay_model: str = "") -> None:
    if not file_hash or not text:
        return
    from backend.vision_relay.relay import (
        get_db,
        get_vision_relay_config,
        save_description_cache,
    )

    db = await get_db()
    try:
        config = await get_vision_relay_config(db)
        if not config or not config.get("cache_descriptions"):
            return
        await save_description_cache(file_hash, text, relay_model, db)
    finally:
        await db.close()


async def _describe_page_image(image_bytes: bytes, file_hash: str, user_id: str) -> dict:
    from backend.vision_relay.relay import describe_image_via_relay

    return await describe_image_via_relay(
        None,
        "image/png",
        file_hash,
        user_id,
        image_bytes=image_bytes,
    )


async def transcribe_scanned_pdf(
    filepath: str,
    file_hash: str | None = None,
    user_id: str | None = None,
) -> str:
    cached = await _cached_pdf_text(file_hash or "")
    if cached:
        return cached

    if not await _vision_relay_enabled():
        raise ExtractionError(
            "PDF sem texto extraível — provavelmente escaneado. "
            "Vision Relay desativado; não foi possível transcrever as páginas."
        )

    try:
        pages = _render_pdf_pages(filepath, max_pages=_PDF_VISION_PAGES)
    except Exception as e:
        logger.error("PyMuPDF render failed:", exc_info=e)
        raise ExtractionError(
            "PDF sem texto extraível — provavelmente escaneado. "
            "Não foi possível renderizar as páginas para transcrição."
        ) from e

    if not pages:
        raise ExtractionError(
            "PDF sem texto extraível — provavelmente escaneado. OCR necessário."
        )

    from backend.vision_relay.relay import RelayError

    parts: list[str] = []
    last_model = ""
    try:
        for i, png in enumerate(pages):
            page_hash = f"{file_hash}:p{i}" if file_hash else f"pdfpage-{i}"
            res = await _describe_page_image(png, page_hash, user_id or "")
            desc = (res.get("description") or "").strip()
            if desc:
                parts.append(f"[Página {i + 1}]\n{desc}")
            last_model = res.get("relay_model") or last_model
    except RelayError as e:
        raise ExtractionError(
            f"PDF sem texto extraível — provavelmente escaneado. Vision Relay falhou: {e}"
        ) from e

    if not parts:
        raise ExtractionError(
            "PDF sem texto extraível — provavelmente escaneado. OCR necessário."
        )

    text = "\n\n".join(parts)
    await _save_pdf_text_cache(file_hash or "", text, last_model)
    return text


async def extract_structured_from_pdf(
    filepath: str,
    file_hash: str | None = None,
    user_id: str | None = None,
) -> StructuredExtractionResult:
    """Extrai PDF página por página, decidindo por página quando usar Vision Relay em PDFs mistos."""
    total_pages, native_pages = _pdf_pages_native_text(filepath)
    if total_pages == 0 or not any(native_pages):
        scanned_text = await transcribe_scanned_pdf(filepath, file_hash=file_hash, user_id=user_id)
        unit = ExtractedUnit(0, "Páginas 1+", "pdf_ocr_page", scanned_text)
        return StructuredExtractionResult(
            text=scanned_text,
            preview_text=scanned_text,
            units=[unit],
            coverage={"status": "complete", "summary": "Transcrição via Vision Relay"},
        )

    missing_indices = [i for i, txt in enumerate(native_pages) if not txt]
    relay_enabled = await _vision_relay_enabled() if missing_indices else False

    units: list[ExtractedUnit] = []
    read_pages: list[int] = []
    ocr_pages: list[int] = []
    omitted_pages: list[int] = []
    ocr_used = 0
    last_model = ""

    for i in range(total_pages):
        page_num = i + 1
        native_txt = native_pages[i] if i < len(native_pages) else ""
        if native_txt:
            units.append(
                ExtractedUnit(
                    unit_index=len(units),
                    locator=f"Página {page_num}",
                    unit_type="pdf_page",
                    content=native_txt,
                )
            )
            read_pages.append(page_num)
            continue

        if relay_enabled and ocr_used < _PDF_VISION_PAGES:
            page_hash = f"{file_hash}:p{i}" if file_hash else f"pdfpage-{i}"
            cached_page = await _cached_pdf_text(page_hash)
            desc = (cached_page or "").strip()
            if not desc:
                try:
                    png = _render_pdf_page(filepath, i)
                    res = await _describe_page_image(png, page_hash, user_id or "")
                    desc = (res.get("description") or "").strip()
                    last_model = res.get("relay_model") or last_model
                    if desc:
                        await _save_pdf_text_cache(page_hash, desc, last_model)
                except Exception as e:
                    logger.warning("Vision Relay falhou na página %d de %s: %s", page_num, filepath, e)
                    desc = ""

            ocr_used += 1
            if desc:
                units.append(
                    ExtractedUnit(
                        unit_index=len(units),
                        locator=f"Página {page_num} (OCR/Vision)",
                        unit_type="pdf_ocr_page",
                        content=desc,
                    )
                )
                read_pages.append(page_num)
                ocr_pages.append(page_num)
                continue

        omitted_pages.append(page_num)

    if not units:
        if not relay_enabled:
            raise ExtractionError(
                "PDF sem texto extraível — provavelmente escaneado. "
                "Vision Relay desativado; não foi possível transcrever as páginas."
            )
        raise ExtractionError(
            "PDF sem texto extraível — provavelmente escaneado. OCR necessário."
        )

    formatted_parts = [f"[{u.locator}]\n{u.content}" for u in units]
    if omitted_pages:
        omitted_str = ", ".join(str(p) for p in omitted_pages)
        status = "partial"
        summary = f"{len(read_pages)} de {total_pages} página(s) lidas; página(s) sem leitura: {omitted_str}"
        formatted_parts.append(f"\n[Aviso de cobertura: {summary}]")
    else:
        status = "complete"
        summary = f"{len(read_pages)} de {total_pages} página(s) lidas"

    full_text = "\n\n".join(formatted_parts).strip()
    return StructuredExtractionResult(
        text=full_text,
        preview_text=full_text,
        units=units,
        coverage={
            "status": status,
            "total_pages": total_pages,
            "read_pages": read_pages,
            "ocr_pages": ocr_pages,
            "omitted_pages": omitted_pages,
            "summary": summary,
        },
    )


async def extract_text_from_pdf(
    filepath: str,
    file_hash: str | None = None,
    user_id: str | None = None,
) -> str:
    res = await extract_structured_from_pdf(filepath, file_hash=file_hash, user_id=user_id)
    return res.text


def _docx_table_to_markdown(table: Table) -> str:
    rows_md: list[list[str]] = []
    for row in table.rows:
        cells = [" ".join((c.text or "").split()).replace("|", "\\|") for c in row.cells]
        rows_md.append(cells)
    if not rows_md:
        return ""
    col_count = max(len(r) for r in rows_md)
    if col_count == 0:
        return ""
    normalized = [r + [""] * (col_count - len(r)) for r in rows_md]
    header = "| " + " | ".join(normalized[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(col_count)) + " |"
    body = ["| " + " | ".join(r) + " |" for r in normalized[1:]]
    return "\n".join([header, sep, *body])


async def extract_structured_from_docx(filepath: str) -> StructuredExtractionResult:
    """Extrai parágrafos e tabelas de DOCX na ordem original do documento."""
    try:
        doc = docx.Document(filepath)
        units: list[ExtractedUnit] = []
        blocks: list[str] = []
        current_section = ""
        para_idx = 0
        table_idx = 0
        para_buf: list[str] = []
        para_start = 1

        def flush_paras() -> None:
            nonlocal para_buf
            if para_buf:
                body = "\n".join(para_buf).strip()
                if body:
                    loc = current_section or f"Parágrafos {para_start}–{para_idx}"
                    units.append(ExtractedUnit(len(units), loc, "docx_section", body))
                para_buf = []

        for child in doc.element.body.iterchildren():
            if isinstance(child, CT_P):
                para = Paragraph(child, doc)
                txt = (para.text or "").strip()
                if not txt:
                    continue
                para_idx += 1
                style_name = (para.style.name or "") if para.style else ""
                if style_name.lower().startswith("heading"):
                    flush_paras()
                    current_section = txt
                    para_start = para_idx
                elif not para_buf:
                    para_start = para_idx
                para_buf.append(txt)
                blocks.append(txt)
            elif isinstance(child, CT_Tbl):
                flush_paras()
                table_idx += 1
                tbl_md = _docx_table_to_markdown(Table(child, doc))
                if tbl_md:
                    loc = f"{current_section} / Tabela {table_idx}" if current_section else f"Tabela {table_idx}"
                    units.append(ExtractedUnit(len(units), loc, "docx_table", tbl_md))
                    blocks.append(tbl_md)

        flush_paras()
        full_text = "\n\n".join(blocks).strip()
        summary = f"{para_idx} parágrafo(s) e {table_idx} tabela(s) lidos"
        return StructuredExtractionResult(
            text=full_text,
            preview_text=full_text,
            units=units,
            coverage={
                "status": "complete" if full_text else "none",
                "paragraph_count": para_idx,
                "table_count": table_idx,
                "summary": summary,
            },
        )
    except Exception as e:
        raise ExtractionError(f"Erro ao extrair texto do DOCX: {e}")


async def extract_text_from_docx(filepath: str) -> str:
    res = await extract_structured_from_docx(filepath)
    return res.text


async def extract_structured_from_csv(filepath: str) -> StructuredExtractionResult:
    """Indexa CSV completo em lotes com cabeçalhos repetidos e reserva corte de 100 linhas à prévia."""
    try:
        df = None
        last_err: Exception | None = None
        for enc in ("utf-8", "latin-1", "utf-16"):
            try:
                df = pd.read_csv(filepath, sep=None, engine="python", encoding=enc)
                break
            except Exception as e:
                last_err = e
        if df is None:
            raise last_err or ExtractionError("Falha ao ler CSV.")

        total_rows = len(df)
        units: list[ExtractedUnit] = []
        batch_texts: list[str] = []

        if total_rows == 0:
            header_only = df.to_markdown(index=False)
            units.append(ExtractedUnit(0, "Cabeçalho (0 linhas)", "csv_rows", header_only))
            return StructuredExtractionResult(
                text=header_only,
                preview_text=header_only,
                units=units,
                coverage={
                    "status": "complete",
                    "total_rows": 0,
                    "indexed_rows": 0,
                    "preview_rows": 0,
                    "summary": "CSV vazio (apenas cabeçalho)",
                },
            )

        for start in range(0, total_rows, _CSV_BATCH_ROWS):
            end = min(start + _CSV_BATCH_ROWS, total_rows)
            batch_df = df.iloc[start:end]
            md = batch_df.to_markdown(index=False)
            loc = f"Linhas {start + 1}–{end}"
            units.append(ExtractedUnit(len(units), loc, "csv_rows", md))
            batch_texts.append(f"[{loc}]\n{md}")

        if total_rows > _CSV_PREVIEW_ROW_LIMIT:
            preview_md = df.head(_CSV_PREVIEW_ROW_LIMIT).to_markdown(index=False)
            preview_md += f"\n\n*(Prévia limitada às primeiras {_CSV_PREVIEW_ROW_LIMIT} de {total_rows} linhas; todas as {total_rows} linhas foram indexadas para consulta)*"
        else:
            preview_md = df.to_markdown(index=False)

        full_text = "\n\n".join(batch_texts)
        return StructuredExtractionResult(
            text=full_text,
            preview_text=preview_md,
            units=units,
            coverage={
                "status": "complete",
                "total_rows": total_rows,
                "indexed_rows": total_rows,
                "preview_rows": min(_CSV_PREVIEW_ROW_LIMIT, total_rows),
                "summary": f"Todas as {total_rows} linha(s) indexadas em {len(units)} lote(s) (prévia exibe {min(_CSV_PREVIEW_ROW_LIMIT, total_rows)})",
            },
        )
    except Exception as e:
        raise ExtractionError(f"Erro ao ler CSV: {e}")


async def extract_text_from_csv(filepath: str) -> str:
    res = await extract_structured_from_csv(filepath)
    return res.preview_text


async def extract_text_from_text_file(filepath: str) -> str:
    for encoding in ("utf-8", "latin-1", "utf-16"):
        try:
            with open(filepath, "r", encoding=encoding) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    raise ExtractionError("Não foi possível decodificar o arquivo de texto (Múltiplas codificações falharam).")


async def extract_structured_from_text_file(filepath: str, is_markdown: bool = False) -> StructuredExtractionResult:
    raw = await extract_text_from_text_file(filepath)
    lines = raw.replace("\r\n", "\n").split("\n")
    total_lines = len(lines)
    units: list[ExtractedUnit] = []

    if is_markdown:
        current_heading = ""
        buf: list[str] = []
        start_line = 1
        for idx, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                if buf:
                    body = "\n".join(buf).strip()
                    if body:
                        loc = f"{current_heading} (linhas {start_line}–{idx - 1})" if current_heading else f"Linhas {start_line}–{idx - 1}"
                        units.append(ExtractedUnit(len(units), loc, "markdown_section", body))
                    buf = []
                current_heading = stripped.lstrip("#").strip()
                start_line = idx
            buf.append(line)
        if buf:
            body = "\n".join(buf).strip()
            if body:
                loc = f"{current_heading} (linhas {start_line}–{total_lines})" if current_heading else f"Linhas {start_line}–{total_lines}"
                units.append(ExtractedUnit(len(units), loc, "markdown_section", body))
    else:
        step = 60
        for start in range(0, total_lines, step):
            end = min(start + step, total_lines)
            body = "\n".join(lines[start:end]).strip()
            if body:
                units.append(ExtractedUnit(len(units), f"Linhas {start + 1}–{end}", "text_lines", body))

    return StructuredExtractionResult(
        text=raw,
        preview_text=raw,
        units=units,
        coverage={
            "status": "complete" if raw.strip() else "none",
            "total_lines": total_lines,
            "summary": f"{total_lines} linha(s) lidas em {len(units)} bloco(s)",
        },
    )


async def extract_structured(
    filepath: str,
    mime_type: str,
    file_hash: str | None = None,
    user_id: str | None = None,
) -> StructuredExtractionResult:
    _, ext = os.path.splitext(filepath.lower())
    mime = (mime_type or "").lower()

    if ext == ".pdf" or "pdf" in mime:
        return await extract_structured_from_pdf(filepath, file_hash=file_hash, user_id=user_id)
    if ext == ".docx" or "wordprocessingml" in mime or "document" in mime:
        return await extract_structured_from_docx(filepath)
    if ext == ".csv" or "csv" in mime:
        return await extract_structured_from_csv(filepath)
    if ext in (".txt", ".md", ".json", ".xml", ".yaml", ".yml") or "text" in mime:
        return await extract_structured_from_text_file(filepath, is_markdown=(ext == ".md" or "markdown" in mime))
    raise ExtractionError(f"Tipo de arquivo '{ext}' não suportado para extração de texto.")


async def extract_text(
    filepath: str,
    mime_type: str,
    file_hash: str | None = None,
    user_id: str | None = None,
) -> str:
    _, ext = os.path.splitext(filepath.lower())
    mime = (mime_type or "").lower()

    if ext == ".pdf" or "pdf" in mime:
        return await extract_text_from_pdf(filepath, file_hash=file_hash, user_id=user_id)
    elif ext == ".docx" or "document" in mime:
        return await extract_text_from_docx(filepath)
    elif ext == ".csv" or "csv" in mime:
        return await extract_text_from_csv(filepath)
    elif ext in (".txt", ".md") or "text" in mime:
        return await extract_text_from_text_file(filepath)
    else:
        raise ExtractionError(f"Tipo de arquivo '{ext}' não suportado para extração de texto.")
