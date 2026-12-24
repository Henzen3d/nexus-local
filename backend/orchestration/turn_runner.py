"""Executor supervisionado de turnos e adaptador de entrega WebSocket (P0.2).

Desacopla o ciclo de vida do turno da conexão WebSocket:
  - ``TurnDeliveryAdapter`` envia frames para os sockets anexados ao turno e
    absorve falhas de transporte de forma central (inclusive antes do primeiro
    token), descartando apenas o envio transitório sem mascarar erros do LLM/DB.
  - ``TurnRunner`` supervisiona o ``asyncio.Task`` do turno com conexão de banco
    própria, preserva ``TurnGuard`` e correlação ``turn_id``/``request_id`` até a
    conclusão real, serializa turnos na mesma conversa permitindo paralelismo
    entre conversas distintas, reanexa submissões duplicadas e arbitra a
    corrida entre cancelamento explícito (Parar) e conclusão.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from fastapi import WebSocketDisconnect

from backend.database import (
    DB_PATH,
    get_chat_turn_state,
    get_db,
    save_chat_turn_partial,
    upsert_chat_turn_state,
)
from backend.logging_config import get_logger
from backend.orchestration.ws_protocol import build_stream_end_failure

logger = get_logger(__name__)

_TRANSPORT_ERROR_MARKERS = (
    "websocket.send",
    "websocket.disconnect",
    "websocket is not connected",
    "close message has been sent",
    "cannot call \"send\"",
    "connection is closed",
)


def is_transport_error(exc: BaseException) -> bool:
    if isinstance(exc, (WebSocketDisconnect, ConnectionResetError, BrokenPipeError, EOFError)):
        return True
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        return any(m in msg for m in _TRANSPORT_ERROR_MARKERS)
    return False


class TurnDeliveryAdapter:
    """Adaptador central de entrega que isola falhas de transporte WebSocket do turno."""

    def __init__(
        self,
        ws: Any | None = None,
        turn_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
    ) -> None:
        self._subscribers: dict[Any, Optional[str]] = {}
        if ws is not None:
            self._subscribers[ws] = turn_id
        self.turn_id = turn_id
        self.conversation_id = conversation_id
        self.user_message_id: Optional[str] = None
        self.stream_started: bool = False
        self.partial_text: str = ""
        self.terminal_event: Optional[dict[str, Any]] = None
        self.fusion_models: Optional[list[str]] = None
        self.fusion_statuses: dict[Any, dict[str, Any]] = {}
        self.fusion_phase_event: Optional[dict[str, Any]] = None
        self.fusion_grounding_event: Optional[dict[str, Any]] = None
        self.fusion_refined_prompt_event: Optional[dict[str, Any]] = None
        self.fusion_judge_start_event: Optional[dict[str, Any]] = None
        self._lock = asyncio.Lock()

    @property
    def has_subscribers(self) -> bool:
        return bool(self._subscribers)

    _MAX_FUSION_POSITIONS = 32

    def _record_fusion_event(self, etype: Optional[str], event: dict[str, Any]) -> None:
        if etype == "fusion_start":
            models = event.get("models")
            self.fusion_models = list(models)[: self._MAX_FUSION_POSITIONS] if isinstance(models, list) else []
            self.fusion_statuses = {}
            self.fusion_phase_event = None
            self.fusion_grounding_event = None
            self.fusion_refined_prompt_event = None
            self.fusion_judge_start_event = None
        elif etype == "fusion_phase":
            self.fusion_phase_event = {
                "type": "fusion_phase",
                "phase": event.get("phase"),
            }
        elif etype == "fusion_refined_prompt":
            self.fusion_refined_prompt_event = {
                "type": "fusion_refined_prompt",
                "prompt": event.get("prompt", ""),
            }
        elif etype == "fusion_grounding":
            self.fusion_grounding_event = {
                "type": "fusion_grounding",
                "status": event.get("status"),
                **({"queries": list(event["queries"])[:20]} if isinstance(event.get("queries"), list) else {}),
                **({"found": event["found"]} if "found" in event else {}),
            }
        elif etype == "fusion_judge_start":
            self.fusion_judge_start_event = {
                "type": "fusion_judge_start",
                "model_id": event.get("model_id"),
                **({"provider_id": event["provider_id"]} if event.get("provider_id") is not None else {}),
            }
        elif etype == "fusion_status":
            pos = event.get("position")
            model_id = event.get("model_id")
            orig_id = event.get("original_model_id")
            if isinstance(pos, int):
                key: Any = ("pos", pos)
            elif orig_id and ("model", orig_id) in self.fusion_statuses:
                key = ("model", orig_id)
            else:
                key = ("model", orig_id or model_id)
            if key not in self.fusion_statuses and len(self.fusion_statuses) >= self._MAX_FUSION_POSITIONS:
                return
            snapshot_entry: dict[str, Any] = {
                "type": "fusion_status",
                "model_id": model_id,
                "status": event.get("status"),
            }
            for field_name in (
                "position",
                "resolved_model_id",
                "provider_id",
                "attempt",
                "response",
                "confidence",
                "confidence_reason",
                "was_fallback",
                "original_model_id",
                "duration_ms",
                "error_reason",
            ):
                if field_name in event:
                    snapshot_entry[field_name] = event[field_name]
            self.fusion_statuses[key] = snapshot_entry

    def _build_fusion_replay(self) -> list[dict[str, Any]]:
        if self.fusion_models is None and not self.fusion_statuses:
            return []
        frames: list[dict[str, Any]] = []
        if self.fusion_models is not None:
            frames.append({
                "type": "fusion_start",
                "models": list(self.fusion_models),
            })
        else:
            derived_models = [
                str(st.get("original_model_id") or st.get("model_id") or "")
                for st in self.fusion_statuses.values()
                if st.get("original_model_id") or st.get("model_id")
            ]
            frames.append({
                "type": "fusion_start",
                "models": derived_models,
            })
        if self.fusion_refined_prompt_event is not None:
            frames.append(dict(self.fusion_refined_prompt_event))
        ordered_statuses = sorted(
            self.fusion_statuses.values(),
            key=lambda st: (0, st["position"]) if isinstance(st.get("position"), int) else (1, 0),
        )
        for st in ordered_statuses:
            frames.append(dict(st))
        if self.fusion_grounding_event is not None:
            frames.append(dict(self.fusion_grounding_event))
        if self.fusion_phase_event is not None:
            frames.append(dict(self.fusion_phase_event))
        if self.fusion_judge_start_event is not None:
            frames.append(dict(self.fusion_judge_start_event))
        return frames

    async def attach(self, ws: Any, turn_id: Optional[str] = None) -> None:
        """Anexa (ou reanexa) um WebSocket ao turno em andamento, sincronizando estado parcial."""
        if ws is None:
            return
        async with self._lock:
            self._subscribers[ws] = turn_id or self.turn_id
            sub_turn_id = self._subscribers[ws]
            replay: list[dict[str, Any]] = []
            if self.conversation_id and self.user_message_id:
                replay.append({
                    "type": "request_ack",
                    "conversation_id": self.conversation_id,
                    "user_message_id": self.user_message_id,
                    "status": "streaming",
                })
            replay.extend(self._build_fusion_replay())
            if self.stream_started and self.conversation_id:
                replay.append({
                    "type": "stream_start",
                    "conversation_id": self.conversation_id,
                    "from_cache": False,
                })
            if self.partial_text:
                replay.append({
                    "type": "token",
                    "content": self.partial_text,
                })
            if self.terminal_event is not None:
                replay.append(dict(self.terminal_event))

            for evt in replay:
                correlated = dict(evt)
                if sub_turn_id is not None:
                    correlated["turn_id"] = sub_turn_id
                if self.conversation_id is not None and "conversation_id" not in correlated:
                    correlated["conversation_id"] = self.conversation_id
                try:
                    await ws.send_json(correlated)
                except Exception:
                    self._subscribers.pop(ws, None)
                    break

    def detach(self, ws: Any) -> None:
        self._subscribers.pop(ws, None)

    async def send_json(self, event: dict[str, Any]) -> None:
        """Envia frame para todos os sockets anexados; falhas de transporte apenas desconectam o socket."""
        if not isinstance(event, dict):
            return
        async with self._lock:
            etype = event.get("type")
            if etype in ("conversation_created", "request_ack", "stream_start") and event.get("conversation_id"):
                self.conversation_id = event["conversation_id"]
            if etype == "request_ack" and event.get("user_message_id"):
                self.user_message_id = event["user_message_id"]
            if etype == "stream_start":
                self.stream_started = True
            elif etype == "stream_clear":
                self.partial_text = ""
            elif etype == "token" and isinstance(event.get("content"), str):
                self.partial_text += event["content"]
            elif etype == "stream_end":
                self.terminal_event = dict(event)
            elif etype in (
                "fusion_start",
                "fusion_phase",
                "fusion_status",
                "fusion_judge_start",
                "fusion_grounding",
                "fusion_refined_prompt",
            ):
                self._record_fusion_event(etype, event)

            dead: list[Any] = []
            for sub_ws, sub_turn_id in list(self._subscribers.items()):
                correlated = dict(event)
                effective_turn = sub_turn_id or self.turn_id
                if effective_turn is not None:
                    correlated["turn_id"] = effective_turn
                if self.conversation_id is not None and "conversation_id" not in correlated:
                    correlated["conversation_id"] = self.conversation_id
                try:
                    await sub_ws.send_json(correlated)
                except Exception as exc:
                    if is_transport_error(exc):
                        logger.info("[TurnDelivery] transporte desconectado; seguindo em background (%s)", type(exc).__name__)
                    else:
                        logger.debug("[TurnDelivery] falha transitória ao enviar para socket (%s)", type(exc).__name__)
                    dead.append(sub_ws)
            for d in dead:
                self._subscribers.pop(d, None)


@dataclass
class ActiveTurn:
    user_id: str
    request_id: str
    turn_id: Optional[str]
    conversation_id: Optional[str]
    project_id: Optional[str]
    delivery: TurnDeliveryAdapter
    turn_guard: Any
    stop_requested: bool = False
    completed_committed: bool = False
    task: Optional[asyncio.Task] = None
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


class TurnRunner:
    """Supervisiona turnos em execução independentes da conexão WebSocket."""

    def __init__(self) -> None:
        self._active_by_req: dict[tuple[str, str], ActiveTurn] = {}
        self._active_by_turn: dict[tuple[str, str], ActiveTurn] = {}
        self._conv_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._registry_lock = asyncio.Lock()

    def has_active_turns(self) -> bool:
        return any(not at.done_event.is_set() for at in self._active_by_req.values())

    def get_active(self, user_id: str, request_id: str) -> Optional[ActiveTurn]:
        at = self._active_by_req.get((user_id, request_id))
        if at and not at.done_event.is_set():
            return at
        return None

    def get_by_turn_id(self, user_id: str, turn_id: str) -> Optional[ActiveTurn]:
        at = self._active_by_turn.get((user_id, turn_id))
        if at and not at.done_event.is_set():
            return at
        return None

    def is_stop_requested(self, user_id: str, request_id: Optional[str], turn_id: Optional[str] = None) -> bool:
        if request_id:
            at = self._active_by_req.get((user_id, request_id))
            if at and at.stop_requested:
                return True
        if turn_id:
            at = self._active_by_turn.get((user_id, turn_id))
            if at and at.stop_requested:
                return True
        return False

    def get_conversation_lock(self, user_id: str, conversation_id: Optional[str]) -> Optional[asyncio.Lock]:
        if not user_id or not conversation_id:
            return None
        key = (user_id, conversation_id)
        lock = self._conv_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._conv_locks[key] = lock
        return lock

    async def reattach(
        self,
        user_id: str,
        request_id: str,
        ws: Any,
        turn_id: Optional[str] = None,
    ) -> bool:
        at = self.get_active(user_id, request_id)
        if at is None:
            return False
        if turn_id:
            self._active_by_turn[(user_id, turn_id)] = at
        await at.delivery.attach(ws, turn_id=turn_id)
        return True

    def detach_socket(self, user_id: str, ws: Any) -> None:
        for (uid, _req), at in list(self._active_by_req.items()):
            if uid == user_id:
                at.delivery.detach(ws)

    async def submit_turn(
        self,
        *,
        user_id: str,
        request_id: str,
        turn_id: Optional[str],
        conversation_id: Optional[str],
        project_id: Optional[str],
        ws: Any,
        turn_guard: Any,
        runner_coro_factory: Callable[[TurnDeliveryAdapter, ActiveTurn], Awaitable[None]],
    ) -> tuple[ActiveTurn, bool]:
        """Registra e inicia (ou reanexa) um turno supervisionado.

        Retorna ``(active_turn, created)``. Se ``created`` for ``False``, o turno
        já estava em andamento para o mesmo ``(user_id, request_id)`` e o socket
        foi reanexado.
        """
        key = (user_id, request_id)
        async with self._registry_lock:
            existing = self._active_by_req.get(key)
            if existing is not None and not existing.done_event.is_set():
                if turn_id:
                    self._active_by_turn[(user_id, turn_id)] = existing
                await existing.delivery.attach(ws, turn_id=turn_id)
                return existing, False

            delivery = TurnDeliveryAdapter(ws=ws, turn_id=turn_id, conversation_id=conversation_id)
            active = ActiveTurn(
                user_id=user_id,
                request_id=request_id,
                turn_id=turn_id,
                conversation_id=conversation_id,
                project_id=project_id,
                delivery=delivery,
                turn_guard=turn_guard,
            )
            self._active_by_req[key] = active
            if turn_id:
                self._active_by_turn[(user_id, turn_id)] = active

        async def _supervised() -> None:
            conv_lock = self.get_conversation_lock(user_id, conversation_id)
            try:
                if conv_lock is not None:
                    async with conv_lock:
                        if active.stop_requested:
                            raise asyncio.CancelledError()
                        await runner_coro_factory(delivery, active)
                else:
                    if active.stop_requested:
                        raise asyncio.CancelledError()
                    await runner_coro_factory(delivery, active)
            except asyncio.CancelledError:
                await save_chat_turn_partial(
                    user_id,
                    request_id,
                    delivery.partial_text or None,
                    status="stopped",
                )
                await delivery.send_json(
                    build_stream_end_failure(
                        reason="stopped_by_user",
                        outcome="cancelled",
                        conversation_id=delivery.conversation_id or conversation_id,
                        turn_id=turn_id,
                        finish_reason="cancelled",
                        message="Geração interrompida pelo usuário.",
                    )
                )
            except Exception as exc:
                logger.exception(
                    "[TurnRunner] erro inesperado no turno req=%s conv=%s",
                    request_id,
                    delivery.conversation_id or conversation_id,
                )
                await save_chat_turn_partial(
                    user_id,
                    request_id,
                    delivery.partial_text or None,
                    status="failed",
                    error_message="Falha ao processar a mensagem.",
                )
                await delivery.send_json({
                    "type": "error",
                    "message": "Falha ao processar a mensagem.",
                    **({"turn_id": turn_id} if turn_id else {}),
                })
                await delivery.send_json(
                    build_stream_end_failure(
                        reason="internal_error",
                        outcome="error",
                        conversation_id=delivery.conversation_id or conversation_id,
                        turn_id=turn_id,
                        finish_reason="error",
                        message="Falha ao processar a mensagem.",
                    )
                )
            finally:
                try:
                    if active.turn_guard is not None:
                        active.turn_guard.finish()
                except Exception:
                    pass
                active.done_event.set()
                async with self._registry_lock:
                    if self._active_by_req.get(key) is active:
                        self._active_by_req.pop(key, None)
                    for k, v in list(self._active_by_turn.items()):
                        if v is active:
                            self._active_by_turn.pop(k, None)

        active.task = asyncio.create_task(_supervised())
        return active, True

    async def stop_turn(
        self,
        user_id: str,
        *,
        request_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        wait_timeout_s: float = 3.0,
    ) -> dict[str, Any]:
        """Cancela explicitamente um turno do usuário, arbitrando corrida com conclusão."""
        active: Optional[ActiveTurn] = None
        if request_id:
            active = self.get_active(user_id, request_id)
        if active is None and turn_id:
            active = self.get_by_turn_id(user_id, turn_id)

        if active is not None:
            target_req_id = active.request_id
            if not active.completed_committed:
                active.stop_requested = True
                if active.task is not None and not active.task.done():
                    active.task.cancel()
            try:
                await asyncio.wait_for(active.done_event.wait(), timeout=wait_timeout_s)
            except asyncio.TimeoutError:
                pass

            db = await get_db()
            try:
                state = await get_chat_turn_state(db, user_id, target_req_id)
            finally:
                await db.close()
            if state:
                return {
                    "ok": True,
                    "found": True,
                    "request_id": target_req_id,
                    "status": state.get("status") or ("completed" if active.completed_committed else "stopped"),
                    "conversation_id": state.get("conversation_id"),
                    "assistant_message_id": state.get("assistant_message_id"),
                    "partial_content": state.get("partial_content") or "",
                }
            return {
                "ok": True,
                "found": True,
                "request_id": target_req_id,
                "status": "completed" if active.completed_committed else "stopped",
                "conversation_id": active.delivery.conversation_id or active.conversation_id,
                "partial_content": active.delivery.partial_text,
            }

        if not request_id:
            return {"ok": False, "found": False, "status": "unknown"}

        db = await get_db()
        try:
            state = await get_chat_turn_state(db, user_id, request_id)
            if not state:
                return {"ok": False, "found": False, "request_id": request_id, "status": "unknown"}
            cur_status = state.get("status")
            if cur_status == "completed":
                return {
                    "ok": True,
                    "found": True,
                    "request_id": request_id,
                    "status": "completed",
                    "conversation_id": state.get("conversation_id"),
                    "assistant_message_id": state.get("assistant_message_id"),
                    "partial_content": state.get("partial_content") or "",
                }
            await save_chat_turn_partial(user_id, request_id, None, status="stopped")
            refreshed = await get_chat_turn_state(db, user_id, request_id)
            return {
                "ok": True,
                "found": True,
                "request_id": request_id,
                "status": (refreshed or state).get("status") or "stopped",
                "conversation_id": (refreshed or state).get("conversation_id"),
                "assistant_message_id": (refreshed or state).get("assistant_message_id"),
                "partial_content": (refreshed or state).get("partial_content") or "",
            }
        finally:
            await db.close()

    async def shutdown(self, timeout_s: float = 3.0) -> None:
        tasks = [
            at.task for at in list(self._active_by_req.values())
            if at.task is not None and not at.task.done()
        ]
        if not tasks:
            return
        for t in tasks:
            t.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout_s)
        except asyncio.TimeoutError:
            pass


turn_runner = TurnRunner()
