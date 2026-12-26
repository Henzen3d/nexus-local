"""
Projects API — CRUD, files, memory, listing.
"""

from __future__ import annotations

import os
import json
import uuid
import shutil
import hashlib
from pathlib import Path
from typing import Optional
import mimetypes
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile, Query, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field

from backend.auth import get_current_user, _decode_claims, _current_role
from backend.attachments.signing import (
    PROJECT_FILE_URL_TTL_SECONDS,
    project_file_content_url,
    verify_project_file_signature,
)
from backend.database import get_db
from backend.projects.indexer import (
    schedule_file_index,
    index_project_file,
    repair_project_chat_index,
)
from backend.projects.memory_job import maybe_synthesize_project_memory, upsert_project_memory

from backend.logging_config import get_logger
logger = get_logger(__name__)

router = APIRouter(prefix="/api/projects", tags=["projects"])

_INLINE_SAFE_MIME = {
    "image/png", "image/jpeg", "image/webp", "image/gif",
    "application/pdf", "text/plain", "text/csv", "text/markdown",
}

_MAX_PROJECT_FILE_BYTES = 25 * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 64 * 1024


async def _read_upload_bounded(file: UploadFile, max_bytes: int) -> bytes:
    """Lê um UploadFile em chunks para evitar OOM antes de validar o limite."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=400,
                detail=f"Arquivo excede {max_bytes // (1024 * 1024)}MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)

security_optional = HTTPBearer(auto_error=False)

async def _resolve_project_file_user(
    project_id: str,
    file_id: str,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_optional),
    uid: Optional[str] = Query(default=None),
    exp: Optional[str] = Query(default=None),
    sig: Optional[str] = Query(default=None),
) -> dict:
    """Autentica acesso ao conteúdo de arquivo de projeto via Bearer JWT ou URL assinada HMAC.

    Query ``?token=<JWT>`` não é mais aceita para evitar vazamento de JWT em logs/Referer.
    """
    if credentials:
        user = _decode_claims(credentials.credentials)
        if not user:
            raise HTTPException(status_code=401, detail="Token inválido ou expirado.")
        role = await _current_role(user["id"])
        if role is None:
            raise HTTPException(status_code=401, detail="Usuário não encontrado.")
        user["role"] = role
        return user

    if verify_project_file_signature(project_id, file_id, uid, exp, sig):
        role = await _current_role(uid)
        if role is None:
            raise HTTPException(status_code=401, detail="Usuário não encontrado.")
        return {"id": uid, "username": uid, "role": role}

    raise HTTPException(status_code=401, detail="Autenticação ou assinatura inválida/expirada.")

STORAGE_ROOT = Path(__file__).resolve().parent.parent / "storage" / "project_files"
STORAGE_ROOT.mkdir(parents=True, exist_ok=True)


# ── Schemas ──────────────────────────────────────────────────────────────────

class ProjectCreate(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    name: str
    description: Optional[str] = ""
    instructions: Optional[str] = ""
    model_default: Optional[str] = None


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    name: Optional[str] = None
    description: Optional[str] = None
    instructions: Optional[str] = None
    model_default: Optional[str] = None
    is_favorite: Optional[bool] = None
    archived: Optional[bool] = None
    retrieval_top_k: Optional[int] = Field(default=None, ge=1, le=20)
    retrieval_threshold: Optional[float] = Field(default=None, ge=0.0, le=1.0)


class ProjectMemoryPatch(BaseModel):
    summary_text: str


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _get_owned_project(db, project_id: str, user_id: str):
    async with db.execute(
        """SELECT id, user_id, name, description, instructions, model_default,
                  is_favorite, archived, retrieval_top_k, retrieval_threshold,
                  created_at, updated_at
           FROM projects WHERE id = ?""",
        (project_id,),
    ) as cur:
        row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Projeto não encontrado.")
    if row[1] != user_id:
        raise HTTPException(status_code=403, detail="Acesso não autorizado.")
    return row


def _project_dict(row, file_count=0, chat_count=0, memory_preview=None):
    return {
        "id": row[0],
        "name": row[2],
        "description": row[3] or "",
        "instructions": row[4] or "",
        "model_default": row[5],
        "is_favorite": bool(row[6]),
        "archived": bool(row[7]),
        "retrieval_top_k": row[8] if row[8] is not None else 6,
        "retrieval_threshold": row[9] if row[9] is not None else 0.38,
        "created_at": row[10],
        "updated_at": row[11],
        "file_count": file_count,
        "chat_count": chat_count,
        "memory_preview": memory_preview,
    }


# ── CRUD ─────────────────────────────────────────────────────────────────────

async def _migrate_project_tags(db, user_id: str) -> int:
    """
    One-shot: convert legacy conversation.project_tag groups into real projects.
    - Creates a project per distinct non-empty tag (matched by name, case-insensitive)
    - Sets conversations.project_id for those chats
    Returns number of projects created.
    """
    created = 0
    try:
        async with db.execute(
            """SELECT DISTINCT TRIM(project_tag) AS tag
               FROM conversations
               WHERE user_id = ?
                 AND project_tag IS NOT NULL
                 AND TRIM(project_tag) != ''""",
            (user_id,),
        ) as cur:
            tags = [r[0] for r in await cur.fetchall() if r[0]]
    except Exception:
        return 0

    for tag in tags:
        # Prefer exact name match; also try slug-ish forms
        async with db.execute(
            """SELECT id FROM projects
               WHERE user_id = ? AND archived = 0
                 AND (LOWER(name) = LOWER(?) OR LOWER(name) = LOWER(?))
               LIMIT 1""",
            (user_id, tag, tag.replace("-", " ")),
        ) as cur:
            existing = await cur.fetchone()

        if existing:
            project_id = existing[0]
        else:
            project_id = str(uuid.uuid4())
            # Humanize slug: lucas stays lucas; acme-services → Acme services-ish
            display = tag.replace("-", " ").strip()
            if display:
                display = display[:1].upper() + display[1:]
            await db.execute(
                """INSERT INTO projects (id, user_id, name, description)
                   VALUES (?, ?, ?, ?)""",
                (project_id, user_id, display or tag, f"Migrado da tag «{tag}»"),
            )
            await db.execute(
                """INSERT INTO project_memory (id, project_id, summary_text)
                   VALUES (?, ?, '')""",
                (str(uuid.uuid4()), project_id),
            )
            created += 1

        await db.execute(
            """UPDATE conversations
               SET project_id = ?
               WHERE user_id = ?
                 AND project_id IS NULL
                 AND project_tag IS NOT NULL
                 AND TRIM(project_tag) = ?""",
            (project_id, user_id, tag),
        )

    if tags:
        await db.commit()
    return created


@router.get("/supported-formats")
async def get_supported_project_formats():
    """Informa formatos suportados, limites e regras de leitura antes do envio."""
    return {
        "max_file_size_bytes": 25 * 1024 * 1024,
        "max_file_size_mb": 25,
        "formats": [
            {
                "ext": ".pdf",
                "label": "PDF",
                "reading_mode": "Texto nativo página a página; páginas escaneadas usam Vision Relay quando ativado (até 8 páginas).",
            },
            {
                "ext": ".docx",
                "label": "Word (.docx)",
                "reading_mode": "Parágrafos e tabelas na ordem do documento.",
            },
            {
                "ext": ".csv",
                "label": "CSV",
                "reading_mode": "Todas as linhas indexadas em lotes com cabeçalho repetido; prévia exibe até 100 linhas.",
            },
            {
                "ext": ".md",
                "label": "Markdown",
                "reading_mode": "Estrutura por títulos, tabelas e linhas preservada.",
            },
            {
                "ext": ".txt",
                "label": "Texto (.txt)",
                "reading_mode": "Decodificação UTF-8/Latin-1/UTF-16 com referência por linhas.",
            },
        ],
    }


@router.get("")
async def list_projects(
    sort: str = "updated",  # updated | name | created
    q: Optional[str] = None,
    include_archived: bool = False,
    current_user: dict = Depends(get_current_user),
):
    db = await get_db()
    try:
        # Promote legacy tag-based groups into first-class projects
        try:
            await _migrate_project_tags(db, current_user["id"])
        except Exception as e:
            logger.info("[projects] tag migration skipped: %s", e)

        order = {
            "name": "p.name COLLATE NOCASE ASC",
            "created": "p.created_at DESC",
            "updated": "p.updated_at DESC",
        }.get(sort, "p.updated_at DESC")

        sql = f"""
            SELECT p.id, p.user_id, p.name, p.description, p.instructions, p.model_default,
                   p.is_favorite, p.archived, p.retrieval_top_k, p.retrieval_threshold,
                   p.created_at, p.updated_at,
                   (SELECT COUNT(*) FROM project_files pf WHERE pf.project_id = p.id) AS file_count,
                   (SELECT COUNT(*) FROM conversations c WHERE c.project_id = p.id) AS chat_count,
                   (SELECT substr(pm.summary_text, 1, 200) FROM project_memory pm WHERE pm.project_id = p.id) AS mem
            FROM projects p
            WHERE p.user_id = ?
        """
        params: list = [current_user["id"]]
        if not include_archived:
            sql += " AND p.archived = 0"
        if q and q.strip():
            sql += " AND (p.name LIKE ? OR p.description LIKE ?)"
            like = f"%{q.strip()}%"
            params.extend([like, like])
        sql += f" ORDER BY p.is_favorite DESC, {order}"

        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [
            {
                **_project_dict(r, file_count=r[12], chat_count=r[13], memory_preview=r[14]),
            }
            for r in rows
        ]
    finally:
        await db.close()


@router.post("")
async def create_project(body: ProjectCreate, current_user: dict = Depends(get_current_user)):
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nome do projeto é obrigatório.")
    project_id = str(uuid.uuid4())
    db = await get_db()
    try:
        await db.execute(
            """INSERT INTO projects
               (id, user_id, name, description, instructions, model_default)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                project_id,
                current_user["id"],
                name,
                (body.description or "").strip(),
                (body.instructions or "").strip(),
                body.model_default,
            ),
        )
        # Empty memory row ready for editing
        await db.execute(
            """INSERT INTO project_memory (id, project_id, summary_text)
               VALUES (?, ?, '')""",
            (str(uuid.uuid4()), project_id),
        )
        await db.commit()
        row = await _get_owned_project(db, project_id, current_user["id"])
        return _project_dict(row)
    finally:
        await db.close()


