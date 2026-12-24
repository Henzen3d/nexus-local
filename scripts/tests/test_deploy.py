"""Sem Docker, Git remoto ou dados reais. As operações externas são simuladas."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import deploy as d

SHA = "a" * 40


class DeployTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name) / "ensaio com espaços"
        for key, value in (("ROOT", base / "app"), ("DATA", base / "private")):
            replace = patch.object(d, key, value)
            replace.start()
            self.addCleanup(replace.stop)
        self.calls = []
        self.layout = "legacy"
        self.started = False
        self.remote = SHA
        self.tunnel = "tunnel1"
        self.tags = {}
        self.images = ["sha256:" + letter * 64 for letter in "bc"]
        self.lose_tag = False
        self.cache_path = "/root/.cache/fastembed"
        for key in ("COMPOSE_REMOVE_ORPHANS", "COMPOSE_PROFILES", "NEXUS_STORAGE_DIR",
                    "NEXUS_DATA_ROOT", "NEXUS_LOG_DIR", "NEXUS_SECRETS_DIR"):
            env = patch.dict(d.os.environ, {key: ""})
            env.start()
            self.addCleanup(env.stop)
        (d.DATA / "backups").mkdir(parents=True, mode=0o700)
        (d.DATA / "secrets").mkdir()
        for name in ("frontend.env", "backend.env"):
            (d.DATA / "secrets" / name).touch(mode=0o600)
        for layout in d.FILES:
            for target, path in d.expected(layout).items():
                if not target.startswith(d.LEGACY):
                    path.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(d.db_path(layout))) as db:
                db.execute("CREATE TABLE users(id TEXT)")
                db.execute("INSERT INTO users VALUES (?)", (layout,))
                db.commit()
        d.prepare_restart("legacy")
        # Windows não implementa as permissões POSIX no stat.
        if sys.platform == "win32":
            original = Path.stat
            def stat(path, *args, **kw):
                result = original(path, *args, **kw)
                if path == d.DATA / "backups" or path.parent == d.DATA / "secrets":
                    values = list(result)
                    values[0] &= ~0o077
                    return d.os.stat_result(values)
                return result
            permissions = patch.object(Path, "stat", stat)
            permissions.start()
            self.addCleanup(permissions.stop)
        stub = patch.object(d, "run", side_effect=self.simulate)
        stub.start()
        self.addCleanup(stub.stop)

    def simulate(self, *args, **kwargs):
        self.calls.append(args)
        binds = d.expected(self.layout)
        env = {"JWT_SECRET": "fake"}
        if self.layout == "persistent":
            env.update(DB_PATH=d.EXTERNAL + "/nexuslocal.db", DB_REQUIRE_EXISTING="1")
        if args[0] == "git":
            return {"branch": "main", "ls-remote": self.remote + "\trefs/heads/main",
                    "rev-parse": SHA}.get(args[1], "")
        if args[1] == "image":
            if args[2] == "ls":
                return self.tags.get(args[-1].split("=")[1], "")
            if args[2] == "tag":
                self.tags[args[-1]] = args[-2]
                return ""
            return self.tags[args[-1]]
        if "build" in args and self.lose_tag:
            self.tags[next(iter(self.tags))] = "sha256:" + "d" * 64
        if args[1] == "inspect":
            labels = {"com.docker.compose.project": "nexuslocal",
                      "com.docker.compose.service": "backend",
                      "com.docker.compose.project.working_dir": str(d.ROOT)}
            mounts = [dict(Type="bind", Source=str(p), Destination=k, RW=True) for k, p in binds.items()]
            mounts.append(dict(Type="volume", Name="nexuslocal_fastembed_cache",
                               Destination="/root/.cache/fastembed", RW=True))
            state = dict(Running=True, Restarting=False, StartedAt="start")
            if args[-1] == "nexus_frontend":
                return json.dumps([dict(State=state, Image=image,
                                        Config=dict(Labels={**labels, "com.docker.compose.service": service}))
                                   for service, image in zip(("backend", "frontend"), self.images)])
            return json.dumps([dict(Id=str(self.started), State=state, Mounts=mounts,
                                    Config=dict(Labels=labels, Env=[f"{k}={v}" for k, v in env.items()])),
                               dict(Id=self.tunnel, State=state)])
        if args[1] == "exec":
            if "urllib" in args[-1]:
                return "ok"
            if self.layout == "persistent":
                return json.dumps([(binds[d.EXTERNAL] / "nexuslocal.db").stat().st_ino])
            return json.dumps([binds[k].stat().st_ino for k in args[6:]])
        if "config" in args:
            volumes = [dict(type="bind", source=str(p), target=k) for k, p in binds.items()]
            volumes.append(dict(type="volume", source="fastembed_cache", target="/root/.cache/fastembed"))
            env["FASTEMBED_CACHE_PATH"] = self.cache_path
            return json.dumps(dict(services=dict(backend=dict(volumes=volumes, environment=env))))
        if "stop" in args and self.layout == "legacy":
            for s in ("-wal", "-shm"):
                Path(str(d.db_path("legacy")) + s).unlink(missing_ok=True)
        if "up" in args:
            self.started = True
        return ""

    def test_default_inspection_no_writes(self):
        d.deploy()
        self.assertFalse(any("stop" in c or "build" in c or "pull" in c for c in self.calls))
        self.assertFalse(list((d.DATA / "backups").iterdir()))

    def test_legacy_and_persistent(self):
        for layout in d.FILES:
            with self.subTest(layout=layout):
                self.calls.clear()
                self.started = False
                self.layout = layout
                with patch.object(Path, "touch", autospec=True, side_effect=Path.touch) as touch:
                    d.deploy(layout, SHA)
                    self.assertEqual(touch.call_count, 2 if layout == "legacy" else 0)
                up = next(c for c in self.calls if "up" in c)
                self.assertIn(d.FILES[layout], up)
                self.assertIn("--no-deps", up)
                self.assertEqual(up[-2:], ("backend", "frontend"))
                self.assertNotIn("cloudflared", up)
                self.assertIn(("git", "pull", "--ff-only", "origin", "main"), self.calls)
        values = set()
        for path in (d.DATA / "backups").iterdir():
            with closing(sqlite3.connect(path)) as db:
                values.add(db.execute("SELECT id FROM users").fetchone()[0])
        self.assertEqual(values, set(d.FILES))

    def test_preserve_both_live_ids_before_build_and_reuse(self):
        d.deploy("legacy", SHA)
        build = next(i for i,c in enumerate(self.calls) if "build" in c)
        self.assertEqual([c[3] for c in self.calls[:build] if c[:3] == ("docker","image","tag")], self.images)
        self.assertEqual(set(self.tags.values()), set(self.images))
        self.calls.clear()
        d.preserve_rollback()
        self.assertFalse(any("tag" in c for c in self.calls))

    def test_wrong_cache_path_blocks_deploy(self):
        self.cache_path = "/tmp/fastembed_cache"
        with self.assertRaisesRegex(d.Abort, "FastEmbed"):
            d.deploy("legacy", SHA)
        self.assertFalse(any("pull" in c or "stop" in c for c in self.calls))

    def test_conflicting_tag_never_overwritten(self):
        key = next(iter(d.running_images()))
        self.tags[key] = "sha256:" + "d" * 64
        with self.assertRaises(d.Abort):
            d.deploy("legacy", SHA)
        self.assertFalse(any("tag" in c or "build" in c or "stop" in c for c in self.calls))

    def test_invalidated_rollback_stops_before_shutdown(self):
        self.lose_tag = True
        with self.assertRaises(d.Abort):
            d.deploy("legacy", SHA)
        self.assertFalse(any("stop" in c for c in self.calls))

    def test_wrong_layout_and_remote_stop_before_pull(self):
        with self.assertRaises(d.Abort):
            d.deploy("persistent", SHA)
        self.remote = "b" * 40
        with self.assertRaises(d.Abort):
            d.deploy("legacy", SHA)
        self.assertFalse(any("pull" in c or "stop" in c for c in self.calls))

    def test_missing_mixed_or_misconfigured(self):
        for binds, env in [({}, {}), ({**d.expected("persistent"), **d.expected("legacy")}, {}),
                           (d.expected("legacy"), {"DB_PATH": "/tmp/a"}),
                           (d.expected("persistent"), {"DB_PATH": d.EXTERNAL + "/nexuslocal.db"})]:
            with self.assertRaises(d.Abort):
                d.classify(binds, env)

    def test_invalid_auxiliary_stops_before_any_touch(self):
        bad = Path(str(d.db_path("legacy")) + "-shm")
        bad.unlink()
        bad.mkdir()
        with patch.object(Path, "touch") as touch, self.assertRaises(d.Abort):
            d.prepare_restart("legacy")
        touch.assert_not_called()

    def test_no_fallback_to_old_file(self):
        self.layout = "persistent"
        d.db_path("persistent").unlink()
        with self.assertRaises(d.Abort):
            d.deploy("persistent", SHA)
        self.assertFalse(self.started)

    def test_bad_integrity_stops_before_pull(self):
        with patch.object(d, "integrity", side_effect=d.Abort("falha")), self.assertRaises(d.Abort):
            d.deploy("legacy", SHA)
        self.assertFalse(any("pull" in c or "stop" in c for c in self.calls))

    def test_changed_mount_or_tunnel_stops_before_shutdown(self):
        with patch.object(d, "snapshot", side_effect=lambda layout: setattr(self, "tunnel", "changed")):
            with self.assertRaises(d.Abort):
                d.deploy("legacy", SHA)
        self.assertFalse(any("stop" in c for c in self.calls))


if __name__ == "__main__":
    unittest.main()
