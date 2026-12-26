<!-- Modified for Molnheim. -->
# Behavior changes

## Molnheim 0.1 containers

- Configuration, database files, logs and backups have separate mounts. The offline kit publishes HTTPS and standard Compose publishes HTTP.
- Startup creates missing SSH credentials and reloads local CA certificates. A new SSH configuration connects only to hosts whose key is known: approve it in the host's form, or put it in `config/ssh/known_hosts`.
- A TLS certificate pair enables port 443 in the container. Generated certificates renew on restart if host names change or fewer than 30 days remain. Operator certificates take precedence.
- Health checks include the version and revision. The footer shows the version.
- Offline updates back up the stopped panel before recreation. The installer preserves existing settings except for the image tag. New settings are listed for manual review.
- The panel must be stopped before restoring a SQLite archive. See [recovery](backups.md#offline-recovery).
- Compose volumes and settings use Molnheim names. [Check your mounts](upgrading.md) before updating.
- New API tokens start with `mol_`. Update any token validation rules in your clients.
- The console of a new VM listens on its host alone (127.0.0.1), and the panel reaches it through SSH. To open consoles with a viewer such as virt-viewer, choose **All interfaces** for the VM. VMs you have keep their setting; Health lists those that are open to the network.
- Hosts are reached over SSH only. A host added over TCP or TLS becomes an SSH host at the update, with its old login as the SSH user (`root` if it had none), and its stored libvirt password is deleted. Let [the panel's SSH key](compute-nodes.md#2-let-the-panel-connect) in on such a host and set the right SSH user on its edit page. A host added as Local, the panel's own machine, keeps using the socket. New hosts are added over SSH, in the API too.
- The container runs with only the rights it needs (`cap_drop`, `no-new-privileges` in the Compose files). If you start it from a Compose file of your own, copy these lines.
- The keys of two-factor sign-in are encrypted in the database, at the first start of the new version. An older version cannot read them: to go back to one, restore the backup made before the update.
- How users sign in, and the mail server, are changed by superusers only. Others who may change the settings see the sign-in settings but cannot change them.
- The gstfsd service on the hosts is no longer used. [Remove it](compute-nodes.md#3-root-password-and-ssh-keys-of-shut-off-vms) and close TCP port 16510. Libvirt's own TCP and TLS ports (16509 and 16514) can be closed too.
- The host service for off-site backups is `molnheim-offsite`. Keep your existing keys when updating its file.
- Cloud-init now receives `iid-dsmolnheim` as the datasource ID. Check existing guests before rebooting because a changed ID can trigger first-boot tasks.

## Storage and settings

Use [the storage guide](install.md#storage) to configure four dedicated mounts. Replace any previous bind override with the four directory settings in `.env`. Keep local Django overrides in `config/local_settings.py`. Use the [upgrade procedure](upgrading.md) when moving existing data.
