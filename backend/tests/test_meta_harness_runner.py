"""Runner Meta-Harness — etapa 01 (avaliação e linha de base).

Executa os casos versionados de ``fixtures/meta_harness/cases_v1.json``
(split ``dev``) contra pontos de entrada reais do produto, com provedores
falsos, relógio determinístico, SQLite descartável por caso e rede externa
bloqueada. Filtro por caso: ``-k mh_trivial_pt``. Exportação opcional:
``META_HARNESS_EXPORT_DIR=<dir>`` grava manifest.json + records.jsonl +
summary.md ao fim da sessão (fora dos arquivos rastreados).

O caso ``mh_ws_real_pt`` (WebSocket autenticado real via TestClient) é um
teste separado porque exige cliente síncrono; o seu registo exportado contém
apenas tipos de frame e contagens — nunca ids, texto ou prompts.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import time
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from backend import database as dbmod
from backend.routers import chat as chat_router
from backend.tests import meta_harness_core as core
from backend.tests.meta_harness_executors import error_record, execute_case, ws_record

REPO_ROOT = Path(__file__).resolve().parents[2]
SPLIT = os.environ.get("META_HARNESS_SPLIT", "dev")
RESERVED_PATH = os.environ.get("META_HARNESS_RESERVED_PATH")
CASES_META = core.load_cases(SPLIT, reserved_path=RESERVED_PATH)
CASES = [{**c, "split": SPLIT} for c in CASES_META["cases"]]
CASE_BY_ID = {c["id"]: c for c in CASES}
RECORDS: list[dict] = []
# Tempos reais de relógio monotônico (saída separada dos registros determinísticos).
# t_status = primeiro status visível; t_text = primeiro texto visível; t_terminal = evento terminal.
# nulos quando não há frame real observável (executores determinísticos com FakeClock).
PERFORMANCE: list[dict] = []

WS_CASE = {
    "id": "mh_ws_real_pt",
    "category": "ws_contract",
    "language": "pt-BR",
    "split": SPLIT,
}


@pytest.fixture(scope="session", autouse=True)
def _mh_session_export():
    yield
    out = os.environ.get("META_HARNESS_EXPORT_DIR")
    if out:
        manifest = core.build_manifest(list(RECORDS), CASES_META, REPO_ROOT)
        paths = core.write_export(Path(out), list(RECORDS), manifest, CASES_META)
        # Write performance.jsonl if available
        if PERFORMANCE:
            perf_path = Path(out) / "performance.jsonl"
            with open(perf_path, "w", encoding="utf-8") as f:
                for p in PERFORMANCE:
                    f.write(json.dumps(p, ensure_ascii=False) + "\n")
        print(f"\n[meta-harness] exportado para {paths['summary'].parent}")


@pytest.fixture(autouse=True)
def _mh_offline_guard(monkeypatch):
    """Bloqueia chamadas externas e desliga workers/integradores do turno.

    Loopback é liberado apenas para a plumbing do asyncio (self-pipe do
    Proactor) e do TestClient; qualquer outro destino levanta erro. Os fakes
    do runner nunca discam serviços em loopback.
    """
    real_connect = socket.socket.connect
    real_create = socket.create_connection
    loopback = {"127.0.0.1", "::1", "localhost"}

    def _is_loopback(address):
        try:
            return str(address[0]) in loopback
        except Exception:
            return False

    def _guarded_connect(self_sock, address):
        if _is_loopback(address):
            return real_connect(self_sock, address)
        raise AssertionError("chamada externa bloqueada no runner meta-harness (offline)")

    def _guarded_create(address, *args, **kwargs):
        if _is_loopback(address):
            return real_create(address, *args, **kwargs)
        raise AssertionError("chamada externa bloqueada no runner meta-harness (offline)")

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket, "create_connection", _guarded_create)
    monkeypatch.setattr(chat_router, "run_post_turn_indexing", AsyncMock())
    monkeypatch.setattr(
        "backend.metrics.task_benchmark_manager.record_task_async", AsyncMock(), raising=False,
    )
    yield


@pytest.mark.parametrize("case_id", [c["id"] for c in CASES], ids=[c["id"] for c in CASES])
async def test_meta_harness_case(case_id, tmp_path):
    case = CASE_BY_ID[case_id]
    try:
        record = await execute_case(case, tmp_path / "case")
    except Exception as exc:  # o export continua utilizável mesmo com a falha
        RECORDS.append(error_record(case))
        raise AssertionError(f"executor do caso {case_id} falhou: {type(exc).__name__}: {exc}") from exc
    RECORDS.append(record)
    # Performance: determinísticos não têm frames reais observáveis (FakeClock)
    PERFORMANCE.append({
        "case_id": case["id"],
        "t_status_ms": None,
        "t_text_ms": None,
        "t_terminal_ms": None,
        "clock": "monotonic",
    })
    assert record["result"] == "pass", (
        f"{case_id}: decisão={record['decision']} (esperado {case['expect']['decision']}), "
        f"calls={record['calls']} (esperado {case['expect'].get('calls')}), "
        f"estágios={[e['stage'] for e in record['events']]} (esperado {case['expect']['event_stages']})"
    )


@pytest.fixture
async def mh_ws_env(monkeypatch):
    await dbmod.init_db()
    chat_router._user_sockets.clear()
    user_id = f"mh-ws-{uuid.uuid4().hex[:8]}"
    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        await db.commit()
    finally:
        await db.close()
    calls = {"provider": 0}

    async def fake_resolve_and_stream(ws, db_, conversation_id, uid, model_id, provider_id, history, *args, **kwargs):
        calls["provider"] += 1
        await ws.send_json({"type": "stream_start", "conversation_id": conversation_id})
        await ws.send_json({"type": "token", "content": "Olá! Como posso ajudar?"})
        return "Olá! Como posso ajudar?", None, model_id, provider_id

    monkeypatch.setattr(chat_router, "resolve_and_stream", fake_resolve_and_stream)
    yield {"user_id": user_id, "calls": calls}
    chat_router._user_sockets.clear()


def test_meta_harness_ws_real_pt(mh_ws_env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import time as _time  # Use time.monotonic for real timing

    from backend.auth import create_access_token

    token = create_access_token(mh_ws_env["user_id"], mh_ws_env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    frames: list[dict] = []
    # Capture real monotonic timing for first status, first text, terminal event
    t0 = _time.monotonic()
    t_status = t_text = t_terminal = None
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            frames.append({"type": "ready"})
            ws.send_json({
                "conversation_id": None,
                "message": "oi, tudo bem?",
                "model_id": "fake/model",
                "provider_id": "fake",
                "use_memory": False,
                "fusion": False,
            })
            for _ in range(40):
                frame = ws.receive_json()
                frames.append(frame)
                # Primeiro status: ready ou stream_start
                if t_status is None and frame.get("type") in ("stream_start", "ready"):
                    t_status = _time.monotonic()
                # Primeiro texto visível: token
                if t_text is None and frame.get("type") == "token":
                    t_text = _time.monotonic()
                if frame.get("type") == "stream_end":
                    t_terminal = _time.monotonic()
                    break
        _wait_no_aiosqlite_threads()

    # Register performance data
    PERFORMANCE.append({
        "case_id": WS_CASE["id"],
        "t_status_ms": None if t_status is None else round((t_status - t0) * 1000, 3),
        "t_text_ms": None if t_text is None else round((t_text - t0) * 1000, 3),
        "t_terminal_ms": None if t_terminal is None else round((t_terminal - t0) * 1000, 3),
        "clock": "monotonic",
    })

    conv_id = next((f.get("conversation_id") for f in frames if f.get("type") == "stream_end"), None)
    _wait_until(
        lambda: _count_assistants_sync(conv_id) == 1,
        desc="uma resposta persistida no turno WS real",
    )
    persisted = _count_assistants_sync(conv_id)
    record = ws_record(WS_CASE, [f.get("type", "") for f in frames], mh_ws_env["calls"]["provider"], persisted)
    RECORDS.append(record)
    assert record["result"] == "pass", f"frames={[f.get('type') for f in frames]} persistidos={persisted}"


def _collect_until_terminal(ws, limit=60):
    frames = []
    for _ in range(limit):
        frame = ws.receive_json()
        frames.append(frame)
        if frame.get("type") == "stream_end":
            break
    return frames


def _sync_scalar(sql, params=()):
    """Consulta síncrona somente-leitura no SQLite descartável dos testes.

    Evita ``asyncio.run`` no cliente (loop extra fechando com operações
    aiosqlite em voo) e permite sincronizar com o loop do servidor."""
    import sqlite3

    conn = sqlite3.connect(f"file:{dbmod.DB_PATH}?mode=ro", uri=True, timeout=5.0)
    try:
        row = conn.execute(sql, params).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _wait_until(predicate, timeout=10.0, interval=0.02, desc="condição"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"timeout de {timeout}s aguardando {desc}")


def _turn_status(user_id, request_id):
    return _sync_scalar(
        "SELECT status FROM chat_turn_state WHERE user_id = ? AND request_id = ?",
        (user_id, request_id),
    )


def _count_assistants_sync(conversation_id):
    return int(
        _sync_scalar(
            "SELECT COUNT(*) FROM messages WHERE role = 'assistant' "
            "AND conversation_id = ? AND content LIKE '%Como posso ajudar%'",
            (conversation_id,),
        )
        or 0
    )


def _assert_no_second_terminal(ws, settle_s=0.5, timeout_s=5.0):
    """Observa frames APÓS o primeiro terminal: drena até ``pong`` (resposta
    ao ping enviado DEPOIS do terminal) e por mais ``settle_s``; um segundo
    ``stream_end`` em qualquer ponto falha o teste. O receptor roda em thread
    com exceções engolidas — o fechamento do socket ao sair do contexto a
    encerra sem vazar exceção de thread."""
    import threading

    collected: list[dict] = []
    lock = threading.Lock()

    def _recv_loop():
        try:
            while True:
                frame = ws.receive_json()
                with lock:
                    collected.append(frame)
        except Exception:
            return

    thread = threading.Thread(target=_recv_loop, daemon=True)
    thread.start()
    ws.send_json({"type": "ping"})

    def _saw_pong():
        with lock:
            return any(f.get("type") == "pong" for f in collected)

    _wait_until(_saw_pong, timeout=timeout_s, desc="pong após o terminal")
    # Janela adicional: um terminal duplicado atrasado ainda seria observado.
    deadline = time.monotonic() + settle_s
    while time.monotonic() < deadline:
        with lock:
            terminals = [f for f in collected if f.get("type") == "stream_end"]
        assert not terminals, f"segundo evento terminal observado: {terminals}"
        time.sleep(0.02)
    with lock:
        terminals = [f for f in collected if f.get("type") == "stream_end"]
    assert not terminals, f"segundo evento terminal observado: {terminals}"


def _wait_no_aiosqlite_threads(timeout=10.0):
    """Sincroniza o fim das conexões aiosqlite do servidor antes de fechar o
    TestClient. A conexão ``db`` do handler WS (``websocket_chat``) é fechada
    no ``finally``; se o portal encerrar o loop antes dessa entrega, a thread
    aiosqlite sobrevivente chama ``call_soon_threadsafe`` num loop fechado
    (``PytestUnhandledThreadExceptionWarning`` no teste seguinte). Aguardar o
    término dessas threads — ainda com o loop aberto — é o ponto explícito
    de sincronização do ciclo de vida."""
    import threading

    import aiosqlite.core as _aio_core

    def _alive():
        return [
            t for t in threading.enumerate()
            if isinstance(t, _aio_core.Connection) and t.is_alive()
        ]

    _wait_until(lambda: not _alive(), timeout=timeout, desc="threads aiosqlite encerradas")


def test_meta_harness_ws_cancel_single_terminal(mh_ws_env, monkeypatch):
    """Cancelamento via stop_turn: exatamente um evento terminal (cancelled)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.auth import create_access_token

    async def slow_stream(ws, db_, conversation_id, uid, model_id, provider_id, history, *args, **kwargs):
        mh_ws_env["calls"]["provider"] += 1
        await ws.send_json({"type": "stream_start", "conversation_id": conversation_id})
        await asyncio.sleep(10)
        await ws.send_json({"type": "token", "content": "nunca deve aparecer"})
        return "nunca deve aparecer", None, model_id, provider_id

    monkeypatch.setattr(chat_router, "resolve_and_stream", slow_stream)
    token = create_access_token(mh_ws_env["user_id"], mh_ws_env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    req_id = "mh-cancel-req-1"
    turn_id = "mh-cancel-turn-1"
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            ws.send_json({
                "request_id": req_id,
                "turn_id": turn_id,
                "conversation_id": None,
                "message": "oi, tudo bem?",
                "model_id": "fake/model",
                "provider_id": "fake",
                "use_memory": False,
                "fusion": False,
            })
            started = False
            for _ in range(30):
                frame = ws.receive_json()
                if frame.get("type") == "stream_start":
                    started = True
                    break
            assert started, "stream_start não observado antes do cancelamento"
            ws.send_json({"type": "stop_turn", "request_id": req_id, "turn_id": turn_id})
            frames = _collect_until_terminal(ws)
            # Unicidade observável: nenhum segundo terminal após o primeiro,
            # e sincronização explícita com o fim do turno supervisionado
            # antes de fechar o cliente (loop do portal).
            _assert_no_second_terminal(ws)
            _wait_until(
                lambda: _turn_status(mh_ws_env["user_id"], req_id) == "stopped",
                desc="chat_turn_state=stopped após cancelamento",
            )
        _wait_no_aiosqlite_threads()
    terminals = [f for f in frames if f.get("type") == "stream_end"]
    assert len(terminals) == 1, f"esperado 1 terminal, frames={[f.get('type') for f in frames]}"
    assert terminals[0].get("outcome") == "cancelled"


def test_meta_harness_ws_retry_persists_once(mh_ws_env):
    """Retry/reconexão com mesmo request_id: provedor chamado uma vez e
    exatamente uma resposta de assistente persistida."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.auth import create_access_token

    token = create_access_token(mh_ws_env["user_id"], mh_ws_env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    payload = {
        "request_id": "mh-retry-req-1",
        "turn_id": "mh-retry-turn-1",
        "conversation_id": None,
        "message": "oi, tudo bem?",
        "model_id": "fake/model",
        "provider_id": "fake",
        "use_memory": False,
        "fusion": False,
    }
    conv_id_holder = {}
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}
            ws.send_json(dict(payload))
            first = _collect_until_terminal(ws)
            first_terminals = [f for f in first if f.get("type") == "stream_end"]
            conv_id_holder["id"] = first_terminals[0].get("conversation_id")
            assert len(first_terminals) == 1 and first_terminals[0].get("outcome") == "success"
            # Retry idempotente: mesmo request_id não deve gerar novo turno.
            ws.send_json(dict(payload))
            second = _collect_until_terminal(ws)
            second_terminals = [f for f in second if f.get("type") == "stream_end"]
            assert len(second_terminals) == 1, f"retry: frames={[f.get('type') for f in second]}"
            assert second_terminals[0].get("outcome") == "success"
            _assert_no_second_terminal(ws)
            _wait_until(
                lambda: _turn_status(mh_ws_env["user_id"], payload["request_id"]) == "completed",
                desc="chat_turn_state=completed após retry",
            )
        _wait_no_aiosqlite_threads()

    _wait_until(
        lambda: _count_assistants_sync(conv_id_holder.get("id")) == 1,
        desc="uma resposta persistida após retry",
    )
    persisted = _count_assistants_sync(conv_id_holder.get("id"))
    assert persisted == 1, f"retry persistiu {persisted} respostas (esperado 1)"
    assert mh_ws_env["calls"]["provider"] == 1


def test_meta_harness_ws_reconnect_reattach(mh_ws_env, monkeypatch):
    """Reconexão durante o turno: reattach_turn entrega o terminal ao novo socket
    sem duplicar o evento terminal nem a persistência."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.auth import create_access_token

    import threading

    released = threading.Event()

    async def gated_stream(ws, db_, conversation_id, uid, model_id, provider_id, history, *args, **kwargs):
        mh_ws_env["calls"]["provider"] += 1
        await ws.send_json({"type": "stream_start", "conversation_id": conversation_id})
        while not released.is_set():
            await asyncio.sleep(0.01)
        await ws.send_json({"type": "token", "content": "Olá! Como posso ajudar?"})
        return "Olá! Como posso ajudar?", None, model_id, provider_id

    monkeypatch.setattr(chat_router, "resolve_and_stream", gated_stream)
    token = create_access_token(mh_ws_env["user_id"], mh_ws_env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    req_id = "mh-reconnect-req-1"
    turn_id = "mh-reconnect-turn-1"

    def _release_soon():
        released.set()

    conv_id_holder2 = {}
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws1:
            assert ws1.receive_json() == {"type": "ready"}
            ws1.send_json({
                "request_id": req_id,
                "turn_id": turn_id,
                "conversation_id": None,
                "message": "oi, tudo bem?",
                "model_id": "fake/model",
                "provider_id": "fake",
                "use_memory": False,
                "fusion": False,
            })
            started = False
            for _ in range(30):
                if ws1.receive_json().get("type") == "stream_start":
                    started = True
                    break
            assert started
            # Novo socket do mesmo usuário reanexa o turno em andamento.
            with client.websocket_connect(f"/ws/chat?token={token}") as ws2:
                assert ws2.receive_json() == {"type": "ready"}
                ws2.send_json({"type": "reattach_turn", "request_id": req_id, "turn_id": turn_id})
                threading.Timer(0.1, _release_soon).start()
                frames2 = _collect_until_terminal(ws2)
                terminals2 = [f for f in frames2 if f.get("type") == "stream_end"]
                conv_id_holder2["id"] = terminals2[0].get("conversation_id") if terminals2 else None
                assert len(terminals2) == 1, f"reattach: frames={[f.get('type') for f in frames2]}"
                assert terminals2[0].get("outcome") == "success"
                _assert_no_second_terminal(ws2)
                _wait_until(
                    lambda: _turn_status(mh_ws_env["user_id"], req_id) == "completed",
                    desc="chat_turn_state=completed após reconexão",
                )
        _wait_no_aiosqlite_threads()

    _wait_until(
        lambda: _count_assistants_sync(conv_id_holder2.get("id")) == 1,
        desc="uma resposta persistida após reconexão",
    )
    persisted = _count_assistants_sync(conv_id_holder2.get("id"))
    assert persisted == 1, f"reconexão persistiu {persisted} respostas (esperado 1)"
    assert mh_ws_env["calls"]["provider"] == 1


def test_export_rejects_unknown_fields():
    valid = error_record(CASE_BY_ID["mh_trivial_pt"])
    bad_top = {**valid, "user_text": "prompt sintético não deve vazar"}
    with pytest.raises(ValueError, match="allowlist"):
        core.validate_record(bad_top)
    bad_event = json.loads(json.dumps(valid))
    bad_event["events"][0]["raw_prompt"] = "não"
    with pytest.raises(ValueError, match="allowlist"):
        core.validate_record(bad_event)
    bad_missing = {k: v for k, v in valid.items() if k != "decision"}
    with pytest.raises(ValueError, match="obrigatórios"):
        core.validate_record(bad_missing)


def test_legacy_v1_records_remain_readable(tmp_path):
    """Relatórios v1 (sem sombra ou com a sombra plana) seguem legíveis."""
    base = error_record(CASE_BY_ID["mh_trivial_pt"])
    sem_sombra = {k: v for k, v in base.items() if not k.startswith("shadow_")}
    core.validate_record(sem_sombra)  # ausência de sombra = legado aceito
    norm = core.normalize_record(sem_sombra)
    assert norm["shadow_version"] == 1 and norm["shadow_attempts"] == []
    assert norm["shadow_proposed_action"] is None and norm["shadow_observed_action"] is None

    plana = dict(sem_sombra, shadow_action="web_search", shadow_reason="explicit_web_requested",
                 shadow_budget={"web_calls": 1, "tool_calls": 0}, shadow_diverged=True)
    norm2 = core.normalize_record(plana)
    core.validate_record(norm2)
    assert norm2["shadow_proposed_action"] == "web_search"
    assert norm2["shadow_proposed_reason"] == "explicit_web_requested"
    assert norm2["shadow_diverged"] is True

    path = tmp_path / "records.jsonl"
    path.write_text(
        json.dumps(sem_sombra) + "\n" + json.dumps(plana) + "\n", encoding="utf-8"
    )
    registros = core.load_records(path)
    assert [r["shadow_version"] for r in registros] == [1, 1]


def test_turn_policy_shadow_precedence_matrix():
    """Sombra pura: precedência atual sem executar modelo/busca/ferramenta."""
    from backend.orchestration.turn_policy import propose_turn_policy

    def action_reason(**kw):
        base = {"client_web_search": False, "server_web_enabled": True}
        base.update(kw)
        proposal = propose_turn_policy(**base)
        return proposal.action, proposal.reason, proposal.budget

    # Gate do servidor vence pedido explícito (inclusive com ferramenta).
    assert action_reason(client_web_search=True, server_web_enabled=False)[:2] == (
        "direct_answer", "web_disabled_by_server")
    assert action_reason(client_web_search=True, server_web_enabled=False,
                         tool_families=("weather",))[:2] == ("tool_only", "web_disabled_by_server")
    # Explícito vence trivial; legado (ausente/False) libera rotas automáticas.
    assert action_reason(client_web_search=True, intent_tier="trivial")[:2] == (
        "web_search", "explicit_web_requested")
    assert action_reason(client_web_search=None, intent_tier="specific_lookup",
                         needs_web_search=True)[:2] == ("web_search", "pre_router_needs_web")
    assert action_reason(client_web_search=False, smart_intent="web_research")[:2] == (
        "web_search", "auto_router_web_research")
    assert action_reason(client_web_search=False, intent_tier="specific_lookup",
                         heuristic_should_search=True)[:2] == ("web_search", "web_heuristic")
    assert action_reason(client_web_search=False, intent_tier="trivial", needs_web_search=True,
                         smart_intent="web_research", heuristic_should_search=True)[:2] == (
        "direct_answer", "trivial_direct")
    # tool_only: busca automática só como fallback (não proposta); explícito combina.
    assert action_reason(tool_families=("weather",), tool_only=True, needs_web_search=True)[:2] == (
        "tool_only", "tool_intent_only")
    assert action_reason(client_web_search=True, tool_families=("weather",), tool_only=True)[:2] == (
        "tool_plus_web", "explicit_web_requested")
    # Foco complementar e clima dependente de busca local.
    assert action_reason(tool_families=("weather",), search_focus="alertas Vila Esperança")[:2] == (
        "tool_plus_web", "tool_and_web_complement")
    dependent = action_reason(dependent_weather=True)
    assert dependent[:2] == ("tool_plus_web", "tool_and_web_complement")
    assert dependent[2] == {"web_calls": 1, "tool_calls": 1, "fallback_tool_calls": 0}
    assert action_reason() == (
        "direct_answer", "no_evidence_signal",
        {"web_calls": 0, "tool_calls": 0, "fallback_tool_calls": 0},
    )
    # news/knowledge são fallback à web no ramo combinado — nunca ferramenta
    # primária: com gatilho web, a proposta é só busca (tool fica contingente).
    news = action_reason(tool_families=("news",), client_web_search=True)
    assert news[:2] == ("web_search", "explicit_web_requested")
    assert news[2] == {"web_calls": 1, "tool_calls": 0, "fallback_tool_calls": 1}
    mixed = action_reason(
        tool_families=("weather", "knowledge"),
        primary_tool_families=("weather",), fallback_tool_families=("knowledge",),
        search_focus="alertas Vila Esperança",
    )
    assert mixed[:2] == ("tool_plus_web", "tool_and_web_complement")
    assert mixed[2] == {"web_calls": 1, "tool_calls": 1, "fallback_tool_calls": 1}
    # Clima dependente sem web: localização não validável → sem ferramenta.
    assert action_reason(server_web_enabled=False, dependent_weather=True)[:2] == (
        "direct_answer", "dependent_weather_requires_validated_location")


async def test_turn_policy_shadow_does_not_change_evidence_flow(tmp_path):
    """Pareado com/sem observação: mesmos desfechos, eventos e chamadas.

    A sombra só é ligada pelo memo do contexto (teste); sem o memo, nenhum
    registro é produzido. Com o memo, a proposta é comparada à ação efetiva.
    """
    from backend.context.request_context import RequestContext
    from backend.tests.fakes.proactive import FakeSocket
    from backend.tests.meta_harness_executors import _close_stack, _evidence_setup

    weather = "Qual a previsão do tempo em Vila Esperança?"
    scenarios = [
        {  # cliente legado: campo web_search ausente -> rotas automáticas livres
            "name": "direct_legacy_missing",
            "prompt": "Escreva uma frase curta sobre o céu azul.",
            "req": {},
            "fake": {"tool_result": "none", "web_result": "one_source", "web_config": "enabled"},
            "calls": {"web": 0, "tool": 0},
            "shadow": {"version": 2, "action": "direct_answer", "reason": "no_evidence_signal",
                       "proposed_action": "direct_answer", "proposed_reason": "no_evidence_signal",
                       "effective_action": "direct_answer", "observed_action": "direct_answer",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 0, "tool_calls": 0, "fallback_tool_calls": 0},
                       "attempts": [{"kind": "web", "family": None, "role": "primary",
                                     "attempted": False, "outcome": "not_attempted", "conditional": False}]},
        },
        {
            "name": "explicit_tool_search",
            "prompt": weather,
            "req": {"web_search": True},
            "fake": {"tool_result": "success", "web_result": "one_source", "web_config": "enabled"},
            "calls": {"web": 1, "tool": 1},
            "shadow": {"version": 2, "action": "tool_plus_web", "reason": "explicit_web_requested",
                       "proposed_action": "tool_plus_web", "proposed_reason": "explicit_web_requested",
                       "effective_action": "tool_plus_web", "observed_action": "tool_plus_web",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 1, "tool_calls": 1, "fallback_tool_calls": 0},
                       "attempts": [
                           {"kind": "tool", "family": "weather", "role": "primary",
                            "attempted": True, "outcome": "success", "conditional": False},
                           {"kind": "web", "family": None, "role": "primary",
                            "attempted": True, "outcome": "success", "conditional": False},
                       ]},
        },
        {
            "name": "web_disabled_by_server",
            "prompt": "Qual foi o resultado da eleição municipal de Vila Esperança?",
            "req": {"web_search": True},
            "fake": {"tool_result": "none", "web_result": "one_source", "web_config": "disabled"},
            "calls": {"web": 0, "tool": 0},
            "shadow": {"version": 2, "action": "direct_answer", "reason": "web_disabled_by_server",
                       "proposed_action": "direct_answer", "proposed_reason": "web_disabled_by_server",
                       "effective_action": "direct_answer", "observed_action": "direct_answer",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 0, "tool_calls": 0, "fallback_tool_calls": 0},
                       "attempts": [{"kind": "web", "family": None, "role": "primary",
                                     "attempted": False, "outcome": "blocked_web_disabled", "conditional": False}]},
        },
        {
            "name": "tool_only",
            "prompt": weather,
            "req": {"web_search": False},
            "fake": {"tool_result": "success", "web_result": "one_source", "web_config": "enabled"},
            "calls": {"web": 0, "tool": 1},
            "shadow": {"version": 2, "action": "tool_only", "reason": "tool_intent_only",
                       "proposed_action": "tool_only", "proposed_reason": "tool_intent_only",
                       "effective_action": "tool_only", "observed_action": "tool_only",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 0, "tool_calls": 1, "fallback_tool_calls": 0},
                       "attempts": [{"kind": "tool", "family": "weather", "role": "primary",
                                     "attempted": True, "outcome": "success", "conditional": False}]},
        },
        {
            "name": "tool_plus_web",
            "prompt": "Qual a previsão para Vila Esperança e há algum alerta oficial?",
            "req": {"web_search": False},
            "fake": {"tool_result": "success", "web_result": "one_source", "web_config": "enabled"},
            "calls": {"web": 1, "tool": 1},
            "shadow": {"version": 2, "action": "tool_plus_web", "reason": "tool_and_web_complement",
                       "proposed_action": "tool_plus_web", "proposed_reason": "tool_and_web_complement",
                       "effective_action": "tool_plus_web", "observed_action": "tool_plus_web",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 1, "tool_calls": 1, "fallback_tool_calls": 0},
                       "attempts": [
                           {"kind": "tool", "family": "weather", "role": "primary",
                            "attempted": True, "outcome": "success", "conditional": False},
                           {"kind": "web", "family": None, "role": "complement",
                            "attempted": True, "outcome": "success", "conditional": False},
                       ]},
        },
        {  # divergência conhecida: proposta é pré-execução; ferramenta falha -> fallback web
            "name": "tool_fallback_diverges",
            "prompt": weather,
            "req": {"web_search": False},
            "fake": {"tool_result": "failure", "web_result": "one_source", "web_config": "enabled"},
            "calls": {"web": 1, "tool": 1},
            "shadow": {"version": 2, "action": "tool_only", "reason": "tool_intent_only",
                       "proposed_action": "tool_only", "proposed_reason": "tool_intent_only",
                       "effective_action": "tool_plus_web", "observed_action": "tool_plus_web",
                       "diverged": True, "divergence_reason": "fallback_after_failure",
                       "budget": {"web_calls": 0, "tool_calls": 1, "fallback_tool_calls": 0},
                       "attempts": [
                           {"kind": "tool", "family": "weather", "role": "primary",
                            "attempted": True, "outcome": "failed", "conditional": False},
                           {"kind": "web", "family": None, "role": "fallback",
                            "attempted": True, "outcome": "success", "conditional": False},
                       ]},
        },
        {  # revisão 1: busca executada e vazia é tentativa — observada = web_search
            "name": "search_empty_attempt",
            "prompt": "Qual foi o resultado da eleição municipal de Vila Esperança?",
            "req": {"web_search": False},
            "routing": "needs_web",
            "fake": {"tool_result": "none", "web_result": "empty", "web_config": "enabled"},
            "calls": {"web": 1, "tool": 0},
            "shadow": {"version": 2, "action": "web_search", "reason": "pre_router_needs_web",
                       "proposed_action": "web_search", "proposed_reason": "pre_router_needs_web",
                       "effective_action": "web_search", "observed_action": "web_search",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 1, "tool_calls": 0, "fallback_tool_calls": 0},
                       "attempts": [{"kind": "web", "family": None, "role": "primary",
                                     "attempted": True, "outcome": "empty", "conditional": False}]},
        },
        {  # revisão 2: news é fallback — com web bem-sucedida, nem é tentada
            "name": "news_fallback_skipped",
            "prompt": "Quais são as últimas notícias de Vila Esperança?",
            "req": {"web_search": True},
            "fake": {"tool_result": "success", "web_result": "one_source", "web_config": "enabled"},
            "calls": {"web": 1, "tool": 0},
            "shadow": {"version": 2, "action": "web_search", "reason": "explicit_web_requested",
                       "proposed_action": "web_search", "proposed_reason": "explicit_web_requested",
                       "effective_action": "web_search", "observed_action": "web_search",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 1, "tool_calls": 0, "fallback_tool_calls": 1},
                       "attempts": [
                           {"kind": "tool", "family": "news", "role": "fallback",
                            "attempted": False, "outcome": "skipped_web_succeeded", "conditional": False},
                           {"kind": "web", "family": None, "role": "primary",
                            "attempted": True, "outcome": "success", "conditional": False},
                       ]},
        },
        {  # revisão 3: clima dependente com web desligada — ferramenta condicional bloqueada
            "name": "dependent_weather_web_off",
            "prompt": "Busque onde fica Vila Esperança e qual é a previsão do tempo?",
            "req": {"web_search": False},
            "fake": {"tool_result": "success", "web_result": "one_source", "web_config": "disabled"},
            "calls": {"web": 0, "tool": 0},
            "shadow": {"version": 2, "action": "direct_answer",
                       "reason": "dependent_weather_requires_validated_location",
                       "proposed_action": "direct_answer",
                       "proposed_reason": "dependent_weather_requires_validated_location",
                       "effective_action": "direct_answer", "observed_action": "direct_answer",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 0, "tool_calls": 1, "fallback_tool_calls": 0},
                       "attempts": [
                           {"kind": "tool", "family": "weather", "role": "conditional",
                            "attempted": False, "outcome": "blocked_location_not_validated", "conditional": True},
                           {"kind": "web", "family": None, "role": "primary",
                            "attempted": False, "outcome": "blocked_web_disabled", "conditional": False},
                       ]},
        },
        {  # falha ao ler a configuração: execute_agentic_search nunca é chamado
            "name": "web_config_read_failed",
            "prompt": "Qual foi o resultado da eleição municipal de Vila Esperança?",
            "req": {"web_search": True},
            "fake": {"tool_result": "none", "web_result": "one_source", "web_config": "read_failed"},
            "calls": {"web": 0, "tool": 0},
            "shadow": {"version": 2, "action": "web_search", "reason": "explicit_web_requested",
                       "proposed_action": "web_search", "proposed_reason": "explicit_web_requested",
                       "effective_action": "direct_answer", "observed_action": "direct_answer",
                       "diverged": True, "divergence_reason": "attempt_never_started",
                       "budget": {"web_calls": 1, "tool_calls": 0, "fallback_tool_calls": 0},
                       "attempts": [{"kind": "web", "family": None, "role": "primary",
                                     "attempted": False, "outcome": "config_read_failed", "conditional": False}]},
        },
        {  # timeout depois do início: tentativa marcada uma única vez, como timeout
            "name": "web_timeout_after_start",
            "prompt": "Qual foi o resultado da eleição municipal de Vila Esperança?",
            "req": {"web_search": False},
            "routing": "needs_web",
            "fake": {"tool_result": "none", "web_result": "timeout", "web_config": "enabled"},
            "calls": {"web": 1, "tool": 0},
            "shadow": {"version": 2, "action": "web_search", "reason": "pre_router_needs_web",
                       "proposed_action": "web_search", "proposed_reason": "pre_router_needs_web",
                       "effective_action": "web_search", "observed_action": "web_search",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 1, "tool_calls": 0, "fallback_tool_calls": 0},
                       "attempts": [{"kind": "web", "family": None, "role": "primary",
                                     "attempted": True, "outcome": "timeout", "conditional": False}]},
        },
        {  # timeout com fila: 1ª ferramenta expira; a 2ª nunca iniciou o dispatch
            "name": "tool_timeout_queue",
            "prompt": "Qual a previsão do tempo em Vila Esperança e qual o dólar hoje?",
            "req": {"web_search": False},
            "fake": {"tool_result": "success", "web_result": "one_source", "web_config": "disabled",
                     "tool_sleep_family": "currency", "tool_sleep_seconds": 6},
            "calls": {"web": 0, "tool": 1},
            "shadow": {"version": 2, "action": "tool_only", "reason": "web_disabled_by_server",
                       "proposed_action": "tool_only", "proposed_reason": "web_disabled_by_server",
                       "effective_action": "tool_only", "observed_action": "tool_only",
                       "diverged": False, "divergence_reason": None,
                       "budget": {"web_calls": 0, "tool_calls": 2, "fallback_tool_calls": 0},
                       "attempts": [
                           {"kind": "tool", "family": "currency", "role": "primary",
                            "attempted": True, "outcome": "timeout", "conditional": False},
                           {"kind": "tool", "family": "weather", "role": "primary",
                            "attempted": False, "outcome": "not_started_timeout", "conditional": False},
                           {"kind": "web", "family": None, "role": "primary",
                            "attempted": False, "outcome": "blocked_web_disabled", "conditional": False},
                       ]},
        },
    ]

    async def run_one(scenario, workdir, shadow_enabled):
        case = {"id": scenario["name"], "input": {"prompt": scenario["prompt"]},
                "fake": scenario["fake"]}
        Path(workdir).mkdir(parents=True, exist_ok=True)
        mocks, stack = await _evidence_setup(workdir, case)
        try:
            ctx = RequestContext(request_id="mh-shadow-pair")
            if shadow_enabled:
                ctx.set_memo("turn_policy_shadow_enabled", True)
            ws = FakeSocket()
            routing = None
            if scenario.get("routing") == "needs_web":
                from backend.orchestration.pre_router import IntentRouting

                routing = IntentRouting(
                    intent_tier="specific_lookup", needs_web_search=True,
                    search_queries=["eleição Vila Esperança resultado"],
                )
            out = await chat_router._resolve_turn_evidence(
                ws, dict(scenario["req"]), scenario["prompt"], "mh-u1", "mh-conv",
                intent_res=None, history=[], intent_routing=routing, turn_ref={},
                request_context=ctx,
            )
            normalized = {
                "web_used": bool(out[0][0]),
                "web_query": out[0][1],
                "source_urls": [s.get("url") for s in (out[0][2] or [])],
                "tools": [(t.family, t.success, t.provider_id) for t in out[1]],
                "attempted": bool(out[2]),
                "answered": bool(out[3]),
                "steps": [(s.get("title"), s.get("status")) for s in (out[0][5] or [])],
            }
            frames = [(f.get("type"), f.get("family"), f.get("query")) for f in ws.sent]
            calls = {"web": mocks["web"].await_count, "tool": mocks["dispatch"].await_count}
            return normalized, frames, calls, ctx.get_memo("turn_policy_shadow")
        finally:
            _close_stack(stack)

    for scenario in scenarios:
        off = await run_one(scenario, tmp_path / scenario["name"] / "off", shadow_enabled=False)
        on = await run_one(scenario, tmp_path / scenario["name"] / "on", shadow_enabled=True)
        assert off[3] is None, f"{scenario['name']}: sem memo, sombra não deve ativar"
        assert on[0] == off[0], f"{scenario['name']}: desfecho divergiu com sombra\n{on[0]}\n{off[0]}"
        # Busca×ferramenta rodam em gather no ramo combinado: a ordem dos
        # primeiros frames pode variar; o conjunto de eventos deve coincidir.
        assert sorted(on[1]) == sorted(off[1]), f"{scenario['name']}: eventos divergiram com sombra"
        assert on[2] == off[2] == scenario["calls"], f"{scenario['name']}: chamadas {on[2]}"
        # Ordem de tentativas pode variar no gather web×ferramenta: compara o
        # conjunto (kind/family/role/outcome), mantendo proposta/orçamento exatos.
        def _sorted_attempts(shadow):
            out = dict(shadow or {})
            out["attempts"] = sorted(
                out.get("attempts") or [],
                key=lambda a: (a["kind"], a["family"] or "", a["role"], a["outcome"]),
            )
            return out

        assert _sorted_attempts(on[3]) == _sorted_attempts(scenario["shadow"]), (
            f"{scenario['name']}: sombra={on[3]}"
        )


