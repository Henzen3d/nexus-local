"""
Project History Retrieval — Consulta verificável ao histórico de conversas do projeto.

Responsabilidades:
  - Distinguir pedidos de listagem ("quais perguntas eu já fiz nas outras conversas?")
    de pedidos temáticos ("o que decidimos sobre X?").
  - Consultar diretamente `messages` JOIN `conversations` respeitando vínculo vigente
    (`c.project_id`, `c.user_id`) e excluindo a conversa atual e a pergunta atual.
  - Suportar paginação determinística sem duplicatas ("Mostrando X de Y") e continuação.
  - Prover fallback lexical quando embeddings/vetores estiverem indisponíveis ou incompletos.
  - Distinguir explicitamente "não há outras conversas", "busca parcial" e "nenhuma correspondência".
  - Classificar mensagens do usuário entre pergunta e pedido/comando quando ambíguo.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Optional

import aiosqlite

from backend.database import DB_PATH
from backend.projects.vector_store import _lexical_score, _tokenize

_LISTING_PATTERNS = (
    r"\bquais?\s+(?:as\s+)?perguntas?\b",
    r"\bo\s+que\s+(?:eu\s+)?(?:ja|já)\s+perguntei\b",
    r"\bminhas\s+perguntas\b",
    r"\bperguntas\s+(?:anteriores|passadas|feitas|das\s+outras\s+conversas|em\s+outras\s+conversas|deste\s+projeto|desse\s+projeto)\b",
    r"\blist(?:e|ar)\s+(?:as\s+)?(?:minhas\s+)?perguntas\b",
    r"\bhistorico\s+de\s+perguntas\b",
    r"\btodas?\s+as\s+perguntas\b",
    r"\bwhat\s+questions\s+have\s+i\s+asked\b",
    r"\blist\s+my\s+(?:previous\s+)?questions\b",
    r"\bother\s+conversations?\s+questions\b",
)

_CONTINUATION_PATTERNS = (
    r"\bcontinu(?:e|ar)\b",
    r"\bmostre\s+(?:o\s+restante|mais|as\s+pr[oó]ximas)\b",
    r"\bpr[oó]ximas?\s+perguntas\b",
    r"\bver\s+mais\s+perguntas\b",
    r"\bshow\s+more\b",
    r"\bnext\s+questions\b",
)

_HISTORY_TOPIC_PATTERNS = (
    r"\boutras?\s+conversas?\b",
    r"\boutro\s+chat\b",
    r"\boutros\s+chats\b",
    r"\bo\s+que\s+(?:n[oó]s\s+)?decidimos\b",
    r"\bdecidido\s+(?:sobre|antes|anteriormente)\b",
    r"\bqual\s+foi\s+a\s+decis[aã]o\b",
    r"\bconversas?\s+(?:anteriores|passadas|do\s+projeto)\b",
    r"\bno\s+hist[oó]rico\s+do\s+projeto\b",
    r"\bj[aá]\s+(?:conversamos|falamos|discutimos|perguntamos)\b",
    r"\b(?:de\s+)?onde\s+paramos\b",
    r"\bem\s+que\s+p[eé]\b",
    r"\bretom(?:e|ar)\b",
    r"\bpr[oó]ximo\s+passo\b",
    r"\bpend[eê]ncias?\b",
    r"\bother\s+chats?\b",
    r"\bother\s+conversations?\b",
    r"\bwhat\s+did\s+we\s+decide\b",
    r"\bwhere\s+did\s+we\s+leave\s+off\b",
    r"\bnext\s+step\b",
)

_INTERROGATIVE_PREFIXES = (
    "qual ", "quais ", "como ", "quando ", "onde ", "por que ", "porque ",
    "quem ", "o que ", "quanto ", "quantos ", "quantas ", "pode ", "tem ",
    "existe ", "há ", "será ", "what ", "which ", "how ", "when ", "where ",
    "why ", "who ", "can ", "is ", "are ", "do ", "does ", "did ",
)


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def classify_history_intent(
    query: str,
    conversation_history: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Classifica se a consulta pede listagem de perguntas, continuação ou busca temática no histórico."""
    raw = (query or "").strip()
    norm = _strip_accents(raw).lower()

    is_listing = any(re.search(pat, norm) for pat in _LISTING_PATTERNS)
    is_continuation = any(re.search(pat, norm) for pat in _CONTINUATION_PATTERNS)
    is_history_topic = any(re.search(pat, norm) for pat in _HISTORY_TOPIC_PATTERNS)

    next_offset = 0
    if is_continuation and conversation_history:
        # Detecta marcador de paginação em mensagens anteriores da mesma conversa
        for msg in reversed(conversation_history):
            if msg.get("role") != "assistant":
                continue
            content = str(msg.get("content") or "")
            # Ex: "Mostrando 5 de 12" ou "próximo_offset=5" ou "(itens 1–5 de 12)"
            m_range = re.search(r"itens?\s+\d+\s*[–-]\s*(\d+)\s+de\s+(\d+)", content, flags=re.IGNORECASE)
            if m_range:
                next_offset = int(m_range.group(1))
                is_listing = True
                break
            m_shown = re.search(r"Mostrando\s+(\d+)\s+de\s+(\d+)", content, flags=re.IGNORECASE)
            if m_shown:
                next_offset = int(m_shown.group(1))
                is_listing = True
                break

    is_resumption = bool(is_continuation and not is_listing)
    if is_listing:
        mode = "listing"
    elif is_history_topic or is_resumption:
        mode = "thematic_history"
    else:
        mode = "general"

    return {
        "mode": mode,
        "history_requested": is_listing or is_history_topic or is_resumption,
        "is_listing": is_listing,
        "is_continuation": is_continuation,
        "is_resumption": is_resumption,
        "offset": max(0, next_offset),
    }


