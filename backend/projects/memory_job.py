"""
Background synthesis of project_memory from recent chat_chunks.
Trigger: after N new chat turns, or lightweight periodic cron.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Optional

import aiosqlite

from backend.database import DB_PATH

from backend.logging_config import get_logger
logger = get_logger(__name__)

# Synthesize after this many new chat chunks since last run
SYNTHESIS_CHUNK_THRESHOLD = 8
MAX_CHUNKS_FOR_SYNTHESIS = 40
SUMMARY_MAX_CHARS = 2500


async def count_chat_chunks(project_id: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT COUNT(*) FROM chat_chunks WHERE project_id = ?", (project_id,)
        ) as cur:
            row = await cur.fetchone()
            return int(row[0] or 0)


def _extract_manual_portion(summary_text: str) -> str:
    """Separa anotações manuais da parcela automática gerada pela síntese."""
    raw = (summary_text or "").strip()
    if not raw:
        return ""
    for marker in ("\n\n---\nResumo automático do projeto", "Resumo automático do projeto"):
        idx = raw.find(marker)
        if idx >= 0:
            return raw[:idx].strip()
    return raw


async def invalidate_task_progress(
    db: aiosqlite.Connection,
    project_id: Optional[str] = None,
    *,
    conversation_id: Optional[str] = None,
) -> None:
    """Invalida registros compactos de progresso de tarefas ao desvincular/mover/excluir."""
    try:
        if conversation_id and project_id:
            await db.execute(
                """UPDATE project_task_progress
                   SET invalidated_at = datetime('now'), updated_at = datetime('now')
                   WHERE project_id = ? AND conversation_id = ? AND invalidated_at IS NULL""",
                (project_id, conversation_id),
            )
        elif conversation_id:
            await db.execute(
                """UPDATE project_task_progress
                   SET invalidated_at = datetime('now'), updated_at = datetime('now')
                   WHERE conversation_id = ? AND invalidated_at IS NULL""",
                (conversation_id,),
            )
        elif project_id:
            await db.execute(
                """UPDATE project_task_progress
                   SET invalidated_at = datetime('now'), updated_at = datetime('now')
                   WHERE project_id = ? AND invalidated_at IS NULL""",
                (project_id,),
            )
    except Exception:
        pass


async def invalidate_project_derived_state(
    db: aiosqlite.Connection,
    project_id: Optional[str],
    *,
    conversation_id: Optional[str] = None,
    new_project_id: Optional[str] = None,
) -> None:
    """
    Invalida derivados automáticos quando uma conversa é movida, desvinculada ou excluída.
    Preserva integralmente anotações manuais em `project_memory.manual_notes`.
    """
    if conversation_id and project_id:
        if new_project_id:
            await db.execute(
                "UPDATE chat_chunks SET project_id = ? WHERE chat_session_id = ? AND project_id = ?",
                (new_project_id, conversation_id, project_id),
            )
        else:
            await db.execute(
                "DELETE FROM chat_chunks WHERE chat_session_id = ? AND project_id = ?",
                (conversation_id, project_id),
            )
    await invalidate_task_progress(db, project_id, conversation_id=conversation_id)

    affected = [pid for pid in dict.fromkeys([project_id, new_project_id]) if pid]
    for pid in affected:
        try:
            async with db.execute(
                "SELECT id, summary_text, manual_notes FROM project_memory WHERE project_id = ?",
                (pid,),
            ) as cur:
                row = await cur.fetchone()
            if row:
                mem_id, summary_text, manual_notes = row[0], row[1] or "", row[2] or ""
                preserved = manual_notes.strip() if manual_notes.strip() else _extract_manual_portion(summary_text)
                tok = max(1, len(preserved) // 4) if preserved else 0
                try:
                    await db.execute(
                        """UPDATE project_memory
                           SET summary_text = ?, manual_notes = ?, auto_summary_text = '',
                               token_count = ?, source_chat_ids = '[]', source_message_ids = '[]',
                               invalidated_at = datetime('now')
                           WHERE id = ?""",
                        (preserved, preserved, tok, mem_id),
                    )
                except Exception:
                    await db.execute(
                        """UPDATE project_memory
                           SET summary_text = ?, token_count = ?, source_chat_ids = '[]'
                           WHERE id = ?""",
                        (preserved, tok, mem_id),
                    )
        except Exception as e:
            logger.warning("[project_memory] invalidate warning for %s: %s", pid, e)

        try:
            await db.execute(
                "UPDATE projects SET updated_at = datetime('now') WHERE id = ?",
                (pid,),
            )
        except Exception:
            pass


async def get_recent_chat_chunks(project_id: str, limit: int = MAX_CHUNKS_FOR_SYNTHESIS) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        try:
            async with db.execute(
                """SELECT cc.id, cc.chat_session_id, cc.chunk_text, cc.created_at,
                          cc.user_message_id, cc.assistant_message_id,
                          c.title AS conversation_title
                   FROM chat_chunks cc
                   JOIN conversations c ON c.id = cc.chat_session_id
                   LEFT JOIN projects p ON p.id = cc.project_id
                   LEFT JOIN messages um ON um.id = cc.user_message_id
                   LEFT JOIN messages am ON am.id = cc.assistant_message_id
                   WHERE cc.project_id = ? AND c.project_id = cc.project_id
                     AND COALESCE(p.archived, 0) = 0
                     AND COALESCE(um.memory_eligible, 1) <> 0
                     AND COALESCE(am.memory_eligible, 1) <> 0
                     AND COALESCE(um.kind, '') <> 'proactive'
                     AND COALESCE(am.kind, '') <> 'proactive'
                   ORDER BY cc.created_at DESC LIMIT ?""",
                (project_id, limit),
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]
        except Exception:
            async with db.execute(
                """SELECT cc.id, cc.chunk_text, cc.created_at
                   FROM chat_chunks cc
                   JOIN conversations c ON c.id = cc.chat_session_id
                   WHERE cc.project_id = ? AND c.project_id = cc.project_id
                   ORDER BY cc.created_at DESC LIMIT ?""",
                (project_id, limit),
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]


_PENDING_MARKERS = (
    "pendência",
    "pendencia",
    "próximo passo",
    "proximo passo",
    "falta ",
    "faltando",
    "pendente",
    "ainda falta",
    "a fazer",
    "todo:",
    "next step",
    "pending",
    "em aberto:",
    "aguardando ",
)
_STRONG_HYPOTHESIS_MARKERS = (
    "hipótese",
    "hipotese",
    "talvez",
    "suponho",
    "podemos testar",
    "cogitando",
    "quem sabe",
    "poderíamos",
    "poderiamos",
    "maybe",
    "hypothesis",
)
_HYPOTHESIS_MARKERS = _STRONG_HYPOTHESIS_MARKERS + (
    "avaliar ",
    "alternativa",
    "em aberto",
)
_DECISION_MARKERS = (
    "decidimos",
    "decidi",
    "decisão",
    "decisao",
    "definido",
    "definimos",
    "escolhemos",
    "escolhi",
    "aprovado",
    "aprovamos",
    "oficial",
    "usaremos",
    "vamos usar",
    "adotamos",
    "adotaremos",
    "fechamos",
    "confirmado",
    "corrigido",
    "correção",
    "correcao",
    "mudamos para",
    "trocamos para",
    "será ",
    "decided",
    "approved",
    "confirmed",
    "switched to",
)
_STEP_DONE_MARKERS = (
    "concluído",
    "concluido",
    "finalizado",
    "implementado",
    "testes passaram",
    "passou",
    "resolvido",
    "entregue",
    "publicado",
    "aplicado",
    "validado",
    "corrigido",
    "completed",
    "implemented",
    "fixed",
)


def _split_synthesis_sentences(line: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", (line or "").strip())
    return [p.strip() for p in parts if p and p.strip()]


def _classify_synthesis_line(line: str, is_user_line: bool) -> str:
    low = (line or "").lower()
    if any(k in low for k in _PENDING_MARKERS):
        return "pending"
    if (
        low.startswith(("hipótese", "hipotese", "hypothesis", "talvez"))
        or any(k in low for k in _STRONG_HYPOTHESIS_MARKERS)
    ):
        return "hypothesis"
    if any(k in low for k in _DECISION_MARKERS):
        return "decision"
    if is_user_line and "?" in line:
        return "open_question"
    if any(k in low for k in _HYPOTHESIS_MARKERS):
        return "hypothesis"
    return "fact"


def _is_confirmed_step(line: str) -> bool:
    low = (line or "").lower()
    if any(neg in low for neg in ("não concluí", "nao conclui", "não foi", "nao foi", "ainda falta")):
        return False
    return any(k in low for k in _STEP_DONE_MARKERS)


def _compact_snippet(text: str, max_len: int = 160) -> str:
    clean = " ".join((text or "").split()).strip()
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def _heuristic_summary(
    chunks: list[dict],
    existing: Optional[str] = None,
    instructions: str = "",
    filenames: Optional[list[str]] = None,
    manual_notes: Optional[str] = None,
) -> tuple[str, str]:
    """
    Síntese Consciente do Projeto:
    Separa anotações manuais da parcela automática, distingue autor ([Usuário] vs [Assistente]),
    separa decisões confirmadas, pendências/próximos passos, hipóteses e fatos,
    priorizando os turnos mais recentes e preservando referências de conversa e data.
    Retorna (combined_summary_text, auto_only_text).
    """
    decisions: list[str] = []
    pending_items: list[str] = []
    hypotheses: list[str] = []
    facts: list[str] = []
    seen_texts: set[str] = set()
    inst_lower = (instructions or "").lower()
    files_str = ", ".join(filenames or [])

    max_decisions, max_pending, max_hypotheses, max_facts = 6, 5, 4, 4

    for c in chunks:  # chunks já vêm ordenados do mais recente para o mais antigo
        text = (c.get("chunk_text") or "").strip()
        if not text:
            continue
        conv_title = (c.get("conversation_title") or "").strip()
        created_at = (c.get("created_at") or "").strip()
        origin_suffix = ""
        if conv_title or created_at:
            meta_bits = [b for b in (conv_title, created_at[:10] if created_at else "") if b]
            origin_suffix = f" ({', '.join(meta_bits)})"

        lines = [l.strip() for l in text.split("\n") if l.strip()]
        current_speaker: Optional[str] = None
        for line in lines:
            low = line.lower()
            clean_line = line
            if low.startswith(("pergunta:", "user:")):
                current_speaker = "user"
            elif low.startswith(("resposta:", "assistant:")):
                current_speaker = "assistant"
            for pref in ("pergunta:", "resposta:", "user:", "assistant:"):
                if clean_line.lower().startswith(pref):
                    clean_line = clean_line[len(pref):].strip()
                    break

            is_user_line = current_speaker == "user"
            author_prefix = (
                "[Usuário] "
                if current_speaker == "user"
                else ("[Assistente] " if current_speaker == "assistant" else "")
            )

            for sentence in _split_synthesis_sentences(clean_line):
                norm_sentence = " ".join(sentence.split())
                if not norm_sentence or len(norm_sentence) < 12:
                    continue
                if len(norm_sentence) > 25 and norm_sentence.lower() in inst_lower:
                    continue
                if len(norm_sentence) > 180:
                    norm_sentence = norm_sentence[:177].rstrip() + "…"

                norm_key = norm_sentence.lower()
                if norm_key in seen_texts:
                    continue
                seen_texts.add(norm_key)

                kind = _classify_synthesis_line(norm_sentence, is_user_line)
                bullet_text = f"• {author_prefix}{norm_sentence}{origin_suffix}"
                if kind == "decision" and len(decisions) < max_decisions:
                    decisions.append(bullet_text)
                elif kind == "pending" and len(pending_items) < max_pending:
                    pending_items.append(bullet_text)
                elif kind in ("hypothesis", "open_question") and len(hypotheses) < max_hypotheses:
                    hypotheses.append(bullet_text)
                elif kind == "fact" and len(facts) < max_facts:
                    facts.append(bullet_text)

                if (
                    len(decisions) >= max_decisions
                    and len(pending_items) >= max_pending
                    and len(hypotheses) >= max_hypotheses
                    and len(facts) >= max_facts
                ):
                    break
        if (
            len(decisions) + len(pending_items) + len(hypotheses) + len(facts)
            >= max_decisions + max_pending + max_hypotheses + max_facts
        ):
            break

    sections: list[str] = []
    if decisions:
        sections.append("Decisões confirmadas:\n" + "\n".join(decisions))
    if pending_items:
        sections.append("Pendências e próximos passos:\n" + "\n".join(pending_items))
    if hypotheses:
        sections.append("Hipóteses e questões em aberto:\n" + "\n".join(hypotheses))
    if facts:
        sections.append("Fatos e contexto:\n" + "\n".join(facts))

    body = "\n\n".join(sections) if sections else "Ainda não há decisões ou fatos suficientes registrados nas conversas."
    header = "Resumo automático do projeto (atualizado a partir das conversas recentes):\n"
    if files_str:
        header = f"Resumo automático do projeto (acervo: {files_str}):\n"

    auto_only = header + body
    preserved_manual = (manual_notes if manual_notes is not None else _extract_manual_portion(existing or "")).strip()
    if preserved_manual:
        combined = f"{preserved_manual}\n\n---\n{auto_only}"
    else:
        combined = auto_only

    if len(combined) > SUMMARY_MAX_CHARS:
        combined = combined[: SUMMARY_MAX_CHARS - 1] + "…"
    return combined, auto_only


async def upsert_project_memory(
    project_id: str,
    summary_text: str,
    source_chat_ids: Optional[list[str]] = None,
    *,
    manual_notes: Optional[str] = None,
    auto_summary_text: Optional[str] = None,
    source_message_ids: Optional[list[str]] = None,
    is_manual_edit: bool = False,
) -> str:
    token_count = max(1, len(summary_text) // 4) if summary_text.strip() else 0
    if is_manual_edit and manual_notes is None:
        manual_notes = _extract_manual_portion(summary_text)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT id FROM project_memory WHERE project_id = ?", (project_id,)
        ) as cur:
            row = await cur.fetchone()
        ids_json = json.dumps(source_chat_ids or [])
        msg_ids_json = json.dumps(source_message_ids or [])
        if row:
            mem_id = row[0]
            try:
                await db.execute(
                    """UPDATE project_memory
                       SET summary_text = ?, token_count = ?, last_synthesized_at = datetime('now'),
                           source_chat_ids = ?,
                           manual_notes = COALESCE(?, manual_notes),
                           auto_summary_text = COALESCE(?, auto_summary_text),
                           source_message_ids = ?,
                           invalidated_at = NULL
                       WHERE id = ?""",
                    (summary_text, token_count, ids_json, manual_notes, auto_summary_text, msg_ids_json, mem_id),
                )
            except Exception:
                await db.execute(
                    """UPDATE project_memory
                       SET summary_text = ?, token_count = ?, last_synthesized_at = datetime('now'),
                           source_chat_ids = ?
                       WHERE id = ?""",
                    (summary_text, token_count, ids_json, mem_id),
                )
        else:
            mem_id = str(uuid.uuid4())
            try:
                await db.execute(
                    """INSERT INTO project_memory
                       (id, project_id, summary_text, token_count, last_synthesized_at,
                        source_chat_ids, manual_notes, auto_summary_text, source_message_ids)
                       VALUES (?, ?, ?, ?, datetime('now'), ?, ?, ?, ?)""",
                    (
                        mem_id,
                        project_id,
                        summary_text,
                        token_count,
                        ids_json,
                        manual_notes or "",
                        auto_summary_text or "",
                        msg_ids_json,
                    ),
                )
            except Exception:
                await db.execute(
                    """INSERT INTO project_memory
                       (id, project_id, summary_text, token_count, last_synthesized_at, source_chat_ids)
                       VALUES (?, ?, ?, ?, datetime('now'), ?)""",
                    (mem_id, project_id, summary_text, token_count, ids_json),
                )
        await db.commit()
        return mem_id


async def maybe_synthesize_project_memory(project_id: str, force: bool = False) -> Optional[str]:
    """
    Executa a síntese de memória do projeto.
    Emparelha mensagens estritamente por `conversation_id`, preserva `manual_notes`
    e registra IDs das mensagens e conversas de origem.
    """
    if not project_id:
        return None

    instructions = ""
    filenames = []
    manual_notes = ""
    mem = None
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        # Etapa 03: projeto arquivado não sintetiza (o contexto já o ignora);
        # evita recriar/atualizar memória de projeto fora de uso, inclusive
        # via force/manual. Esquema sem a coluna cai no caminho legado.
        try:
            async with db.execute(
                "SELECT archived FROM projects WHERE id = ?",
                (project_id,),
            ) as cur:
                _proj_row = await cur.fetchone()
            if _proj_row is not None and int(_proj_row[0] or 0) == 1:
                return None
        except Exception:
            pass
        try:
            async with db.execute(
                "SELECT summary_text, manual_notes, last_synthesized_at, source_chat_ids FROM project_memory WHERE project_id = ?",
                (project_id,),
            ) as cur:
                mem = await cur.fetchone()
        except Exception:
            async with db.execute(
                "SELECT summary_text, last_synthesized_at, source_chat_ids FROM project_memory WHERE project_id = ?",
                (project_id,),
            ) as cur:
                mem = await cur.fetchone()

        if mem:
            manual_notes = (mem["manual_notes"] if "manual_notes" in mem.keys() else "") or ""
            if not manual_notes.strip():
                manual_notes = _extract_manual_portion(mem["summary_text"] or "")

        # Instruções
        async with db.execute("SELECT instructions FROM projects WHERE id = ?", (project_id,)) as cur:
            p_row = await cur.fetchone()
            if p_row and p_row["instructions"]:
                instructions = p_row["instructions"]

        # Arquivos
        async with db.execute("SELECT filename FROM project_files WHERE project_id = ?", (project_id,)) as cur:
            f_rows = await cur.fetchall()
            filenames = [r["filename"] for r in f_rows if r["filename"]]

    # 1. Busca chunks em chat_chunks (já validados por vínculo vigente)
    chunks = await get_recent_chat_chunks(project_id)

    # 2. Complementa diretamente de `messages` emparelhando estritamente dentro da MESMA conversa!
    if len(chunks) < 5:
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            try:
                async with db.execute(
                    """SELECT c.id AS conv_id, c.title AS conv_title,
                              m.id AS msg_id, m.role, m.content, m.created_at,
                              COALESCE(m.memory_eligible, 1) AS memory_eligible,
                              COALESCE(m.kind, '') AS kind
                       FROM conversations c
                       JOIN messages m ON m.conversation_id = c.id
                       WHERE c.project_id = ? AND m.content IS NOT NULL AND TRIM(m.content) != ''
                       ORDER BY m.created_at ASC, m.rowid ASC LIMIT 80""",
                    (project_id,),
                ) as cur:
                    msg_rows = await cur.fetchall()
            except Exception:
                async with db.execute(
                    """SELECT c.id AS conv_id, c.title AS conv_title,
                              m.id AS msg_id, m.role, m.content, m.created_at
                       FROM conversations c
                       JOIN messages m ON m.conversation_id = c.id
                       WHERE c.project_id = ? AND m.content IS NOT NULL AND TRIM(m.content) != ''
                       ORDER BY m.created_at ASC, m.rowid ASC LIMIT 80""",
                    (project_id,),
                ) as cur:
                    msg_rows = await cur.fetchall()

            # Emparelha perguntas e respostas estritamente por conv_id (suporta chats intercalados)
            pending_q_by_conv: dict[str, tuple[str, str, str, bool]] = {}
            existing_pair_keys = {
                (c.get("user_message_id"), c.get("assistant_message_id"))
                for c in chunks
                if c.get("user_message_id")
            }
            for r in msg_rows:
                conv_id = r["conv_id"]
                role = r["role"]
                content = (r["content"] or "").strip()
                blocked = (
                    (1 if r["memory_eligible"] is None else int(r["memory_eligible"])) == 0
                    if "memory_eligible" in r.keys()
                    else False
                ) or (
                    str(r["kind"] or "") == "proactive"
                    if "kind" in r.keys()
                    else False
                )
                if role == "user":
                    pending_q_by_conv[conv_id] = (r["msg_id"], content, r["created_at"], blocked)
                elif role == "assistant" and conv_id in pending_q_by_conv:
                    u_id, q_text, _q_ts, u_blocked = pending_q_by_conv.pop(conv_id)
                    if u_blocked or blocked:
                        continue
                    if (u_id, r["msg_id"]) in existing_pair_keys:
                        continue
                    pair = f"Pergunta: {q_text}\nResposta: {content}"
                    chunks.append({
                        "id": f"msg-{r['msg_id']}",
                        "chat_session_id": conv_id,
                        "conversation_title": r["conv_title"] or "Conversa sem título",
                        "user_message_id": u_id,
                        "assistant_message_id": r["msg_id"],
                        "chunk_text": pair[:2500],
                        "created_at": r["created_at"],
                    })

    if not chunks and not force:
        return None

    n = len(chunks)
    if not force and n < SYNTHESIS_CHUNK_THRESHOLD and mem and mem["summary_text"]:
        return None

    existing = mem["summary_text"] if mem else None
    summary, auto_only = _heuristic_summary(
        chunks,
        existing=existing if force else None,
        instructions=instructions,
        filenames=filenames,
        manual_notes=manual_notes,
    )

    source_chat_ids = list(dict.fromkeys(
        str(c.get("chat_session_id") or c.get("id")) for c in chunks if c.get("chat_session_id") or c.get("id")
    ))
    source_msg_ids = [
        mid
        for c in chunks
        for mid in (c.get("user_message_id"), c.get("assistant_message_id"))
        if mid
    ]
    await upsert_project_memory(
        project_id,
        summary,
        source_chat_ids,
        manual_notes=manual_notes,
        auto_summary_text=auto_only,
        source_message_ids=source_msg_ids,
    )
    try:
        await refresh_project_task_progress(project_id)
    except Exception as prog_err:
        logger.warning("[project_memory] task progress refresh failed for %s: %s", project_id, prog_err)
    return summary


async def refresh_project_task_progress(
    project_id: str,
    *,
    conversation_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> int:
    """
    Extrai ou atualiza registros compactos de progresso em `project_task_progress`
    sem chamada extra de LLM, preservando distinção usuário/assistente e últimas correções.
    """
    if not project_id:
        return 0
    target_db = db_path or DB_PATH
    updated = 0

    async with aiosqlite.connect(target_db) as db:
        db.row_factory = aiosqlite.Row
        if conversation_id:
            async with db.execute(
                """SELECT c.id, c.user_id, c.title
                   FROM conversations c
                   JOIN projects p ON p.id = c.project_id
                   WHERE c.id = ? AND c.project_id = ? AND COALESCE(p.archived, 0) = 0""",
                (conversation_id, project_id),
            ) as cur:
                convs = await cur.fetchall()
            if not convs:
                await invalidate_task_progress(db, project_id, conversation_id=conversation_id)
                await db.commit()
                return 0
        else:
            # Invalida registros órfãos cujo chat saiu do projeto
            try:
                await db.execute(
                    """UPDATE project_task_progress
                       SET invalidated_at = datetime('now'), updated_at = datetime('now')
                       WHERE project_id = ? AND invalidated_at IS NULL
                         AND conversation_id NOT IN (
                             SELECT id FROM conversations WHERE project_id = ?
                         )""",
                    (project_id, project_id),
                )
            except Exception:
                pass
            async with db.execute(
                """SELECT c.id, c.user_id, c.title
                   FROM conversations c
                   JOIN projects p ON p.id = c.project_id
                   WHERE c.project_id = ? AND COALESCE(p.archived, 0) = 0
                   ORDER BY c.updated_at DESC
                   LIMIT 12""",
                (project_id,),
            ) as cur:
                convs = await cur.fetchall()

        for conv in convs:
            cid = str(conv["id"])
            uid = str(conv["user_id"])
            raw_title = (conv["title"] or "").strip()

            try:
                async with db.execute(
                    """SELECT id, role, content, COALESCE(memory_eligible, 1) AS memory_eligible,
                              COALESCE(kind, '') AS kind
                       FROM messages
                       WHERE conversation_id = ? AND role IN ('user', 'assistant')
                         AND content IS NOT NULL AND TRIM(content) != ''
                       ORDER BY rowid DESC
                       LIMIT 24""",
                    (cid,),
                ) as cur:
                    raw_msgs = await cur.fetchall()
            except Exception:
                async with db.execute(
                    """SELECT id, role, content
                       FROM messages
                       WHERE conversation_id = ? AND role IN ('user', 'assistant')
                         AND content IS NOT NULL AND TRIM(content) != ''
                       ORDER BY rowid DESC
                       LIMIT 24""",
                    (cid,),
                ) as cur:
                    raw_msgs = await cur.fetchall()
            msgs = [
                m
                for m in reversed(raw_msgs)
                if not (
                    (
                        (1 if m["memory_eligible"] is None else int(m["memory_eligible"])) == 0
                        if "memory_eligible" in m.keys()
                        else False
                    )
                    or (
                        str(m["kind"] or "") == "proactive"
                        if "kind" in m.keys()
                        else False
                    )
                )
            ]

            if not msgs:
                await invalidate_task_progress(db, project_id, conversation_id=cid)
                continue

            first_user_msg = next((m for m in msgs if m["role"] == "user"), None)
            first_user_text = (first_user_msg["content"] or "").strip() if first_user_msg else ""
            task_title = raw_title if raw_title and raw_title.lower() != "nova conversa" else _compact_snippet(first_user_text, 80)
            goal = _compact_snippet(first_user_text, 160) if first_user_text else task_title

            last_confirmed_step = ""
            relevant_decision = ""
            pending_item = ""
            contributing_ids: list[str] = []
            if first_user_msg:
                contributing_ids.append(str(first_user_msg["id"]))

            for m in msgs:
                mid = str(m["id"])
                is_user = m["role"] == "user"
                tag = "[Usuário]" if is_user else "[Assistente]"
                content = (m["content"] or "").strip()
                lines = [l.strip() for l in content.split("\n") if l.strip()]
                for line in lines:
                    for pref in ("pergunta:", "resposta:", "user:", "assistant:"):
                        if line.lower().startswith(pref):
                            line = line[len(pref):].strip()
                            break
                    for sentence in _split_synthesis_sentences(line):
                        norm = " ".join(sentence.split())
                        if len(norm) < 10:
                            continue
                        kind = _classify_synthesis_line(norm, is_user)
                        tagged = f"{tag} {_compact_snippet(norm, 150)}"
                        if kind == "decision":
                            relevant_decision = tagged
                            if mid not in contributing_ids:
                                contributing_ids.append(mid)
                        elif kind == "pending":
                            pending_item = tagged
                            if mid not in contributing_ids:
                                contributing_ids.append(mid)
                        elif _is_confirmed_step(norm):
                            last_confirmed_step = tagged
                            if mid not in contributing_ids:
                                contributing_ids.append(mid)

            # Fallback conservador para última etapa confirmada caso nenhum marcador explícito tenha casado
            if not last_confirmed_step:
                last_asst = next((m for m in reversed(msgs) if m["role"] == "assistant"), None)
                if last_asst:
                    mid = str(last_asst["id"])
                    last_confirmed_step = f"[Assistente] {_compact_snippet(last_asst['content'], 140)}"
                    if mid not in contributing_ids:
                        contributing_ids.append(mid)

            latest_msg_id = str(msgs[-1]["id"])
            if latest_msg_id not in contributing_ids:
                contributing_ids.append(latest_msg_id)

            msg_ids_json = json.dumps(contributing_ids[-8:])
            digest_payload = "|".join((task_title, goal, last_confirmed_step, relevant_decision, pending_item, msg_ids_json))
            source_hash = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()[:24]

            async with db.execute(
                "SELECT id, source_hash, invalidated_at FROM project_task_progress WHERE project_id = ? AND conversation_id = ?",
                (project_id, cid),
            ) as cur:
                existing_row = await cur.fetchone()

            if existing_row and existing_row["source_hash"] == source_hash and existing_row["invalidated_at"] is None:
                continue

            if existing_row:
                await db.execute(
                    """UPDATE project_task_progress
                       SET user_id = ?, task_title = ?, goal = ?, last_confirmed_step = ?,
                           relevant_decision = ?, pending_item = ?, source_message_ids = ?,
                           source_hash = ?, invalidated_at = NULL, updated_at = datetime('now')
                       WHERE id = ?""",
                    (
                        uid,
                        task_title,
                        goal,
                        last_confirmed_step,
                        relevant_decision,
                        pending_item,
                        msg_ids_json,
                        source_hash,
                        existing_row["id"],
                    ),
                )
            else:
                await db.execute(
                    """INSERT INTO project_task_progress
                       (id, user_id, project_id, conversation_id, task_title, goal,
                        last_confirmed_step, relevant_decision, pending_item,
                        source_message_ids, source_hash, invalidated_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, datetime('now'))""",
                    (
                        str(uuid.uuid4()),
                        uid,
                        project_id,
                        cid,
                        task_title,
                        goal,
                        last_confirmed_step,
                        relevant_decision,
                        pending_item,
                        msg_ids_json,
                        source_hash,
                    ),
                )
            updated += 1

        await db.commit()
    return updated


async def ingest_external_findings(
    project_id: str,
    findings: list[str],
    source_label: str = "external",
) -> Optional[str]:
    """
    Proactive cross-source retrieval hook (plan §5).
    When external connectors (web search, free-registry notes, etc.) surface
    durable facts, append them into project_memory without replacing manual text.
    No-op if findings is empty — safe to call when sources are not connected.
    """
    clean = [f.strip() for f in (findings or []) if f and str(f).strip()]
    if not project_id or not clean:
        return None

    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT summary_text FROM project_memory WHERE project_id = ?",
            (project_id,),
        ) as cur:
            row = await cur.fetchone()
    existing = (row[0] if row else "") or ""

    block_lines = [f"• [{source_label}] {f}" for f in clean[:10]]
    block = "\n".join(block_lines)
    if block in existing:
        return existing

    header = "\n\n## Achados de fontes externas\n"
    if "## Achados de fontes externas" in existing:
        combined = existing.rstrip() + "\n" + block
    else:
        combined = (existing.rstrip() + header + block).strip()
    if len(combined) > SUMMARY_MAX_CHARS:
        combined = combined[: SUMMARY_MAX_CHARS - 1] + "…"
    await upsert_project_memory(project_id, combined)
    return combined


async def synthesize_all_active_projects() -> int:
    """Periodic job: walk projects with recent chat activity."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """SELECT DISTINCT project_id FROM chat_chunks
               WHERE project_id IS NOT NULL
               ORDER BY created_at DESC LIMIT 50"""
        ) as cur:
            rows = await cur.fetchall()
    count = 0
    for (pid,) in rows:
        try:
            out = await maybe_synthesize_project_memory(pid)
            if out:
                count += 1
        except Exception as e:
            logger.error("[project_memory] synthesis failed for %s:", pid, exc_info=e)
    return count
