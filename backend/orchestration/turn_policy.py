"""Política do turno em modo sombra (etapa 02, item 1).

Módulo puro: não lê banco, não chama modelo, busca ou ferramenta. Ele apenas
combina sinais que o fluxo atual já calculou — triagem
(``IntentRouting``), Smart Router (``intent``), configuração de busca do
servidor, sinal ``web_search`` do cliente e plano de ferramentas
(``plan_tool_requests``) — e devolve a ação que a precedência atual
*sugeriria*, com motivo estável e orçamento pequeno.

Ordem real no produto (``backend/routers/chat.py::_run_turn``):
triagem primeiro, Smart Router somente no modo Auto, evidência em seguida
(``_resolve_turn_evidence`` planeja ferramentas e delega a busca a
``_resolve_web_search``). A precedência da busca em ``_resolve_web_search`` é:
servidor desabilitado bloqueia tudo; ``web_search=True`` do cliente é pedido
explícito; foco complementar/dependente de ferramenta; triagem sinalizando
``needs_web_search``; Smart Router ``web_research``; heurística de busca.
Campo ausente ou ``false`` em ``web_search`` preserva o comportamento legado:
as rotas automáticas continuam disponíveis (não é um "off" explícito).

Este módulo NÃO influencia o turno: quem chama decide apenas registrar a
proposta para comparação com a ação efetivamente executada.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

ACTION_DIRECT = "direct_answer"
ACTION_WEB = "web_search"
ACTION_TOOL = "tool_only"
ACTION_TOOL_WEB = "tool_plus_web"

REASON_WEB_DISABLED = "web_disabled_by_server"
REASON_EXPLICIT_WEB = "explicit_web_requested"
REASON_TOOL_COMPLEMENT = "tool_and_web_complement"
REASON_PRE_ROUTER_WEB = "pre_router_needs_web"
REASON_AUTO_ROUTER_WEB = "auto_router_web_research"
REASON_WEB_HEURISTIC = "web_heuristic"
REASON_TOOL_ONLY = "tool_intent_only"
REASON_TOOL = "tool_intent"
REASON_TRIVIAL = "trivial_direct"
REASON_NO_SIGNAL = "no_evidence_signal"
REASON_DEPENDENT_BLOCKED = "dependent_weather_requires_validated_location"
REASON_CLIENT_OFF = "client_web_off"

# Famílias que o fluxo real trata como alternativa/fallback à busca web
# (``web_alternatives`` em ``_resolve_turn_evidence``): só executam quando a
# busca não produz evidência — nunca são ferramenta primária nesse ramo.
FALLBACK_TOOL_FAMILIES = ("news", "knowledge")


@dataclass(frozen=True)
class TurnPolicyProposal:
    action: str
    reason: str
    budget: dict[str, int]


def propose_turn_policy(
    *,
    client_web_search: bool | None,
    client_web_blocked: bool = False,
    server_web_enabled: bool | None,
    intent_tier: str | None = None,
    needs_web_search: bool = False,
    smart_intent: str | None = None,
    heuristic_should_search: bool = False,
    tool_families: Sequence[str] = (),
    primary_tool_families: Sequence[str] | None = None,
    fallback_tool_families: Sequence[str] = (),
    tool_only: bool = False,
    search_focus: str | None = None,
    dependent_weather: bool = False,
) -> TurnPolicyProposal:
    """Propõe a ação do turno a partir dos sinais já calculados.

    ``client_web_search``: ``True`` = pedido explícito do cliente; ``False``
    ou ``None`` (campo ausente, cliente legado) = rotas automáticas livres.
    ``server_web_enabled``: ``False`` bloqueia qualquer busca na proposta;
    ``None`` = sinal indisponível nesta chamada (não bloqueia).

    ``primary_tool_families``/``fallback_tool_families`` espelham a partição
    real do fluxo (``primary_tools`` × ``web_alternatives``). Sem a partição
    explícita, ``news``/``knowledge`` em ``tool_families`` são modeladas como
    fallback — é como o ramo combinado as trata (só rodam se a web falhar).
    """
    families = tuple(tool_families or ())
    if primary_tool_families is None:
        primary = tuple(f for f in families if f not in FALLBACK_TOOL_FAMILIES)
        fallback = tuple(fallback_tool_families or ()) or tuple(
            f for f in families if f in FALLBACK_TOOL_FAMILIES
        )
    else:
        primary = tuple(primary_tool_families or ())
        fallback = tuple(fallback_tool_families or ())
    has_tool = bool(primary) or bool(dependent_weather)
    tool_budget = len(primary) + (1 if dependent_weather and "weather" not in primary else 0)

    def done(action: str, reason: str) -> TurnPolicyProposal:
        return TurnPolicyProposal(
            action=action,
            reason=reason,
            budget={
                "web_calls": 1 if action in (ACTION_WEB, ACTION_TOOL_WEB) else 0,
                "tool_calls": tool_budget,
                "fallback_tool_calls": len(fallback),
            },
        )

    # Bloqueio explícito do cliente (web_search_mode="off") vence qualquer
    # configuração de grounding/fallback, espelhando o contrato do item 2.
    if client_web_blocked:
        if has_tool and not dependent_weather:
            return done(ACTION_TOOL, REASON_CLIENT_OFF)
        if has_tool:
            return done(ACTION_TOOL, REASON_CLIENT_OFF)
        return done(ACTION_DIRECT, REASON_CLIENT_OFF)

    # Gate do servidor vence qualquer sinal de busca (explícito inclusive),
    # espelhando _resolve_web_search. O clima dependente ainda precisa de uma
    # localização validada vinda da busca: sem web, ele não é executável —
    # só outras ferramentas primárias sustentam um ``tool_only`` aqui.
    if server_web_enabled is False:
        if dependent_weather and not primary:
            return done(ACTION_DIRECT, REASON_DEPENDENT_BLOCKED)
        if has_tool:
            return done(ACTION_TOOL, REASON_WEB_DISABLED)
        return done(ACTION_DIRECT, REASON_WEB_DISABLED)

    # Gatilho web, na precedência real. Com tool_only (e sem pedido explícito
    # nem foco complementar), a busca atual só entra como fallback se a
    # ferramenta falhar — por isso não é proposta aqui.
    web_reason: str | None = None
    if client_web_search is True:
        web_reason = REASON_EXPLICIT_WEB
    elif search_focus or dependent_weather:
        web_reason = REASON_TOOL_COMPLEMENT
    elif not tool_only and intent_tier != "trivial":
        if needs_web_search:
            web_reason = REASON_PRE_ROUTER_WEB
        elif smart_intent == "web_research":
            web_reason = REASON_AUTO_ROUTER_WEB
        elif heuristic_should_search:
            web_reason = REASON_WEB_HEURISTIC

    if has_tool and web_reason:
        return done(ACTION_TOOL_WEB, web_reason)
    if has_tool:
        return done(ACTION_TOOL, REASON_TOOL_ONLY if tool_only else REASON_TOOL)
    if web_reason:
        return done(ACTION_WEB, web_reason)
    if intent_tier == "trivial":
        return done(ACTION_DIRECT, REASON_TRIVIAL)
    return done(ACTION_DIRECT, REASON_NO_SIGNAL)


def effective_turn_action(
    *,
    web_used: bool,
    tool_attempted: bool,
    has_tool_results: bool,
) -> str:
    """Ação efetivamente executada, derivada só dos desfechos observados."""
    if web_used and has_tool_results:
        return ACTION_TOOL_WEB
    if web_used:
        return ACTION_WEB
    if has_tool_results:
        return ACTION_TOOL
    # Tentativa sem resultado (ou nenhuma evidência): a geração segue direta.
    _ = tool_attempted
    return ACTION_DIRECT


def observed_turn_action(attempts: Sequence[dict]) -> str:
    """Ação observada a partir das TENTATIVAS registradas (não dos desfechos).

    Busca executada que voltou vazia conta como busca tentada; ferramenta
    reaproveitada (reconciliação) conta como participação de ferramenta,
    embora nenhum dispatch novo tenha ocorrido. Fallback só conta se tentou.
    """
    web_tried = any(
        a.get("kind") == "web" and a.get("attempted") for a in attempts
    )
    tool_used = any(
        a.get("kind") == "tool"
        and (a.get("attempted") or a.get("outcome") == "reused")
        for a in attempts
    )
    if web_tried and tool_used:
        return ACTION_TOOL_WEB
    if web_tried:
        return ACTION_WEB
    if tool_used:
        return ACTION_TOOL
    return ACTION_DIRECT


COVERAGE_COMPLETE = "complete"
COVERAGE_PARTIAL = "partial"
COVERAGE_ABSENT = "absent"

# Desfechos de busca tentada sem evidência utilizável (os mesmos enums que
# ``_resolve_web_search`` já reporta ao observer de sombra).
MISSING_WEB_OUTCOMES = frozenset({"empty", "failed", "timeout"})


def evidence_coverage_state(
    *,
    web_outcomes: Sequence[dict] = (),
    web_used: bool = False,
    has_tool_results: bool = False,
    has_failed_tools: bool = False,
    tool_attempted: bool = False,
) -> dict:
    """Estado de cobertura da evidência a partir dos sinais já observados.

    Reusa só resultados/estados que o fluxo já produziu (desfecho da busca,
    presença de resultado de ferramenta e falhas registradas) — nenhuma
    classificação nova é calculada e nenhuma chamada extra é feita. A
    classificação específica de catálogos/preços continua em
    ``web_search.formatter.classify_search_coverage``.

    ``partial``: algo confirmado presente, mas parte tentada ficou sem
    evidência (busca vazia/falha ou ferramenta que falhou). ``absent``:
    evidência foi tentada e nada utilizável voltou. Busca bloqueada
    (``off``/servidor) ou não tentada nunca conta como faltante.

    Busca prevista mas não executada por prazo vencido
    (``not_started_timeout`` com ``attempted=False``) é sinal próprio:
    conta para parcial/ausente quando havia evidência/planejamento, mas
    não vira ``web_missing`` — nada afirma que a busca foi executada.
    Bloqueios (``blocked_client_off``/``blocked_web_disabled``) seguem
    fora de ambos.
    """
    missing_web = [
        o for o in web_outcomes
        if o.get("attempted") and o.get("outcome") in MISSING_WEB_OUTCOMES
    ]
    planned_not_executed = [
        o for o in web_outcomes
        if not o.get("attempted") and o.get("outcome") == "not_started_timeout"
    ]
    present = bool(web_used or has_tool_results)
    missing = bool(missing_web or has_failed_tools)
    if present and (missing or planned_not_executed):
        state = COVERAGE_PARTIAL
    elif not present and (planned_not_executed or missing_web or (tool_attempted and has_failed_tools)):
        state = COVERAGE_ABSENT
    elif not present and tool_attempted and not web_used and not missing_web and not has_failed_tools:
        # Ferramenta tentada sem resultado nem falha registrada: ausente,
        # espelhando o aviso genérico já existente no turno.
        state = COVERAGE_ABSENT
    else:
        state = COVERAGE_COMPLETE
    return {
        "state": state,
        "web_missing": bool(missing_web),
        "web_missing_roles": sorted({str(o.get("role")) for o in missing_web if o.get("role")}),
        "web_not_executed": bool(planned_not_executed),
        "web_not_executed_roles": sorted({str(o.get("role")) for o in planned_not_executed if o.get("role")}),
        "tool_failed": bool(has_failed_tools),
    }


def shadow_divergence_reason(
    proposed_action: str,
    observed_action: str,
    attempts: Sequence[dict],
) -> str | None:
    """Motivo estável da divergência proposta×observada (None se convergem)."""
    if proposed_action == observed_action:
        return None
    if any(
        a.get("kind") == "tool"
        and a.get("role") == "conditional"
        and a.get("outcome") == "blocked_location_not_validated"
        for a in attempts
    ):
        return "dependent_weather_location_not_validated"
    if any(a.get("kind") == "web" and a.get("role") == "fallback" and a.get("attempted") for a in attempts):
        return "fallback_after_failure"
    if any(a.get("kind") == "tool" and a.get("role") == "fallback" and a.get("attempted") for a in attempts):
        return "fallback_tool_after_web_not_succeeded"
    if any(
        not a.get("attempted")
        and a.get("outcome") in ("config_read_failed", "connection_failed", "failed_before_call")
        for a in attempts
    ):
        return "attempt_never_started"
    if any(a.get("outcome") == "timeout" for a in attempts):
        return "timeout_after_start"
    return "observed_action_differs_from_proposal"
