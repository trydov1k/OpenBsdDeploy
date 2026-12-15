import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import deploy


class StaticTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(deploy, "SITES", Path(tmp)))
        self.app = deploy.Service(deploy.validate_profile(dict(
            kind="static", name="resume", repository="org/site",
            asset="site.tar.gz", port=5002, health="/")))
        self.app.releases.mkdir(parents=True)
        self.archive = Path(tmp) / "site.tar.gz"
        self.health = self.enterContext(patch.object(self.app, "healthy", return_value=True))
        self.commands = self.enterContext(patch("deploy.subprocess.run"))

    def publish(self, version, name="index.html"):
        data = version.encode()
        with tarfile.open(self.archive, "w:gz") as bundle:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
        self.app.deploy(self.archive, version, version)

    def test_switch_and_rollback(self):
        self.publish("v1.0.0")
        self.publish("v2.0.0")
        self.assertFalse(self.app.current.readlink().is_absolute())
        self.app.rollback()
        self.assertTrue(self.app.hold.exists())
        self.assertEqual((self.app.current / "public/index.html").read_text(), "v1.0.0")
        self.commands.assert_not_called()

    def test_failed_check_restores_site(self):
        self.publish("v1.0.0")
        self.health.return_value = False
        with self.assertRaises(RuntimeError):
            self.publish("v2.0.0")
        self.assertEqual(self.app.current.resolve().name, "v1.0.0")

    def test_invalid_archive(self):
        for name in ("app.js", ".env", "../index.html"):
            with self.assertRaises(ValueError):
                self.publish("v1.0.0", name)
        self.assertFalse(self.app.current.is_symlink())
