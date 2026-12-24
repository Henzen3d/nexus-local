"""Deploy de atualização do NexusLocal. Nunca migra entre layouts."""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing

ROOT = Path(__file__).resolve().parents[1]
DATA = Path("/home/osmar/nexusdata")
LEGACY = "/app/backend/nexuslocal.db"
EXTERNAL = "/app/nexusdata"
SUFFIXES = ("", "-wal", "-shm")
FILES = {"legacy": "docker-compose.yml", "persistent": "docker-compose.persistent.yml"}


class Abort(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Abort(reason)


def run(*argv, timeout=None):
    # Nunca encaminhe inspeção de container, ambiente, configuração ou logs ao terminal.
    result = subprocess.run(argv, cwd=ROOT, env={**os.environ, "COMPOSE_REMOVE_ORPHANS": "0"}, capture_output=True, text=True,
                            errors="replace", timeout=timeout)
    require(result.returncode == 0, f"{argv[0]} {argv[1]} falhou (saída {result.returncode})")
    return result.stdout.strip()


def db_path(layout):
    return (ROOT / "backend" if layout == "legacy" else DATA / "database") / "nexuslocal.db"


def expected(layout):
    db = db_path(layout)
    if layout == "legacy":
        return {**{LEGACY + s: Path(str(db) + s) for s in SUFFIXES},
                "/app/backend/storage": ROOT / "backend/storage", "/app/logs": ROOT / "logs"}
    return {EXTERNAL: db.parent, "/app/backend/storage": DATA / "storage",
            "/app/logs": DATA / "logs"}


def classify(binds, env):
    candidates = [layout for layout in FILES if binds == expected(layout)]
    require(len(candidates) == 1, "Mounts ambíguos ou externos ao layout aprovado")
    layout = candidates[0]
    if layout == "legacy":
        require((env.get("DB_PATH") or LEGACY) == LEGACY, "DB_PATH legado divergente")
    else:
        require(env.get("DB_PATH") == EXTERNAL + "/nexuslocal.db"
                and env.get("DB_REQUIRE_EXISTING") == "1", "Banco persistente sem guarda ou caminho correto")
    return layout


def check_paths(layout):
    db = db_path(layout)
    require(db.is_file() and not db.is_symlink() and db.stat().st_size > 0,
            "Banco ausente, vazio ou inválido")
    for mount, path in expected(layout).items():
        require(path.resolve() == path, "Link inesperado em um mount")
        if not mount.startswith(LEGACY):
            require(path.is_dir(), "Diretório obrigatório ausente")
    for suffix in SUFFIXES[1:]:
        side = Path(str(db) + suffix)
        require(not side.is_symlink() and (not side.exists() or side.is_file()),
                "WAL/SHM inválido. Preserve o container e investigue antes de continuar")


def inspect_active():
    backend, tunnel = json.loads(run("docker", "inspect", "nexus_backend", "nexus_tunnel"))
    labels = backend["Config"]["Labels"]
    require(backend["State"]["Running"] and not backend["State"]["Restarting"]
            and tunnel["State"]["Running"] and not tunnel["State"]["Restarting"],
            "Backend ou túnel não está estável")
    require(labels["com.docker.compose.project"] == "nexuslocal"
            and labels["com.docker.compose.service"] == "backend"
            and Path(labels["com.docker.compose.project.working_dir"]).resolve() == ROOT,
            "Projeto Compose ou checkout incorreto")
    mounts = backend["Mounts"]
    require(all(m["RW"] for m in mounts) and len(mounts) == 1 + sum(m["Type"] == "bind" for m in mounts)
            and any(m["Type"] == "volume" and m.get("Name") == "nexuslocal_fastembed_cache"
                    and m["Destination"] == "/root/.cache/fastembed" for m in mounts),
            "Volumes diferentes do esperado")
    binds = {m["Destination"]: Path(m["Source"]) for m in mounts if m["Type"] == "bind"}
    layout = classify(binds, dict(v.split("=", 1) for v in backend["Config"]["Env"] if "=" in v))
    check_paths(layout)
    # Um bind antigo pode continuar apontando para um inode desvinculado no host.
    inside = LEGACY if layout == "legacy" else EXTERNAL + "/nexuslocal.db"
    stat_code = "import os,sys,json; print(json.dumps([os.stat(p).st_ino for p in sys.argv[1:]]))"
    suffixes = SUFFIXES if layout == "legacy" else ("",)
    inodes = json.loads(run("docker", "exec", "nexus_backend", "python", "-c", stat_code,
                            *(inside + s for s in suffixes)))
    require(inodes == [Path(str(db_path(layout)) + s).stat().st_ino for s in suffixes],
            "Banco ou auxiliares diferentes no host e no container")
    return layout, backend["Id"], (tunnel["Id"], tunnel["State"]["StartedAt"])


def running_images():
    """Identify the two live images independently of the checkout or mutable latest tags."""
    containers = json.loads(run("docker", "inspect", "nexus_backend", "nexus_frontend"))
    require(len(containers) == 2, "Par de imagens de retorno incompleto")
    images = {}
    for service, container in zip(("backend", "frontend"), containers):
        labels = container["Config"]["Labels"]
        require(container["State"]["Running"] and not container["State"]["Restarting"]
                and labels.get("com.docker.compose.project") == "nexuslocal"
                and labels.get("com.docker.compose.service") == service
                and Path(labels["com.docker.compose.project.working_dir"]).resolve() == ROOT,
                "Serviço de retorno indisponível ou de outro projeto")
        image = container["Image"]
        require(re.fullmatch("sha256:[0-9a-f]{64}", image), "ID de imagem inválido")
        tag = f"nexuslocal-{service}:rollback-{image.split(':')[1]}"
        images[tag] = image
    return images


def verify_rollback(images):
    for tag, image in images.items():
        require(run("docker", "image", "inspect", "--format", "{{.Id}}", tag) == image,
                "Imagem de retorno ausente ou divergente")


def preserve_rollback():
    images = running_images()
    for tag, image in images.items():
        existing = run("docker", "image", "ls", "--no-trunc", "--quiet", "--filter", f"reference={tag}")
        require(existing in ("", image), "Tag de retorno já aponta para outra imagem")
        if not existing:
            run("docker", "image", "tag", image, tag)
    verify_rollback(images)
    for tag in images:
        print(f"Imagem de retorno verificada = {tag}")
    return images


def compose(layout, *args):
    env = ROOT / ".env" if layout == "legacy" else DATA / "secrets/frontend.env"
    return run("docker", "compose", "--env-file", str(env), "-p", "nexuslocal", "-f", FILES[layout], *args)


def validate_config(layout):
    require(not any(os.getenv(k) for k in ("COMPOSE_REMOVE_ORPHANS", "COMPOSE_PROFILES",
            "NEXUS_STORAGE_DIR", "NEXUS_DATA_ROOT", "NEXUS_LOG_DIR", "NEXUS_SECRETS_DIR")),
            "Remova substituições de layout ou perfis do ambiente do operador")
    cfg = json.loads(compose(layout, "config", "--format", "json"))
    service = cfg["services"]["backend"]
    binds = {m["target"]: Path(m["source"]) for m in service["volumes"] if m["type"] == "bind"}
    require(classify(binds, service["environment"]) == layout, "Configuração e mounts ativos divergem")
    require(bool(service["environment"].get("JWT_SECRET")), "Configuração de autenticação ausente")
    cache = "/root/.cache/fastembed"
    require(service["environment"].get("FASTEMBED_CACHE_PATH") == cache and any(
        m["type"] == "volume" and m.get("source") == "fastembed_cache" and m["target"] == cache
        and not m.get("read_only") for m in service["volumes"]
    ), "FastEmbed sem volume persistente no caminho configurado")
    if layout == "persistent":
        for name in ("frontend.env", "backend.env"):
            private = DATA / "secrets" / name
            require(private.is_file() and private.resolve() == private and not private.stat().st_mode & 0o077,
                    "Arquivo de configuração externo ausente ou permissivo")
    require(all(m.get("bind", {}).get("create_host_path", False) is False
                    for m in service["volumes"] if m["type"] == "bind" and (layout == "persistent" or m["target"].startswith(LEGACY))), "Bind permite criação automática")


def integrity(conn):
    require(conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Integridade SQLite falhou")


def snapshot(layout):
    directory = DATA / "backups"
    require(directory.is_dir() and directory.resolve() == directory and not directory.stat().st_mode & 0o077,
            "Prepare diretório externo de backups privado (0700)")
    with closing(sqlite3.connect(db_path(layout).as_uri() + "?mode=ro", uri=True)) as src:
        integrity(src)
        fd, name = tempfile.mkstemp(prefix="nexuslocal_backup_", suffix=".db", dir=directory)
        os.close(fd)
        with closing(sqlite3.connect(name)) as dst:
            src.backup(dst)
        with closing(sqlite3.connect(Path(name).as_uri() + "?mode=ro", uri=True)) as copy:
            integrity(copy)
    print(f"Backup verificado em {name}")


def prepare_restart(layout):
    check_paths(layout)
    if layout == "legacy":
        for suffix in SUFFIXES[1:]:
            Path(str(db_path(layout)) + suffix).touch(mode=0o600, exist_ok=True)


def verify_health():
    probe = ("import json,urllib.request; "
             "print(json.load(urllib.request.urlopen('http://localhost:8000/health',timeout=3))['status'])")
    for _ in range(30):
        try:
            if run("docker", "exec", "nexus_backend", "python", "-c", probe, timeout=6) == "ok":
                return
        except (Abort, subprocess.TimeoutExpired):
            pass
        time.sleep(2)
    raise Abort("Health interno indisponível. Não faça limpeza nem retorne ao banco antigo")


def deploy(layout=None, sha=None):
    active = inspect_active()
    require(layout is None or active[0] == layout, "Layout solicitado não está ativo")
    layout = active[0]
    validate_config(layout)
    print(f"Layout confirmado por mounts e ambiente = {layout}")
    if not sha:
        return
    require(re.fullmatch("[a-f0-9]{40}", sha), "Informe o SHA completo autorizado")
    require(run("git", "branch", "--show-current") == "main" and
            not run("git", "status", "--porcelain"), "Use main com checkout limpo")
    require(run("git", "ls-remote", "--heads", "origin", "refs/heads/main").split()[:1] == [sha],
            "SHA remoto diferente do autorizado")
    before = run("git", "rev-parse", "HEAD")
    snapshot(layout)
    run("git", "pull", "--ff-only", "origin", "main")
    require(run("git", "rev-parse", "HEAD") == sha, "SHA pós-pull divergente")
    require(not run("git", "diff", "--name-only", before, sha, "--", "scripts/deploy.sh", "scripts/deploy.py"),
            "Procedimento atualizado pelo pull. Revise e repita com a nova versão")
    validate_config(layout)
    rollback = preserve_rollback()
    compose(layout, "build", "--no-cache", "backend", "frontend")
    verify_rollback(rollback)
    require(running_images() == rollback, "Imagens ativas mudaram durante o build")
    require(inspect_active() == active, "Estado mudou durante o build")
    require(run("git", "rev-parse", "HEAD") == sha and not run("git", "status", "--porcelain"),
            "Checkout mudou durante o build")
    validate_config(layout)
    print("Iniciando parada do backend. Se falhar, mantenha o layout e siga o procedimento de recuperação.")
    compose(layout, "stop", "backend")
    prepare_restart(layout)
    compose(layout, "up", "-d", "--no-deps", "--no-build", "--force-recreate", "backend", "frontend")
    verify_health()
    verify_rollback(rollback)
    after = inspect_active()
    require(after[0] == layout and after[1] != active[1] and after[2] == active[2],
            "Recriação ou continuidade do túnel não confirmada")
    compose(layout, "ps")
    print("Health e mounts confirmados. Revisar logs privados e fazer smoke antes da limpeza manual.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layout", choices=FILES)
    parser.add_argument("--apply", metavar="SHA")
    options = parser.parse_args()
    if options.apply and not options.layout:
        parser.error("--apply exige --layout")
    try:
        deploy(options.layout, options.apply)
    except Abort as error:
        sys.exit(f"Interrompido. {error}")
    except (OSError, subprocess.SubprocessError, sqlite3.Error, KeyError, ValueError, TypeError) as error:
        sys.exit(f"Falha de operação ou configuração ({type(error).__name__}). Verifique localmente.")
