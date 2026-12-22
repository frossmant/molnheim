<!-- Modified for Molnheim. -->
# Behavior changes

## Molnheim 0.1 containers

- Configuration, database files, logs and backups have separate mounts. The offline kit publishes HTTPS and standard Compose publishes HTTP.
- Startup creates missing SSH credentials and reloads local CA certificates. A new SSH configuration accepts new host keys and rejects changed keys. Supply verified known hosts and your own SSH configuration for stricter policies.
- A TLS certificate pair enables port 443 in the container. Generated certificates renew on restart if host names change or fewer than 30 days remain. Operator certificates take precedence.
- Health checks include the version and revision. The footer shows the version.
- Offline updates back up the stopped panel before recreation. The installer preserves existing settings except for the image tag. New settings are listed for manual review.
- The panel must be stopped before restoring a SQLite archive. See [recovery](backups.md#offline-recovery).
- Compose volumes and settings use Molnheim names. [Check your mounts](upgrading.md) before updating.
- New API tokens start with `mol_`. Update any token validation rules in your clients.
- Host services use `molnheim-gstfsd` and `molnheim-offsite`. Keep your existing keys when updating service files.
- Cloud-init now receives `iid-dsmolnheim` as the datasource ID. Check existing guests before rebooting because a changed ID can trigger first-boot tasks.

## Storage and settings

Use [the storage guide](install.md#storage) to configure four dedicated mounts. Replace any previous bind override with the four directory settings in `.env`. Keep local Django overrides in `config/local_settings.py`. Use the [upgrade procedure](upgrading.md) when moving existing data.
