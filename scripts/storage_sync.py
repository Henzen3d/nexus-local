"""Sincronização verificada do storage persistente (etapas 00.5A/00.5B).

Migração e reversão copiam ``backend/storage`` depois de interromper as
gravações. Uma cópia incremental simples (``rsync -a`` sem ``--delete``)
deixa arquivo excluído reaparecer no destino e não prova o que foi copiado.
Este módulo faz, nesta ordem:

1. prepara um *staging* vazio com cópia fiel da origem;
2. monta o manifesto da origem (caminho relativo, tamanho e SHA-256);
3. verifica o staging contra o manifesto (sem falta, sobra ou divergência);
4. publica no destino como espelho — arquivos novos/alterados entram e os
   removidos na origem **saem** do destino;
5. verifica o destino contra o mesmo manifesto.

Com os escritores parados, a troca por diretório mantém a versão anterior
ao lado do staging. As duas renomeações exigem o mesmo sistema de arquivos.
Em caso de interrupção abrupta, verificar a pasta storage-previous-* antes
de religar o serviço. Usar staging e manifesto fora do checkout.

Somente stdlib. Não abre o banco. Uso:

    python scripts/storage_sync.py \
        --source /home/osmar/nexusdata/storage \
        --staging /home/osmar/nexusdata/backups/staging-<data> \
        --target backend/storage \
        --manifest-out /home/osmar/nexusdata/backups/storage-<data>.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Iterable, Optional

MANIFEST_VERSION = 1
SHA_CHUNK = 1024 * 1024
MAX_PROBLEMS_SHOWN = 5


class SyncVerificationError(RuntimeError):
    """Staging ou destino divergiu do manifesto; nada deve ser publicado."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(SHA_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _files(root: Path) -> Iterable[Path]:
    return (item for item in sorted(root.rglob("*")) if item.is_file())


def _dirs(root: Path) -> list[str]:
    return sorted(_relative(item, root) for item in root.rglob("*") if item.is_dir())


def build_manifest(root: Path) -> dict:
    """Manifesto da origem: versão, caminhos, tamanhos, SHA-256 e diretórios."""
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"origem do storage ausente: {root}")
    _check_tree(root)
    files = {}
    for item in _files(root):
        files[_relative(item, root)] = {"size": item.stat().st_size, "sha256": _sha256(item)}
    return {
        "version": MANIFEST_VERSION,
        "source": str(root),
        "directories": _dirs(root),
        "files": files,
    }