@router.get("/{project_id}")
async def get_project(project_id: str, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        row = await _get_owned_project(db, project_id, current_user["id"])
        async with db.execute(
            "SELECT COUNT(*) FROM project_files WHERE project_id = ?", (project_id,)
        ) as cur:
            file_count = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM conversations WHERE project_id = ?", (project_id,)
        ) as cur:
            chat_count = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT summary_text, last_synthesized_at FROM project_memory WHERE project_id = ?",
            (project_id,),
        ) as cur:
            mem = await cur.fetchone()
        data = _project_dict(row, file_count=file_count, chat_count=chat_count)
        data["memory"] = {
            "summary_text": mem[0] if mem else "",
            "last_synthesized_at": mem[1] if mem else None,
            "scope_badge": "Apenas você",
        }
        from backend.projects.context_assembler import calculate_project_capacity
        data["capacity"] = await calculate_project_capacity(project_id)
        return data
    finally:
        await db.close()


@router.get("/{project_id}/capacity")
async def get_project_capacity(
    project_id: str,
    limit: Optional[int] = None,
    current_user: dict = Depends(get_current_user),
):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
    finally:
        await db.close()
    from backend.projects.context_assembler import calculate_project_capacity
    return await calculate_project_capacity(project_id, capacity_limit=limit or 131072)



