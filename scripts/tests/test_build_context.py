"""Valida os caminhos versionados por nome e sonda o Docker com dados sintéticos."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def included(patterns, path):
    # Simulação apenas do subconjunto de padrões usado aqui. A prova real usa Docker.
    include = True
    for line in patterns:
        if not line or line.startswith("#"):
            continue
        rule = re.escape(line.lstrip("!"))
        rule = rule.replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
        if re.fullmatch(rule, path):
            include = line.startswith("!")
    return include


class BuildContext(unittest.TestCase):
    def test_contextos(self):
        for app in ("backend", "frontend"):
            paths = subprocess.check_output(["git", "ls-files", "-z", app], cwd=ROOT).decode().split("\0")
            patterns = (ROOT / app / ".dockerignore").read_text(encoding="utf-8").splitlines()
            wanted = set()
            for full in filter(None, paths):
                path = full[len(app) + 1:]
                if app == "backend":
                    if path.startswith(("tests/", "scripts/", "storage/")) or path in {
                        "Dockerfile", ".dockerignore", "pytest.ini", "requirements-dev.txt", "reset_admin_pwd.py",
                        "data/test_failover.py", "data/test_scorer.py",
                    } or ".db" in path:
                        continue
                elif not path.startswith(("src/", "public/")) and path not in {
                    "package.json", "package-lock.json", "index.html", "tsconfig.json",
                    "vite.config.ts", "vite.scene.config.ts", "nginx.conf", "nginx-security-headers.conf",
                }:
                    continue
                wanted.add(path)
            self.assertGreater(len(wanted), 50)
            for path in sorted(wanted):
                self.assertTrue(included(patterns, path), path)
            if app == "backend":
                dockerfile = (ROOT / app / "Dockerfile").read_text(encoding="utf-8")
                self.assertNotIn("COPY . ", dockerfile)
                for package in {p.split("/")[0] for p in wanted if "/" in p}:
                    self.assertIn(f"COPY {package}/ ./backend/{package}/", dockerfile)
            blocked = {"private.db.bak.20990101", "store.db-wal", ".env", ".env.local", "settings.pem",
                       "copy.sqlite", "db", "dump.sql", "copy.tar.gz", "x.log.1", "storage/private.py",
                       "src/client_secret_test.json", "src/temp.db.backup.json", "routers/x.db.py",
                       "src/.codex/test.json", "public/.env.png", "node_modules/exemplo.ts"}
            for folder in ("secrets", ".git", ".claude", ".codex", ".opencode", ".hermes",
                           ".agents", ".agent", ".cursor", ".gemini", ".qwen", ".vscode", "node_modules"):
                blocked.add(f"src/{folder}/private.json")
                blocked.add(f"src/components/{folder}/nested/test.ts")
                blocked.add(f"tools/families/{folder}/private.py")
            for path in blocked:
                self.assertFalse(included(patterns, path), path)
            if os.environ.get("CHECK_DOCKER") == "1":
                self.probe_docker(app, wanted, blocked)

    def probe_docker(self, app, wanted, blocked):
        with tempfile.TemporaryDirectory() as temp:
            context = Path(temp) / "input"
            output = Path(temp) / "output"
            for name in wanted | blocked:
                dest = context / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"fixture")
            (context / ".dockerignore").write_bytes((ROOT / app / ".dockerignore").read_bytes())
            subprocess.run(["docker", "build", "--network=none", "--no-cache", "--output",
                            f"type=local,dest={output}", "-f", "-", str(context)],
                           input=b"FROM scratch\nCOPY . /\n", check=True)
            files = {p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()}
            self.assertEqual(wanted, files)
            subprocess.run([sys.executable, str(ROOT / "scripts/check_sensitive_files.py"),
                            "--artifacts", str(output)], check=True)


if __name__ == "__main__":
    unittest.main()
