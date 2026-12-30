# OpenBSD Deploy

**English** · [Русский](README.ru.md)

Deploy .NET services and static sites from GitHub Releases to OpenBSD. The `deploy` CLI checks for updates every five minutes, verifies the archive’s SHA-256 checksum and checks the new release after activation.

| Profile | Workload | Health check |
| --- | --- | --- |
| `web` | [.NET web app](examples/kalert_api.json) | HTTP 200 at the configured `health` path |
| `worker` | [.NET background service](examples/kalert_worker.json) | Five `rcctl check` calls over ten seconds |
| `static` | [Static site](STATIC.en.md) | HTTP 200 through OpenBSD `httpd` |

## Install the CLI

You need Python 3.11+ and an existing root crontab. For .NET services, install a compatible runtime in `/usr/local/dotnet`. Static sites require `httpd`.

From a reviewed checkout on OpenBSD, run

```sh
doas install -o root -g wheel -m 755 deploy.py /usr/local/sbin/deploy
deploy --help
doas deploy list
```

For a website, continue with the [static site guide](STATIC.en.md). The following setup is for .NET services.

## Prepare a .NET release

1. Pin the SDK in `global.json` in your application repository.
2. Copy the [release workflow](templates/release.yml) to `.github/workflows/openbsd.yml` on the default branch.
3. Add one JSON profile per service under `deploy/services/`. Set `name`, `repository`, `project`, `dll`, `asset` and `kind`. Web apps also require `port` and `health`. Use distinct service names and archive names.
4. After CI passes, publish a stable release with a new tag such as `v1.2.3`. Wait for each archive and its matching `.sha256` file.
5. Copy the profile to the server. Create a local JSON file containing string-valued environment variables. Use `{}` if none are needed. Keep this file out of Git.

For custom builds, package a portable, framework-dependent application as a `tar.gz` containing only directories and regular files. Place the DLL and matching `.runtimeconfig.json` at the archive root. Use the `sha256sum` checksum format. Limit release publishing to trusted maintainers.

## Register a service

For a profile named `demo.json` with `"name": "demo"` and a local environment file named `demo.env.json`, run

```sh
doas deploy install demo.json demo.env.json
doas deploy status demo
```

When prompted, enter a GitHub token with read-only **Contents** access to the application repository. Repeating `install` with the same profile preserves the existing environment. If the first release was still building, repeat the command once both assets are available.

## Manage releases

| Command (run with `doas`) | Action |
| --- | --- |
| `deploy list` | List names, profile types and repositories |
| `deploy status [name]` | Show process state, active tag, update mode and failed tag |
| `deploy update name` | Check the latest release |
| `deploy update name --retry` | Retry a failed tag after correcting the problem |
| `deploy restart name` | Restart a .NET service and check its health |
| `deploy rollback name` | Restore the previous build and pause automatic updates |
| `deploy resume name` | Resume updates and immediately check for a release |
| `deploy token name` | Replace the GitHub token |

If activation fails, the tool attempts to restore the previous build when available. It skips the failed tag until a new version appears or you use `--retry`. Each service updates independently and retains up to three builds after a successful deployment.

A manual rollback pauses updates until you run `resume`. **Rolling back an application does not undo database migrations.**

For `demo`, check the scheduled update log at `/var/log/svc_demo-update.log`.

## Tests

```sh
python3 -m unittest -v
```

Tests use temporary files and simulate GitHub, `rcctl` and the runtime. To verify a deployment on OpenBSD, publish two successive versions of a test application and check `status`, `rollback` and `resume`.