async def test_meta_harness_reproducible_two_runs(tmp_path):
    """Duas rodadas offline dos mesmos casos: após remover metadados
    variáveis, decisões e resultados coincidem byte a byte."""
    for case in CASES:
        first = await execute_case(case, tmp_path / "run1" / case["id"])
        second = await execute_case(case, tmp_path / "run2" / case["id"])
        assert core.strip_volatile(first) == core.strip_volatile(second), case["id"]


async def test_export_survives_executor_failure(tmp_path):
    """Condição de falha: registo de erro + registo bom geram artefatos íntegros."""
    good = await execute_case(CASE_BY_ID["mh_trivial_pt"], tmp_path / "ok")
    bad = error_record(CASE_BY_ID["mh_memory_on_pt"])
    manifest = core.build_manifest([good, bad], CASES_META, REPO_ROOT)
    paths = core.write_export(tmp_path / "out", [good, bad], manifest, CASES_META)
    for path in paths.values():
        assert path.is_file()
    lines = paths["records"].read_text(encoding="utf-8").strip().splitlines()
    parsed = [json.loads(line) for line in lines]
    assert len(parsed) == 2
    assert {p["case_id"] for p in parsed} == {"mh_trivial_pt", "mh_memory_on_pt"}
    summary = paths["summary"].read_text(encoding="utf-8")
    assert "mh_trivial_pt" in summary and "executor_error" not in summary or "mh_memory_on_pt" in summary