def classify_user_utterance_kind(text: str) -> str:
    """Classifica uma mensagem do usuário em 'pergunta' ou 'pedido/comando' quando ambígua."""
    clean = (text or "").strip()
    if not clean:
        return "pedido/comando"
    if clean.startswith("/"):
        return "pedido/comando"
    if "?" in clean:
        return "pergunta"
    lowered = clean.lower()
    if any(lowered.startswith(p) for p in _INTERROGATIVE_PREFIXES):
        return "pergunta"
    return "pedido/comando"


@dataclass
class SiblingListingResult:
    total_questions: int = 0
    total_conversations: int = 0
    shown_count: int = 0
    offset: int = 0
    has_more: bool = False
    next_offset: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)
    grouped_conversations: list[dict[str, Any]] = field(default_factory=list)
    status_label: str = "ok"  # ok | no_other_conversations


async def fetch_sibling_user_questions(
    project_id: str,
    user_id: Optional[str],
    *,
    exclude_conversation_id: Optional[str] = None,
    exclude_message_id: Optional[str] = None,
    offset: int = 0,
    limit: int = 20,
    db_path: Optional[str] = None,
) -> SiblingListingResult:
    """
    Lista mensagens de papel `user` em outras conversas vinculadas ao projeto e ao dono.
    Inclui perguntas sem resposta, ordenadas por data com desempate estável por rowid,
    agrupadas por conversa e com contagem exata no banco.
    """
    db_path = str(db_path or DB_PATH)
    if not project_id:
        return SiblingListingResult(status_label="no_other_conversations")

    where_clauses = [
        "c.project_id = ?",
        "p.archived = 0",
        "m.role = 'user'",
        "m.content IS NOT NULL",
        "TRIM(m.content) != ''",
        # Etapa 03: pergunta de turno sem memória pessoal não é listada como
        # contexto aprendido em conversas irmãs.
        "COALESCE(m.memory_eligible, 1) <> 0",
        "COALESCE(m.kind, '') <> 'proactive'",
    ]
    params: list[Any] = [project_id]

    if user_id is not None:
        where_clauses.append("c.user_id = ?")
        where_clauses.append("p.user_id = ?")
        params.extend([user_id, user_id])
    if exclude_conversation_id:
        where_clauses.append("c.id != ?")
        params.append(exclude_conversation_id)
    if exclude_message_id:
        where_clauses.append("m.id != ?")
        params.append(exclude_message_id)

    where_sql = " AND ".join(where_clauses)

    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row

        # Verifica se existem outras conversas no projeto (mesmo sem mensagens)
        conv_where = ["c.project_id = ?", "p.archived = 0"]
        conv_params: list[Any] = [project_id]
        if user_id is not None:
            conv_where.extend(["c.user_id = ?", "p.user_id = ?"])
            conv_params.extend([user_id, user_id])
        if exclude_conversation_id:
            conv_where.append("c.id != ?")
            conv_params.append(exclude_conversation_id)

        async with db.execute(
            f"""SELECT COUNT(DISTINCT c.id)
                FROM conversations c
                JOIN projects p ON p.id = c.project_id
                WHERE {' AND '.join(conv_where)}""",
            conv_params,
        ) as cur:
            sibling_conv_total = int((await cur.fetchone())[0] or 0)

        async with db.execute(
            f"""SELECT m.id AS message_id,
                       m.conversation_id,
                       c.title AS conversation_title,
                       c.updated_at AS conversation_updated_at,
                       m.content,
                       m.created_at,
                       m.rowid AS msg_rowid,
                       EXISTS (
                           SELECT 1 FROM messages a
                           WHERE a.conversation_id = m.conversation_id
                             AND a.role = 'assistant'
                             AND a.rowid > m.rowid
                       ) AS has_reply
                FROM messages m
                JOIN conversations c ON c.id = m.conversation_id
                JOIN projects p ON p.id = c.project_id
                WHERE {where_sql}
                ORDER BY m.created_at ASC, m.rowid ASC""",
            params,
        ) as cur:
            rows = await cur.fetchall()

    total_questions = len(rows)
    if total_questions == 0:
        return SiblingListingResult(
            total_questions=0,
            total_conversations=sibling_conv_total,
            status_label="no_other_conversations" if sibling_conv_total == 0 else "no_questions_found",
        )

    safe_offset = max(0, min(offset, total_questions))
    safe_limit = max(1, min(limit, 100))
    sliced = rows[safe_offset : safe_offset + safe_limit]

    items: list[dict[str, Any]] = []
    by_conv: dict[str, dict[str, Any]] = {}
    conv_ids_all = {r["conversation_id"] for r in rows}

    for idx_in_total, r in enumerate(sliced, start=safe_offset + 1):
        content = (r["content"] or "").strip()
        kind = classify_user_utterance_kind(content)
        conv_id = r["conversation_id"]
        conv_title = (r["conversation_title"] or "Conversa sem título").strip()
        item = {
            "index": idx_in_total,
            "message_id": r["message_id"],
            "conversation_id": conv_id,
            "conversation_title": conv_title,
            "author_role": "user",
            "utterance_kind": kind,
            "content": content,
            "created_at": r["created_at"],
            "has_reply": bool(r["has_reply"]),
        }
        items.append(item)
        if conv_id not in by_conv:
            by_conv[conv_id] = {
                "conversation_id": conv_id,
                "conversation_title": conv_title,
                "updated_at": r["conversation_updated_at"],
                "items": [],
            }
        by_conv[conv_id]["items"].append(item)

    shown_count = len(items)
    next_offset = safe_offset + shown_count
    has_more = next_offset < total_questions

    return SiblingListingResult(
        total_questions=total_questions,
        total_conversations=len(conv_ids_all),
        shown_count=shown_count,
        offset=safe_offset,
        has_more=has_more,
        next_offset=next_offset,
        items=items,
        grouped_conversations=list(by_conv.values()),
        status_label="ok",
    )


