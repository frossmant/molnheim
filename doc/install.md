<!-- Modified for Molnheim. -->
# Installation

Molnheim supports container deployments only. The panel runs in a Linux container and connects to KVM hosts through libvirt.

## Docker

Follow the [Docker quick start](../README.md#deploy-with-docker-compose). Docker builds the image from the checkout. The default `.env.example` binds to `127.0.0.1:8080` and uses SQLite. No Python installation is needed on the Docker host.

For a guided installation, run `./install.sh --docker` in the checkout. It checks Docker, asks for the hostname and port, offers bind mounts, and waits for a healthy container. It preserves an existing `.env`.

## First login

On a new installation, get the one-time token from the Docker host.

```bash
docker compose exec molnheim cat data/setup_token
```

Open the panel and choose an administrator name and password. Leave the optional KVM address blank to add a host later. The wizard registers SSH hosts without installing keys. Follow [SSH setup](compute-nodes.md) to finish connecting them.

After setup, sign in with the new account. The token is removed. Run `docker compose restart molnheim` to load the hostname and time zone saved in `data/setup.json`. Values explicitly set in `.env` take precedence.

Existing databases keep their users. Older installations with a generated initial password can still read it with `docker compose exec molnheim cat data/admin_password` until the first password change. Setting `MOLNHEIM_ADMIN_PASSWORD` before the first startup skips the wizard. Remove that variable and recreate the container after provisioning.

### Lost password

Run `docker compose exec -u www-data molnheim venv/bin/python manage.py changepassword admin`. Substitute your administrator name.

## Configuration

Edit `.env` and run `docker compose up -d --wait` to recreate the service. Keep the file private and back it up separately.

| Setting | Purpose |
| --- | --- |
| `MOLNHEIM_LISTEN` | Host interface. The example uses loopback. |
| `MOLNHEIM_PORT` | HTTP port on the Docker host. |
| `MOLNHEIM_HOSTNAME` | DNS name or IPv4 address used by the browser, without a scheme or port. |
| `MOLNHEIM_TIMEZONE` | IANA time zone, such as `Europe/Stockholm`. |
| `MOLNHEIM_HTTPS` | Enable only behind a [TLS reverse proxy](configuration.md#https-and-reverse-proxy). This does not provision certificates. |
| `MOLNHEIM_BACKUPS_ENABLED` | Enable or disable the daily panel backup. VM backup schedules are separate. |

For a remote deployment, keep loopback and use an SSH tunnel or reverse proxy. For direct access on a trusted network, set the listen address to the server's LAN IP and set the hostname to the address used in the browser. Plain HTTP does not encrypt credentials.

Copy selected settings from [the advanced example](../.env.advanced.example) into `.env` for PostgreSQL, LDAP, SMTP, SSH hosts and other options. Select the database before first startup. Changing the database settings does not migrate existing data.

## Storage

Compose keeps panel data, backups, SSH keys and certificates in four named volumes by default. Keep the same Compose project name when upgrading. Never run `docker compose down -v` if you want to keep those volumes.

For a new installation using bind mounts, put this line in `.env` before the first start.

```dotenv
COMPOSE_FILE=docker-compose.yml:docker-compose.bind.yml
```

Use dedicated empty directories named `data/`, `backups/`, `ssh/` and `certificates/` beside the Compose file. The container changes ownership and permissions on these paths. Never point them at your personal SSH directory. Switching storage modes does not copy files. [Back up](backups.md) and migrate existing data first.

## Updates

Back up the panel and `.env` before updating. For a checkout on the release branch, run these commands from its directory.

```bash
git pull --ff-only
docker compose up -d --build --wait
docker compose ps
```

For existing WebVirtCloud deployments, read the [migration guide](upgrading.md) first. Legacy configuration names, volume keys and override files still work. Without `.env` or `MOLNHEIM_BIND`, the legacy host port remains 80.

### Prebuilt images

After the maintainer publishes the 0.1 image, set `MOLNHEIM_IMAGE=ghcr.io/frossmant/molnheim:0.1` and `MOLNHEIM_PULL_POLICY=missing` in `.env`. Use `docker compose pull && docker compose up -d --no-build --wait` to update from the registry.
