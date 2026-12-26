<!-- Modified for Molnheim. -->
# Backups

- [Panel backups](#panel-backups): the panel's own database, keys and settings, every day.
- [VM backups](#vm-backups): the VMs' disks, into a storage pool.

## Offline recovery

The [offline update script](../deploy/offline/README.md#roll-back-sqlite) stops the panel before saving the database and configuration together in `MOLNHEIM_BACKUP_DIR`. Save `.env` and the matching image separately. The archive contains credentials. Store a protected copy away from the host.

Use `manage.py restore /restore.tar.gz` in a one-off container with the original panel stopped and the trusted archive mounted read-only. The kit includes a [complete rollback command](../deploy/offline/README.md#roll-back-sqlite). Restore refuses a live worker or Gunicorn sharing the directory. It checks SQLite integrity, rejects links and unsafe archive paths, and retains replaced files under `before-restore-*` in each of the data and config directories. Review and securely remove those copies when no longer needed.

Use regular files for certificates and keys. Linked certificate files prevent a backup from being published. The archive must contain the files directly at its root. To use a daily SQLite backup, package its contents with `tar -czf restore.tar.gz -C "$backup_directory" .`. Keep your existing TLS and CA directories when using a daily backup that omits them. Mount both configuration and data during recovery. See [PostgreSQL recovery](upgrading.md#restoring-a-postgresql-database) for external databases. VM disks require separate backups.

## Panel backups

Administrators can open **Backups → Molnheim** to request a backup at the next minute, see the latest result or change the daily time in the panel time zone. `MOLNHEIM_BACKUPS_ENABLED=false` disables the daily schedule. Manual and scheduled backups share retention.

The container runs a panel backup at 03:15 daily and keeps the seven newest backups in `/srv/molnheim/backups` by default. Set `MOLNHEIM_DAILY_BACKUP_KEEP` to change this count (1–3650). The offline updater uses `MOLNHEIM_BACKUP_KEEP` separately. The SSH directory includes nested and hidden files. SSH symlinks are skipped. Each includes the database, secret key, worker identity, SSH keys, TLS certificates and any local settings or wizard configuration. SQLite backups include an integrity check. PostgreSQL uses a custom-format dump. Back up your Compose files and `.env` separately.

Run a backup now and copy it to a private directory on the host.

```bash
umask 077
backup=$(docker compose exec -T molnheim molnheim backup) &&
docker compose exec -T molnheim molnheim verify "$backup" &&
docker compose cp "molnheim:$backup" ..
```

Before publishing a backup or pruning older copies, Molnheim re-reads the saved files and verifies their checksums. Run `docker compose exec molnheim molnheim backup verify` to check the latest copy again. Each new daily backup contains a SHA-256 manifest covering the database and saved files. Verification detects accidental changes. An attacker who can replace the backup can also replace its manifest. Each new backup is then tested without restoring it: its database is opened and checked, it must not be of a newer version than the panel, it must have users, and its key must read the passwords stored in it. **Test** on the page does the same for any backup. When the newest does not pass, or is more than two days old, Health tells, and twice as many older ones are kept for as long as new ones do not pass. Of a PostgreSQL dump only the list of its contents is read. With `MOLNHEIM_PASSWORD_KEY` the passwords need that key, which is not in the backup: keep a copy of it elsewhere. Restore checks an included manifest before installing anything. Older archives without one still receive SQLite integrity checks.

To restore a trusted SQLite archive into an existing installation with its original configuration, stop the panel first. With `restore.tar.gz` in the current directory run

```bash
docker compose stop molnheim &&
docker compose run --rm --no-deps --entrypoint molnheim \
  -v "$PWD/restore.tar.gz:/restore.tar.gz:ro" molnheim restore /restore.tar.gz &&
docker compose up -d --wait
```

Ensure the panel user can read the mounted archive. Keep a copy off the Docker host. See [restore and rollback](upgrading.md#restore-and-rollback).

### Second place

The backups lie on the panel's own machine. Under **Second place** on the same page an administrator chooses a backup target: the newest backup is copied there within a minute, and each new one after it was made. As many are kept as beside the panel. Choose a target on another machine.

A backup holds the keys to all hosts, so each copy is encrypted with a password you choose. **Write it down outside the panel**: without it nobody can open the copies. The panel reads the first copy back, opens it with the password and tests it as it tests the backup itself, and does so again every month. A copy that fails is written anew within the hour, and is told as a failed backup.

A copy is `molnheim-panel-<date>-<time>.tar.gz.enc` in the target's folder. Any machine with OpenSSL opens it, and asks for the password:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 \
  -in molnheim-panel-20261226-031500.tar.gz.enc -out restore.tar.gz
```

`restore.tar.gz` is what `molnheim restore` takes, as [above](#panel-backups). With PostgreSQL, unpack it and restore its `db.pgdump` as [described here](upgrading.md#restoring-a-postgresql-database).

### Off-site copy

`molnheim-offsite.timer` copies the backups every day at 03:45 with [restic](https://restic.net) over SFTP to another server, encrypted with a password that only you and the panel's host hold, and keeps 7 daily, 4 weekly and 6 monthly copies there. It runs on the panel's host as root, also with Docker. It fails, and `journalctl -u molnheim-offsite` says why, when the newest backup is older than 26 hours or the copy does not finish.

On the other server, create the user the copies go to (`molnheimbackup` on `backup.example.com` below):

```bash
useradd -m molnheimbackup && install -d -o molnheimbackup -m 700 ~molnheimbackup/.ssh
```

On the panel's host, from a root shell in a source checkout:

1. Install restic and curl (RHEL: `dnf -y install epel-release && dnf -y install restic`, openSUSE: `zypper -n install restic curl`) and the job:

   ```bash
   apt-get -y install restic curl
   install -m 755 conf/molnheim-offsite.sh /usr/local/sbin/molnheim-offsite
   cp conf/systemd/molnheim-offsite.service conf/systemd/molnheim-offsite.timer /etc/systemd/system/
   ```

2. Give the host a key of its own for the other server:

   ```bash
   install -d -m 700 /root/.ssh
   ssh-keygen -q -t ed25519 -N '' -f /root/.ssh/molnheim-offsite
   cat >> /root/.ssh/config <<'EOF'
   Host molnheim-offsite
     HostName backup.example.com
     User molnheimbackup
     IdentityFile /root/.ssh/molnheim-offsite
   EOF
   ```

   Add `/root/.ssh/molnheim-offsite.pub` to `~molnheimbackup/.ssh/authorized_keys` on the other server (owned by `molnheimbackup`, mode 600), then connect once to record the server's key:

   ```bash
   ssh -o StrictHostKeyChecking=accept-new molnheim-offsite true
   ```

3. Write the settings with a new password and create the repository. With Docker, set `MOLNHEIM_BACKUPS` to the volume, `$(docker volume inspect -f '{{.Mountpoint}}' molnheim_molnheim-backups)`. `MOLNHEIM_HEARTBEAT` is optional: a URL called after each good copy, such as a [healthchecks.io](https://healthchecks.io) check, which tells you when a day passes without one.

   ```bash
   install -m 600 /dev/null /etc/molnheim-offsite.env
   cat > /etc/molnheim-offsite.env <<EOF
   RESTIC_REPOSITORY=sftp:molnheim-offsite:restic
   RESTIC_PASSWORD=$(head -c 30 /dev/urandom | base64)
   MOLNHEIM_BACKUPS=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/srv/molnheim/backups"}}{{.Source}}{{end}}{{end}}' molnheim)
   MOLNHEIM_HEARTBEAT=
   EOF
   (set -a && . /etc/molnheim-offsite.env && restic init)
   ```

   Keep `RESTIC_REPOSITORY`, `RESTIC_PASSWORD` and the server's address in your password manager: without the password nobody can read the copies, you included.

4. Start it and take the first copy:

   ```bash
   systemctl daemon-reload && systemctl enable --now molnheim-offsite.timer &&
   systemctl start molnheim-offsite && journalctl -u molnheim-offsite -n 5
   ```

To get a backup back when the panel's host is lost, give the new host a key as in step 2, then:

```bash
read -rs RESTIC_PASSWORD && export RESTIC_PASSWORD RESTIC_REPOSITORY=sftp:molnheim-offsite:restic
restic snapshots --tag molnheim
restic restore latest --tag molnheim --target /root/offsite-restore
b=$(find /root/offsite-restore -type d -name 'molnheim-backup-*' -printf '%T@ %p\n' | sort -n | tail -n 1 | cut -d' ' -f2-)
```

and follow [Moving to a new machine](upgrading.md#moving-to-a-new-machine) with that `b` (leave out its `b=` line).

## VM backups

Superusers back a VM up from its **Backups** tab into a backup target. The panel does not copy VM backups off site: the target's storage does.

### Backup targets

A target is a `dir` or `netfs` storage pool made on each host that sees it, added on **Backups → Backup targets** (another host's pool is accepted only when it is the same directory). The target must be:

- on storage apart from the VMs' disks: a target on the same storage is lost with it;
- writable by QEMU;
- with NFS on SELinux hosts, allowed: `setsebool -P virt_use_nfs 1`.

An NFS target, on each host:

```bash
virsh -c qemu:///system pool-define-as vmbackups netfs --source-host nfs.example.com --source-path /export/vmbackups --target /var/lib/libvirt/vmbackups
virsh -c qemu:///system pool-build vmbackups && virsh -c qemu:///system pool-start vmbackups && virsh -c qemu:///system pool-autostart vmbackups
```

After the panel's database is lost, add the target again and use **Read backups from target**.

### Taking a backup

- From the **Backups** page of a group, a host or a cluster: **Back up** on a VM's row takes one at once to the target chosen above the list. Tick several VMs for **Back up chosen**, or **Schedule chosen** to start a schedule with them. The row's menu opens the VM's backups with every option.
- A running VM keeps running: its disks are copied from one instant, with its file systems frozen for it when the guest agent answers. A shut-off VM's disks are copied as they are.
- A backup holds the disks, the VM's definition, its UEFI variables, its TPM state and a manifest. A running VM's TPM state is read just before and just after the moment the disks are taken at; when the guest changed it between them, the backup fails and can be taken again. Keep the recovery key of a guest that uses BitLocker outside the VM.
- Not backed up: VMs with a TPM of their own settings (encryption, a state path), host devices, shared host directories, or encrypted or non-file disks. CD-ROMs are left out.

### Restoring

- **As a new VM**, with its network disconnected unless asked, on a host that has the target's pool; the new VM gets the backed-up VM's TPM state.
- **Over its own shut-off VM:** its disks are copied as new volumes it is switched to, and its UEFI variables and TPM state go back to the backup's. The old volumes are kept until deleted.
- **One disk** as a new volume.

### VM owners

Users with the **Can back up instances** permission back up the VMs they may change into targets opened to VM owners on the target's page. They restore those backups over the VM (the disks it ran from are then deleted) or as a new VM on the VM's host, within their quota, and delete the backups they took; those count in their backup quota (GiB, with the user's quota).

### Schedules

**Backups → Schedules** backs VMs up on the weekdays you choose, every day unless you say otherwise: chosen VMs, every VM of a compute or every VM with a chosen tag (not templates), into a target, at a time in the panel's time zone (`TZ`).

- **When:** the job worker starts each VM's backup within 6 hours of the time, as many at once per target as its page allows (Backups at once, 1 by default; a backup by hand beyond that waits its turn in Jobs), and waits for a host in maintenance; a VM not started in that window waits for the next day.
- **Again after a failure:** a backup that failed is tried again 15 minutes later, up to three times in its 6 hours. One that was cancelled is not. The notice of the failure tells when.
- **Speed limit:** a target's page sets how many MiB a second the backups into it copy at most, together. Molnheim divides it among the backups that run and their disks, and looks again every 10 seconds, so a change holds for a backup under way. The disks of a VM that is off are copied by libvirt at full speed.
- **Kept:** the newest backups of each VM up to a number, and optionally the newest backup of each of the last N weeks and of the last N months. Older backups of a schedule are deleted; backups taken by hand are not.
- **Incremental:** with "A full backup every N backups" above 1, a schedule's backups of a running VM with qcow2 disks between two full ones copy only what changed since the previous one. Each is restored like a full one, and a chain of them is deleted once all of it is beyond the number kept. A migration, a restore over the VM or a shut-off VM's backup makes the next one full.
- **Missing:** each target is checked once a day; a backup whose files are gone is marked missing.

- **Second copy:** with a second target, each VM's newest backup is copied there as a full backup of the same moment, and that target keeps copies by its own numbers. A host with a storage pool of both targets does the copying, for example one that also mounts an NFS share at another site. A copy is restored, verified and deleted like any backup, also when the first target is lost.
- **Restore tests:** with "Restore tests a week" above 0, the schedule restores one VM's newest backup a day, up to that number a week, the VM tested longest ago first. The copy has another name and its network unplugged. It must start, and its guest agent must answer within 10 minutes; a VM whose own agent does not answer passes after running for 3 minutes. Then the copy is removed. It needs the VM's memory free on a host of the target. A failed test is alerted. **Test a restore now** on the schedule's page runs one at once.

### Scheduled snapshots

**Backups → Schedules → Snapshot schedules** takes an external snapshot of chosen VMs, or of those with a tag, on chosen days and deletes its own older ones beyond the number kept. A snapshot is no backup: it is on the VM's own storage. A VM with snapshots cannot be migrated, so balancing and maintenance skip it, and media in its drives must be ejected first.

### Verifying

**Single files** (a ready backup's Restore menu, superusers) lists the folders of a backup, and downloads a file, or a folder as `.tar.gz`. A host of the backup's target opens the disks read-only in a small VM of its own, so nothing on the VM or in the backup changes. The host needs `guestfish` (package `guestfs-tools` or `libguestfs-tools`; openSUSE and SLES: `guestfs-tools`), an SSH connection in the panel, and an SSH user that may read the backup files, usually root. Each folder takes some seconds. Encrypted disks cannot be opened. Every download is in the log.

**Verify** (a ready backup's Restore menu, superusers) reads the backup's files whole from the target, with those of the backups it builds on: each must be there at its size and format, an incremental disk on its base's file, and every file with the SHA-256 it had when written or, for a disk, at its first verification (recorded then; a disk changed since is reported). What is wrong marks the backup **Damaged**; the job can be cancelled.
