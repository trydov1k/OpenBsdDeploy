# Static sites on OpenBSD

**English** · [Русский](STATIC.md) · [Install the CLI](README.md#install-the-cli)

Use Python 3.11+, an existing root crontab and OpenBSD `httpd` with its standard `/var/www` chroot. Make sure root owns `/var/www/htdocs/deploy` and only root can write to it.

## Configure the site

Create a JSON profile with `name`, `repository`, `asset`, `kind` (set to `static`), `port` and `health`. For a site named `resume`, set the document root inside the chroot to `/htdocs/deploy/svc_resume/current/public`. Use a free port on `127.0.0.1` and load MIME types from `/usr/share/misc/mime.types`. Check the server configuration before installing the site.

Publish a stable `vX.Y.Z` release with a `.tar.gz` archive and a matching `.tar.gz.sha256` file. Put a nonempty `index.html` at the archive root. Include only public files. Links and hidden paths are rejected.

## Install and check

```sh
doas deploy install resume.json
doas deploy status resume
```

Enter a GitHub token with read-only **Contents** access to the site repository when prompted. Static profiles do not accept environment files. If installation fails, correct the configuration and run the install command again.

## Updates and recovery

Updates are checked every five minutes. Run these commands individually as needed.

| Command | Action |
| --- | --- |
| `doas deploy update resume` | Check now |
| `doas deploy update resume --retry` | Retry after fixing a failed update |
| `doas deploy rollback resume` | Restore the previous version and pause updates |
| `doas deploy resume resume` | Resume updates for the site named `resume` |

The tool switches the relative `current` symlink inside the chroot. The administrator manages `httpd` separately. Deployments do not restart it. For public access, configure an HTTPS reverse proxy to the local site port.