def test_reserved_split_loads_from_external_path(tmp_path):
    """Split reservado externo: arquivo temporário sintético com IDs próprios
    (diferentes dos de desenvolvimento) carrega via caminho externo."""
    dev_ids = {c["id"] for c in CASES}
    synthetic = {
        "fixture_version": "meta-harness-cases-v1",
        "rubric_version": "rubric-v1",
        "schema_version": "meta-harness-export-v1",
        "split": "reserved",
        "cases": [
            {
                "id": "mh_reserved_synth_001",
                "category": "triage",
                "language": "pt-BR",
                "kind": "pre_router",
                "critical": True,
                "known_gap": False,
                "input": {"prompt": "oi, tudo bem?", "intent_hint": "trivial", "cache_state": "cold"},
                "fake": {},
                "expect": {
                    "decision": "trivial_direct",
                    "event_stages": ["triage"],
                    "calls": {"provider": 0, "web": 0, "tool": 0, "aux": 0},
                    "quality": {"adherence": 2, "correctness": 2, "support": None},
                },
            }
        ],
    }
    path = tmp_path / "cases_reserved_v1.json"
    path.write_text(json.dumps(synthetic, ensure_ascii=False), encoding="utf-8")
    loaded = core.load_cases("reserved", reserved_path=path)
    assert loaded["split"] == "reserved"
    ids = {c["id"] for c in loaded["cases"]}
    assert ids == {"mh_reserved_synth_001"}
    assert ids.isdisjoint(dev_ids), "IDs do reservado sintético devem diferir dos de desenvolvimento"


