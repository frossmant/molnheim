<!-- Modified for Molnheim. -->
# Installation

Molnheim supports container deployments only. The panel runs in a Linux container and connects to KVM hosts through libvirt.

## Air-gapped Linux

Use the [offline deployment kit](../deploy/offline/README.md) from the same commit as the image. Verify the signed bundle before unpacking it. Use Docker Compose v2 or Podman. On Synology DSM use Container Manager and substitute `/volume1/docker/molnheim` for `/opt/molnheim`.

```sh
sh install.sh -d /opt/molnheim
cd /opt/molnheim
# Check .env before starting
sh update.sh
```

Open `https://HOST:8443`. The installer prints a generated password once. For interactive setup, clear the administrator password variable before the first start. Repeat the two commands with the next verified bundle to update. The kit supports new Molnheim installations and their updates.

## Docker

Follow the [Docker quick start](../README.md#deploy-with-docker-compose). The standalone Compose file pulls the published image. A source checkout builds it locally. Each defaults to `127.0.0.1:8080` with SQLite. No Python installation is needed on the Docker host.

For a guided installation, run `./install.sh` in the checkout. It checks Docker, asks for the hostname and port, offers bind mounts, and waits for a healthy container. It preserves an existing `.env`.

## Diagnostics

Run `docker compose exec molnheim molnheim doctor` from the Compose directory. For an offline installation use `docker exec molnheim molnheim doctor` or `podman exec molnheim molnheim doctor`.

Startup checks the effective environment, storage mounts and free space before changing ownership. Each mount needs at least 64 MiB free. After provisioning, the doctor checks the panel user's directory permissions, configured private keys and Django configuration. It prints the image version and build revision. Published builds and the guided installer supply the revision. For manual builds, export `MOLNHEIM_REVISION=$(git rev-parse --short HEAD)` before building or the revision may show as `unknown`.

If startup fails, check `docker compose logs --tail=80 molnheim`. Keep logs private. See [backups](backups.md) for the backup, verification and restore commands.

## First login

On a new installation, get the one-time token from the Docker host.

```bash
docker compose exec molnheim cat config/setup_token
```

Open the panel and choose an administrator name and password. Leave the optional KVM address blank to add a host later. The wizard requires a trusted SSH host key and working login to register a host. Follow [SSH setup](compute-nodes.md) to finish connecting them.

After setup, sign in with the new account. The token is removed. Run `docker compose restart molnheim` to load the hostname and time zone saved in `config/setup.json`. Values explicitly set in `.env` take precedence.

Existing databases keep their users. Older installations with a generated initial password can still read it with `docker compose exec molnheim cat config/admin_password` until the first password change. Setting `MOLNHEIM_ADMIN_PASSWORD` before the first startup skips the wizard. Remove that variable and recreate the container after provisioning.

### Lost password

Run `docker compose exec -u www-data molnheim venv/bin/python manage.py changepassword admin`. Substitute your administrator name.

## Configuration

Create or edit `.env` beside your Compose file and run `docker compose up -d --wait` to recreate the service. Keep the file private and back it up separately.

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

Standard Compose uses four named volumes. Set any of these variables in the project’s private `.env` before starting. A directory takes precedence over the corresponding Docker volume. Unset both to use the project default.

| Contents | Host directory | Docker volume name | Container path |
| --- | --- | --- | --- |
| SSH, TLS, CA, PKI, secret key, node ID and setup | `MOLNHEIM_CONFIG_DIR` | `MOLNHEIM_CONFIG_VOLUME` | `/srv/molnheim/config` |
| SQLite database and journals | `MOLNHEIM_DATA_DIR` | `MOLNHEIM_DATA_VOLUME` | `/srv/molnheim/data` |
| Panel and worker logs | `MOLNHEIM_LOGS_DIR` | `MOLNHEIM_LOGS_VOLUME` | `/srv/molnheim/runtime-logs` |
| Daily panel backups | `MOLNHEIM_BACKUP_DIR` | `MOLNHEIM_BACKUP_VOLUME` | `/srv/molnheim/backups` |

For example, keep three folders beside the Compose file and use a named volume for SQLite.

```dotenv
MOLNHEIM_CONFIG_DIR=./storage/config
MOLNHEIM_DATA_VOLUME=panel-db
MOLNHEIM_LOGS_DIR=./storage/logs
MOLNHEIM_BACKUP_DIR=./storage/backups
```

If you used the retired `docker-compose.bind.yml`, remove it from `COMPOSE_FILE` and any `-f` arguments before upgrading. Set all four directory variables to your existing paths. The old defaults were `./storage/config`, `./storage/data`, `./storage/logs` and `./storage/backups`. Check the mounts with `docker compose config` before starting.

Set `MOLNHEIM_DATA_DIR=./storage/data` for a fourth folder. Use absolute paths or paths starting with `./`. Use separate, dedicated locations outside the image build context or under the excluded `storage/` folder. The container changes ownership and permissions. Never mount a personal SSH directory. Keep SQLite on a local filesystem.

Check the resolved mounts with `docker compose config` privately. Changing these settings does not move files. Keep the same Compose project name when upgrading and avoid `docker compose down -v` on a live installation.

## Updates

Follow the [upgrade and rollback guide](upgrading.md) before changing storage or deployment methods.
