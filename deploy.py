#!/usr/local/bin/python3 -I
"""Manage static sites and portable .NET services on OpenBSD."""
import argparse
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

SETTINGS = Path("/etc/apps")
SITES = Path("/var/www/htdocs/deploy")
APPS = Path("/var/apps")
CLI = Path("/usr/local/sbin/deploy")
RCCTL = "/usr/sbin/rcctl"
VERSION = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
NAME = re.compile(r"[a-z][a-z0-9_]{0,18}")


def read_profile(path):
    return validate_profile(json.loads(path.read_text()))


def validate_profile(data):
    for key, pattern in {
        "name": NAME.pattern,
        "repository": r"[\w.-]+/[\w.-]+",
        **({} if data["kind"] == "static" else {"dll": r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.dll"}),
        "asset": r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.tar\.gz",
    }.items():
        if not isinstance(data[key], str) or not re.fullmatch(pattern, data[key], re.ASCII):
            raise ValueError("Invalid " + key)
    if data["kind"] in ("web", "static"):
        port = data["port"]
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("Invalid port")
        if not re.fullmatch(r"/[A-Za-z0-9_./-]*", data["health"]):
            raise ValueError("Invalid health path")
    elif data["kind"] != "worker":
        raise ValueError("Expected web, static or worker")
    return data


def write(path, content, mode, group="wheel"):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        stream.write(content)
    try:
        shutil.chown(stream.name, "root", group)
        os.chmod(stream.name, mode)
        os.replace(stream.name, path)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def verify_runtime(runtime_config):
    options = json.loads(runtime_config.read_text())["runtimeOptions"]
    frameworks = options.get("frameworks") or [options["framework"]]
    result = subprocess.check_output(
        ["/usr/local/dotnet/dotnet", "--list-runtimes"], text=True
    )
    installed = [line.split()[:2] for line in result.splitlines() if line.strip()]
    for framework in frameworks:
        name = framework["name"]
        version = framework["version"]
        series = ".".join(version.split(".")[:2]) + "."
        if not any(item == name and candidate.startswith(series)
                   and ("-" in version or "-" not in candidate)
                   for item, candidate in installed):
            raise RuntimeError(f"Missing runtime for {name} {version}")


def register(profile_path, env_path):
    profile = read_profile(profile_path)
    if (SETTINGS / (profile["name"] + ".legacy.json")).exists():
        raise ValueError("Service already managed via legacy launcher")
    app = "svc_" + profile["name"]
    user = "_" + app
    base = APPS / app
    settings = SETTINGS
    if not CLI.is_file() or not os.access(CLI, os.X_OK):
        raise ValueError(f"Install the CLI at {CLI} first")
    manifest = settings / (app + ".service.json")
    config = settings / (app + ".json")
    rc = Path("/etc/rc.d") / app
    if profile["kind"] == "static":
        if env_path is not None:
            raise ValueError("Static sites do not accept environment files")
        site = Service(profile)
        if manifest.exists():
            if read_profile(manifest) != profile:
                raise ValueError("Profile mismatch")
        else:
            if site.base.exists() or base.exists() or config.exists() or site.token.exists():
                raise ValueError("Site path collision")
            for other in settings.glob("svc_*.service.json"):
                if read_profile(other).get("port") == profile["port"]:
                    raise ValueError("Port already reserved")
            settings.mkdir(mode=0o755, exist_ok=True)
            write(manifest, json.dumps(profile, indent=2), 0o644)
        site.releases.mkdir(parents=True, exist_ok=True)
        with site.lock():
            if not site.token.exists():
                site.set_token()
            site.update(force=not site.current.is_symlink())
            if not site.current.is_symlink() or not site.healthy():
                raise RuntimeError("Check release assets and httpd configuration")
            schedule(profile["name"])
        return
    if env_path is None:
        raise ValueError("Environment file required")
    values = json.loads(env_path.read_text()) if not config.exists() else {}
    if not isinstance(values, dict) or not all(
        re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) and isinstance(value, str)
        and "\x00" not in value for key, value in values.items()
    ):
        raise ValueError("Expected a JSON object with string environment variables")
    if manifest.exists():
        if read_profile(manifest) != profile:
            raise SystemExit("Service already registered with different settings")
    else:
        if any(path.exists() for path in (base, rc, config, config.with_suffix(".token"))):
            raise SystemExit("Service path collision")
        try:
            pwd.getpwnam(user)
        except KeyError:
            pass
        else:
            raise SystemExit("Service account already exists")
        if profile["kind"] == "web":
            for other in settings.glob("svc_*.service.json"):
                if read_profile(other).get("port") == profile["port"]:
                    raise SystemExit("Port already reserved")
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", profile["port"]))
        settings.mkdir(mode=0o755, exist_ok=True)
        write(manifest, json.dumps(profile, indent=2), 0o644)

    shared = base / "shared"
    try:
        account = pwd.getpwnam(user)
    except KeyError:
        subprocess.run(["useradd", "-g", "=uid", "-d", str(shared),
                        "-s", "/sbin/nologin", user], check=True)
        account = pwd.getpwnam(user)
    if account.pw_dir != str(shared) or account.pw_uid == 0:
        raise SystemExit("Unexpected service account")
    (base / "releases").mkdir(parents=True, exist_ok=True)
    shared.mkdir(mode=0o700, exist_ok=True)
    shutil.chown(shared, user, user)
    if not config.exists():
        write(config, json.dumps(values, indent=2), 0o640, user)
    dll = profile["dll"].replace(".", "[.]")
    write(rc, f"""#!/bin/ksh
daemon="/usr/local/bin/python3"
daemon_flags="-I {CLI} serve {profile['name']}"
daemon_user="{user}"
. /etc/rc.d/rc.subr
rc_bg=YES
rc_reload=NO
pexp="/usr/local/dotnet/dotnet {base}/current/{dll}"
rc_cmd "$1"
""", 0o755)
    instance = Service(profile)
    with instance.lock():
        if not instance.token.exists():
            instance.set_token()
        instance.service("enable")
        instance.update(force=not instance.current.is_symlink())
        if not instance.current.is_symlink():
            raise RuntimeError("No active release. Check assets and retry install.")
        instance.service("check")
        schedule(profile["name"])


def schedule(name):
    command = f"{CLI} update {name}"
    line = f"*/5 * * * * {command} >>/var/log/svc_{name}-update.log 2>&1"
    table = subprocess.check_output(["crontab", "-l"], text=True)
    if line not in table.splitlines():
        subprocess.run(["crontab", "-"], input=table.rstrip() + "\n" + line + "\n",
                       text=True, check=True)


class Service:
    def __init__(self, profile, legacy=False):
        self.legacy = legacy
        self.profile = profile
        self.app = profile["name"] if legacy else "svc_" + profile["name"]
        self.static = profile["kind"] == "static"
        self.base = (SITES if self.static else APPS) / self.app
        self.releases = self.base / "releases"
        self.current = self.base / "current"
        self.config = SETTINGS / (self.app + ".json")
        self.token = self.config.with_suffix(".token")
        self.api = "https://api.github.com/repos/" + profile["repository"] + "/releases/"
        self.dll = profile.get("dll")
        self.asset = profile["asset"]
        self.health = None
        if profile["kind"] in ("web", "static"):
            self.health = f"http://127.0.0.1:{profile['port']}{profile['health']}"
        self.previous = self.base / ".previous"
        self.hold = self.base / ".hold"
        self.failed = self.base / ".failed"

    def lock(self):
        stream = (self.base / ".lock").open("a")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            raise
        return stream

    def set_token(self):
        value = getpass.getpass("GitHub read-only token: ").strip()
        if not value:
            raise ValueError("Empty token")
        write(self.token, value, 0o600)

    def serve(self):
        if self.static:
            raise ValueError("Managed by httpd")
        if os.getuid() == 0:
            raise SystemExit("Refusing to serve as root")
        os.chdir(self.current)
        env = json.loads(self.config.read_text())
        if not self.legacy and self.profile["kind"] == "web":
            env["ASPNETCORE_URLS"] = f"http://127.0.0.1:{self.profile['port']}"
        env.update(HOME=str(self.base / "shared"), DOTNET_ROOT="/usr/local/dotnet",
                   PATH="/bin:/usr/bin:/usr/local/bin")
        dotnet = "/usr/local/dotnet/dotnet"
        os.execve(dotnet, [dotnet, str(self.current / self.dll)], env)

    def download(self, url, output=None):
        request = urllib.request.Request(url)
        # urllib drops unredirected headers when following a signed asset URL.
        request.add_unredirected_header("Authorization", "Bearer " + self.token.read_text().strip())
        request.add_header("Accept", "application/octet-stream" if output else "application/vnd.github+json")
        with urllib.request.urlopen(request, timeout=60) as response:
            if output is None:
                return json.load(response)
            with output.open("wb") as stream:
                shutil.copyfileobj(response, stream)

    def unpack(self, archive, target):
        if self.static:
            target = target / "public"
            target.mkdir()
        with tarfile.open(archive, "r:gz") as bundle:
            for member in bundle:
                path = Path(member.name)
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError("Invalid archive path")
                if self.static and any(part.startswith(".") for part in path.parts):
                    raise ValueError("Hidden site file")
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError("Unsupported archive entry")
                dest = target / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as source, dest.open("xb") as stream:
                    shutil.copyfileobj(source, stream)
        if self.static:
            index = target / "index.html"
            if not index.is_file() or not index.stat().st_size:
                raise ValueError("Missing index.html")
            return
        runtime_config = self.dll[:-4] + ".runtimeconfig.json"
        required = [self.dll, runtime_config]
        if self.legacy:
            required.append("wwwroot/index.html")
        for name in required:
            if not (target / name).is_file() or not (target / name).stat().st_size:
                raise ValueError("Missing " + name)

        verify_runtime(target / runtime_config)

    def healthy(self):
        if self.health is None:
            for _ in range(5):
                time.sleep(2)
                if subprocess.run([RCCTL, "check", self.app]).returncode:
                    return False
            return True
        for _ in range(45):
            try:
                with urllib.request.urlopen(self.health, timeout=2) as response:
                    if response.status == 200:
                        return True
            except OSError:
                pass
            time.sleep(2)
        return False

    def service(self, action):
        subprocess.run([RCCTL, action, self.app], check=True)

    def switch(self, target):
        link = self.base / ".next"
        link.unlink(missing_ok=True)
        link.symlink_to(target.relative_to(self.base) if self.static else target)
        link.replace(self.current)

    def activate(self, target):
        old = self.current.resolve(strict=True) if self.current.is_symlink() else None
        if self.static:
            self.switch(target)
            try:
                if not self.healthy():
                    raise RuntimeError("Check httpd and site health URL")
            except BaseException:
                if old:
                    self.switch(old)
                else:
                    self.current.unlink()
                raise
            if old:
                self.previous.write_text(old.name)
            print("Active:", target.name)
            return
        if old and self.running():
            self.service("stop")
        try:
            self.switch(target)
            self.service("start")
            if not self.healthy():
                raise RuntimeError("Health check failed")
        except BaseException:
            subprocess.run([RCCTL, "stop", self.app])
            if old:
                self.switch(old)
                self.service("start")
                if not self.healthy():
                    raise RuntimeError("Rollback health check failed")
            else:
                self.current.unlink(missing_ok=True)
            raise
        if old:
            self.previous.write_text(old.name)
        print("Active:", target.name)

    def deploy(self, archive, tag, digest):
        target = self.releases / tag
        with tempfile.TemporaryDirectory(dir=self.releases) as tmp:
            stage = Path(tmp) / "app"
            stage.mkdir()
            self.unpack(archive, stage)
            if target.exists():
                if (target / ".deploy-sha256").read_text() != digest:
                    raise ValueError("Version already exists with different content")
            else:
                (stage / ".deploy-sha256").write_text(digest)
                stage.rename(target)
        failed = self.failed
        try:
            self.activate(target)
        except Exception:
            failed.write_text(tag)
            if not self.previous.exists() or self.previous.read_text() != tag:
                if target != self.current.resolve():
                    shutil.rmtree(target)
            raise
        failed.unlink(missing_ok=True)
        keep = {tag}
        if self.previous.exists():
            keep.add(self.previous.read_text())
        versions = sorted(self.releases.glob("v*"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in versions:
            if not VERSION.fullmatch(stale.name):
                continue
            if len(keep) < 3:
                keep.add(stale.name)
            elif stale.name not in keep:
                shutil.rmtree(stale)

    def update(self, force=False):
        if self.hold.exists():
            if force:
                raise ValueError("Updates paused. Use deploy resume first.")
            return
        release = self.download(self.api + "latest")
        tag = release["tag_name"]
        match = VERSION.fullmatch(tag)
        if not match or release["draft"] or release["prerelease"]:
            return
        failed = self.failed
        if not force and failed.exists() and failed.read_text() == tag:
            return
        old = VERSION.fullmatch(self.current.resolve(strict=True).name) if self.current.is_symlink() else None
        if old and tuple(map(int, old.groups())) >= tuple(map(int, match.groups())):
            return
        assets = {item["name"]: item["id"] for item in release["assets"]}
        if self.asset not in assets or self.asset + ".sha256" not in assets:
            print("Waiting for release assets:", tag, self.asset)
            return
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / self.asset
            checksum = Path(tmp) / (self.asset + ".sha256")
            for path in (checksum, archive):
                self.download(self.api + "assets/" + str(int(assets[path.name])), path)
            with archive.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if checksum.read_text().split()[:1] != [digest]:
                raise ValueError("SHA256 mismatch")
            self.deploy(archive, tag, digest)

    def running(self):
        if self.static:
            return self.current.is_symlink() and self.healthy()
        result = subprocess.run([RCCTL, "check", self.app], capture_output=True)
        return result.returncode == 0

    def rollback(self):
        if not self.previous.exists():
            raise ValueError("No previous release")
        version = self.previous.read_text()
        if not VERSION.fullmatch(version):
            raise ValueError("Invalid previous version")
        target = self.releases / version
        if self.static:
            if not (target / "public/index.html").is_file():
                raise ValueError("Missing rollback site")
        else:
            verify_runtime(target / (self.dll[:-4] + ".runtimeconfig.json"))
        self.hold.touch()
        self.activate(target)
        print("Automatic updates paused. Use deploy resume", self.profile["name"])

    def status(self):
        version = self.current.resolve().name if self.current.is_symlink() else "-"
        state = "running" if self.running() else "stopped"
        mode = "paused" if self.hold.exists() else "auto"
        failed = self.failed.read_text() if self.failed.exists() else "-"
        print(f"{self.profile['name']}  {state}  {version}  {mode}  failed={failed}")


def load_service(name):
    if not NAME.fullmatch(name):
        raise ValueError("Invalid service name")
    legacy = SETTINGS / f"{name}.legacy.json"
    profile = read_profile(legacy if legacy.exists() else SETTINGS / f"svc_{name}.service.json")
    if profile["name"] != name:
        raise ValueError("Service name mismatch")
    return Service(profile, legacy=legacy.exists())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    install = commands.add_parser("install", help="Register service and fetch latest release")
    install.add_argument("profile", type=Path)
    install.add_argument("environment", type=Path, nargs="?")
    commands.add_parser("list", help="List registered profiles")
    commands.add_parser("status", help="Show process and release state").add_argument("name", nargs="?")
    for action in ("restart", "rollback", "resume", "token", "serve", "update"):
        command = commands.add_parser(action)
        command.add_argument("name")
        if action == "update":
            command.add_argument("--retry", action="store_true", help="Retry a failed release")
    args = parser.parse_args()
    if args.action == "serve":
        return load_service(args.name).serve()
    if os.getuid() != 0:
        raise SystemExit("Run maintenance with doas")
    os.umask(0o022)
    if args.action == "install":
        with open("/var/run/openbsd-register.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            register(args.profile, args.environment)
        return
    if args.action == "list" or (args.action == "status" and not args.name):
        names = [p.name[4:-len(".service.json")] for p in SETTINGS.glob("svc_*.service.json")]
        names.extend(p.name.removesuffix(".legacy.json") for p in SETTINGS.glob("*.legacy.json"))
        for name in sorted(names):
            service = load_service(name)
            if args.action == "list":
                print(name, service.profile["kind"], service.profile["repository"])
            else:
                service.status()
        return
    service = load_service(args.name)
    with service.lock():
        if args.action == "status":
            service.status()
        elif args.action == "token":
            service.set_token()
        elif args.action == "update":
            service.update(args.retry)
        elif args.action == "resume":
            service.hold.unlink(missing_ok=True)
            service.update()
        elif args.action == "rollback":
            service.rollback()
        elif args.action == "restart":
            if service.static:
                raise ValueError("Static sites are managed by httpd")
            service.service("restart")
            if not service.healthy():
                raise RuntimeError("Health check failed")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError,
            tarfile.TarError, KeyError) as error:
        sys.exit(f"deploy: {error}")

