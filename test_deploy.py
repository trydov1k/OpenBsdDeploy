import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import deploy


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.enterContext(patch.object(deploy, "APPS", root))
        self.enterContext(patch.object(deploy, "SETTINGS", root))
        profile = dict(name="demo", kind="web", port=8100, health="/health",
                       dll="Demo.dll", asset="demo.tar.gz", repository="org/demo")
        (root / "svc_demo.service.json").write_text(json.dumps(profile))
        self.app = deploy.load_service("demo")
        self.app.releases.mkdir(parents=True)
        self.archive = root / "demo.tar.gz"
        with tarfile.open(self.archive, "w:gz") as bundle:
            for name in ("Demo.dll", "Demo.runtimeconfig.json"):
                info = tarfile.TarInfo(name)
                info.size = 1
                bundle.addfile(info, io.BytesIO(b"x"))
        self.digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.tag = "v1.0.0"
        self.enterContext(patch.object(deploy.Service, "download", side_effect=self.download))

        self.commands = self.enterContext(patch("deploy.subprocess.run"))
        self.commands.return_value.returncode = 0
        self.health = self.enterContext(patch.object(self.app, "healthy", return_value=True))
        self.enterContext(patch("deploy.verify_runtime"))

    def download(self, url, output=None):
        if output is None:
            assets = [{"id": 1, "name": self.app.asset},
                      {"id": 2, "name": self.app.asset + ".sha256"}]
            return dict(tag_name=self.tag, assets=assets, draft=False, prerelease=False)
        if output.name == self.app.asset:
            output.write_bytes(self.archive.read_bytes())
        else:
            output.write_text(self.digest)

    def test_rollback_pauses_cron_and_resume_reactivates(self):
        self.app.update()
        self.tag = "v1.1.0"
        self.app.update()
        self.app.rollback()
        self.app.update()
        self.assertEqual(self.app.current.resolve().name, "v1.0.0")
        with patch("sys.argv", ["deploy", "resume", "demo"]), patch("deploy.os.getuid", return_value=0):
            with patch("deploy.load_service", return_value=self.app):
                deploy.main()
        self.assertEqual(self.app.current.resolve().name, self.tag)
        self.assertFalse(self.app.hold.exists())

    def test_unhealthy_build_restores_old_and_skips_retry(self):
        self.app.update()
        self.tag = "v2.0.0"
        self.health.side_effect = [False, True]
        with self.assertRaises(RuntimeError):
            self.app.update()
        self.assertEqual(self.app.current.resolve().name, "v1.0.0")
        self.commands.reset_mock()
        self.app.update()
        self.commands.assert_not_called()

    def test_bad_checksum_does_not_stop_service(self):
        self.app.update()
        self.commands.reset_mock()
        self.tag = "v1.1.0"
        self.digest = "bad"
        with self.assertRaisesRegex(ValueError, "SHA256"):
            self.app.update()
        self.commands.assert_not_called()

    def test_lock_excludes_parallel_update(self):
        with self.app.lock(), self.assertRaises(BlockingIOError):
            self.app.lock()

    def test_worker_must_keep_running(self):
        worker = deploy.Service(dict(self.app.profile, kind="worker"))
        self.commands.return_value.returncode = 1
        with patch("deploy.time.sleep"):
            self.assertFalse(worker.healthy())

    def test_archive_cannot_escape_staging(self):
        with tarfile.open(self.archive, "w:gz") as bundle:
            bundle.addfile(tarfile.TarInfo("../outside"))
        with self.assertRaisesRegex(ValueError, "archive path"):
            self.app.unpack(self.archive, self.app.releases)


class ExistingServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.object(deploy, "SETTINGS", self.root))
        self.enterContext(patch.object(deploy, "APPS", self.root))
        profile = dict(name="example", repository="org/project", kind="web",
                       dll="Example.dll", asset="example.tar.gz", port=8080, health="/health")
        (self.root / "example.legacy.json").write_text(json.dumps(profile))
        (self.root / "example").mkdir()

    def test_existing_paths_and_service_name(self):
        service = deploy.load_service("example")
        self.assertEqual(service.app, "example")
        self.assertEqual(service.current, self.root / "example/current")
        self.assertEqual(service.config, self.root / "example.json")
        self.assertEqual(service.token, self.root / "example.token")

    def test_existing_launcher_commands(self):
        self.enterContext(patch("deploy.os.getuid", return_value=0))
        for action in ("serve", "update", "token"):
            method = "set_token" if action == "token" else action
            with self.subTest(action=action), patch("sys.argv", ["deploy", action, "example"]), \
                    patch.object(deploy.Service, method, autospec=True) as handler:
                deploy.main()
                handler.assert_called_once()
                self.assertEqual(handler.call_args.args[0].app, "example")
