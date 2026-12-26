<!-- Modified for Molnheim. -->
# Updating Molnheim

Before any change, [take a backup](backups.md#panel-backups), copy it off the host and save your Compose files and private `.env`. Record the running image and project name.

```bash
docker inspect --format '{{.Image}} {{index .Config.Labels "com.docker.compose.project"}}' "$(docker compose ps -q molnheim)"
```

Keep the old image until you have checked the new installation. Never use `docker compose down -v` on an installation you want to keep.

## Try the update first

`rehearse-update.sh` tries the new version on a copy of your panel while the panel goes on running. Run it on the Docker host, in the folder with your Compose file:

```bash
sh rehearse-update.sh                                      # a source checkout, after git pull
sh rehearse-update.sh ghcr.io/frossmant/molnheim:0.1       # a published image
```

It copies the database, keys and settings into a second container that has **no network**, so the copy cannot reach your hosts, start a VM or send a message. There it updates the database, checks that hosts, VMs, users and stored passwords are all there, and opens the main pages. Then it deletes the copy. The running panel is only read. It says how long the update took, or shows why it failed.

The second panel needs about 1 GB of memory for a minute or two. On a Synology NAS run it with `sudo`. If your container has another name, put `MOLNHEIM_CONTAINER=NAME` in front. A panel with PostgreSQL cannot be rehearsed this way.

It does not test the connection to your hosts, nor HTTPS or a proxy in front of the panel. Take a backup before the real update as well.

## Check existing volumes before updating

Record the current mounts while the container is running.

```bash
docker inspect --format '{{range .Mounts}}{{println .Destination .Name .Source}}{{end}}' "$(docker compose ps -q molnheim)"
```

Check the [four mount destinations](install.md#storage). If you already use this layout, retain the same directories or volume names in `.env`.

If your earlier Molnheim installation keeps keys in `data/`, take a panel backup and use the [fresh project procedure](#moving-to-a-new-machine) below. Save any missing `tls/`, `ca/`, `setup_token` or `admin_password` from the old data mount into the backup directory first. Preserve the old backup history separately. Remove old storage overrides from the new project. Keep the old mounts intact until you verify the new panel.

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
sh rehearse-update.sh        # optional: tries it on a copy first
docker compose up -d --build --wait
docker compose ps
```

Sign in and verify your hosts and backup settings. If a previously configured installation asks for first-run setup, stop it and check the volume names and database settings.

## Restore and rollback

Stop the affected panel. For rollback, select the image that made the backup. For a locally retained image, tag its recorded image ID with `docker image tag IMAGE_ID molnheim:rollback` and set `MOLNHEIM_IMAGE=molnheim:rollback` and `MOLNHEIM_PULL_POLICY=never` in the recovery directory's `.env`. Restore the matching backup into a new project as described below. An older image may be incompatible with an upgraded database.

## Moving to a new machine

Use a fresh standalone project with empty volumes and a different project name. Restore your private settings, using fresh storage paths and volume names. Keep the original panel stopped so two workers cannot run the same jobs. Set `b` to your trusted backup directory. These commands create the container without starting the panel, then restore SQLite and the saved files.

```bash
(
  set -eu
  b=../molnheim-backup-YYYYMMDD-HHMMSS
  test -s "$b/secret_key"
  test -s "$b/db.sqlite3"
  docker compose create --no-build
  docker compose cp "$b/db.sqlite3" molnheim:/srv/molnheim/data/
  for file in secret_key node_id setup.json setup_token admin_password local_settings.py; do
    if test -f "$b/$file"; then
      docker compose cp "$b/$file" molnheim:/srv/molnheim/config/
    fi
  done
  for dir in ssh pki ca tls; do
    if test -d "$b/$dir"; then
      docker compose cp "$b/$dir" molnheim:/srv/molnheim/config/
    fi
  done
  docker compose up -d --wait
)
```

Verify login with the restored credentials before retiring the previous project. Panel backups do not include VM disks.

### Restoring a PostgreSQL database

Restore `db.pgdump` to a new empty database with `pg_restore --exit-on-error --no-owner --dbname=DATABASE "$b/db.pgdump"`. Configure the new database connection in `.env`. Follow the file restore steps above, omitting the SQLite check and the database copy command.