@router.patch("/{project_id}")
async def update_project(
    project_id: str,
    body: ProjectUpdate,
    current_user: dict = Depends(get_current_user),
):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        fields = []
        params = []
        mapping = {
            "name": body.name,
            "description": body.description,
            "instructions": body.instructions,
            "model_default": body.model_default,
            "retrieval_top_k": body.retrieval_top_k,
            "retrieval_threshold": body.retrieval_threshold,
        }
        for col, val in mapping.items():
            if val is not None:
                if col == "name" and not str(val).strip():
                    raise HTTPException(status_code=400, detail="Nome não pode ser vazio.")
                fields.append(f"{col} = ?")
                params.append(val.strip() if isinstance(val, str) else val)
        if body.is_favorite is not None:
            fields.append("is_favorite = ?")
            params.append(1 if body.is_favorite else 0)
        if body.archived is not None:
            fields.append("archived = ?")
            params.append(1 if body.archived else 0)
        if not fields:
            raise HTTPException(status_code=400, detail="Nada para atualizar.")
        fields.append("updated_at = datetime('now')")
        params.append(project_id)
        await db.execute(
            f"UPDATE projects SET {', '.join(fields)} WHERE id = ?",
            params,
        )
        await db.commit()
        row = await _get_owned_project(db, project_id, current_user["id"])
        return _project_dict(row)
    finally:
        await db.close()


