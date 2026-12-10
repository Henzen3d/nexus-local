"""Núcleo puro do runner Meta-Harness (etapa 01).

Sem imports de ``backend.database``: este módulo só lê os casos versionados,
valida os registos exportáveis contra a allowlist aprovada, monta o manifesto
e escreve JSON/JSONL + resumo Markdown num diretório de saída escolhido na
execução (fora dos arquivos rastreados).

Regras do plano 01 aplicadas aqui:
- Campos desconhecidos são REJEITADOS no export (``validate_record``).
- Registos nunca carregam texto livre do usuário, prompts reais, memória,
  tokens de acesso nem raciocínio oculto: só enums de decisão/estado, fontes
  sintéticas, contagens, tokens (nulos nos fakes) e durações do relógio fake.
- O manifesto não tem timestamps: duas execuções offline sobre o mesmo
  checkout produzem os mesmos bytes (git SHA + hash do patch/worktree).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "meta-harness-export-v2"
FIXTURE_VERSION = "meta-harness-cases-v1"
RUBRIC_VERSION = "rubric-v1"
PROFILE = "fake-offline-v1"
SEED = 20261208
MODEL_ID = "fake-chat-model-v1"
MODEL_VERSION = "fake-1"
PROVIDER = "fake"
LIMITS = {
    "max_provider_calls_per_case": 3,
    "case_timeout_ms": 14000,
    "offline_only": True,
}

# Lista aprovada de campos de topo de cada registo exportado.
APPROVED_FIELDS = frozenset({
    "case_id",
    "split",
    "category",
    "language",
    "decision",
    "result",
    "reason_code",
    "events",
    "source_url",
    "calls",
    "shadow_version",
    "shadow_action",
    "shadow_reason",
    "shadow_budget",
    "shadow_proposed_action",
    "shadow_proposed_reason",
    "shadow_observed_action",
    "shadow_diverged",
    "shadow_divergence_reason",
    "shadow_attempts",
    "tokens_input",
    "tokens_output",
    "durations_ms",
    "quality",
    "cache_state",
})
APPROVED_EVENT_FIELDS = frozenset({"seq", "stage", "state"})
APPROVED_CALL_FIELDS = frozenset({"provider", "web", "tool", "aux"})
APPROVED_QUALITY_FIELDS = frozenset({"adherence", "correctness", "support"})
# Campos da política em sombra: ausentes em registos v1 (etapa 01 e primeira
# sombra da etapa 02) — ``normalize_record`` os preenche e ``validate_record``
# aceita a ausência apenas para leitura compatível desses relatórios.
SHADOW_FIELDS = frozenset({
    "shadow_version",
    "shadow_action",
    "shadow_reason",
    "shadow_budget",
    "shadow_proposed_action",
    "shadow_proposed_reason",
    "shadow_observed_action",
    "shadow_diverged",
    "shadow_divergence_reason",
    "shadow_attempts",
})
APPROVED_ATTEMPT_FIELDS = frozenset({"kind", "family", "role", "attempted", "outcome", "conditional"})
APPROVED_BUDGET_FIELDS = frozenset({"web_calls", "tool_calls", "fallback_tool_calls"})

# Metadados variáveis removidos antes de comparar duas rodadas (plano 01).
VOLATILE_KEYS = frozenset({"generated_at", "timestamp", "run_started_at", "elapsed_wall_ms"})

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "meta_harness"


def cases_path(split: str = "dev") -> Path:
    if split == "dev":
        return FIXTURES_DIR / "cases_v1.json"
    return FIXTURES_DIR / f"cases_{split}_v1.json"


def load_cases(split: str = "dev", reserved_path: str | Path | None = None) -> dict[str, Any]:
    """Lê o arquivo de casos do split pedido.

    Para ``split=reserved``, um caminho externo pode ser fornecido via
    ``reserved_path`` (ou ``META_HARNESS_RESERVED_PATH`` no runner). O
    conjunto reservado não é versionado: se o arquivo não existir, o erro é
    explícito (falha de ambiente, não do produto) e nenhum artefato é fingido."""
    if split == "reserved" and reserved_path:
        path = Path(reserved_path)
        if not path.is_file():
            raise FileNotFoundError(f"conjunto reservado externo não encontrado: {path}")
    else:
        path = cases_path(split)
        if not path.is_file():
            raise FileNotFoundError(
                f"conjunto meta-harness '{split}' não montado em {path} "
                "(o reservado é separado pelo revisor antes de ajustar candidatos)"
            )
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("split") != split:
        raise ValueError(f"split do arquivo {path.name} diverge do pedido: {data.get('split')!r} != {split!r}")
    return data


def validate_record(record: dict[str, Any]) -> None:
    """Rejeita qualquer campo fora da allowlist aprovada (topo e aninhados).

    Registos legados (v1) sem os campos de sombra são aceitos para leitura;
    ``normalize_record`` preenche os defaults antes de um re-export.
    """
    unknown = set(record) - APPROVED_FIELDS
    if unknown:
        raise ValueError(f"campos fora da allowlist no export: {sorted(unknown)}")
    missing = (APPROVED_FIELDS - SHADOW_FIELDS) - set(record)
    if missing:
        raise ValueError(f"campos obrigatórios ausentes no export: {sorted(missing)}")
    for event in record["events"]:
        bad = set(event) - APPROVED_EVENT_FIELDS
        if bad:
            raise ValueError(f"campo de evento fora da allowlist: {sorted(bad)}")
    bad_calls = set(record["calls"]) - APPROVED_CALL_FIELDS
    if bad_calls:
        raise ValueError(f"campo de calls fora da allowlist: {sorted(bad_calls)}")
    bad_quality = set(record["quality"]) - APPROVED_QUALITY_FIELDS
    if bad_quality:
        raise ValueError(f"campo de quality fora da allowlist: {sorted(bad_quality)}")
    budget = record.get("shadow_budget")
    if isinstance(budget, dict):
        bad_budget = set(budget) - APPROVED_BUDGET_FIELDS
        if bad_budget:
            raise ValueError(f"campo de shadow_budget fora da allowlist: {sorted(bad_budget)}")
    for attempt in record.get("shadow_attempts") or []:
        bad_attempt = set(attempt) - APPROVED_ATTEMPT_FIELDS
        if bad_attempt:
            raise ValueError(f"campo de shadow_attempts fora da allowlist: {sorted(bad_attempt)}")


def normalize_record(record: dict[str, Any]) -> dict[str, Any]:
    """Cópia com defaults v2 — relatórios v1 seguem legíveis sem inventar dado.

    A proposta legada (``shadow_action``/``shadow_reason``/``shadow_budget``)
    é preservada nos campos ``shadow_proposed_*``; tentativas não registradas
    na época ficam ``[]`` e a ação observada ``None`` (não reconstruível).
    """
    out = dict(record)
    proposed = out.get("shadow_proposed_action") or out.get("shadow_action")
    out.setdefault("shadow_version", 2 if "shadow_attempts" in out else 1)
    out.setdefault("shadow_action", proposed)
    out.setdefault("shadow_proposed_action", proposed)
    out.setdefault("shadow_reason", out.get("shadow_proposed_reason"))
    out.setdefault("shadow_proposed_reason", out.get("shadow_reason"))
    out.setdefault("shadow_budget", None)
    out.setdefault("shadow_observed_action", None)
    out.setdefault("shadow_diverged", False)
    out.setdefault("shadow_divergence_reason", None)
    out.setdefault("shadow_attempts", [])
    return out


def load_records(path: str | Path) -> list[dict[str, Any]]:
    """Lê um ``records.jsonl`` (v1 ou v2), normaliza e valida cada registo."""
    records = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = normalize_record(json.loads(line))
        validate_record(record)
        records.append(record)
    return records


def strip_volatile(value: Any) -> Any:
    """Cópia profunda sem metadados variáveis (timestamps etc.)."""
    if isinstance(value, dict):
        return {k: strip_volatile(v) for k, v in value.items() if k not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [strip_volatile(v) for v in value]
    return value


def _git(repo_root: Path, *args: str) -> bytes:
    try:
        out = subprocess.run(
            ["git", *args], cwd=str(repo_root), capture_output=True, timeout=30,
        )
        return out.stdout if out.returncode == 0 else b""
    except Exception:
        return b""


def patch_hash(repo_root: Path, tracked_extra_files: list[Path]) -> tuple[str, str]:
    """(estado, hash) determinístico do worktree: diff rastreado + status +
    conteúdo dos arquivos novos desta etapa (ainda não rastreados)."""
    porcelain = _git(repo_root, "status", "--porcelain=v1", "--untracked-files=normal")
    diff = _git(repo_root, "diff", "--binary", "HEAD")
    digest = hashlib.sha256()
    digest.update(diff)
    digest.update(porcelain)
    for path in tracked_extra_files:
        digest.update(path.name.encode("utf-8"))
        if path.is_file():
            digest.update(path.read_bytes())
    if not porcelain.strip() and not diff.strip():
        return "clean", None  # type: ignore[return-value]
    return "dirty", digest.hexdigest()


def build_manifest(records: list[dict[str, Any]], cases_meta: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    extra = [
        Path(__file__),
        Path(__file__).parent / "test_meta_harness_runner.py",
        Path(__file__).parent / "run_meta_harness.py",
        cases_path(cases_meta.get("split", "dev")),
    ]
    state, phash = patch_hash(repo_root, [p for p in extra if p.is_file()])
    return {
        # Formato de export v2 (política em sombra separada); relatórios v1
        # já gravados permanecem legíveis via ``load_records``.
        "schema_version": SCHEMA_VERSION,
        "fixture_version": cases_meta.get("fixture_version", FIXTURE_VERSION),
        "rubric_version": cases_meta.get("rubric_version", RUBRIC_VERSION),
        "split": cases_meta.get("split", "dev"),
        "git_sha": _git(repo_root, "rev-parse", "HEAD").decode("utf-8", "replace").strip() or "unknown",
        "worktree_state": state,
        "patch_hash": phash,
        "profile": PROFILE,
        "seed": SEED,
        "model_id": MODEL_ID,
        "model_version": MODEL_VERSION,
        "provider": PROVIDER,
        "limits": dict(LIMITS),
        "case_count": len(records),
        "passed": sum(1 for r in records if r.get("result") == "pass"),
        "failed": sum(1 for r in records if r.get("result") != "pass"),
    }


def _quality_cell(value: Any) -> str:
    return "-" if value is None else str(value)


def summarize(records: list[dict[str, Any]], manifest: dict[str, Any], cases_meta: dict[str, Any]) -> str:
    """Resumo Markdown determinístico (sem timestamps)."""
    by_id = {c["id"]: c for c in cases_meta.get("cases", [])}
    lines = [
        "# Meta-Harness — linha de base (etapa 01)",
        "",
        f"- Perfil: `{manifest['profile']}` (provedores falsos, offline, SQLite descartável)",
        f"- Esquema: `{manifest['schema_version']}` · Fixture: `{manifest['fixture_version']}` · Rubrica: `{manifest['rubric_version']}`",
        f"- Split: `{manifest['split']}` · Casos: {manifest['case_count']} · Passaram: {manifest['passed']} · Falharam: {manifest['failed']}",
        f"- Git SHA: `{manifest['git_sha']}` · Worktree: `{manifest['worktree_state']}`"
        + (f" · patch_hash: `{manifest['patch_hash']}`" if manifest.get("patch_hash") else ""),
        f"- Seed: {manifest['seed']} · Modelo fake: `{manifest['model_id']}` ({manifest['model_version']}) via `{manifest['provider']}`",
        f"- Limites: {json.dumps(manifest['limits'], sort_keys=True, ensure_ascii=False)}",
        "",
        "## Resultados por caso",
        "",
        "| Caso | Categoria | Decisão observada | Resultado | Ader. | Corr. | Sup. | Chamadas (prov/web/tool/aux) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in sorted(records, key=lambda x: x["case_id"]):
        gap = " ⚠ lacuna conhecida" if by_id.get(r["case_id"], {}).get("known_gap") else ""
        lines.append(
            f"| {r['case_id']}{gap} | {r['category']} | {r['decision']} | {r['result']} "
            f"| {_quality_cell(r['quality']['adherence'])} | {_quality_cell(r['quality']['correctness'])} "
            f"| {_quality_cell(r['quality']['support'])} "
            f"| {r['calls']['provider']}/{r['calls']['web']}/{r['calls']['tool']}/{r['calls']['aux']} |"
        )
    gaps = [c for c in cases_meta.get("cases", []) if c.get("known_gap")]
    lines += ["", "## Lacunas conhecidas registradas na linha de base", ""]
    if gaps:
        lines += [f"- `{c['id']}`: comportamento atual registrado em `cases_v1.json` (`known_gap: true`)." for c in gaps]
    else:
        lines.append("- Nenhuma.")
    lines += [
        "",
        "## Reprodução",
        "",
        "```powershell",
        ".\\.venv\\Scripts\\python.exe backend\\tests\\run_meta_harness.py --export-dir <dir> --basetemp <dir gravável novo>",
        ".\\.venv\\Scripts\\python.exe -m pytest backend/tests/test_meta_harness_runner.py -q -p no:cacheprovider --basetemp <dir gravável novo>",
        "```",
        "",
        "Filtro por caso: `pytest ... -k mh_trivial_pt` ou `run_meta_harness.py --case mh_trivial_pt`.",
        "Exportação: defina `META_HARNESS_EXPORT_DIR` (ou use o CLI) para gravar `manifest.json`, `records.jsonl` e este resumo fora dos arquivos rastreados.",
        "",
        "Rubrica rubric-v1 (0–2): aderência, correção e suporte de evidência; `null` = dimensão inaplicável. "
        "Tokens são `null` nos fakes (sem uso de provedor real). Durações vêm do relógio fake determinístico.",
        "",
    ]
    return "\n".join(lines)


def write_export(out_dir: Path, records: list[dict[str, Any]], manifest: dict[str, Any], cases_meta: dict[str, Any]) -> dict[str, Path]:
    """Valida TODOS os registos antes de escrever qualquer arquivo."""
    records = [normalize_record(r) for r in records]
    for record in records:
        validate_record(record)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    records_path = out_dir / "records.jsonl"
    summary_path = out_dir / "summary.md"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    ordered = sorted(records, key=lambda r: r["case_id"])
    records_path.write_text(
        "".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in ordered),
        encoding="utf-8",
    )
    summary_path.write_text(summarize(ordered, manifest, cases_meta), encoding="utf-8")
    return {"manifest": manifest_path, "records": records_path, "summary": summary_path}