@pytest.fixture
async def mh_ws_history_env(monkeypatch, tmp_path):
    """Ambiente WS com captura da primeira leitura (raw_history) via triagem.

    O histórico final ao provedor vem de ``load_history`` (preservado); aqui
    capturamos ``raw_history`` no ponto em que ele é entregue à triagem
    (``run_pre_router_triage``), que é a primeira leitura limitada na etapa 02.
    Também capturamos o histórico final entregue ao provedor falso, as
    chamadas da busca web falsa e semeamos um anexo documental sintético em
    storage temporário (espelhando ``test_chat_grounding_and_retry.py``).
    """
    await dbmod.init_db()
    chat_router._user_sockets.clear()
    user_id = f"mh-ws-hist-{uuid.uuid4().hex[:8]}"

    # Anexo sintético (ID válido att_<32 hex>) em storage temporário.
    from backend.attachments import storage as storage_mod

    monkeypatch.setattr(storage_mod, "STORAGE_DIR", tmp_path)
    (tmp_path / "relatorio.pdf").write_bytes(b"%PDF-1.4\n% documento sintetico mh\n")
    attachment_id = "att_" + uuid.uuid4().hex

    db = await dbmod.get_db()
    try:
        await db.execute(
            "INSERT INTO users (id, username, password_hash, role) VALUES (?, ?, 'x', 'user')",
            (user_id, user_id),
        )
        await db.execute(
            """INSERT INTO attachments
               (id, filename, mime_type, file_type, storage_path, extracted_text, user_id, size_bytes, file_hash)
               VALUES (?, 'relatorio.pdf', 'application/pdf', 'document', 'relatorio.pdf',
                       'Receita do relatorio: 7829.', ?, 8, 'test-hash')""",
            (attachment_id, user_id),
        )
        await db.commit()
    finally:
        await db.close()
    captured: dict = {"histories": [], "provider_histories": [], "search_calls": []}
    calls = {"provider": 0, "fail_next": False}

    from backend.orchestration.pre_router import IntentRouting

    async def fake_triage(db_, user_message, user_id=None, history=None, **kwargs):
        captured["histories"].append([dict(m) for m in (history or [])])
        routing = IntentRouting(intent_tier="specific_lookup", reasoning_effort="medium", needs_web_search=False)
        routing.mode_status_pt = "fake"
        return routing

    monkeypatch.setattr("backend.orchestration.pre_router.run_pre_router_triage", fake_triage)

    async def fake_resolve_and_stream(ws, db_, conversation_id, uid, model_id, provider_id, history, *args, **kwargs):
        calls["provider"] += 1
        captured["provider_histories"].append([dict(m) for m in (history or [])])
        await ws.send_json({"type": "stream_start", "conversation_id": conversation_id})
        if calls.get("fail_next"):
            calls["fail_next"] = False
            await ws.send_json({"type": "token", "content": "resposta parcial interrompida"})
            raise RuntimeError("falha sintética para interromper a primeira tentativa")
        await ws.send_json({"type": "token", "content": "Olá! Como posso ajudar?"})
        return "Olá! Como posso ajudar?", None, model_id, provider_id

    monkeypatch.setattr(chat_router, "resolve_and_stream", fake_resolve_and_stream)

    # Busca contextual offline: config habilitada + uma fonte sintética.
    # Assinatura real: get_web_search_config(db) (backend/web_search/providers.py).
    async def _fake_web_config(db=None):
        return {"enabled": True, "heuristic_enabled": True, "heuristic_sensitivity": "medium"}

    async def _fake_agentic_search(*args, **kwargs):
        captured["search_calls"].append({
            "query": args[0] if args else kwargs.get("query"),
            "history": [dict(m) for m in (kwargs.get("history") or [])],
        })
        return {
            "search_results": [
                {"url": "https://example.org/fonte", "title": "Fonte sintética", "snippet": "Evidência sintética um."}
            ],
            "scraped_pages": [],
            "queries_run": ["consulta sintética"],
        }

    monkeypatch.setattr(chat_router, "get_web_search_config", _fake_web_config)
    monkeypatch.setattr(chat_router, "execute_agentic_search", _fake_agentic_search)
    yield {
        "user_id": user_id,
        "calls": calls,
        "captured": captured,
        "attachment_id": attachment_id,
        "storage_dir": tmp_path,
    }
    chat_router._user_sockets.clear()


