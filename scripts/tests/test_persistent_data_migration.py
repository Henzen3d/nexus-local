"""Dados persistentes fora do checkout — testes das etapas 00.5A/00.5B.

Cobertura desta rodada (revisão 00.5B):

* configuração Docker de ensaio **isolada** (sem nomes, redes, volumes, túnel ou
  portas de produção e com diretórios temporários);
* ensaio Docker **real**: criação, escrita, WAL/SHM no host, recriação de
  container, persistência, backup, restauração e guarda de banco ausente/vazio
  (roda com ``CHECK_DOCKER=1`` e binário Docker presente);
* sincronização de storage com staging vazio, manifesto (caminho/tamanho/hash)
  e espelho com remoções — adição, alteração, exclusão e falha;
* ambientes de subprocesso isolados: sem herdar ``os.environ``, com
  ``--env-file`` explícito e sem carregar o ``.env`` real.

Nada aqui abre o banco vivo, backups existentes, ``.env``, volumes ou
containers de produção.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import storage_sync  # noqa: E402  (scripts/storage_sync.py)

CANDIDATE = ROOT / "docker-compose.persistent.yml"
CURRENT = ROOT / "docker-compose.yml"
REHEARSAL_FIXTURE = ROOT / "scripts" / "tests" / "docker" / "rehearsal"
REQUIRE_DOCKER = os.environ.get("CHECK_DOCKER") == "1"

SECRETS_SHAPE = re.compile(rb"(?:sk-|gh[pousr]_|AIza|GOCSPX-|ya29\.)[A-Za-z0-9_-]{16,}")

# Só o suficiente para o processo rodar. Nada de configuração do app.
ENV_ALLOWLIST = (
    "PATH", "PATHEXT", "COMSPEC", "SystemRoot", "SYSTEMDRIVE", "WINDIR",
    "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME",
    "PROGRAMDATA", "PROGRAMFILES", "APPDATA", "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
    "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
)
CONFIG_PREFIXES = ("DB_", "NEXUS_", "JWT_", "CLOUDFLARE_", "VITE_", "PROACTIVE_", "ATTACHMENTS_")


def minimal_env(**extra) -> dict[str, str]:
    """Ambiente de subprocesso sem herança de configuração do projeto."""
    env = {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}
    for key in list(env):
        if key.upper().startswith(CONFIG_PREFIXES):
            env.pop(key)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update({key: str(value) for key, value in extra.items()})
    return env


def compose_command(compose_file: Path, project_dir: Path, env_file: Path, project_name: str, *args: str) -> list[str]:
    """Comando Compose sem carregar o ``.env`` do checkout (env-file explícito)."""
    return [
        "docker", "compose",
        "-f", str(compose_file),
        "--project-directory", str(project_dir),
        "-p", project_name,
        "--env-file", str(env_file),
        *args,
    ]


def write_env_file(path: Path, **values) -> None:
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")


def backup_sqlite(source: Path, target: Path) -> None:
    """Cópia consistente (.backup) usada na migração e na reversão."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(source))) as src, closing(sqlite3.connect(str(target))) as dst:
        src.backup(dst)
        dst.commit()


def integrity(path: Path) -> str:
    with closing(sqlite3.connect(str(path))) as conn:
        return conn.execute("PRAGMA integrity_check;").fetchone()[0]