@router.delete("/{project_id}")
async def delete_project(project_id: str, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        # Collect file paths for cleanup
        async with db.execute(
            "SELECT raw_path FROM project_files WHERE project_id = ?", (project_id,)
        ) as cur:
            paths = [r[0] for r in await cur.fetchall() if r[0]]
        from backend.orchestration.background_jobs import invalidate_jobs
        await invalidate_jobs(
            db,
            project_id=project_id,
            reason_code="project_deleted",
            commit=False,
        )
        # Detach conversations (keep chats as avulsos)
        await db.execute(
            "UPDATE conversations SET project_id = NULL WHERE project_id = ?",
            (project_id,),
        )
        await db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        await db.commit()
        for p in paths:
            try:
                fp = Path(p)
                if not fp.is_absolute():
                    fp = Path(__file__).resolve().parent.parent / p
                if fp.exists():
                    fp.unlink()
            except Exception:
                pass
        return {"ok": True}
    finally:
        await db.close()


# ── Memory ───────────────────────────────────────────────────────────────────

@router.patch("/{project_id}/memory")
async def patch_project_memory(
    project_id: str,
    body: ProjectMemoryPatch,
    current_user: dict = Depends(get_current_user),
):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        await upsert_project_memory(project_id, body.summary_text or "", is_manual_edit=True)
        await db.execute(
            "UPDATE projects SET updated_at = datetime('now') WHERE id = ?",
            (project_id,),
        )
        await db.commit()
        return {
            "ok": True,
            "summary_text": body.summary_text or "",
            "scope_badge": "Apenas você",
        }
    finally:
        await db.close()


@router.post("/{project_id}/memory/synthesize")
async def synthesize_memory(project_id: str, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
    finally:
        await db.close()
    summary = await maybe_synthesize_project_memory(project_id, force=True)
    return {"ok": True, "summary_text": summary or ""}


# ── Files ────────────────────────────────────────────────────────────────────

def _disk_file_exists(raw_path: Optional[str]) -> bool:
    if not raw_path:
        return False
    p = Path(raw_path)
    if not p.is_absolute():
        p = Path(__file__).resolve().parent.parent / raw_path
    return p.exists() and p.is_file()


def _parse_json_safe(raw: Optional[str], default=None):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _disambiguate_filename(filename: str, existing_names: set[str]) -> str:
    stem, ext = os.path.splitext(filename)
    counter = 2
    while True:
        candidate = f"{stem} ({counter}){ext}"
        if candidate not in existing_names:
            return candidate
        counter += 1


def _safe_rel_path(dest_path: Path) -> str:
    try:
        return str(dest_path.relative_to(Path(__file__).resolve().parent.parent)).replace("\\", "/")
    except ValueError:
        return str(dest_path)


async def _ingest_project_file_bytes(
    db,
    *,
    project_id: str,
    contents: bytes,
    filename: str,
    mime: str,
    conflict_mode: str = "revision",
) -> dict:
    size_bytes = len(contents)
    if size_bytes == 0:
        raise HTTPException(status_code=400, detail="Arquivo vazio.")
    if size_bytes > 25 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Arquivo excede 25MB.")

    file_hash = hashlib.sha256(contents).hexdigest()
    safe_name = os.path.basename(filename or "arquivo.txt")

    # 1. Mesmo hash no projeto -> duplicata exata
    async with db.execute(
        "SELECT id, filename FROM project_files WHERE project_id = ? AND file_hash = ?",
        (project_id, file_hash),
    ) as cur:
        same_hash = await cur.fetchone()
    if same_hash:
        raise HTTPException(
            status_code=409,
            detail=f"Arquivo duplicado: já existe um arquivo idêntico ('{same_hash[1]}') neste projeto.",
        )

    # 2. Mesmo nome com hash diferente -> revisão, manter ambos ou rejeitar
    async with db.execute(
        """SELECT id, filename, version_number, active_version_id, extracted_text
           FROM project_files
           WHERE project_id = ? AND filename = ?""",
        (project_id, safe_name),
    ) as cur:
        same_name = await cur.fetchone()

    if same_name:
        if conflict_mode == "reject":
            raise HTTPException(
                status_code=409,
                detail=f"Já existe um arquivo chamado '{safe_name}' neste projeto com conteúdo diferente.",
            )
        if conflict_mode == "keep_both":
            async with db.execute(
                "SELECT filename FROM project_files WHERE project_id = ?",
                (project_id,),
            ) as n_cur:
                existing_names = {r[0] for r in await n_cur.fetchall()}
            safe_name = _disambiguate_filename(safe_name, existing_names)
        else:
            # Revisão atômica sobre o mesmo project_file_id
            existing_file_id = same_name[0]
            next_version = int(same_name[2] or 1) + 1
            version_id = f"pfv_{uuid.uuid4().hex}"
            job_id = f"pij_{uuid.uuid4().hex}"

            dest_dir = STORAGE_ROOT / project_id
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = dest_dir / f"{existing_file_id}_v{next_version}_{safe_name}"
            dest_path.write_bytes(contents)
            rel_path = _safe_rel_path(dest_path)

            await db.execute(
                """INSERT INTO project_file_versions
                   (id, project_file_id, version_number, file_hash, size_bytes, raw_path, status)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending')""",
                (version_id, existing_file_id, next_version, file_hash, size_bytes, rel_path),
            )
            await db.execute(
                """INSERT INTO project_index_jobs
                   (id, project_id, project_file_id, version_id, job_type, status)
                   VALUES (?, ?, ?, ?, 'file_revision', 'pending')""",
                (job_id, project_id, existing_file_id, version_id),
            )
            await db.execute(
                "UPDATE projects SET updated_at = datetime('now') WHERE id = ?",
                (project_id,),
            )
            await db.commit()

            # Indexa a revisão mantendo a versão ativa anterior até a nova concluir com sucesso
            schedule_file_index(existing_file_id, version_id=version_id, job_id=job_id)

            return {
                "id": existing_file_id,
                "filename": safe_name,
                "mime_type": mime,
                "size_bytes": size_bytes,
                "file_size": size_bytes,
                "file_hash": file_hash,
                "token_count": 0,
                "index_status": "indexing",
                "original_available": True,
                "version_number": next_version,
                "pending_version_id": version_id,
                "revision_created": True,
            }

    file_id = f"pf_{uuid.uuid4().hex}"
    version_id = f"pfv_{uuid.uuid4().hex}"
    job_id = f"pij_{uuid.uuid4().hex}"

    dest_dir = STORAGE_ROOT / project_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / f"{file_id}_{safe_name}"
    dest_path.write_bytes(contents)
    rel_path = _safe_rel_path(dest_path)

    extracted = None
    extraction_status = "pending"
    coverage_json = None
    extractor_ver = None
    try:
        from backend.attachments.extractors import extract_structured, EXTRACTOR_VERSION
        res = await extract_structured(str(dest_path), mime, file_hash=file_hash)
        extracted = res.text
        extraction_status = (res.coverage or {}).get("status", "complete")
        coverage_json = json.dumps(res.coverage or {}, ensure_ascii=False)
        extractor_ver = res.extractor_version or EXTRACTOR_VERSION
    except Exception as e:
        logger.warning("[projects] extract warning:", exc_info=e)

    token_count = max(1, len(extracted) // 4) if (extracted and extracted.strip()) else 0

    await db.execute(
        """INSERT INTO project_files
           (id, project_id, filename, mime_type, raw_path, extracted_text,
            size_bytes, file_size, file_hash, token_count, index_status,
            active_version_id, extractor_version, extraction_status,
            extraction_coverage_json, search_capability, version_number)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, 'lexical_only', 1)""",
        (
            file_id,
            project_id,
            safe_name,
            mime,
            rel_path,
            extracted,
            size_bytes,
            size_bytes,
            file_hash,
            token_count,
            version_id,
            extractor_ver,
            extraction_status,
            coverage_json,
        ),
    )
    await db.execute(
        """INSERT INTO project_file_versions
           (id, project_file_id, version_number, file_hash, size_bytes, raw_path,
            extractor_version, extracted_text, coverage_json, status)
           VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, 'pending')""",
        (
            version_id,
            file_id,
            file_hash,
            size_bytes,
            rel_path,
            extractor_ver,
            extracted,
            coverage_json,
        ),
    )
    await db.execute(
        """INSERT INTO project_index_jobs
           (id, project_id, project_file_id, version_id, job_type, status)
           VALUES (?, ?, ?, ?, 'file_index', 'pending')""",
        (job_id, project_id, file_id, version_id),
    )
    await db.execute(
        "UPDATE projects SET updated_at = datetime('now') WHERE id = ?",
        (project_id,),
    )
    await db.commit()

    schedule_file_index(file_id, version_id=version_id, job_id=job_id)

    return {
        "id": file_id,
        "filename": safe_name,
        "mime_type": mime,
        "size_bytes": size_bytes,
        "file_size": size_bytes,
        "file_hash": file_hash,
        "token_count": token_count,
        "index_status": "pending",
        "original_available": True,
        "extraction_status": extraction_status,
        "extraction_coverage": _parse_json_safe(coverage_json),
        "search_capability": "lexical_only",
        "version_number": 1,
        "active_version_id": version_id,
    }


@router.get("/{project_id}/files")
async def list_project_files(
    project_id: str,
    include_text: bool = Query(default=False),
    current_user: dict = Depends(get_current_user),
):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        try:
            async with db.execute(
                """SELECT id, filename, mime_type, size_bytes, file_size, file_hash,
                          token_count, extracted_text, index_status, index_error,
                          indexed_at, created_at, raw_path,
                          active_version_id, extractor_version, extraction_status,
                          extraction_coverage_json, search_capability, version_number
                   FROM project_files WHERE project_id = ?
                   ORDER BY created_at DESC""",
                (project_id,),
            ) as cur:
                rows = await cur.fetchall()
        except Exception:
            async with db.execute(
                """SELECT id, filename, mime_type, size_bytes, file_size, file_hash,
                          token_count, extracted_text, index_status, index_error,
                          indexed_at, created_at, raw_path
                   FROM project_files WHERE project_id = ?
                   ORDER BY created_at DESC""",
                (project_id,),
            ) as cur:
                rows = await cur.fetchall()

        # Busca status do último job de cada arquivo para expor progresso/falha de revisão
        latest_jobs: dict[str, tuple[str, Optional[str]]] = {}
        try:
            async with db.execute(
                """SELECT project_file_id, status, last_error
                   FROM project_index_jobs
                   WHERE project_id = ?
                   ORDER BY created_at DESC""",
                (project_id,),
            ) as j_cur:
                for pf_id, j_st, j_err in await j_cur.fetchall():
                    if pf_id not in latest_jobs:
                        latest_jobs[pf_id] = (j_st, j_err)
        except Exception:
            pass

        files_out = []
        for r in rows:
            size_b = r[3] or 0
            f_size = r[4] or size_b
            f_hash = r[5]
            tok = r[6] or 0
            ext_txt = r[7] or ""
            if tok == 0 and ext_txt:
                tok = max(1, len(ext_txt) // 4)
            raw_path = r[12] if len(r) > 12 else None
            original_ok = _disk_file_exists(raw_path)
            cov_raw = r[16] if len(r) > 16 else None
            cov_obj = _parse_json_safe(cov_raw)
            ext_status = (r[15] if len(r) > 15 else None) or (
                "complete" if ext_txt.strip() else ("error" if r[8] == "error" else "none")
            )
            search_cap = (r[17] if len(r) > 17 else None) or (
                "semantic_and_lexical" if r[8] == "ready" else "unavailable"
            )
            j_info = latest_jobs.get(r[0])

            item = {
                "id": r[0],
                "filename": r[1],
                "mime_type": r[2],
                "size_bytes": f_size,
                "file_size": f_size,
                "file_hash": f_hash,
                "token_count": tok,
                "index_status": r[8],
                "index_error": r[9],
                "indexed_at": r[10],
                "created_at": r[11],
                "original_available": original_ok,
                "extraction_status": ext_status,
                "extraction_coverage": cov_obj,
                "search_capability": search_cap,
                "content_url": project_file_content_url(project_id, r[0], current_user["id"], download=False),
                "download_url": project_file_content_url(project_id, r[0], current_user["id"], download=True),
                "version_number": (r[18] if len(r) > 18 and r[18] else 1),
                "active_version_id": r[13] if len(r) > 13 else None,
                "extractor_version": r[14] if len(r) > 14 else None,
                "latest_job_status": j_info[0] if j_info else None,
                "latest_job_error": j_info[1] if j_info else None,
            }
            if include_text:
                item["extracted_text"] = ext_txt
            files_out.append(item)
        return files_out
    finally:
        await db.close()


@router.post("/{project_id}/files")
async def upload_project_file(
    project_id: str,
    file: UploadFile = File(...),
    conflict_mode: str = Form("revision"),
    current_user: dict = Depends(get_current_user),
):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        contents = await _read_upload_bounded(file, _MAX_PROJECT_FILE_BYTES)
        mime = file.content_type or "application/octet-stream"
        return await _ingest_project_file_bytes(
            db,
            project_id=project_id,
            contents=contents,
            filename=file.filename or "arquivo.txt",
            mime=mime,
            conflict_mode=conflict_mode,
        )
    finally:
        await db.close()


class PromoteAttachmentBody(BaseModel):
    attachment_id: str
    conflict_mode: str = "revision"


@router.post("/{project_id}/files/from-attachment")
async def promote_attachment_to_project(
    project_id: str,
    body: PromoteAttachmentBody,
    current_user: dict = Depends(get_current_user),
):
    """Promove um anexo de chat do usuário para o acervo do projeto reutilizando o original."""
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        async with db.execute(
            """SELECT a.id, a.filename, a.mime_type, a.storage_path, a.user_id, c.user_id
               FROM attachments a
               LEFT JOIN messages m ON m.id = a.message_id
               LEFT JOIN conversations c ON c.id = m.conversation_id
               WHERE a.id = ?""",
            (body.attachment_id,),
        ) as cur:
            att = await cur.fetchone()
        if not att:
            raise HTTPException(status_code=404, detail="Anexo não encontrado.")
        owner_id = att[4] or att[5]
        if owner_id != current_user["id"]:
            raise HTTPException(status_code=403, detail="Acesso não autorizado a este anexo.")

        from backend.attachments.storage import get_absolute_path
        abs_path = get_absolute_path(att[3]) if att[3] else None
        if not abs_path or not abs_path.exists():
            raise HTTPException(status_code=404, detail="Arquivo original do anexo não encontrado no disco.")

        contents = abs_path.read_bytes()
        return await _ingest_project_file_bytes(
            db,
            project_id=project_id,
            contents=contents,
            filename=att[1],
            mime=att[2] or "application/octet-stream",
            conflict_mode=body.conflict_mode,
        )
    finally:
        await db.close()


@router.post("/{project_id}/files/{file_id}/reindex")
async def reindex_file(
    project_id: str,
    file_id: str,
    version_id: Optional[str] = Query(default=None),
    current_user: dict = Depends(get_current_user),
):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        async with db.execute(
            "SELECT id FROM project_files WHERE id = ? AND project_id = ?",
            (file_id, project_id),
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
        target_vid = version_id
        if not target_vid:
            async with db.execute(
                """SELECT version_id FROM project_index_jobs
                   WHERE project_file_id = ? AND status = 'error'
                   ORDER BY created_at DESC LIMIT 1""",
                (file_id,),
            ) as j_cur:
                j_row = await j_cur.fetchone()
                if j_row and j_row[0]:
                    target_vid = j_row[0]
    finally:
        await db.close()
    result = await index_project_file(file_id, version_id=target_vid)
    return result


@router.post("/{project_id}/files/retry-failed")
async def retry_failed_project_files(
    project_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Reprocessa apenas os arquivos afetados por falhas."""
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        async with db.execute(
            """SELECT DISTINCT pf.id, pf.filename
               FROM project_files pf
               LEFT JOIN project_index_jobs j ON j.project_file_id = pf.id AND j.status = 'error'
               WHERE pf.project_id = ? AND (pf.index_status = 'error' OR j.id IS NOT NULL)""",
            (project_id,),
        ) as cur:
            rows = await cur.fetchall()
    finally:
        await db.close()

    results = []
    for fid, fname in rows:
        res = await index_project_file(fid)
        results.append({"id": fid, "filename": fname, **res})
    return {"ok": True, "retried": len(results), "results": results}


@router.post("/{project_id}/files/reindex-all")
async def reindex_all_files(
    project_id: str,
    current_user: dict = Depends(get_current_user),
):
    """
    Re-chunk + re-embed every file in the project (e.g. after chunker improvements).
    Runs sequentially to avoid saturating the embedder.
    """
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        async with db.execute(
            "SELECT id, filename FROM project_files WHERE project_id = ? ORDER BY created_at ASC",
            (project_id,),
        ) as cur:
            rows = await cur.fetchall()
    finally:
        await db.close()

    results = []
    for file_id, filename in rows:
        res = await index_project_file(file_id)
        results.append({"id": file_id, "filename": filename, **res})

    ok = sum(1 for r in results if r.get("ok"))
    return {"ok": ok == len(results), "total": len(results), "indexed": ok, "results": results}


@router.post("/{project_id}/files/{file_id}/sign")
async def sign_project_file(
    project_id: str,
    file_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Emite URLs assinadas temporárias (HMAC + expiração) para abrir/baixar arquivo de projeto."""
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        async with db.execute(
            "SELECT id FROM project_files WHERE id = ? AND project_id = ?",
            (file_id, project_id),
        ) as cur:
            if not await cur.fetchone():
                raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
        return {
            "url": project_file_content_url(project_id, file_id, current_user["id"], download=False),
            "download_url": project_file_content_url(project_id, file_id, current_user["id"], download=True),
            "expires_in": PROJECT_FILE_URL_TTL_SECONDS,
        }
    finally:
        await db.close()


@router.get("/{project_id}/files/{file_id}/content")
async def get_project_file_content(
    project_id: str,
    file_id: str,
    download: bool = Query(default=False),
    user: dict = Depends(_resolve_project_file_user),
):
    """
    Serve raw file content for inline browser viewing (PDFs, images, text) or download.
    Falls back to recovered text explicitly labeled when the original file is absent on disk.
    """
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, user["id"])
        async with db.execute(
            """SELECT filename, mime_type, raw_path, extracted_text
               FROM project_files
               WHERE id = ? AND project_id = ?""",
            (file_id, project_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
        filename, mime_type, raw_path, extracted_text = row

        fp = None
        if raw_path:
            base = STORAGE_ROOT.resolve()
            p = Path(raw_path)
            if not p.is_absolute():
                p = Path(__file__).resolve().parent.parent / raw_path
            try:
                resolved = p.resolve(strict=True)
                if base in resolved.parents and resolved.is_file():
                    fp = resolved
            except (FileNotFoundError, RuntimeError, OSError):
                fp = None

        safe_name = quote(filename or "document")
        if fp:
            media_type = mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
            disposition = "attachment" if download else ("inline" if media_type in _INLINE_SAFE_MIME else "attachment")
            csp = (
                "default-src 'none'; object-src 'self'; frame-ancestors 'self'"
                if media_type == "application/pdf"
                else "default-src 'none'; sandbox"
            )
            headers = {
                "Cache-Control": "private, max-age=3600",
                "Content-Disposition": f"{disposition}; filename*=UTF-8''{safe_name}",
                "Content-Security-Policy": csp,
                "X-Content-Type-Options": "nosniff",
                "X-Nexus-Original-Available": "1",
            }
            return FileResponse(str(fp), media_type=media_type, headers=headers)

        if extracted_text:
            stem = os.path.splitext(filename or "documento")[0]
            recovered_name = quote(f"{stem}.recuperado.txt")
            disposition = "attachment" if download else "inline"
            return Response(
                content=extracted_text,
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f"{disposition}; filename*=UTF-8''{recovered_name}",
                    "X-Nexus-Original-Available": "0",
                    "X-Nexus-Recovered-Text": "1",
                },
            )

        raise HTTPException(status_code=404, detail="Conteúdo do arquivo não disponível no disco.")
    finally:
        await db.close()


@router.get("/{project_id}/files/{file_id}/details")
async def get_project_file_details(
    project_id: str,
    file_id: str,
    current_user: dict = Depends(get_current_user),
):
    """
    Retrieve full file metadata including extracted text, coverage, original availability,
    search capability, and revision history for modal previewing.
    """
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        try:
            async with db.execute(
                """SELECT id, filename, mime_type, size_bytes, file_size, file_hash,
                          token_count, extracted_text, index_status, index_error,
                          indexed_at, created_at, raw_path,
                          active_version_id, extractor_version, extraction_status,
                          extraction_coverage_json, search_capability, version_number
                   FROM project_files
                   WHERE id = ? AND project_id = ?""",
                (file_id, project_id),
            ) as cur:
                r = await cur.fetchone()
        except Exception:
            async with db.execute(
                """SELECT id, filename, mime_type, size_bytes, file_size, file_hash,
                          token_count, extracted_text, index_status, index_error,
                          indexed_at, created_at, raw_path
                   FROM project_files
                   WHERE id = ? AND project_id = ?""",
                (file_id, project_id),
            ) as cur:
                r = await cur.fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="Arquivo não encontrado.")

        f_size = r[4] or r[3] or 0
        tok = r[6] or 0
        ext_txt = r[7] or ""
        if tok == 0 and ext_txt:
            tok = max(1, len(ext_txt) // 4)
        raw_path = r[12] if len(r) > 12 else None
        original_ok = _disk_file_exists(raw_path)
        cov_obj = _parse_json_safe(r[16] if len(r) > 16 else None)
        ext_status = (r[15] if len(r) > 15 else None) or (
            "complete" if ext_txt.strip() else ("error" if r[8] == "error" else "none")
        )
        search_cap = (r[17] if len(r) > 17 else None) or (
            "semantic_and_lexical" if r[8] == "ready" else "unavailable"
        )

        versions = []
        try:
            async with db.execute(
                """SELECT id, version_number, file_hash, size_bytes, extractor_version,
                          status, error_message, created_at, activated_at
                   FROM project_file_versions
                   WHERE project_file_id = ?
                   ORDER BY version_number DESC""",
                (file_id,),
            ) as v_cur:
                for vr in await v_cur.fetchall():
                    versions.append({
                        "id": vr[0],
                        "version_number": vr[1],
                        "file_hash": vr[2],
                        "size_bytes": vr[3],
                        "extractor_version": vr[4],
                        "status": vr[5],
                        "error_message": vr[6],
                        "created_at": vr[7],
                        "activated_at": vr[8],
                    })
        except Exception:
            pass

        return {
            "id": r[0],
            "filename": r[1],
            "mime_type": r[2],
            "size_bytes": f_size,
            "file_size": f_size,
            "file_hash": r[5],
            "token_count": tok,
            "extracted_text": ext_txt,
            "index_status": r[8],
            "index_error": r[9],
            "indexed_at": r[10],
            "created_at": r[11],
            "original_available": original_ok,
            "extraction_status": ext_status,
            "extraction_coverage": cov_obj,
            "search_capability": search_cap,
            "version_number": (r[18] if len(r) > 18 and r[18] else 1),
            "active_version_id": r[13] if len(r) > 13 else None,
            "extractor_version": r[14] if len(r) > 14 else None,
            "content_url": project_file_content_url(project_id, r[0], current_user["id"], download=False),
            "download_url": project_file_content_url(project_id, r[0], current_user["id"], download=True),
            "versions": versions,
        }
    finally:
        await db.close()


@router.delete("/{project_id}/files/{file_id}")
async def delete_project_file(
    project_id: str,
    file_id: str,
    current_user: dict = Depends(get_current_user),
):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        async with db.execute(
            "SELECT raw_path FROM project_files WHERE id = ? AND project_id = ?",
            (file_id, project_id),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
        await db.execute("DELETE FROM project_files WHERE id = ?", (file_id,))
        await db.execute(
            "UPDATE projects SET updated_at = datetime('now') WHERE id = ?",
            (project_id,),
        )
        await db.commit()
        if row[0]:
            try:
                fp = Path(row[0])
                if not fp.is_absolute():
                    fp = Path(__file__).resolve().parent.parent / row[0]
                if fp.exists():
                    fp.unlink()
            except Exception:
                pass
        return {"ok": True}
    finally:
        await db.close()


# ── Chats inside project ─────────────────────────────────────────────────────

@router.get("/{project_id}/chats")
async def list_project_chats(project_id: str, current_user: dict = Depends(get_current_user)):
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        async with db.execute(
            """SELECT c.id, c.title, c.model_id, c.provider_id, c.created_at, c.updated_at,
                      COUNT(m.id) as message_count
               FROM conversations c
               LEFT JOIN messages m ON m.conversation_id = c.id
               WHERE c.project_id = ? AND c.user_id = ?
               GROUP BY c.id
               ORDER BY c.updated_at DESC""",
            (project_id, current_user["id"]),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {
                "id": r[0],
                "title": r[1],
                "model_id": r[2],
                "provider_id": r[3],
                "created_at": r[4],
                "updated_at": r[5],
                "message_count": r[6],
            }
            for r in rows
        ]
    finally:
        await db.close()


class ProjectChatCreate(BaseModel):
    model_config = ConfigDict(protected_namespaces=())
    title: Optional[str] = None
    model_id: Optional[str] = None
    provider_id: Optional[str] = None


@router.post("/{project_id}/chats")
async def create_project_chat(
    project_id: str,
    body: Optional[ProjectChatCreate] = None,
    current_user: dict = Depends(get_current_user),
):
    body = body or ProjectChatCreate()
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
        conv_id = str(uuid.uuid4())
        title = (body.title or "Nova conversa").strip() or "Nova conversa"
        await db.execute(
            """INSERT INTO conversations
               (id, user_id, title, model_id, provider_id, project_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                conv_id,
                current_user["id"],
                title,
                body.model_id,
                body.provider_id,
                project_id,
            ),
        )
        await db.execute(
            "UPDATE projects SET updated_at = datetime('now') WHERE id = ?",
            (project_id,),
        )
        await db.commit()
        return {"id": conv_id, "project_id": project_id, "title": title}
    finally:
        await db.close()


# ── Diagnostics & Idempotent Index Repair ────────────────────────────────────

@router.get("/{project_id}/diagnostics")
async def get_project_diagnostics(
    project_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Diagnóstico do projeto: cobertura do índice, jobs e telemetria do último turno."""
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])

        async with db.execute(
            "SELECT COUNT(*) FROM conversations WHERE project_id = ? AND user_id = ?",
            (project_id, current_user["id"]),
        ) as cur:
            conversations_count = int((await cur.fetchone())[0] or 0)

        async with db.execute(
            """SELECT COUNT(m.id)
               FROM messages m
               JOIN conversations c ON c.id = m.conversation_id
               WHERE c.project_id = ? AND c.user_id = ? AND m.role = 'user'
                 AND TRIM(COALESCE(m.content, '')) != ''""",
            (project_id, current_user["id"]),
        ) as cur:
            eligible_turns_count = int((await cur.fetchone())[0] or 0)

        try:
            async with db.execute(
                """SELECT COUNT(DISTINCT COALESCE(cc.user_message_id, cc.id))
                   FROM chat_chunks cc
                   JOIN conversations c ON c.id = cc.chat_session_id
                   WHERE c.project_id = ? AND cc.project_id = c.project_id""",
                (project_id,),
            ) as cur:
                indexed_turns_count = int((await cur.fetchone())[0] or 0)
        except Exception:
            indexed_turns_count = 0

        coverage_percent = (
            100.0
            if eligible_turns_count == 0
            else round(min(100.0, (indexed_turns_count / eligible_turns_count) * 100.0), 1)
        )

        async with db.execute(
            """SELECT COUNT(*),
                      SUM(CASE WHEN index_status = 'ready' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN extraction_status = 'partial' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN index_status = 'error' THEN 1 ELSE 0 END)
               FROM project_files WHERE project_id = ?""",
            (project_id,),
        ) as cur:
            frow = await cur.fetchone()
        files_count = int((frow[0] if frow else 0) or 0)
        files_ready = int((frow[1] if frow else 0) or 0)
        files_partial = int((frow[2] if frow else 0) or 0)
        files_error = int((frow[3] if frow else 0) or 0)

        pending_jobs_count = 0
        try:
            async with db.execute(
                "SELECT COUNT(*) FROM project_index_jobs WHERE project_id = ? AND status IN ('pending', 'running')",
                (project_id,),
            ) as cur:
                pending_jobs_count = int((await cur.fetchone())[0] or 0)
        except Exception:
            pass

        last_retrieval = None
        try:
            async with db.execute(
                """SELECT search_mode, candidates_found, selected_count, sent_count,
                          file_candidates_found, file_sent_count, trim_reasons_json,
                          latency_ms, created_at
                   FROM project_retrieval_telemetry
                   WHERE project_id = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (project_id,),
            ) as cur:
                trow = await cur.fetchone()
            if trow:
                last_retrieval = {
                    "search_mode": trow[0],
                    "candidates_found": trow[1],
                    "selected_count": trow[2],
                    "sent_count": trow[3],
                    "file_candidates_found": trow[4],
                    "file_sent_count": trow[5],
                    "trim_reasons": _parse_json_safe(trow[6], []),
                    "latency_ms": trow[7],
                    "created_at": trow[8],
                }
        except Exception:
            pass

        diag_status = "healthy"
        if conversations_count == 0 and files_count == 0:
            diag_status = "empty"
        elif pending_jobs_count > 0 or coverage_percent < 100.0 or files_error > 0:
            diag_status = "lagging_index"
        elif last_retrieval:
            trims = last_retrieval.get("trim_reasons") or []
            if any("related_chats" in str(t) or "files" in str(t) for t in trims):
                diag_status = "budget_trim"
            elif (last_retrieval.get("candidates_found") or 0) == 0 and (last_retrieval.get("file_candidates_found") or 0) == 0 and (conversations_count > 1 or files_count > 0):
                diag_status = "low_relevance"

        return {
            "project_id": project_id,
            "conversations_count": conversations_count,
            "eligible_turns_count": eligible_turns_count,
            "indexed_turns_count": indexed_turns_count,
            "coverage_percent": coverage_percent,
            "files_count": files_count,
            "files_ready_count": files_ready,
            "files_partial_count": files_partial,
            "files_error_count": files_error,
            "pending_jobs_count": pending_jobs_count,
            "status": diag_status,
            "last_retrieval": last_retrieval,
        }
    finally:
        await db.close()


@router.post("/{project_id}/repair-index")
async def repair_project_index_endpoint(
    project_id: str,
    resynthesize: bool = Query(default=True),
    current_user: dict = Depends(get_current_user),
):
    """Repara de forma idempotente o índice de conversas do projeto e opcionalmente resintetiza a memória."""
    db = await get_db()
    try:
        await _get_owned_project(db, project_id, current_user["id"])
    finally:
        await db.close()

    repair_res = await repair_project_chat_index(project_id)
    if resynthesize:
        await maybe_synthesize_project_memory(project_id, force=True)
    return repair_res