def _seed_tied_history(user_id: str) -> str:
    """Semeia conversa com 8 mensagens; timestamps empatados em pares.

    Usa sqlite3 síncrono (mesmo arquivo do conftest) para não misturar
    loops com o TestClient síncrono do teste.
    """
    import sqlite3

    conv_id = str(uuid.uuid4())
    conn = sqlite3.connect(f"file:{dbmod.DB_PATH}?cache=shared", uri=True, timeout=10.0)
    try:
        conn.execute(
            "INSERT INTO conversations (id, user_id, title) VALUES (?, ?, 'Tied history')",
            (conv_id, user_id),
        )
        msgs = [
            (f"{conv_id[:8]}-m0", "user", "msg0"),
            (f"{conv_id[:8]}-m1", "assistant", "msg1"),
            (f"{conv_id[:8]}-m2", "user", "msg2"),
            (f"{conv_id[:8]}-m3", "assistant", "msg3"),
            (f"{conv_id[:8]}-m4", "user", "msg4"),
            (f"{conv_id[:8]}-m5", "assistant", "msg5"),
            (f"{conv_id[:8]}-m6", "user", "msg6"),
            (f"{conv_id[:8]}-m7", "assistant", "msg7"),
        ]
        for i, (mid, role, content) in enumerate(msgs):
            ts = "2026-01-01T00:00:00Z" if i <= 3 else "2026-01-01T00:01:00Z"
            conn.execute(
                "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                (mid, conv_id, role, content, ts),
            )
        conn.commit()
    finally:
        conn.close()
    return conv_id


