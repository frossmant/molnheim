<!-- Modified for Molnheim. -->
# Updating Molnheim

Before any change, [take a backup](backups.md#panel-backups), copy it off the host and save your Compose files and private `.env`. Record the running image and project name.

```bash
docker inspect --format '{{.Image}} {{index .Config.Labels "com.docker.compose.project"}}' "$(docker compose ps -q molnheim)"
```

Keep the old image until you have checked the new installation. Never use `docker compose down -v` on an installation you want to keep.

## Docker

For the standalone `compose.yaml`, update the image in the installation directory.

```bash
docker compose pull
docker compose up -d --wait
docker compose ps
```

For a source checkout, keep the same project name and use these commands instead.

```bash
git pull --ff-only
docker compose up -d --build --wait
docker compose ps
```

Sign in and verify your hosts and backup settings. If a previously configured installation asks for first-run setup, stop it and check the volume names and database settings.

## Moving from WebVirtCloud

The source checkout still uses the original Docker volume keys. Keep the existing Compose project name, change the service key in overrides to `molnheim` and update mount targets from `/srv/webvirtcloud` to `/srv/molnheim`. Existing environment variables remain supported. Use [Molnheim names](configuration.md#environment-variables) for new settings.

The default endpoint changed to `127.0.0.1:8080`. Set `MOLNHEIM_BIND` in `.env` to keep a custom address and port.

### Switch from a source checkout to the standalone image

For standard named volumes, stop the old stack with `docker compose down` after backing up. In a separate directory, save [compose.image.yml](../compose.image.yml) as `compose.yaml` and [docker-compose.legacy.yml](../docker-compose.legacy.yml) under its original name. Copy the original settings and add these lines to `.env`, substituting the recorded project name.

```dotenv
COMPOSE_PROJECT_NAME=original-project-name
COMPOSE_FILE=compose.yaml:docker-compose.legacy.yml
```

Remove any local build settings and check custom overrides before starting. Run `docker compose pull` and `docker compose up -d --wait`. The override requires all four original volumes and fails if any are missing. Keep it for subsequent updates. For bind mounts, keep the source deployment or restore a backup into fresh volumes.

## Restore and rollback

Stop the affected panel. For rollback, select the image that made the backup. For a locally retained image, tag its recorded image ID with `docker image tag IMAGE_ID molnheim:rollback` and set `MOLNHEIM_IMAGE=molnheim:rollback` and `MOLNHEIM_PULL_POLICY=never` in the recovery directory's `.env`. Restore the matching backup into a new project as described below. An older image may be incompatible with an upgraded database.

## Moving to a new machine

Use a fresh standalone project with empty volumes and a different project name. Restore your private settings, omitting any legacy volume override. Keep the original panel stopped so two workers cannot run the same jobs. Set `b` to your trusted backup directory. These commands create the container without starting the panel, then restore SQLite and the saved files.

```bash
(
  set -eu
  b=../webvirtcloud-backup-YYYYMMDD-HHMMSS
  test -s "$b/secret_key"
  test -s "$b/db.sqlite3"
  docker compose create --no-build
  for file in db.sqlite3 secret_key node_id setup.json local_settings.py; do
    if test -f "$b/$file"; then
      docker compose cp "$b/$file" molnheim:/srv/molnheim/data/
    fi
  done
  if test -d "$b/ssh"; then docker compose cp "$b/ssh/." molnheim:/var/www/.ssh/; fi
  if test -d "$b/pki"; then docker compose cp "$b/pki/." molnheim:/var/www/.pki/; fi
  docker compose up -d --wait
)
```

Verify login with the restored credentials before retiring the previous project. Panel backups do not include VM disks.

### Restoring a PostgreSQL database

Restore `db.pgdump` to a new empty database with `pg_restore --exit-on-error --no-owner --dbname=DATABASE "$b/db.pgdump"`. Configure the new database connection in `.env`. Follow the file restore steps above, omitting the SQLite check and removing `db.sqlite3` from the loop.