def format_sibling_listing_block(listing: SiblingListingResult) -> str:
    """Formata a listagem de perguntas do banco com contagem exata e paginação sem duplicatas."""
    if listing.status_label == "no_other_conversations":
        return (
            "## Histórico de Perguntas em Outras Conversas do Projeto\n"
            "Estado: não há outras conversas vinculadas a este projeto.\n"
            "Informe objetivamente ao usuário que ainda não existem outras conversas neste projeto além do chat atual."
        )
    if listing.total_questions == 0:
        return (
            "## Histórico de Perguntas em Outras Conversas do Projeto\n"
            f"Estado: existem {listing.total_conversations} outra(s) conversa(s) neste projeto, "
            "porém nenhuma mensagem do usuário foi encontrada."
        )

    start_n = listing.offset + 1
    end_n = listing.offset + listing.shown_count
    lines = [
        "## Perguntas e Pedidos em Outras Conversas do Projeto (Consulta Direta ao Banco)",
        f"Contagem exata no banco: {listing.total_questions} mensagem(ns) do usuário em {listing.total_conversations} conversa(s).",
        f"Mostrando {listing.shown_count} de {listing.total_questions} (itens {start_n}–{end_n}).",
        "INSTRUÇÃO OBRIGATÓRIA:",
        "- Liste fielmente os itens abaixo mantendo a conversa de origem, a data, se é pergunta ou pedido/comando e se houve resposta.",
        "- NUNCA estime ou altere o total calculado pelo banco.",
        "- Se houver mais itens além dos mostrados, informe exatamente \"Mostrando "
        f"{end_n} de {listing.total_questions}\" (ou \"Mostrando {listing.shown_count} de {listing.total_questions}, itens {start_n}–{end_n}\") "
        "e convide o usuário a pedir para continuar sem repetir os anteriores.",
    ]

    for grp in listing.grouped_conversations:
        lines.append(f"\n### Conversa: «{grp['conversation_title']}» (id={grp['conversation_id']})")
        for item in grp["items"]:
            reply_note = "respondida" if item["has_reply"] else "sem resposta"
            lines.append(
                f"- [#{item['index']} | {item['utterance_kind']} | {reply_note} | {item['created_at']} | msg_id={item['message_id']}] "
                f"{item['content']}"
            )

    if listing.has_more:
        lines.append(
            f"\nPaginação: restam {listing.total_questions - end_n} item(ns). "
            f"Próximo offset: {listing.next_offset}."
        )
    return "\n".join(lines)