def _insert_posterior_message(conv_id: str, content: str) -> None:
    """Insere mensagem com rowid posterior ao pedido original (retry interrompido)."""
    import sqlite3

    conn = sqlite3.connect(f"file:{dbmod.DB_PATH}?cache=shared", uri=True, timeout=10.0)
    try:
        conn.execute(
            "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
            (f"{conv_id[:8]}-post-{uuid.uuid4().hex[:6]}", conv_id, content, "2026-01-01T00:02:00Z"),
        )
        conn.commit()
    finally:
        conn.close()


def test_meta_harness_ws_history_limit_manual_suffix(mh_ws_history_env):
    """Etapa 02: manual sem Fusion => últimas 4 mais recentes, em ordem cronológica.

    Com >4 mensagens e timestamps empatados, o sufixo correto é msg4..msg7.
    Auto e Fusion mantêm o histórico completo (8 mensagens).

    Cada cenário usa uma conversa fresca (o turno persiste respostas e
    mutaria o histórico dos cenários seguintes). O retry após conclusão é
    verificado pela fronteira do corte (mesmo request_id completa sem nova
    chamada); o retry após interrupção relê o histórico excluindo a mensagem
    posterior ao pedido original. Busca e anexo conferem o histórico final
    entregue ao provedor falso.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.auth import create_access_token

    token = create_access_token(mh_ws_history_env["user_id"], mh_ws_history_env["user_id"], "user")
    app = FastAPI()
    app.include_router(chat_router.router)
    captured = mh_ws_history_env["captured"]

    def base_payload(conv_id, **extra):
        payload = {
            "conversation_id": conv_id,
            "message": "nova pergunta?",
            "model_id": "fake/model",
            "provider_id": "fake",
            "use_memory": False,
            "fusion": False,
            "attachment_ids": [],
        }
        payload.update(extra)
        return payload

    def last_history():
        return captured["histories"][-1]

    def contents(hist):
        return [m["content"] for m in hist if m.get("role") in ("user", "assistant")]

    def last_provider_history():
        return captured["provider_histories"][-1]

    def joined(hist):
        parts = []
        for m in hist or []:
            content = m.get("content") if isinstance(m, dict) else None
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                parts.append(" ".join(str(p.get("text", "")) for p in content if isinstance(p, dict)))
        return "\n".join(parts)

    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/chat?token={token}") as ws:
            assert ws.receive_json() == {"type": "ready"}

            def send(payload):
                ws.send_json(payload)
                frames = _collect_until_terminal(ws)
                assert frames and frames[-1].get("type") == "stream_end", frames
                return frames

            # 1) Manual sem Fusion: sufixo cronológico msg4..msg7 (4 mais recentes)
            conv1 = _seed_tied_history(mh_ws_history_env["user_id"])
            send(base_payload(conv1))
            assert contents(last_history()) == ["msg4", "msg5", "msg6", "msg7"], last_history()

            # 2) Retry: mesmo request_id mantém a fronteira e não chama o provedor de novo
            conv2 = _seed_tied_history(mh_ws_history_env["user_id"])
            req_id = f"mh-hist-retry-{uuid.uuid4().hex[:8]}"
            turn_id = f"mh-hist-retry-turn-{uuid.uuid4().hex[:8]}"
            payload_retry = base_payload(conv2, request_id=req_id, turn_id=turn_id)
            send(payload_retry)
            assert contents(last_history()) == ["msg4", "msg5", "msg6", "msg7"]
            before_p = mh_ws_history_env["calls"]["provider"]
            before_h = len(captured["histories"])
            send(payload_retry)  # retry idempotente: already_completed, sem nova geração
            assert mh_ws_history_env["calls"]["provider"] == before_p, "retry não deve chamar provedor novamente"
            assert len(captured["histories"]) == before_h, "retry não deve reler/refazer a triagem"
            _wait_until(
                lambda: _count_assistants_sync(conv2) == 1,
                desc="uma resposta persistida após retry do histórico",
            )

            # 2b) Retry após interrupção: 1ª tentativa falha no provedor (sem
            # resposta persistida); uma mensagem posterior ao pedido original é
            # inserida e o retry relê o histórico — o corte por rowid a exclui,
            # mantendo o sufixo cronológico msg4..msg7 na primeira leitura.
            conv2b = _seed_tied_history(mh_ws_history_env["user_id"])
            req_id2b = f"mh-hist-retry-int-{uuid.uuid4().hex[:8]}"
            turn_first = f"mh-hist-retry-int-turn1-{uuid.uuid4().hex[:8]}"
            turn_second = f"mh-hist-retry-int-turn2-{uuid.uuid4().hex[:8]}"
            payload_int = base_payload(
                conv2b,
                message="pergunta original interrompida?",
                request_id=req_id2b,
                turn_id=turn_first,
            )
            before_p_int = mh_ws_history_env["calls"]["provider"]
            mh_ws_history_env["calls"]["fail_next"] = True
            frames_int = send(payload_int)
            assert frames_int[-1].get("outcome") != "success", frames_int
            _wait_until(
                lambda: _turn_status(mh_ws_history_env["user_id"], req_id2b) == "failed",
                desc="turno interrompido marcado failed antes do retry",
            )
            assert _count_assistants_sync(conv2b) == 0, "tentativa interrompida não deve persistir resposta"
            _insert_posterior_message(conv2b, "msg-posterior-nao-deve-aparecer")
            before_h_int = len(captured["histories"])
            send(base_payload(
                conv2b,
                message="pergunta original interrompida?",
                request_id=req_id2b,
                turn_id=turn_second,
            ))
            assert len(captured["histories"]) == before_h_int + 1, "retry interrompido deve reler/refazer a triagem"
            assert contents(last_history()) == ["msg4", "msg5", "msg6", "msg7"], last_history()
            assert "msg-posterior-nao-deve-aparecer" not in joined(last_provider_history())
            assert "pergunta original interrompida?" in joined(last_provider_history())
            assert mh_ws_history_env["calls"]["provider"] == before_p_int + 2
            _wait_until(
                lambda: _count_assistants_sync(conv2b) == 1,
                desc="uma resposta persistida após retry do turno interrompido",
            )

            # 3) Auto: histórico completo (sem limite), 8 mensagens na primeira leitura
            conv3 = _seed_tied_history(mh_ws_history_env["user_id"])
            send(base_payload(conv3, model_id="auto"))
            assert contents(last_history()) == [f"msg{i}" for i in range(8)], last_history()

            # 4) Fusion: histórico completo, 8 mensagens
            conv4 = _seed_tied_history(mh_ws_history_env["user_id"])
            send(base_payload(conv4, fusion=True))
            assert contents(last_history()) == [f"msg{i}" for i in range(8)], last_history()

            # 5) Busca contextual em manual: pergunta dependente do contexto
            # anterior; a busca falsa é chamada com as 4 mensagens esperadas e
            # a fonte sintética chega ao histórico final do provedor falso.
            conv5 = _seed_tied_history(mh_ws_history_env["user_id"])
            question5 = "Com base no que conversamos antes, o que foi respondido por último?"
            before_search = len(captured["search_calls"])
            send(base_payload(conv5, message=question5, web_search=True))
            assert contents(last_history()) == ["msg4", "msg5", "msg6", "msg7"]
            assert len(captured["search_calls"]) == before_search + 1, captured["search_calls"]
            search_call = captured["search_calls"][-1]
            assert search_call["query"] == question5, search_call
            assert contents(search_call["history"]) == ["msg4", "msg5", "msg6", "msg7"], search_call
            final_web = joined(last_provider_history())
            assert "Evidência sintética um." in final_web, final_web
            assert "https://example.org/fonte" in final_web, final_web

            # 6) Anexo válido em manual: documento sintético em storage
            # temporário; o trecho extraído chega ao histórico final do
            # provedor falso e o limite da primeira leitura é mantido.
            conv6 = _seed_tied_history(mh_ws_history_env["user_id"])
            send(base_payload(
                conv6,
                message="Quanto foi a receita no documento?",
                attachment_ids=[mh_ws_history_env["attachment_id"]],
            ))
            assert contents(last_history()) == ["msg4", "msg5", "msg6", "msg7"]
            assert "Receita do relatorio: 7829." in joined(last_provider_history()), joined(last_provider_history())
        _wait_no_aiosqlite_threads()
