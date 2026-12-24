"""CLI do runner Meta-Harness (etapa 01).

Uso (da raiz do repo, com a .venv)::

    .\\.venv\\Scripts\\python.exe backend\\tests\\run_meta_harness.py --export-dir meta-harness-out\\baseline
    .\\.venv\\Scripts\\python.exe backend\\tests\\run_meta_harness.py --case mh_trivial_pt --export-dir <dir>
    .\\.venv\\Scripts\\python.exe backend\\tests\\run_meta_harness.py --split reserved --reserved-path <path-to-cases_reserved_v1.json>

Sem ``--export-dir`` a exportação não acontece. O código de saída é o do
pytest. Cria ``--basetemp`` temporário gravável se não for informado.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Runner local Meta-Harness (offline, provedores falsos)")
    parser.add_argument("--case", default=None, help="ID do caso (filtro -k), ex.: mh_trivial_pt")
    parser.add_argument("--split", default="dev", choices=("dev", "reserved"), help="conjunto (padrão: dev)")
    parser.add_argument("--reserved-path", default=None, help="caminho externo para cases_reserved_v1.json (split=reserved)")
    parser.add_argument("--export-dir", default=None, help="diretório de saída (manifest.json/records.jsonl/summary.md)")
    parser.add_argument("--basetemp", default=None, help="diretório temporário novo e gravável para o pytest")
    args = parser.parse_args(argv)

    export_dir = Path(args.export_dir) if args.export_dir else None
    if export_dir is not None and not export_dir.is_absolute():
        export_dir = REPO_ROOT / export_dir
    if args.basetemp:
        # Pasta indicada pelo operador: nunca passar a pasta em si ao pytest —
        # criar um subdiretório exclusivo dentro dela (evita reutilizar dados).
        parent = Path(args.basetemp)
        parent.mkdir(parents=True, exist_ok=True)
        basetemp = tempfile.mkdtemp(prefix="meta-harness-pytest-", dir=str(parent))
    else:
        basetemp = tempfile.mkdtemp(prefix="meta-harness-pytest-")

    env = dict(os.environ)
    env["META_HARNESS_SPLIT"] = args.split
    if args.reserved_path:
        env["META_HARNESS_RESERVED_PATH"] = args.reserved_path
    if export_dir is not None:
        env["META_HARNESS_EXPORT_DIR"] = str(export_dir)

    cmd = [
        sys.executable, "-m", "pytest", "backend/tests/test_meta_harness_runner.py",
        "-q", "-p", "no:cacheprovider", "--basetemp", str(basetemp),
    ]
    if args.case:
        cmd += ["-k", args.case]
    print("[meta-harness] comando:", " ".join(cmd))
    if export_dir is not None:
        print(f"[meta-harness] exportação em: {export_dir}")
    result = subprocess.run(cmd, cwd=str(REPO_ROOT), env=env)
    if export_dir is not None:
        for name in ("manifest.json", "records.jsonl", "summary.md"):
            path = export_dir / name
            print(f"[meta-harness] {'OK ' if path.is_file() else 'FALTA'} {path}")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
