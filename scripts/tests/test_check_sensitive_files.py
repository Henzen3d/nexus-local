"""Repositórios sintéticos, sem acessar o banco do aplicativo."""
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "scripts/check_sensitive_files.py"


class CheckSensitiveFiles(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Teste")
        self.git("config", "user.email", "teste@example.invalid")
        self.git("config", "commit.gpgSign", "false")
        self.git("config", "core.hooksPath", ".hooks-vazios")
        (self.repo / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "base")

    def run_cmd(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(args, cwd=self.repo, capture_output=True, env=env)

    def git(self, *args):
        result = self.run_cmd("git", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().decode()

    def check(self, code, *args):
        result = self.run_cmd(sys.executable, str(GUARD), *(args or ("--staged",)))
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn(b"NAO_MOSTRAR", result.stdout + result.stderr)
        return result.stdout

    def test_inventory_separates_index_head_and_history(self):
        name = "NAO_MOSTRAR.db.pre deploy"
        self.check(0, "--inventory-paths")
        (self.repo / name).write_bytes(b"synthetic")
        self.git("add", "-f", name)
        self.git("commit", "-qm", "synthetic")
        self.git("rm", "--cached", "--", name)
        before = self.git("write-tree")
        result = self.check(1, "--inventory-paths")
        self.assertIn(b"HEAD = 1", result)
        self.assertIn(b"ndice = 0", result)
        self.assertEqual(before, self.git("write-tree"))
        self.git("commit", "-qm", "untrack")
        result = self.check(1, "--inventory-paths")
        self.assertIn(b"HEAD = 0", result)
        self.assertIn(b"local = 1", result)
        self.assertEqual((self.repo / name).read_bytes(), b"synthetic")

    def test_untracking_preserves_source_but_pull_removes_tracked_copies(self):
        import hashlib

        names = ["NAO_MOSTRAR.db." + suffix for suffix in
                 ("bak", "pre deploy", "before", "after", "snapshot")]
        for i, name in enumerate(names):
            (self.repo / name).write_bytes(f"synthetic-{i}".encode())
        self.git("add", "-f", "--", *names)
        self.git("commit", "-qm", "synthetic")

        def hashes(folder):
            return {name: hashlib.sha256((folder / name).read_bytes()).digest()
                    for name in names}

        with tempfile.TemporaryDirectory() as temp:
            operator = Path(temp) / "operator"
            archive = Path(temp) / "archive"
            archive.mkdir()
            self.git("clone", "-q", "--no-local", ".", str(operator))
            for name in names:
                (archive / name).write_bytes((operator / name).read_bytes())
            original = hashes(self.repo)
            self.assertEqual(hashes(archive), original)
            self.git("rm", "--cached", "--", *names)
            self.git("add", "-A")
            self.assertEqual(set(self.git("diff", "--cached", "--name-status").splitlines()),
                             {"D\t" + name for name in names})
            self.git("commit", "-qm", "untrack")
            self.assertEqual(hashes(self.repo), original)
            self.git("-C", str(operator), "pull", "--ff-only")
            self.assertTrue(all(not (operator / name).exists() for name in names))
            self.assertEqual(hashes(archive), original)
            restored = Path(temp) / "restore-outside-git"
            restored.mkdir()
            for name in names:
                (restored / name).write_bytes((archive / name).read_bytes())
            self.assertEqual(hashes(restored), original)
            self.assertEqual(self.git("-C", str(operator), "ls-tree", "--name-only",
                                      "HEAD~1", "--", *names).splitlines(), sorted(names))

    def test_inventory_includes_other_branches(self):
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-qb", "side")
        (self.repo / "NAO_MOSTRAR.key").write_bytes(b"synthetic")
        self.git("add", "-f", ".")
        self.git("commit", "-qm", "side")
        self.git("checkout", "-q", head)
        self.assertIn(b"local = 1", self.check(1, "--inventory-paths"))

    def test_ignore_e_adicao_forcada(self):
        for name in ["teste.db.bak.20990101", "b.db-001", "arq.sqlite3.old", "dados.sql.gz",
                     "x.dump", ".env.secret", "client_secret_a.json", "privada.pem", "x.log.1",
                     ".codex/settings.json", "oauth_secret.json", "copia.zip"]:
            self.assertEqual(self.git("check-ignore", "--no-index", name), name)
        (self.repo / "NAO_MOSTRAR.db.bak.20990101").write_text("teste")
        self.git("add", "-f", ".")
        self.assertIn(b"nome-restrito", self.check(1))

    def test_exemplo_saneado_e_indice_diferente_do_disco(self):
        env = self.repo / ".env.example"
        env.write_text("API_KEY=\n")
        self.git("add", ".env.example")
        self.check(0)
        env.write_text("API_KEY=" + "NAO_MOSTRAR" * 4)
        self.check(0)
        self.git("add", ".env.example")
        env.write_text("API_KEY=\n")
        self.assertIn(b"possivel-segredo", self.check(1))

    def test_sqlite_sem_extensao(self):
        db = sqlite3.connect(self.repo / "NAO_MOSTRAR")
        try:
            db.execute("CREATE TABLE ficticia (id INTEGER)")
        finally:
            db.close()
        self.git("add", ".")
        self.assertIn(b"sqlite", self.check(1))

    def test_arquivo_apagado_em_commit_posterior(self):
        base = self.git("rev-parse", "HEAD")
        path = self.repo / "NAO_MOSTRAR com espacos"
        path.write_text("gh" + "p_" + "NAO_MOSTRAR" * 4)
        self.git("add", ".")
        self.git("commit", "-qm", "introduz")
        path.unlink()
        self.git("add", "-u")
        self.check(0)
        self.git("commit", "-qm", "remove")
        self.check(1, "--range", base, self.git("rev-parse", "HEAD"))
        self.check(2, "--range", "invalido", base)

    def test_artefatos_e_binario_grande(self):
        folder = self.repo / "dist"
        folder.mkdir()
        path = folder / "NAO_MOSTRAR"
        path.write_bytes(b"PK\x03\x04ficticio")
        self.assertIn(b"compactado", self.check(1, "--artifacts", "dist"))
        path.write_bytes(b"-----BEGIN " + b"PRIVATE KEY-----")
        self.check(1, "--artifacts", "dist")
        path.write_bytes(b"conteudo permitido")
        self.check(0, "--artifacts", "dist")
        with path.open("wb") as stream:
            stream.truncate(10 * 1024 * 1024 + 1)
        self.git("add", ".")
        self.assertIn(b"tamanho", self.check(1))
        self.check(2, "--artifacts", "inexistente")


if __name__ == "__main__":
    unittest.main()
