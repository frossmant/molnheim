<!-- Modified for Molnheim. -->
# Updating Molnheim

Before any change, [take a backup](backups.md#panel-backups), copy it off the host and save your Compose files and private `.env`. Record the running image and project name.

```bash
docker inspect --format '{{.Image}} {{index .Config.Labels "com.docker.compose.project"}}' "$(docker compose ps -q molnheim)"
```

Keep the old image until you have checked the new installation. Never use `docker compose down -v` on an installation you want to keep.

## Check existing volumes before updating

Record the current mounts while the container is running.

```bash
docker inspect --format '{{range .Mounts}}{{println .Destination .Name}}{{end}}' "$(docker compose ps -q molnheim)"
```

If your named volumes differ from the new Compose defaults, save [the volume override](../docker-compose.legacy.yml) alongside the updated Compose file. Add the following to `.env`, replacing each example with the exact recorded name. For standalone installations use `compose.yaml` in place of `docker-compose.yml`. Keep custom bind mounts in your own override.

```dotenv
COMPOSE_FILE=docker-compose.yml:docker-compose.legacy.yml
MOLNHEIM_DATA_VOLUME=existing-data
MOLNHEIM_BACKUPS_VOLUME=existing-backups
MOLNHEIM_SSH_VOLUME=existing-ssh
MOLNHEIM_PKI_VOLUME=existing-pki
```

Review [environment settings](configuration.md) before starting. Use the `MOLNHEIM_` prefix and set `MOLNHEIM_DB_NAME` and `MOLNHEIM_DB_USER` explicitly if your PostgreSQL values differ from the new defaults. Check the resolved mounts with `docker compose config` before running `up`.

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

## Restore and rollback

Stop the affected panel. For rollback, select the image that made the backup. For a locally retained image, tag its recorded image ID with `docker image tag IMAGE_ID molnheim:rollback` and set `MOLNHEIM_IMAGE=molnheim:rollback` and `MOLNHEIM_PULL_POLICY=never` in the recovery directory's `.env`. Restore the matching backup into a new project as described below. An older image may be incompatible with an upgraded database.

## Moving to a new machine

Use a fresh standalone project with empty volumes and a different project name. Restore your private settings, omitting any legacy volume override. Keep the original panel stopped so two workers cannot run the same jobs. Set `b` to your trusted backup directory. These commands create the container without starting the panel, then restore SQLite and the saved files.

```bash
(
  set -eu
  b=../molnheim-backup-YYYYMMDD-HHMMSS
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
