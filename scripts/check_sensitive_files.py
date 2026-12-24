"""Barreira de publicação. Não imprime nomes, conteúdo ou trechos de blobs."""
import argparse
import os
from collections import Counter
from fnmatch import fnmatchcase
from pathlib import Path
import re
import subprocess
import sys

MAX_BYTES = 10 * 1024 * 1024
PRIVATE_DIRS = {
    ".agent", ".agents", ".claude", ".codex", ".cursor", ".hermes", ".gemini",
    ".opencode", ".qwen", "secrets", ".aws", ".ssh", ".git",
}
PRIVATE_FILES = """
*.db *.db.* *.db-* *.sqlite* *.dump *.sql *.sql.* *.bak *.bak.* *.backup
*.tgz *.gz *.zip *.7z *.tar *.bz2 *.rar *.zst *.xz *.log *.log.* *.pem *.key
*.p12 *.pfx *.jks .env* *.env *.env.* .npmrc .netrc id_rsa* id_ed25519*
client_secret*.json credentials*.json service_account*.json service-account*.json
token*.json *oauth*.json
""".split()
SECRETS = re.compile(
    rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    rb"|(?:gh[pousr]_|github_pat_|sk-(?:proj-|or-v1-)?|AIza|GOCSPX-|ya29\.|1//)[a-zA-Z0-9_-]{24,}"
    rb"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    rb"|(?i:\b(?:api[_-]?key|client_secret|refresh_token|access_token|private_key|"
    rb"secret_access_key|password|vapid_private_key)\b['\"]?\s*[:=]\s*['\"]?[a-z0-9_+./=-]{20,})"
)
ARCHIVES = (b"PK\x03\x04", b"\x1f\x8b", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07",
            b"\xfd7zXZ\x00", b"BZh", b"\x28\xb5\x2f\xfd")


def path_risk(path):
    *dirs, name = path.replace("\\", "/").casefold().split("/")
    if PRIVATE_DIRS.intersection(dirs) or "backend/storage/" in "/".join([*dirs, name]):
        if not (dirs in (["backend", "storage", "attachments"], ["backend", "storage", "project_files"])
                and name == ".gitkeep"):
            return "diretorio-privado"
    if name != ".env.example" and any(fnmatchcase(name, pattern) for pattern in PRIVATE_FILES):
        return "nome-restrito"
    return None


def content_risk(data):
    if data.startswith(b"SQLite format 3\0"):
        return "sqlite"
    if data.startswith(ARCHIVES) or data[257:262] == b"ustar":
        return "compactado"
    if SECRETS.search(data):
        return "possivel-segredo"
    return None


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def changes(revisions):
    opts = ("--raw", "-z", "--no-abbrev", "--no-renames", "--diff-filter=ACMT")
    if not revisions:
        yield git("diff", "--cached", *opts)
        return
    base, head = revisions
    if not all(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) for sha in revisions):
        raise ValueError("SHA")
    commits = git("rev-list", f"{base}..{head}").splitlines()
    for commit in commits:
        yield git("diff-tree", "--root", "--no-commit-id", "-r", "--diff-merges=first-parent",
                  *opts, commit.decode("ascii"))


def git_risks(revisions):
    seen = set()
    for raw in changes(revisions):
        fields = iter(raw.split(b"\0"))
        for header in fields:
            if not header:
                continue
            _, mode, _, oid, _ = header.split()
            path = next(fields).decode("utf-8", "surrogateescape")
            risk = path_risk(path)
            if risk:
                yield risk
            elif mode not in (b"100644", b"100755"):
                yield "tipo-nao-autorizado"
            elif oid not in seen:
                seen.add(oid)
                sha = oid.decode("ascii")
                if int(git("cat-file", "-s", sha)) > MAX_BYTES:
                    yield "tamanho"
                else:
                    yield content_risk(git("cat-file", "blob", sha))


def artifacts(path):
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        yield "link"
    elif path.is_dir():
        for child in path.iterdir():
            yield from artifacts(child)
    elif path.is_file():
        risk = path_risk(path.as_posix())
        if risk:
            yield risk
        elif path.stat().st_size > MAX_BYTES:
            yield "tamanho"
        else:
            yield content_risk(path.read_bytes())
    else:
        raise ValueError("arquivo")


def inventory_paths():
    """Conta caminhos distintos, sem abrir arquivos, buscar blobs ou imprimir nomes."""
    def names(*args):
        raw = subprocess.check_output(
            ["git", "--no-replace-objects", *args], stderr=subprocess.DEVNULL,
            env={**os.environ, "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"})
        return {p for p in raw.split(b"\0") if p}

    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("histórico parcial")
    groups = {
        "índice": names("ls-files", "--cached", "--full-name", "-z", "--", ":/"),
        "HEAD": names("ls-tree", "--full-tree", "-r", "-z", "--name-only", "HEAD"),
        "histórico local": names("log", "--all", "--full-history", "-m", "--root",
                                 "--no-renames", "--no-ext-diff", "--no-textconv",
                                 "--format=", "--name-only", "-z", "HEAD"),
    }
    found = False
    for label, paths in groups.items():
        counts = Counter(path_risk(p.decode("utf-8", "surrogateescape")) for p in paths)
        counts.pop(None, None)
        found |= bool(counts)
        print(f"{label} = {sum(counts.values())} caminhos sinalizados")
        for reason, total in sorted(counts.items()):
            print(f"  {reason} = {total}")
    return int(found)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--staged", action="store_true")
    group.add_argument("--inventory-paths", action="store_true",
                       help="Somente nomes no índice, HEAD e histórico das refs locais. Não examina conteúdo.")
    group.add_argument("--range", nargs=2, metavar=("BASE_SHA", "HEAD_SHA"))
    group.add_argument("--artifacts", type=Path, nargs="+", metavar="CAMINHO")
    args = parser.parse_args()
    try:
        if args.inventory_paths:
            return inventory_paths()
        if args.artifacts:
            results = (risk for path in args.artifacts for risk in artifacts(path))
        else:
            results = git_risks(args.range)
        counts = Counter(results)
    except (OSError, subprocess.CalledProcessError, ValueError, RuntimeError):
        print("Verificação incompleta. Interrompa a publicação.", file=sys.stderr)
        return 2
    ok = counts.pop(None, 0)
    print(f"Verificados sem alerta = {ok}. Bloqueios = {sum(counts.values())}.")
    for reason, total in sorted(counts.items()):
        print(f"{reason} = {total}")
    return int(bool(counts))


if __name__ == "__main__":
    sys.exit(main())
