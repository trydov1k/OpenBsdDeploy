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


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.enterContext(patch.object(deploy, "SETTINGS", root))
        self.enterContext(patch.object(deploy, "APPS", root))
        self.enterContext(patch.object(deploy, "CLI", Path(deploy.__file__)))
        self.enterContext(patch("deploy.shutil.chown"))
        self.script = root / "example.py"
        self.original = ('APP = "example"\nDLL = "Example.Api.dll"\n'
                         'REPO = "example/project"\nHEALTH = "http://127.0.0.1:5000/health"\n')
        self.script.write_text(self.original)
        self.config = root / "example.json"
        self.config.write_text('{"ASPNETCORE_URLS":"http://127.0.0.1:5000","key":"test"}')
        self.token = root / "example.token"
        self.token.write_text("test")
        release = root / "example/releases/v1.0.0"
        release.mkdir(parents=True)
        (release / "Example.Api.dll").touch()
        self.current = root / "example/current"
        self.current.symlink_to(release)
        self.table = self.enterContext(patch("deploy.subprocess.check_output",
                                            return_value=f"*/5 * * * * python3 {self.script} update"))
        self.enterContext(patch("deploy.Service.running", return_value=True))
        self.health = self.enterContext(patch("deploy.Service.healthy", return_value=True))
        self.run = self.enterContext(patch("deploy.subprocess.run"))

    def test_adopt_repeat_and_restore(self):
        files = [self.config, self.token, self.current]
        before = [(p.lstat().st_ino, p.lstat().st_mtime_ns) for p in files]
        deploy.migrate("example", dry_run=True)
        self.assertEqual(self.original, self.script.read_text())
        deploy.migrate("example")
        deploy.migrate("example")
        service = deploy.load_service("example")
        self.assertEqual(service.app, "example")
        self.assertEqual(service.asset, "example.tar.gz")
        self.assertEqual(service.current, self.current)
        self.assertEqual(self.script.read_text(), deploy.launcher("example"))
        compile(self.script.read_text(), "launcher", "exec")
        self.run.assert_called_once()
        deploy.migrate("example", restore=True)
        self.assertEqual(self.original, self.script.read_text())
        self.assertEqual(before, [(p.lstat().st_ino, p.lstat().st_mtime_ns) for p in files])
        self.assertFalse((deploy.SETTINGS / "example.legacy.json").exists())

    def test_failed_check_restores_launcher(self):
        self.health.side_effect = [True, False]
        with self.assertRaises(RuntimeError):
            deploy.migrate("example")
        self.assertEqual(self.original, self.script.read_text())
        self.assertFalse((deploy.SETTINGS / "example.legacy.json").exists())

    def test_duplicate_cron_rejected(self):
        self.table.return_value += "\n" + self.table.return_value
        with self.assertRaises(ValueError):
            deploy.migrate("example")
        self.assertEqual(self.original, self.script.read_text())