def write_manifest(manifest: dict, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(manifest, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def read_manifest(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("version") != MANIFEST_VERSION or not isinstance(data.get("files"), dict):
        raise ValueError(f"manifesto inválido: {path}")
    return data


def diff_tree(root: Path, manifest: dict) -> dict:
    """Completa a árvore contra o manifesto sem lançar; devolve as divergências."""
    root = Path(root)
    expected = manifest["files"]
    actual = {_relative(item, root): item for item in _files(root)} if root.is_dir() else {}
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    changed = []
    for relative in sorted(set(expected) & set(actual)):
        item = actual[relative]
        if item.stat().st_size != expected[relative]["size"] or _sha256(item) != expected[relative]["sha256"]:
            changed.append(relative)
    expected_dirs = set(manifest.get("directories", []))
    actual_dirs = set(_dirs(root)) if root.is_dir() else set()
    return {
        "missing": missing,
        "extra": extra,
        "changed": changed,
        "missing_dirs": sorted(expected_dirs - actual_dirs),
        "extra_dirs": sorted(actual_dirs - expected_dirs),
    }


def verify_tree(root: Path, manifest: dict, label: str) -> None:
    """Levanta SyncVerificationError quando a árvore diverge do manifesto."""
    problems = diff_tree(root, manifest)
    total = sum(len(problems[key]) for key in problems)
    if total:
        summary = ", ".join(f"{key}={len(problems[key])}" for key in problems)
        shown = [f"{key}: {problems[key][:MAX_PROBLEMS_SHOWN]}" for key in problems if problems[key]]
        raise SyncVerificationError(f"{label} divergiu do manifesto ({summary}) — {'; '.join(shown)}")


def stage_tree(source: Path, staging: Path) -> dict:
    """Copia a origem para um staging vazio e devolve o manifesto da origem."""
    source = Path(source)
    staging = Path(staging)
    if staging.exists() and any(staging.iterdir()):
        raise ValueError(f"staging precisa estar vazio: {staging}")
    _validate_paths(source, staging)
    _check_tree(source)
    staging.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, staging, dirs_exist_ok=True, copy_function=shutil.copy2)
    return build_manifest(source)


def _check_tree(root):
    def fail(error):
        raise error

    for directory, folders, files in os.walk(root, onerror=fail):
        for name in folders + files:
            item = Path(directory, name)
            if item.is_symlink() or getattr(item, "is_junction", lambda: False)() or not (item.is_dir() or item.is_file()):
                raise ValueError("storage contém link ou entrada especial")


def _validate_paths(*paths):
    roots = []
    for item in paths:
        if item is None:
            continue
        path = Path(item)
        if path.is_symlink():
            raise ValueError("link como raiz do storage")
        root = path.resolve()
        if root == root.parent or any(root == p or root in p.parents or p in root.parents for p in roots):
            raise ValueError("caminhos do storage precisam ser independentes")
        roots.append(root)


def publish_tree(staging: Path, target: Path, manifest: dict) -> None:
    """Troca offline. Se a instalação ou a conferência falhar, restaura a árvore anterior."""
    _validate_paths(staging, target)
    verify_tree(staging, manifest, "staging")
    target.parent.mkdir(parents=True, exist_ok=True)
    if staging.stat().st_dev != target.parent.stat().st_dev:
        raise ValueError("staging e destino exigem o mesmo sistema de arquivos")
    previous = None
    if target.exists():
        if not target.is_dir() or os.path.ismount(target):
            raise ValueError("destino inválido ou montado")
        previous = Path(tempfile.mkdtemp(prefix="storage-previous-", dir=staging.parent)) / "storage"
        os.replace(target, previous)
    installed = False
    try:
        os.replace(staging, target)
        installed = True
        verify_tree(target, manifest, "destino")
    except BaseException:
        if installed:
            os.replace(target, staging)
        if previous is not None:
            os.replace(previous, target)
        raise


def snapshot_tree(target: Path, snapshot: Path) -> None:
    """Preserva o destino anterior antes da publicação (área de backups)."""
    target = Path(target)
    snapshot = Path(snapshot)
    if snapshot.exists() and any(snapshot.iterdir()):
        raise ValueError(f"diretório de snapshot precisa estar vazio: {snapshot}")
    snapshot.mkdir(parents=True, exist_ok=True)
    if target.exists():
        _check_tree(target)
        shutil.copytree(target, snapshot, dirs_exist_ok=True, copy_function=shutil.copy2)


def sync_storage(source: Path, staging: Path, target: Path, manifest_out: Optional[Path] = None) -> dict:
    """Fluxo completo: staging vazio → manifesto → verificação → publicação."""
    _validate_paths(source, staging, target, manifest_out)
    manifest = stage_tree(source, staging)
    if manifest_out:
        write_manifest(manifest, Path(manifest_out))
    publish_tree(staging, target, manifest)
    return manifest


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, required=True, help="árvore autoritativa (dados atuais)")
    parser.add_argument("--staging", type=Path, required=True, help="diretório vazio para a cópia verificada")
    parser.add_argument("--target", type=Path, required=True, help="destino do espelho")
    parser.add_argument("--manifest-out", type=Path, help="onde gravar o manifesto JSON")
    parser.add_argument("--snapshot-dir", type=Path, help="cópia do destino anterior antes de publicar")
    args = parser.parse_args(argv)

    try:
        _validate_paths(args.source, args.staging, args.target, args.manifest_out, args.snapshot_dir)
        if args.snapshot_dir:
            snapshot_tree(args.target, args.snapshot_dir)
        manifest = sync_storage(args.source, args.staging, args.target, args.manifest_out)
    except (SyncVerificationError, ValueError, OSError) as exc:
        print(f"[ERRO] {exc}")
        return 1

    files = manifest["files"]
    print(
        f"[OK] {len(files)} arquivo(s), {sum(f['size'] for f in files.values())} bytes, "
        f"verificados na origem, no staging e no destino."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