class PathResolution(unittest.TestCase):
    """Scripts operacionais obedecem DB_PATH sem importar backend.database."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="nexus 00.5B scripts ")
        self.root = Path(self._temp.name)
        self.data = self.root / "backend" / "data"
        self.data.mkdir(parents=True)
        for name in ("seed_families.py", "populate_model_rankings.py"):
            shutil.copy2(ROOT / "backend" / "data" / name, self.data / name)
        (self.data / "model_rankings.json").write_text(
            json.dumps({"rankings": {"deepseek-r1": {"quality_score": 91, "popularity_rank": 1}}}),
            encoding="utf-8",
        )
        self.db = self.root / "persistente" / "nexuslocal.db"
        self.db.parent.mkdir()
        self._create_db(self.db)

    def tearDown(self):
        self._temp.cleanup()

    @staticmethod
    def _create_db(path: Path) -> None:
        with closing(sqlite3.connect(str(path))) as conn:
            conn.executescript(
                """
                CREATE TABLE models (id TEXT PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE model_families (id TEXT PRIMARY KEY, display_name TEXT, description TEXT);
                CREATE TABLE model_family_members (
                    id TEXT PRIMARY KEY, family_id TEXT, model_id TEXT, fallback_order INTEGER
                );
                CREATE TABLE model_rankings (
                    model_id TEXT PRIMARY KEY, quality_score INTEGER, popularity_rank INTEGER,
                    nexuslocal_score INTEGER, source TEXT
                );
                CREATE TABLE model_quota_status (
                    model_id TEXT PRIMARY KEY, status TEXT, consecutive_errors INTEGER
                );
                """
            )
            conn.execute("INSERT INTO models (id, name) VALUES ('siliconflow/deepseek-r1', 'DeepSeek R1')")
            conn.commit()

    def _run(self, script: str) -> subprocess.CompletedProcess:
        # Sem herança de os.environ: só o necessário + DB_PATH sintético.
        return subprocess.run(
            [sys.executable, str(self.data / script)],
            cwd=str(self.root),
            env=minimal_env(DB_PATH=str(self.db)),
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_seed_families_uses_db_path(self):
        result = self._run("seed_families.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        with closing(sqlite3.connect(str(self.db))) as conn:
            family = conn.execute("SELECT display_name FROM model_families WHERE id='deepseek-r1'").fetchone()
            member = conn.execute("SELECT model_id FROM model_family_members").fetchone()
        self.assertEqual(family, ("DeepSeek R1",))
        self.assertEqual(member, ("siliconflow/deepseek-r1",))
        self.assertFalse((self.root / "backend" / "nexuslocal.db").exists())

    def test_populate_model_rankings_uses_db_path(self):
        result = self._run("populate_model_rankings.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        with closing(sqlite3.connect(str(self.db))) as conn:
            row = conn.execute(
                "SELECT quality_score FROM model_rankings WHERE model_id='siliconflow/deepseek-r1'"
            ).fetchone()
        self.assertEqual(row, (91,))
        self.assertFalse((self.root / "backend" / "nexuslocal.db").exists())

    def test_scripts_do_not_import_the_backend_package(self):
        for name in ("seed_families.py", "populate_model_rankings.py"):
            source = (self.data / name).read_text(encoding="utf-8")
            self.assertNotIn("import backend", source, name)
            self.assertNotIn("from backend", source, name)
            self.assertIn("DB_PATH", source, name)

    def test_subprocess_env_does_not_inherit_project_configuration(self):
        """O ambiente do teste é montado por lista, não copiado de os.environ."""
        env = minimal_env(DB_PATH="X")
        self.assertEqual(env["DB_PATH"], "X")
        inherited = {key for key in env if key.upper().startswith(CONFIG_PREFIXES)}
        self.assertLessEqual(inherited, {"DB_PATH"})
        for forbidden in ("JWT_SECRET", "CLOUDFLARE_TOKEN", "NEXUS_DATA_ROOT", "NEXUS_SECRETS_DIR"):
            self.assertNotIn(forbidden, minimal_env())


class ComposeCandidate(unittest.TestCase):
    """Configuração candidata: montagens, caminhos e independência de chaves."""

    @classmethod
    def setUpClass(cls):
        cls.raw = CANDIDATE.read_text(encoding="utf-8")
        cls.config = yaml.safe_load(cls.raw)

    def test_candidate_is_not_the_default_file(self):
        current = yaml.safe_load(CURRENT.read_text(encoding="utf-8"))
        self.assertNotIn("/app/nexusdata", CURRENT.read_text(encoding="utf-8"))
        mounts = current["services"]["backend"]["volumes"]
        for suffix in ("", "-wal", "-shm"):
            bind = next(m for m in mounts if isinstance(m, dict) and m["target"] == "/app/backend/nexuslocal.db" + suffix)
            self.assertEqual(bind["source"], "./backend/nexuslocal.db" + suffix)
            self.assertIs(bind["bind"]["create_host_path"], False)
        self.assertNotEqual(CANDIDATE.name, CURRENT.name)

    def test_fastembed_uses_the_named_volume_in_both_layouts(self):
        for path in (CURRENT, CANDIDATE):
            with self.subTest(path=path.name):
                backend = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]["backend"]
                mount = "/root/.cache/fastembed"
                self.assertIn("fastembed_cache:" + mount, backend["volumes"])
                self.assertIn("FASTEMBED_CACHE_PATH=" + mount, backend["environment"])

    def test_services_and_network_are_preserved(self):
        services = self.config["services"]
        self.assertEqual(set(services), {"backend", "frontend", "cloudflared", "computer"})
        for service in services.values():
            self.assertIn("nexus_net", service["networks"])
        self.assertEqual(services["backend"]["container_name"], "nexus_backend")
        self.assertEqual(services["frontend"]["container_name"], "nexus_frontend")
        self.assertIs(services["backend"]["init"], True)
        self.assertEqual(services["backend"]["restart"], "always")
        self.assertIn("nexus_net", self.config["networks"])
        self.assertIn("fastembed_cache", self.config["volumes"])
        self.assertIn("fastembed_cache:/root/.cache/fastembed", services["backend"]["volumes"])

    def test_single_sqlite_directory_mount(self):
        volumes = self.config["services"]["backend"]["volumes"]
        binds = [v for v in volumes if isinstance(v, dict)]
        targets = {v["target"] for v in binds}
        self.assertEqual(targets, {"/app/nexusdata", "/app/backend/storage", "/app/logs"})

        sqlite_mounts = [v for v in binds if v["target"] == "/app/nexusdata"]
        self.assertEqual(len(sqlite_mounts), 1)
        self.assertTrue(sqlite_mounts[0]["source"].endswith("/database"))

        joined = json.dumps(volumes)
        for forbidden in ("nexuslocal.db", "-wal", "-shm"):
            self.assertNotIn(forbidden, joined)

    def test_binds_never_create_host_paths(self):
        for volume in self.config["services"]["backend"]["volumes"]:
            if isinstance(volume, dict):
                self.assertEqual(volume["type"], "bind")
                self.assertIs(volume["bind"]["create_host_path"], False, volume["target"])

    def test_backend_environment_points_to_candidate_paths(self):
        env = self.config["services"]["backend"]["environment"]
        self.assertIn("DB_PATH=/app/nexusdata/nexuslocal.db", env)
        self.assertIn("DB_REQUIRE_EXISTING=1", env)

    def test_private_configuration_lives_outside_the_checkout(self):
        env_file = self.config["services"]["backend"]["env_file"]
        env_file = env_file if isinstance(env_file, str) else env_file[0]
        self.assertNotIn(env_file, (".env", "./.env", "/app/.env"))
        self.assertIn("${NEXUS_SECRETS_DIR", env_file)
        self.assertIn("secrets", env_file)
        self.assertTrue(env_file.endswith("backend.env"))

    def test_cloudflared_token_is_independent(self):
        self.assertNotIn("${CLOUDFLARE_TOKEN}", self.raw)
        tunnel = self.config["services"]["cloudflared"]
        self.assertEqual(tunnel["profiles"], ["tunnel-maintenance"])
        self.assertIs(tunnel["env_file"][0]["required"], False)
        env_file = tunnel["env_file"][0]["path"]
        env_file = env_file if isinstance(env_file, str) else env_file[0]
        self.assertIn("${NEXUS_SECRETS_DIR", env_file)
        self.assertTrue(env_file.endswith("cloudflared.env"))
        self.assertNotIn("environment", self.config["services"]["cloudflared"])

    def test_frontend_build_interpolation_is_preserved(self):
        args = self.config["services"]["frontend"]["build"]["args"]
        self.assertIn("VITE_API_URL=${VITE_API_URL}", args)
        self.assertIn("VITE_WS_URL=${VITE_WS_URL}", args)

    def test_local_rehearsal_paths_are_parameterized(self):
        for variable in ("NEXUS_DATA_ROOT", "NEXUS_STORAGE_DIR", "NEXUS_LOG_DIR", "NEXUS_SECRETS_DIR"):
            self.assertIn("${" + variable, self.raw)

    def test_candidate_carries_no_credentials(self):
        self.assertIsNone(SECRETS_SHAPE.search(self.raw.encode("utf-8")))
        self.assertNotIn("TUNNEL_TOKEN=", self.raw)
        self.assertNotIn("JWT_SECRET=", self.raw)

    @unittest.skipUnless(REQUIRE_DOCKER, "define CHECK_DOCKER=1 para validar com o Compose")
    def test_docker_compose_config_accepts_candidate(self):
        if not shutil.which("docker"):
            self.skipTest("Docker indisponível neste ambiente")
        with tempfile.TemporaryDirectory(prefix="nexus-compose-00.5B-") as temp:
            base = Path(temp)
            (base / "database").mkdir()
            (base / "logs").mkdir()
            (base / "storage").mkdir()
            secrets = base / "secrets"
            secrets.mkdir()
            (secrets / "backend.env").write_text("JWT_SECRET=teste-sintetico-nao-usar\n", encoding="utf-8")
            # O teste de configuração deve funcionar sem a credencial do túnel.
            env_file = base / "rehearsal.env"
            write_env_file(
                env_file,
                NEXUS_DATA_ROOT=str(base),
                NEXUS_LOG_DIR=str(base / "logs"),
                NEXUS_STORAGE_DIR=str(base / "storage"),
                NEXUS_SECRETS_DIR=str(secrets),
                VITE_API_URL="",
                VITE_WS_URL="",
            )
            result = subprocess.run(
                compose_command(CANDIDATE, base, env_file, "nexuscandidate", "config"),
                cwd=str(base),
                env=minimal_env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("/app/nexusdata", result.stdout)
            self.assertNotIn("nexuslocal.db-wal", result.stdout)


class RehearsalFixture(unittest.TestCase):
    """A configuração de ensaio não compartilha nada com produção."""

    @classmethod
    def setUpClass(cls):
        cls.raw = (REHEARSAL_FIXTURE / "compose.yml").read_text(encoding="utf-8")
        cls.config = yaml.safe_load(cls.raw)
        cls.app_source = (REHEARSAL_FIXTURE / "app.py").read_text(encoding="utf-8")

    def test_single_service_without_production_names(self):
        self.assertEqual(set(self.config["services"]), {"app"})
        self.assertNotIn("container_name", self.config["services"]["app"])
        joined = json.dumps(self.config)
        for forbidden in ("nexus_backend", "nexus_frontend", "nexus_tunnel", "nexus_net", "cloudflared"):
            self.assertNotIn(forbidden, joined)

    def test_no_shared_network_volume_tunnel_or_ports(self):
        self.assertNotIn("networks", self.config)
        self.assertNotIn("volumes", self.config)
        self.assertNotIn("ports", self.raw)
        self.assertNotIn("expose", self.raw)
        self.assertNotIn("cloudflared", self.raw.lower())
        service = self.config["services"]["app"]
        self.assertNotIn("networks", service)
        self.assertNotIn("ports", service)

    def test_binds_are_temporary_and_never_created(self):
        binds = [volume for volume in self.config["services"]["app"]["volumes"] if isinstance(volume, dict)]
        self.assertGreaterEqual(len(binds), 3)
        for volume in binds:
            self.assertEqual(volume["type"], "bind")
            self.assertTrue(volume["source"].startswith("${REHEARSAL_DATA_ROOT:?diretorio temporario obrigatorio}"), volume["source"])
            self.assertIs(volume["bind"]["create_host_path"], False, volume["target"])
        # Caminhos de host (não os destinos dentro do container) são temporários.
        for volume in binds:
            self.assertNotIn("/home/", volume["source"])
            self.assertNotIn("nexusdata", volume["source"])
            self.assertNotIn("C:", volume["source"])
        self.assertNotIn(":rw", self.raw)

    def test_fixture_uses_the_real_guard_module(self):
        self.assertIn("import db_guard", self.app_source)
        self.assertIn("db_guard.enforce_existing_database", self.app_source)
        dockerfile = (REHEARSAL_FIXTURE / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY app.py db_guard.py", dockerfile)
        self.assertIn('ENTRYPOINT ["python", "app.py"]', dockerfile)
        self.assertIn('CMD ["count"]', dockerfile)
        self.assertEqual(self.config["services"]["app"]["network_mode"], "none")

    def test_fixture_app_behaves_locally(self):
        """Executa o app do ensaio fora do Docker para provar o contrato."""
        guard_source = (ROOT / "backend" / "db_guard.py").read_text(encoding="utf-8")
        self.assertIn("def enforce_existing_database", guard_source)
        with tempfile.TemporaryDirectory(prefix="nexus rehearsal local ") as temp:
            root = Path(temp)
            for name in ("app.py", "Dockerfile", "compose.yml"):
                shutil.copy2(REHEARSAL_FIXTURE / name, root / name)
            shutil.copy2(ROOT / "backend" / "db_guard.py", root / "db_guard.py")
            database = root / "database"
            backups = root / "backups"
            storage = root / "storage"
            for folder in (database, backups, storage):
                folder.mkdir()
            db = database / "nexuslocal.db"
            env = minimal_env(
                DB_PATH=str(db),
                BACKUPS_DIR=str(backups),
                READY_FLAG=str(storage / "ready"),
            )

            def run(*args, extra=None):
                return subprocess.run(
                    [sys.executable, str(root / "app.py"), *args],
                    cwd=str(root),
                    env={**env, **(extra or {})},
                    capture_output=True,
                    text=True,
                    timeout=120,
                )

            self.assertEqual(run("init").returncode, 0)
            self.assertIn("count=2", run("write", "2").stdout)
            verify = run("verify")
            self.assertEqual(verify.returncode, 0)
            self.assertIn("journal_mode=wal", verify.stdout)
            self.assertIn("integrity=ok", verify.stdout)
            self.assertEqual(run("backup").returncode, 0)
            self.assertTrue((backups / "nexuslocal-backup.db").is_file())

            for suffix in ("", "-wal", "-shm"):
                Path(f"{db}{suffix}").unlink(missing_ok=True)
            self.assertEqual(run("restore").returncode, 0)
            self.assertIn("count=2", run("count").stdout)

            # Guarda ligada: banco ausente e vazio não são recriados.
            for suffix in ("", "-wal", "-shm"):
                Path(f"{db}{suffix}").unlink(missing_ok=True)
            blocked = run("init", extra={"DB_REQUIRE_EXISTING": "1"})
            self.assertEqual(blocked.returncode, 3)
            self.assertIn("[GUARD]", blocked.stderr)
            self.assertFalse(db.exists())

            db.write_bytes(b"")
            blocked = run("init", extra={"DB_REQUIRE_EXISTING": "1"})
            self.assertEqual(blocked.returncode, 3)
            self.assertEqual(db.stat().st_size, 0)


class StorageSync(unittest.TestCase):
    """Staging + manifesto + espelho: adição, alteração, exclusão e falha."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="nexus storage sync ")
        self.root = Path(self._temp.name)
        self.source = self.root / "origem"
        self.target = self.root / "destino"
        self.staging = self.root / "staging"
        self.manifest = self.root / "manifesto.json"
        (self.source / "attachments" / "conv-1").mkdir(parents=True)
        (self.source / "project_files" / "proj-1").mkdir(parents=True)
        (self.source / "attachments" / "conv-1" / "nota.txt").write_text("anexo v1", encoding="utf-8")
        (self.source / "project_files" / "proj-1" / "manual.md").write_text("documento", encoding="utf-8")

        # Destino defasado: cópia anterior + arquivo que já não existe na origem.
        storage_sync.sync_storage(self.source, self.staging, self.target)
        (self.target / "attachments" / "stale").mkdir()
        (self.target / "attachments" / "stale" / "fantasma.txt").write_text("nao deve ficar", encoding="utf-8")
        self.assertFalse(self.staging.exists())

    def tearDown(self):
        self._temp.cleanup()

    def test_added_changed_and_deleted_files_are_mirrored(self):
        # Depois da troca: anexo novo, imagem gerada, alteração e exclusão.
        (self.source / "attachments" / "conv-2").mkdir()
        (self.source / "attachments" / "conv-2" / "novo.txt").write_text("anexo novo", encoding="utf-8")
        (self.source / "attachments" / "conv-2" / "imagem.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.source / "attachments" / "conv-1" / "nota.txt").write_text("anexo v2", encoding="utf-8")
        (self.source / "project_files" / "proj-1" / "manual.md").unlink()

        manifest = storage_sync.sync_storage(self.source, self.staging, self.target, self.manifest)

        self.assertEqual(
            (self.target / "attachments" / "conv-2" / "novo.txt").read_text(encoding="utf-8"),
            "anexo novo",
        )
        self.assertTrue((self.target / "attachments" / "conv-2" / "imagem.png").is_file())
        self.assertEqual(
            (self.target / "attachments" / "conv-1" / "nota.txt").read_text(encoding="utf-8"),
            "anexo v2",
        )
        # Excluído na origem não pode reaparecer no destino.
        self.assertFalse((self.target / "project_files" / "proj-1" / "manual.md").exists())
        self.assertFalse((self.target / "attachments" / "stale").exists())
        self.assertFalse(list(self.target.rglob("*.syncing-tmp")))

        stored = storage_sync.read_manifest(self.manifest)
        self.assertEqual(stored["files"], manifest["files"])
        self.assertEqual(sorted(stored["files"]), ["attachments/conv-1/nota.txt", "attachments/conv-2/imagem.png", "attachments/conv-2/novo.txt"])

    def test_manifest_records_size_and_hash(self):
        manifest = storage_sync.build_manifest(self.source)
        entry = manifest["files"]["attachments/conv-1/nota.txt"]
        self.assertEqual(entry["size"], len("anexo v1".encode("utf-8")))
        self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(manifest["directories"], ["attachments", "attachments/conv-1", "project_files", "project_files/proj-1"])

    def test_staging_must_be_empty(self):
        self.staging.mkdir()
        (self.staging / "lixo.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            storage_sync.stage_tree(self.source, self.staging)

    def test_verification_failure_leaves_target_untouched(self):
        manifest = storage_sync.stage_tree(self.source, self.staging)
        (self.staging / "attachments" / "conv-1" / "nota.txt").write_text("adulterado", encoding="utf-8")
        before = sorted(path.relative_to(self.target).as_posix() for path in self.target.rglob("*"))
        with self.assertRaises(storage_sync.SyncVerificationError):
            storage_sync.verify_tree(self.staging, manifest, "staging")
        after = sorted(path.relative_to(self.target).as_posix() for path in self.target.rglob("*"))
        self.assertEqual(before, after)
        self.assertEqual((self.target / "attachments" / "conv-1" / "nota.txt").read_text(encoding="utf-8"), "anexo v1")

    def test_failure_during_publish_recovers_on_rerun(self):
        from unittest.mock import patch
        before = storage_sync.build_manifest(self.target)
        (self.source / "attachments/conv-1/nota.txt").write_text("novo")
        replace = os.replace

        def fail_install(src, dst):
            if src == self.staging:
                raise OSError("falha sintética entre renomeações")
            replace(src, dst)

        with patch.object(storage_sync.os, "replace", fail_install):
            with self.assertRaises(OSError):
                storage_sync.sync_storage(self.source, self.staging, self.target)
        self.assertEqual(before, storage_sync.build_manifest(self.target))
        manifest = storage_sync.build_manifest(self.source)
        storage_sync.verify_tree(self.staging, manifest, "staging")
        storage_sync.publish_tree(self.staging, self.target, manifest)
        storage_sync.verify_tree(self.target, manifest, "destino")

    def test_final_check_failure_restores_target(self):
        from unittest.mock import patch
        before = storage_sync.build_manifest(self.target)
        verify = storage_sync.verify_tree

        def fail_final(root, manifest, label):
            if root == self.target:
                raise storage_sync.SyncVerificationError("falha sintética")
            verify(root, manifest, label)

        with patch.object(storage_sync, "verify_tree", fail_final):
            with self.assertRaises(storage_sync.SyncVerificationError):
                storage_sync.sync_storage(self.source, self.staging, self.target)
        self.assertEqual(before, storage_sync.build_manifest(self.target))

    def test_overlapping_storage_paths_rejected(self):
        with self.assertRaises(ValueError):
            storage_sync.sync_storage(self.source, self.source / "stage", self.target)

    def test_snapshot_preserves_previous_target(self):
        snapshot = self.root / "backups" / "storage-anterior"
        storage_sync.snapshot_tree(self.target, snapshot)
        self.assertTrue((snapshot / "attachments" / "stale" / "fantasma.txt").is_file())
        (self.source / "attachments" / "conv-2").mkdir()
        (self.source / "attachments" / "conv-2" / "novo.txt").write_text("novo", encoding="utf-8")
        storage_sync.sync_storage(self.source, self.staging, self.target)
        self.assertFalse((self.target / "attachments" / "stale").exists())
        self.assertTrue((snapshot / "attachments" / "stale" / "fantasma.txt").is_file())

    def test_cli_reports_success_and_failure(self):
        env = minimal_env()
        ok = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "storage_sync.py"),
                "--source", str(self.source),
                "--staging", str(self.staging),
                "--target", str(self.target),
                "--manifest-out", str(self.manifest),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("[OK]", ok.stdout)
        self.assertTrue(self.manifest.is_file())

        self.staging.mkdir(exist_ok=True)
        (self.staging / "lixo.txt").write_text("x", encoding="utf-8")
        failed = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "storage_sync.py"),
                "--source", str(self.source),
                "--staging", str(self.staging),
                "--target", str(self.target),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(failed.returncode, 1)
        self.assertIn("[ERRO]", failed.stdout)


class MigrationAndReversal(unittest.TestCase):
    """Ensaio sintético: copiar para fora, operar e reverter sem perder dados novos."""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(prefix="nexus migração 00.5B ")
        self.root = Path(self._temp.name)
        self.checkout = self.root / "checkout" / "backend"
        self.legacy_db = self.checkout / "nexuslocal.db"
        self.storage = self.checkout / "storage"
        (self.storage / "attachments" / "conv-1").mkdir(parents=True)
        (self.storage / "project_files" / "proj-1").mkdir(parents=True)
        (self.storage / "attachments" / "conv-1" / "nota.txt").write_text("anexo antigo", encoding="utf-8")
        (self.storage / "attachments" / "conv-1" / "obsoleto.txt").write_text("sera excluido", encoding="utf-8")
        (self.storage / "project_files" / "proj-1" / "manual.md").write_text("documento antigo", encoding="utf-8")
        with closing(sqlite3.connect(str(self.legacy_db))) as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT NOT NULL);
                INSERT INTO messages (content) VALUES ('mensagem anterior à troca');
                """
            )
            conn.commit()

        self.data_root = self.root / "nexus data" / "nexusdata"
        self.new_db = self.data_root / "database" / "nexuslocal.db"
        self.new_storage = self.data_root / "storage"
        self.backups = self.data_root / "backups"
        self.staging = self.backups / "staging-migracao"
        backup_sqlite(self.legacy_db, self.new_db)
        storage_sync.sync_storage(
            self.storage, self.staging, self.new_storage, self.backups / "storage-migracao.json"
        )
        self.initial_copy = self.root / "cópia inicial do storage"
        storage_sync.snapshot_tree(self.new_storage, self.initial_copy)

    def tearDown(self):
        self._temp.cleanup()

    def _contents(self, db: Path) -> list[str]:
        with closing(sqlite3.connect(str(db))) as conn:
            return [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")]

    def test_migration_keeps_schema_and_files(self):
        self.assertEqual(integrity(self.new_db), "ok")
        self.assertEqual(self._contents(self.new_db)[0], "mensagem anterior à troca")
        self.assertTrue((self.new_storage / "attachments" / "conv-1" / "nota.txt").is_file())
        self.assertTrue((self.new_storage / "project_files" / "proj-1" / "manual.md").is_file())
        self.assertTrue((self.backups / "storage-migracao.json").is_file())

    def test_reversal_syncs_data_created_after_the_switch(self):
        # Uso normal depois da troca: conversa, anexo, documento e imagem gerada.
        with closing(sqlite3.connect(str(self.new_db))) as conn:
            conn.execute("INSERT INTO messages (content) VALUES ('mensagem depois da troca')")
            conn.commit()
        (self.new_storage / "attachments" / "conv-2").mkdir()
        (self.new_storage / "attachments" / "conv-2" / "novo.txt").write_text("anexo novo", encoding="utf-8")
        (self.new_storage / "attachments" / "conv-2" / "imagem-gerada.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (self.new_storage / "project_files" / "proj-2").mkdir()
        (self.new_storage / "project_files" / "proj-2" / "escopo.md").write_text("documento novo", encoding="utf-8")
        (self.new_storage / "attachments" / "conv-1" / "nota.txt").write_text("anexo atualizado", encoding="utf-8")
        (self.new_storage / "attachments" / "conv-1" / "obsoleto.txt").unlink()

        # A cópia inicial já está defasada: prova de que uma única cópia não basta.
        self.assertFalse((self.initial_copy / "attachments" / "conv-2").exists())
        self.assertTrue((self.initial_copy / "attachments" / "conv-1" / "obsoleto.txt").is_file())

        # Reversão com as gravações interrompidas: banco por .backup, storage por espelho.
        backup_sqlite(self.new_db, self.legacy_db)
        storage_sync.sync_storage(
            self.new_storage, self.backups / "staging-reversao", self.storage,
            self.backups / "storage-reversao.json",
        )

        self.assertEqual(integrity(self.legacy_db), "ok")
        self.assertEqual(
            self._contents(self.legacy_db),
            ["mensagem anterior à troca", "mensagem depois da troca"],
        )
        self.assertEqual(
            (self.storage / "attachments" / "conv-2" / "novo.txt").read_text(encoding="utf-8"),
            "anexo novo",
        )
        self.assertTrue((self.storage / "attachments" / "conv-2" / "imagem-gerada.png").is_file())
        self.assertEqual(
            (self.storage / "project_files" / "proj-2" / "escopo.md").read_text(encoding="utf-8"),
            "documento novo",
        )
        self.assertEqual(
            (self.storage / "attachments" / "conv-1" / "nota.txt").read_text(encoding="utf-8"),
            "anexo atualizado",
        )
        # Excluído depois da troca não volta para o checkout.
        self.assertFalse((self.storage / "attachments" / "conv-1" / "obsoleto.txt").exists())

    def test_backup_after_wal_writes_is_consistent(self):
        with closing(sqlite3.connect(str(self.new_db))) as writer:
            writer.execute("PRAGMA journal_mode=WAL;")
            writer.execute("INSERT INTO messages (content) VALUES ('gravado em WAL')")
            writer.commit()
            copy = self.backups / "cópia final.db"
            backup_sqlite(self.new_db, copy)
            self.assertEqual(integrity(copy), "ok")
            self.assertIn("gravado em WAL", self._contents(copy))


class DockerRehearsal(unittest.TestCase):
    """Ensaio Docker real do storage/banco (depende de Docker + CHECK_DOCKER=1)."""

    @classmethod
    def setUpClass(cls):
        if os.environ.get("CHECK_DOCKER") != "1":
            raise unittest.SkipTest("define CHECK_DOCKER=1 para executar o ensaio Docker")
        if shutil.which("docker") is None:
            raise unittest.SkipTest("Docker indisponível neste ambiente")
        cls.temp = tempfile.TemporaryDirectory(prefix="nexus-docker-rehearsal-00.5B-", ignore_cleanup_errors=True)
        cls.root = Path(cls.temp.name)
        for name in ("app.py", "Dockerfile", "compose.yml"):
            shutil.copy2(REHEARSAL_FIXTURE / name, cls.root / name)
        shutil.copy2(ROOT / "backend" / "db_guard.py", cls.root / "db_guard.py")
        cls.compose_file = cls.root / "compose.yml"
        cls.env_file = cls.root / "rehearsal.env"
        cls.project = f"nexusrehearsal{uuid.uuid4().hex[:10]}"
        cls._reset_dirs()
        cls._write_env()
        subprocess.run(["docker", "image", "inspect", "python:3.11-slim"],
                       env=minimal_env(), stdout=subprocess.DEVNULL, check=True, timeout=30)
        build = cls._compose("build", "--pull=false", timeout=600)
        if build.returncode != 0:
            # Com Docker presente e CHECK_DOCKER=1, falha de build é falha real:
            # pular esconderia um ensaio quebrado.
            raise RuntimeError(f"build do ensaio falhou: {build.stderr[-800:]}")

    @classmethod
    def tearDownClass(cls):
        try:
            cls._compose("down", "--rmi", "local", "--remove-orphans", timeout=180)
        finally:
            cls.temp.cleanup()

    @classmethod
    def _reset_dirs(cls):
        for name in ("database", "storage", "backups"):
            folder = cls.root / name
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir()

    @classmethod
    def _write_env(cls, require_existing: str = "0"):
        write_env_file(cls.env_file, REHEARSAL_DATA_ROOT=str(cls.root), DB_REQUIRE_EXISTING=require_existing)

    @classmethod
    def _compose(cls, *args: str, check: bool = True, timeout: int = 300):
        return subprocess.run(
            compose_command(cls.compose_file, cls.root, cls.env_file, cls.project, *args),
            cwd=str(cls.root),
            env=minimal_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=check,
        )

    def _run(self, *args: str, timeout: int = 240):
        return self._compose("run", "--rm", "app", *args, check=False, timeout=timeout)

    def setUp(self):
        self._reset_dirs()
        self._write_env()

    def test_bind_never_creates_missing_host_directory(self):
        shutil.rmtree(self.root / "database")
        result = self._run("init")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "database").exists())

    def test_create_write_wal_shm_and_recreation(self):
        self.assertEqual(self._run("init").returncode, 0)
        written = self._run("write", "3")
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertIn("count=3", written.stdout)
        verified = self._run("verify")
        self.assertIn("journal_mode=wal", verified.stdout)
        self.assertIn("integrity=ok", verified.stdout)

        proc = subprocess.Popen(
            compose_command(self.compose_file, self.root, self.env_file, self.project, "run", "--rm", "app", "hold", "6"),
            cwd=str(self.root),
            env=minimal_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            self._wait_for(self.root / "storage" / "ready")
            self.assertTrue((self.root / "database" / "nexuslocal.db-wal").exists())
            self.assertTrue((self.root / "database" / "nexuslocal.db-shm").exists())
            stdout, stderr = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertIn("ready", stdout)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        self.assertTrue((self.root / "database" / "nexuslocal.db").is_file())

        # Recriação: um container novo enxerga o dado gravado no diretório do host.
        self.assertEqual(self._compose("up", "-d", "app").returncode, 0)
        self._compose("down", "--remove-orphans", check=False)
        count = self._run("count")
        self.assertEqual(count.returncode, 0, count.stderr)
        self.assertIn("count=4", count.stdout)

    def test_backup_and_restore(self):
        self.assertEqual(self._run("init").returncode, 0)
        self.assertIn("count=2", self._run("write", "2").stdout)
        self.assertEqual(self._run("backup").returncode, 0)
        backup = self.root / "backups" / "nexuslocal-backup.db"
        self.assertTrue(backup.is_file())
        self.assertEqual(integrity(backup), "ok")

        for suffix in ("", "-wal", "-shm"):
            Path(f"{self.root / 'database' / 'nexuslocal.db'}{suffix}").unlink(missing_ok=True)
        self.assertEqual(self._run("restore").returncode, 0)
        restored = self._run("count")
        self.assertIn("count=2", restored.stdout)
        self.assertEqual(integrity(self.root / "database" / "nexuslocal.db"), "ok")

    def test_guard_blocks_missing_database(self):
        self._write_env(require_existing="1")
        result = self._run("init")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("[GUARD]", result.stderr + result.stdout)
        self.assertFalse((self.root / "database" / "nexuslocal.db").exists())

    def test_guard_blocks_empty_database(self):
        self._write_env(require_existing="1")
        empty = self.root / "database" / "nexuslocal.db"
        empty.write_bytes(b"")
        result = self._run("init")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("[GUARD]", result.stderr + result.stdout)
        self.assertEqual(empty.stat().st_size, 0)

    @staticmethod
    def _wait_for(path: Path, timeout: float = 120.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(0.25)
        raise AssertionError(f"tempo esgotado aguardando {path.name}")


class RehearsalPreparation(unittest.TestCase):
    """O plano documenta o ensaio, a sincronização e a limitação de Docker."""

    def test_plan_documents_the_contracts(self):
        plan = (ROOT / "docs" / "operations" / "persistent-data-migration.md")
        text = plan.read_text(encoding="utf-8")
        self.assertIn("/home/osmar/nexusdata", text)
        self.assertIn("CHECK_DOCKER=1", text)
        self.assertIn("create_host_path: false", text)
        self.assertIn("staging", text)
        self.assertIn("manifesto", text)
        self.assertIn("--env-file", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