async def get_sibling_chat_coverage(
    project_id: str,
    user_id: Optional[str],
    *,
    exclude_conversation_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """Verifica quantas conversas irmãs existem e se o índice vetorial está completo."""
    db_path = str(db_path or DB_PATH)
    if not project_id:
        return {
            "sibling_conversations": 0,
            "eligible_user_messages": 0,
            "indexed_chunks": 0,
            "embedded_chunks": 0,
            "is_index_complete": True,
        }

    conv_where = ["c.project_id = ?", "p.archived = 0"]
    params: list[Any] = [project_id]
    if user_id is not None:
        conv_where.extend(["c.user_id = ?", "p.user_id = ?"])
        params.extend([user_id, user_id])
    if exclude_conversation_id:
        conv_where.append("c.id != ?")
        params.append(exclude_conversation_id)

    where_sql = " AND ".join(conv_where)

    async with aiosqlite.connect(db_path) as db:
        async with db.execute(
            f"""SELECT COUNT(DISTINCT c.id)
                FROM conversations c
                JOIN projects p ON p.id = c.project_id
                WHERE {where_sql}""",
            params,
        ) as cur:
            sibling_convs = int((await cur.fetchone())[0] or 0)

        async with db.execute(
            f"""SELECT COUNT(m.id)
                FROM messages m
                JOIN conversations c ON c.id = m.conversation_id
                JOIN projects p ON p.id = c.project_id
                WHERE {where_sql} AND m.role = 'user' AND TRIM(COALESCE(m.content, '')) != ''
                  AND COALESCE(m.memory_eligible, 1) <> 0
                  AND COALESCE(m.kind, '') <> 'proactive'""",
            params,
        ) as cur:
            eligible_msgs = int((await cur.fetchone())[0] or 0)

        async with db.execute(
            f"""SELECT COUNT(DISTINCT cc.user_message_id),
                       COUNT(DISTINCT CASE WHEN cc.embedding IS NOT NULL THEN cc.user_message_id END)
                FROM chat_chunks cc
                JOIN conversations c ON c.id = cc.chat_session_id
                JOIN projects p ON p.id = c.project_id
                LEFT JOIN messages um ON um.id = cc.user_message_id
                LEFT JOIN messages am ON am.id = cc.assistant_message_id
                WHERE {where_sql} AND c.project_id = cc.project_id AND cc.user_message_id IS NOT NULL
                  AND COALESCE(um.memory_eligible, 1) <> 0
                  AND COALESCE(am.memory_eligible, 1) <> 0
                  AND COALESCE(um.kind, '') <> 'proactive'
                  AND COALESCE(am.kind, '') <> 'proactive'""",
            params,
        ) as cur:
            row = await cur.fetchone()
            indexed_chunks = int((row[0] if row else 0) or 0)
            embedded_chunks = int((row[1] if row else 0) or 0)

    is_complete = (eligible_msgs == 0) or (indexed_chunks >= eligible_msgs and embedded_chunks >= eligible_msgs)
    return {
        "sibling_conversations": sibling_convs,
        "eligible_user_messages": eligible_msgs,
        "indexed_chunks": indexed_chunks,
        "embedded_chunks": embedded_chunks,
        "is_index_complete": is_complete,
    }


async def search_chat_messages_fallback(
    project_id: str,
    query: str,
    user_id: Optional[str] = None,
    *,
    exclude_conversation_id: Optional[str] = None,
    exclude_message_id: Optional[str] = None,
    top_k: int = 5,
    max_scan_messages: int = 400,
    include_recent_if_no_match: bool = False,
    db_path: Optional[str] = None,
) -> list[dict[str, Any]]:
    """
    Busca lexical direta em `messages` no mesmo escopo do projeto quando vetores
    faltarem, estiverem incompletos ou não retornarem resultados.
    Carrega a mensagem completa e sua vizinhança imediata (pergunta + resposta).
    Respeita dono, projeto, limite de leitura e exclusão da mensagem corrente.
    """
    db_path = str(db_path or DB_PATH)
    if not project_id:
        return []

    q_tokens = _tokenize(query)

    where_clauses = [
        "c.project_id = ?",
        "p.archived = 0",
        "m.content IS NOT NULL",
        "TRIM(m.content) != ''",
        # Etapa 03: fallback lexical não ressuscita turno sem memória pessoal.
        "COALESCE(m.memory_eligible, 1) <> 0",
        "COALESCE(m.kind, '') <> 'proactive'",
    ]
    params: list[Any] = [project_id]
    if user_id is not None:
        where_clauses.extend(["c.user_id = ?", "p.user_id = ?"])
        params.extend([user_id, user_id])
    if exclude_conversation_id:
        where_clauses.append("c.id != ?")
        params.append(exclude_conversation_id)
    if exclude_message_id:
        where_clauses.append("m.id != ?")
        params.append(exclude_message_id)

    where_sql = " AND ".join(where_clauses)
    scan_limit = max(20, min(int(max_scan_messages), 1000))

    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT m.id AS message_id,
                       m.conversation_id,
                       c.title AS conversation_title,
                       m.role,
                       m.content,
                       m.created_at,
                       m.rowid AS msg_rowid
                FROM messages m
                JOIN conversations c ON c.id = m.conversation_id
                JOIN projects p ON p.id = c.project_id
                WHERE {where_sql}
                ORDER BY m.created_at DESC, m.rowid DESC
                LIMIT ?""",
            [*params, scan_limit],
        ) as cur:
            all_rows = [dict(r) for r in await cur.fetchall()]
    all_rows.reverse()  # restaura ordem cronológica dentro da janela limitada

    if not all_rows:
        return []

    # Agrupa por conversa para carregar vizinhança (pergunta <-> resposta)
    by_conv: dict[str, list[dict[str, Any]]] = {}
    for row in all_rows:
        by_conv.setdefault(row["conversation_id"], []).append(row)

    scored: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for conv_id, msgs in by_conv.items():
        for idx, m in enumerate(msgs):
            content = (m["content"] or "").strip()
            score = _lexical_score(q_tokens, content) if q_tokens else 0.0
            if q_tokens and score <= 0.0:
                continue

            # Monta contexto completo com vizinho imediato do mesmo chat
            author_role = m["role"]
            conv_title = (m["conversation_title"] or "Conversa sem título").strip()
            pair_lines = []
            anchor_id = m["message_id"]

            if author_role == "user":
                pair_lines.append(f"[Usuário | {m['created_at']}]: {content}")
                if idx + 1 < len(msgs) and msgs[idx + 1]["role"] == "assistant":
                    nxt = msgs[idx + 1]
                    pair_lines.append(f"[Assistente | {nxt['created_at']}]: {(nxt['content'] or '').strip()}")
            elif author_role == "assistant":
                if idx - 1 >= 0 and msgs[idx - 1]["role"] == "user":
                    prv = msgs[idx - 1]
                    pair_lines.append(f"[Usuário | {prv['created_at']}]: {(prv['content'] or '').strip()}")
                    anchor_id = prv["message_id"]
                pair_lines.append(f"[Assistente | {m['created_at']}]: {content}")
            else:
                pair_lines.append(f"[{author_role} | {m['created_at']}]: {content}")

            pair_key = (conv_id, anchor_id)
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)

            chunk_text = "\n".join(pair_lines)
            scored.append({
                "id": f"msg-{m['message_id']}",
                "message_id": m["message_id"],
                "conversation_id": conv_id,
                "conversation_title": conv_title,
                "author_role": author_role,
                "created_at": m["created_at"],
                "chunk_text": chunk_text,
                "score": score,
                "source": "chat_lexical_fallback",
            })

    # Ordena por relevância, e em caso de empate por data mais recente primeiro para destacar correções
    scored.sort(key=lambda x: (-x["score"], -(len(x["created_at"] or "")), x["created_at"] or "", -int(x.get("score") == 0)))
    # Re-ordena top_k cronologicamente para expor evolução/correções de decisões
    if not scored and include_recent_if_no_match:
        for conv_id, msgs in by_conv.items():
            for idx, m in enumerate(msgs):
                content = (m["content"] or "").strip()
                author_role = m["role"]
                conv_title = (m["conversation_title"] or "Conversa sem título").strip()
                pair_lines = []
                anchor_id = m["message_id"]
                if author_role == "user":
                    pair_lines.append(f"[Usuário | {m['created_at']}]: {content}")
                    if idx + 1 < len(msgs) and msgs[idx + 1]["role"] == "assistant":
                        nxt = msgs[idx + 1]
                        pair_lines.append(f"[Assistente | {nxt['created_at']}]: {(nxt['content'] or '').strip()}")
                elif author_role == "assistant":
                    if idx - 1 >= 0 and msgs[idx - 1]["role"] == "user":
                        prv = msgs[idx - 1]
                        pair_lines.append(f"[Usuário | {prv['created_at']}]: {(prv['content'] or '').strip()}")
                        anchor_id = prv["message_id"]
                    pair_lines.append(f"[Assistente | {m['created_at']}]: {content}")
                else:
                    pair_lines.append(f"[{author_role} | {m['created_at']}]: {content}")
                pair_key = (conv_id, anchor_id)
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                scored.append({
                    "id": f"msg-{m['message_id']}",
                    "message_id": m["message_id"],
                    "conversation_id": conv_id,
                    "conversation_title": conv_title,
                    "author_role": author_role,
                    "created_at": m["created_at"],
                    "chunk_text": "\n".join(pair_lines),
                    "score": 0.15,
                    "source": "chat_recent_fallback",
                    "_rowid": int(m.get("msg_rowid") or 0),
                })
        scored.sort(key=lambda x: (x.get("created_at") or "", int(x.get("_rowid") or 0)), reverse=True)

    top = scored[: max(1, top_k)]
    for item in top:
        item.pop("_rowid", None)
    top.sort(key=lambda x: (x["created_at"] or "", x["message_id"]))
    return top
