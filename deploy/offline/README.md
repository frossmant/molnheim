<!-- Modified for Molnheim. -->
# Molnheim on an air-gapped Linux host

For new installations, use Docker Engine with Compose v2 or Podman on Linux. Podman runs the container directly. No Compose provider, registry login or internet access is required on the target. Use one engine throughout the life of an installation.

## Prepare a bundle on a connected host

Use the repository root at a single commit. Build on a machine matching the target architecture, or configure cross-platform building first. For Synology x86_64 use Linux AMD64. Replace the example revision with the full source commit when using an extracted tarball.

```sh
set -eu
revision=$(git rev-parse HEAD)
tag=master-$(printf %.12s "$revision")
mkdir -p bundle/images
cp -R deploy/offline/. bundle/
podman build --format docker --platform linux/amd64 \
  --build-arg MOLNHEIM_REVISION="$revision" \
  --build-arg MOLNHEIM_CREATED="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  -t "molnheim:$tag" .
podman save --format docker-archive -o "bundle/images/molnheim-$tag.tar" "molnheim:$tag"
gzip "bundle/images/molnheim-$tag.tar"
```

For Docker use `docker build` and `docker save` without the Podman format options. The build also works without arguments. Keep the image tag and archive name paired as `molnheim:REF-SHA` and `images/molnheim-REF-SHA.tar.gz`. Include the hidden `.env.example`. Transfer through your normal signing and verification process. Verify the bundle before running any scripts.

## Install

Use a dedicated directory. For rootful Docker or Podman, run as root so updates can archive the private panel directory. Rootless Podman uses the same account and user namespace for every update. Run from the unpacked bundle. The installer only places files.

```sh
sh install.sh -d /opt/molnheim
cd /opt/molnheim
# Review .env before starting
sh update.sh
```

On Synology DSM 7.2+, install Container Manager and use a root shell with `docker compose` available. Substitute `/volume1/docker/molnheim` for `/opt/molnheim`. Avoid creating a second project in the DSM interface.

With multiple archives, pass `-i images/molnheim-REF-SHA.tar.gz` to install.sh. Uncompressed `.tar` also works. The default destination is `./molnheim`. Keep the bundle separate from the installation.

Save the printed administrator password. It remains in the private `.env` until you clear it. To use the setup wizard instead, clear `MOLNHEIM_ADMIN_PASSWORD` before first startup and read the token with `docker exec molnheim cat config/setup_token` or the Podman equivalent.

Open `https://HOST:8443`. Verify the generated certificate fingerprint against `config/tls/.generated` on the host. Change the initial password, clear it in `.env` and run the update script again to remove it from the container environment. Protect `.env.previous` and backup archives like credentials.

## Configuration

Use plain `KEY=value` lines without shell expansion, quoting or inline comments. Docker and Podman parse complex values differently. The installer detects host names and IPv4 addresses. Check the list manually on multi-interface hosts.

| Setting | Default and use |
| --- | --- |
| MOLNHEIM_ENGINE | `auto` prefers Docker Compose, then Podman. Set `docker` or `podman` explicitly when both exist. |
| MOLNHEIM_IMAGE | Local image tag selected by the installer. No registry pulls. |
| MOLNHEIM_CONFIG_DIR | `./config` for settings, credentials and certificates. |
| MOLNHEIM_LOGS_DIR | `./logs` for application logs. |
| MOLNHEIM_DATA_DIR | `./data`, dedicated persistent storage. The container changes its ownership and permissions. |
| MOLNHEIM_BACKUP_DIR | `./backups`, pre-update archives and the daily backups in `panel/`. |
| MOLNHEIM_BACKUP_KEEP | Seven pre-update archives by default. |
| MOLNHEIM_HTTPS_PORT | `8443` on all host interfaces. Restrict exposure at the host. Update trusted origins when changing the port. |
| MOLNHEIM_TLS | `1` creates a self-signed certificate when no pair exists. |
| MOLNHEIM_HTTPS | `1` enables HTTPS redirects, HSTS and secure cookies. |
| MOLNHEIM_ALLOWED_HOSTS | Comma-separated host names and IP addresses. |
| MOLNHEIM_CSRF_TRUSTED_ORIGINS | Comma-separated HTTPS origins including the published port. |
| MOLNHEIM_ADMIN_USERNAME, MOLNHEIM_ADMIN_PASSWORD | First startup only. |

### Certificates, KVM hosts and Active Directory

- Set `MOLNHEIM_TLS_DAYS` to 1–3650 days for new certificates (default 3650). Set `MOLNHEIM_TLS_AUTO_RENEW=false` to disable replacement of a generated pair, including on hostname changes.
- Place the certificate chain and unencrypted private key in `config/tls/molnheim.crt` and `config/tls/molnheim.key`. Set key permissions to 600. Restart after replacement. Keep generated and operator-supplied pairs separate.
- Copy trusted internal CA certificates to `config/ca/`, one PEM certificate per `.crt` file. Restart to refresh the trust store.
- Add the public key in `config/ssh/id_ed25519.pub` to the authorized keys of the intended SSH user. Preload verified host keys in `config/ssh/known_hosts` before registering SSH hosts. Registration requires a trusted host key and a working login. Add KVM hosts with **Add host** in the panel or use `MOLNHEIM_COMPUTES=name=address` with `MOLNHEIM_COMPUTES_LOGIN`. Set `MOLNHEIM_COMPUTES_KEY=id_ed25519` for an existing shared key or `MOLNHEIM_COMPUTES_KEYS=kvm01=key1,kvm02=key2` for overrides. Place those files under `config/ssh/` before starting.
- For Active Directory use internal DNS, synchronized clocks and LDAPS. Set `MOLNHEIM_LDAP_ENABLED=true`, the URI, bind DN, password and user base from `env.example`. Restrict access with the group setting. Test with a separate browser session while retaining local admin access.

## Upgrade

From the new verified bundle run the same install command against the original directory. It saves `.env.previous`, changes only the image selection, reports missing settings and refreshes `env.example`. Review the changes, then run `sh update.sh` in the installation directory. The script loads the local image, stops an existing panel, archives its database files and configuration, recreates the container and checks its health. The kit retains the prior image as `molnheim:previous` and retires older, unchanged image tags recorded in its local inventory after a healthy start. Keep the previous verified bundle until the update has been tested. The updater keeps the last successful settings in `.env.healthy`. Protect this file like `.env`. If startup fails, it retries the previous image only when SQLite passes its integrity check and the schema and migration history are unchanged. The update still reports failure. PostgreSQL and changed schemas require manual recovery.

## Roll back SQLite

Stop the panel and use the matching previous image and pre-update archive. This example uses Docker, the default data directory and a trusted backup. For Podman substitute `podman` and use the same OS account that installed the panel. Keep the current installation and backup protected.

```sh
docker stop -t 95 molnheim
docker run --rm --pull=never --network none \
  -v "$PWD/config:/srv/molnheim/config:Z" \
  -v "$PWD/data:/srv/molnheim/data:Z" \
  -v "$PWD/backups/data-TIMESTAMP.tar.gz:/restore.tar.gz:ro,Z" \
  --entrypoint /srv/molnheim/venv/bin/python molnheim:previous manage.py restore /restore.tar.gz
```

Reinstall the previous bundle, review the private settings against your saved copy, then run `sh update.sh`. The restore retains replaced files under `before-restore-*` in each of the data and config directories. It preserves the daily backup history. A PostgreSQL deployment needs a separate database restore. VM disks are outside this backup.
