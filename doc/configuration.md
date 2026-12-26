<!-- Modified for Molnheim. -->
# Configuration

What happens when a host fails is in [Availability](availability.md); what the panel watches and tells is in [Monitoring and notifications](monitoring.md).

## Container operations

Run commands with `docker compose exec molnheim molnheim` followed by the command below. For example, run `docker compose exec molnheim molnheim status`. With Podman, use `podman exec -it molnheim molnheim status`.

| Command | Purpose |
| --- | --- |
| `help`, `version` | Show available commands or the image version and revision. |
| `status`, `doctor` | Check running services and panel health, or diagnose configuration and storage. |
| `hosts list` | Show registered hosts without contacting them. |
| `hosts hardware [NAME]` | Show cached sensor and BMC readings for enabled SSH hosts. |
| `hosts test [NAME]` | Test libvirt connections. Returns a failure if no hosts match or a connection fails. |
| `password reset [USERNAME]` | Prompt for a new local password. Defaults to the configured admin username or `admin`. |
| `backup [--keep N]` | Make and verify a panel backup, then retain the newest N copies. |
| `backup list` | Show backup directories, newest first. |
| `backup verify [DIRECTORY]` | Check the newest backup or a specific directory against its manifest. |
| `maintenance` | Run database maintenance now. |

Run `restore ARCHIVE` only in a [one-off container with the panel stopped](backups.md). It restores SQLite panel data. VM disks and external PostgreSQL recovery are separate.

Maintenance runs daily at 04:15 on the container clock, independently of backups. It runs SQLite `PRAGMA optimize` or PostgreSQL `ANALYZE (SKIP_LOCKED)`. Set `MOLNHEIM_MAINTENANCE_ENABLED=false` to disable the schedule. The job does not run a full vacuum.

Set optional limits in `.env`, for example `MOLNHEIM_CPUS=2`, `MOLNHEIM_MEMORY_LIMIT=2g` and `MOLNHEIM_PIDS_LIMIT=512`. By default Molnheim sets no fixed resource budget. Docker Compose and the offline Podman launcher apply limits when recreating the container. Check that the host supports the requested limits.

### Docker secrets

For a fresh installation with `compose.yaml`, put the panel key in a private `secrets/panel_key` file and save this as `compose.override.yaml` beside it. With `docker-compose.yml`, use `docker-compose.override.yml`.

```yaml
services:
  molnheim:
    secrets: [panel_key]
    environment:
      MOLNHEIM_SECRET_KEY_FILE: /run/secrets/panel_key
secrets:
  panel_key:
    file: ./secrets/panel_key
```

Keep the directory private and make the mounted file readable by the container's `www-data` user. Use an absolute container path to a single nonempty UTF-8 line. Never set both the value and its file. The same suffix works for `MOLNHEIM_ADMIN_PASSWORD`, `MOLNHEIM_DB_PASSWORD`, `MOLNHEIM_EMAIL_HOST_PASSWORD` and `MOLNHEIM_LDAP_BIND_PASSWORD`. The admin password is for initial provisioning. Use the reset command for an existing account.

Preserve the original panel key when switching an existing installation. Keep the mounted secret available on every start and protect backups, which include the active panel key. Recreate the container after changing settings with `docker compose up -d --force-recreate --wait`.

## Environment variables

| Variable | Effect |
| --- | --- |
| `MOLNHEIM_BIND` | Docker Compose host address and port, default `127.0.0.1:8080`. Set `MOLNHEIM_BIND=127.0.0.1:8088` in the shell or project `.env` file for a local panel. |
| `MOLNHEIM_ALLOWED_HOSTS` | extra host names/IPs the panel answers to (comma-separated, `*` for any; a network such as `192.0.2.0/24` is refused at start); other hosts get 400 |
| `MOLNHEIM_CSRF_TRUSTED_ORIGINS` | extra trusted origins, e.g. `https://molnheim.example.com` |
| `MOLNHEIM_HTTPS=1` | HTTPS profile, see [HTTPS and reverse proxy](#https-and-reverse-proxy) |
| `MOLNHEIM_SERIAL_CONSOLE` | unset: the switch in **Settings → Console** decides; 1 or 0 goes before it, see [Serial console](#serial-console) |
| `MOLNHEIM_DEBUG=1` | Django debug mode: error pages show the traceback and settings; for trying things out only, never on a panel others use |
| `MOLNHEIM_DB_HOST` | use PostgreSQL instead of sqlite (new installs); `MOLNHEIM_DB_PORT`/`_NAME`/`_USER`/`_PASSWORD` default to 5432/molnheim/molnheim/empty |
| `MOLNHEIM_EMAIL_HOST`, `MOLNHEIM_EMAIL_PORT`, `MOLNHEIM_EMAIL_HOST_USER`, `MOLNHEIM_EMAIL_HOST_PASSWORD`, `MOLNHEIM_EMAIL_SECURITY`, `MOLNHEIM_EMAIL_VERIFY`, `MOLNHEIM_DEFAULT_FROM_EMAIL` | the SMTP relay, see [E-mail](#e-mail) |
| `MOLNHEIM_TIMEZONE` | time zone of the panel's dates and times and, in Docker, of the container (its daily backup), e.g. `Europe/Istanbul`; default UTC |
| `MOLNHEIM_READ_ONLY_HOSTS` | Comma-separated registered host addresses for [read-only access](compute-nodes.md#read-only-hosts). |
| `MOLNHEIM_LOG_SIZE_MB`, `MOLNHEIM_LOG_FILES` | Rotation size in MiB (1–4096, default 10) and retained application log backups (1–100, default 5). Docker uses the same values for its log size and total file count. Podman uses the size limit. |
| `MOLNHEIM_LOG_FILE` | log file (default `runtime-logs/molnheim.log`; a relative path is from the panel's directory; rotated at 10 MB × 5) |
| `MOLNHEIM_SECRET_KEY` | Django secret key (default: the `config/secret_key` file) |
| `MOLNHEIM_PASSWORD_KEY` | key of the stored passwords, see [Stored passwords](#stored-passwords) (default: made from the secret key); `MOLNHEIM_PASSWORD_KEY_FILE` works too |
| `MOLNHEIM_ADMIN_USERNAME`, `MOLNHEIM_ADMIN_PASSWORD` | the first superuser, read by the first `migrate` only, see [First login](install.md#first-login) |
| `MOLNHEIM_COMPUTES`, `MOLNHEIM_COMPUTES_LOGIN` | SSH computes added by each `migrate` when the panel does not have them yet (by name or address), e.g. `kvm01=192.0.2.11,kvm02=192.0.2.12`; the login defaults to `root`. Existing computes are not changed |
| `MOLNHEIM_LDAP_ENABLED=true`, `MOLNHEIM_LDAP_*` | LDAP / Active Directory sign-in, see [LDAP from the environment](ldap.md#from-the-environment) |
| `MOLNHEIM_OIDC_ENABLED=true`, `MOLNHEIM_OIDC_*` | OpenID Connect single sign-on, see [Single sign-on](sso.md) |
| `MOLNHEIM_COMPUTES_KEY`, `MOLNHEIM_COMPUTES_KEYS` | [Shared and per-host SSH key filenames](compute-nodes.md#register-hosts-at-startup) in `config/ssh/` |
| `MOLNHEIM_HOST_INTERFACES=0` | do not read the interfaces of a host whose libvirt has no interface driver over SSH (see [Host interfaces without the interface driver](#host-interfaces-without-the-interface-driver)) |

Boolean `MOLNHEIM_*` settings accept `true`, `false`, `1` and `0`.

### Where to set them

Use [Docker configuration](install.md#configuration) for new installations. Set variables in `.env`. Existing `docker-compose.override.yml` files are supported. Recreate the container after edits.

```bash
docker compose up -d
```

### Workers

The container runs four Gunicorn workers by default. To change the count, set `GUNICORN_CMD_ARGS=--workers 2` in `.env` and recreate the container.

## Account controls

Use **Profile → Sign out other sessions** to end your other browser sessions. The current session and API tokens remain active. Revoke tokens separately in the profile. Administrators can adjust the failure limit, lockout duration and session length in Settings. Use **Logs** to search audit records or show only failures. **Excel** exports the matching rows across pages, up to 100,000 rows.

## Stored passwords

The database holds the passwords of hosts, BMCs, patch servers and notification targets, and the keys of two-factor sign-in, encrypted, with a key made from `MOLNHEIM_PASSWORD_KEY` or, without it, from the secret key. Those stored before are encrypted at the first migration.

A copy of the database alone therefore no longer gives them away. A **panel backup** does: it holds the secret key beside the database, so that it can be restored. To keep them apart, set `MOLNHEIM_PASSWORD_KEY` to a long random text and store it elsewhere. The panel encrypts the passwords again with it within a few minutes. Without that text a restored panel cannot read the passwords; it says so under **Health → Needs attention**, and you type them again. Users with two-factor sign-in then need a recovery code, or an administrator who resets it.

## Local settings

Options that are not environment variables (LDAP, `LOGIN_TRUSTED_PROXIES` or any other setting of `molnheim/settings.py`) go into `config/local_settings.py`. `settings.py` runs it after its own defaults, with their names at hand, so it sets or changes any of them (`ALLOWED_HOSTS += [...]`). Updates replace `settings.py` and leave this file alone. For example:

```python
TIME_ZONE = "Europe/Istanbul"
ALLOWED_HOSTS += ["molnheim.example.com"]
```

- It uses the names of `settings.py`, not of the environment variables: a line `MOLNHEIM_HTTPS = 1` does nothing; `SERIAL_CONSOLE_ENABLED = True` sets what `MOLNHEIM_SERIAL_CONSOLE=1` sets.
- Its values win over the environment's.
- A value `settings.py` derives from another is not derived again: with `EMAIL_HOST_USER` set here, set `DEFAULT_FROM_EMAIL` here too. The log file is set only with `MOLNHEIM_LOG_FILE` in the environment.
- Use mode 600 for local settings that contain passwords.

Docker keeps it in the config volume. Write it next to the compose file, then (the start makes it the panel user's):

```bash
docker compose cp local_settings.py molnheim:/srv/molnheim/config/
docker compose restart molnheim
```

## Host interfaces without the interface driver

Some distributions ship libvirt without its interface driver (`virtinterfaced`; openSUSE Leap 16 for one). The Interfaces pages of such a host read its interfaces from the host itself, over the SSH login of the compute, with read-only commands: `ip -j -d addr` (devices, bonds, VLANs, bridges, addresses), `ovs-vsctl` (Open vSwitch bridges, their ports and VLAN tags) and `nmcli` (start on boot, how addresses are set), the last two when installed. They are shown read-only; change them on the host, for example with `nmcli`. A compute over TCP or TLS lists none. `MOLNHEIM_HOST_INTERFACES=0` turns the reading off.

## Running manage.py

Docker, in the directory you installed from:

```bash
docker compose exec -u www-data molnheim venv/bin/python3 manage.py <command>
```

## HTTPS and reverse proxy

For a panel served over HTTPS:

- set `MOLNHEIM_HTTPS=1`: session and CSRF cookies become HTTPS-only, HTTP is redirected to HTTPS (except `/datasource/`, which VMs fetch over HTTP), and HSTS is sent for one year;
- add the HTTPS origin to `MOLNHEIM_CSRF_TRUSTED_ORIGINS`, e.g. `MOLNHEIM_CSRF_TRUSTED_ORIGINS=https://molnheim.example.com` and `MOLNHEIM_HTTPS=1` in `.env`.

A proxy that ends TLS sends `X-Forwarded-Proto: https`.

Failed logins are counted per client address, so the panel must see the real one, over HTTP too:

- **Only the bundled nginx:** nothing more; it passes the client address in `X-Real-IP`.
- **A proxy in front of the bundled nginx:** name it in `MOLNHEIM_TRUSTED_PROXIES` in `.env` and recreate the container, or all clients share its address. It takes addresses and networks, separated by commas. `gateway` stands for the container's gateway: that is what Docker shows for a proxy on the Docker host itself, such as a NAS's own reverse proxy. The proxy must send `X-Forwarded-For`. Only name proxies that every client goes through: with `gateway`, a client that reaches the published port directly could give itself another address, so publish the port on 127.0.0.1 or an address only the proxy uses. **Administration → System health** shows the address the panel sees for you.
- **A proxy that replaces the bundled nginx:** it sets `X-Real-IP` itself. On another machine (gunicorn bound beyond 127.0.0.1), it must also be in `LOGIN_TRUSTED_PROXIES` in [`config/local_settings.py`](#local-settings).

## Cloud-init datasource

Molnheim serves cloud-init metadata to guest instances: the hostname, and the SSH keys of the VM's users for the image's default user. The panel finds the VM by the reverse DNS name of the address the request comes from: its first label must be the name of exactly one VM, or no keys are sent. The host in the URL must be in `ALLOWED_HOSTS`:

```yaml
datasource:
  OpenStack:
    metadata_urls: [ "http://molnheim.example.com/datasource" ]
```

Without the network: tick **Cloud-init seed** (Advanced) when creating a VM. The VM gets a CD-ROM with its hostname and your SSH keys (a NoCloud seed, `cidata-<uuid>.iso` in the disk's directory pool), which the image's cloud-init reads at first boot; it is deleted with the VM's disks.

### A template for the seed

Distribution cloud images (`GenericCloud`, `genericcloud`) come with cloud-init. A template installed from an ISO needs it once:

1. Start a VM on the template disk and install cloud-init in it: `dnf install -y cloud-init` or `apt install -y cloud-init`.
2. Remove what makes it this machine and shut it down:

   ```sh
   cloud-init clean --logs --seed
   truncate -s 0 /etc/machine-id
   poweroff
   ```

   Empty `/etc/machine-id`, do not delete it: without the file a Debian 12 clone gets no DHCP address (`cloud-init clean --machine-id` deletes it there).
3. Turn on **Settings > Options > Use as a template**, so the VM is not started again.

Create VMs with **Clone from template**, this VM's disk as **Template volume** and **Cloud-init seed** ticked. At first boot a VM takes its name as hostname and gets new SSH host keys and a new machine-id; your keys go to the image's default user (`default_user` in `/etc/cloud/cloud.cfg`, for example `almalinux` or `debian`), and `cloud-init status` says `done`. The seed sets no password and no static address: the network comes up with DHCP. A copy made on the VM's **Clone** tab gets no seed.

## Two-factor login (OTP)

Every user can turn it on under **Profile → Two-factor sign-in**: scan the QR code with Google Authenticator, 1Password, Microsoft Authenticator, Bitwarden or another app that shows six digits, and type its code. The page then shows ten recovery codes. Each signs in once when the app is lost; the profile makes new ones. Turning it off takes a code of the app or a recovery code.

**Settings → Login** has the switches:

- **Two-factor sign-in:** on by default. While it is off, nobody is asked for a code, and those who set one up keep it for when it is on again.
- **Who must set it up:** nobody, administrators or everyone. They set it up at their next page. A role can ask it of its users as well (see [permissions](permissions.md)).
- **Passkeys:** whether users can add one and sign in with it.

`OTP_ENABLED = True` or `False` in [`config/local_settings.py`](#local-settings) goes before the first switch, which then only shows it. `OTP_ENABLED = False` is the way in when nobody can sign in any more. An administrator removes the device of one user on that user's page.

The QR code is mailed as a link to a page that shows it, good for one hour: the mail does not hold the code's secret. Email OTP QR code on a user's page (Users) sends it; Lost OTP? on the login page sends it to an enrolled user who gives their address.

## Single sign-on and passkeys

See [Single sign-on and passkeys](sso.md).

## E-mail

The panel sends mail for notifications, the monthly usage report, VMs whose time is up and e-mail OTP. It needs an SMTP relay, set in one of two places:

- **In `.env`**, for an automatic installation. The panel uses it from the first start.
- **Administration → Settings → E-mail.** The page shows what `.env` says. What you save there goes before it, until you press **Use the server's configuration**. The password is [encrypted](#stored-passwords). **Send a test** tries what the form says before you save.

| Encryption | `MOLNHEIM_EMAIL_SECURITY` | Usual port |
| --- | --- | --- |
| None: mail and password cross the network as they are. For a relay on a network you trust | `none` | 25 |
| STARTTLS: the connection starts plain and is encrypted before the login. Refused when the server does not offer it | `starttls` (default) | 587 |
| TLS from the start | `tls` | 465 |

A relay on the local network without a login:

```dotenv
MOLNHEIM_EMAIL_HOST=192.0.2.25
MOLNHEIM_EMAIL_SECURITY=none
MOLNHEIM_DEFAULT_FROM_EMAIL=molnheim@example.com
```

`MOLNHEIM_EMAIL_PORT` defaults to the usual port. Leave `MOLNHEIM_EMAIL_HOST_USER` and `MOLNHEIM_EMAIL_HOST_PASSWORD` empty for a relay that knows the panel by its address. The sender defaults to the user name. `MOLNHEIM_EMAIL_VERIFY=false` accepts a certificate the panel cannot verify; adding the CA to `config/ca` is better. `MOLNHEIM_EMAIL_USE_TLS=true` or `false`, from earlier versions, still means `starttls` or `none`.

## Health check

`/healthz`, without a login, answers 200 while the database answers and the job worker runs, 503 otherwise: point a monitor at it. The Docker image's health check reads it too.

## Serial console

A VM without graphics (no `<graphics>` device, a `<console type='pty'>`) opens a serial console (xterm.js) instead of VNC. It is off by default. Turn it on in **Settings → Console**. `MOLNHEIM_SERIAL_CONSOLE=true` or `false` in `.env` goes before that switch.

- The VM page's Settings → Console switches a shut-off VM between VNC and serial (Console type). A new VNC console takes the form's other fields.
- The guest must use its serial port: a login prompt needs `systemctl enable --now serial-getty@ttyS0`, boot messages need the kernel parameter `console=ttyS0,115200`. The console shows only what the guest writes after it opens; press Enter for a new prompt.
- socketiod listens on 127.0.0.1:6081; the page reaches it through nginx's `/socket.io/` location on the panel's own address.
- It accepts the console page's signed token, which expires after 120 s, only from a session of the user it was given to, as noVNC does. An open console checks its user's access about every 10 s and closes once it is lost.
- One console per VM, at most 20 at a time; a second one is refused with the reason, except a superuser's, which takes the console over.
- View console logs with `docker compose logs molnheim`.

## Dashboard and favorites

Set these optional values in `.env` and recreate the container to apply them.

| Variable | Default | Purpose |
| --- | --- | --- |
| `MOLNHEIM_STATE_POLL_SECONDS` | 5 | Check VM states every 1–3600 seconds while the list is visible. |
| `MOLNHEIM_FLEET_POLL_SECONDS` | 30 | Refresh totals on the first state check after this interval (1–3600 seconds). |
| `MOLNHEIM_DAILY_BACKUP_KEEP` | 7 | Keep 1–3650 daily panel backups. |

Totals refresh in place. A changed VM list waits for active dialogs and jobs before reloading. The VM performance graphs have their own refresh schedule.

The Instances page summarizes the machines you can access. CPU and memory figures compare running VMs with all VMs that returned readings. They show allocations, not live CPU load or guest memory use. Search and filters change the list. The overview keeps the full totals.

**Views** in the VM list saves its search, filters, columns and sorting under a name, with your account.

Use the star beside a VM to add it to Favorites. Stars are saved per account in this browser. Select several VMs to see their combined resources in the bulk action bar. Hidden rows are excluded.

On wide screens, use the button beside the Molnheim logo to switch between the sidebar and the top menu. Small screens use the collapsible menu.

### VM administration

Administrators can open **Manage** on a VM to save notes, compare the next boot configuration against a baseline and review the snapshot tree. Set a count to keep the newest internal snapshots. Older internal leaves are marked for manual review. Current, parent and external snapshots stay protected from the review list. Delete only after checking the snapshot in the Snapshots tab.

Choose **Use as a template** on a powered-off VM to open its template switch in **Settings → Options**. Turning it on disables autostart and prevents starting that VM. Clone it first if you need to keep the original available. Select a template on the dashboard or after choosing a host in **New VM**. Review its inherited configuration and disk names before cloning. Host devices stay with the original VM. **What a VM made from it gets**, beside that switch, keeps the VM group, tags, backup schedule, redundancy, start number and service checks for its clones. A service check is an address with `{name}` for the name of the new VM, such as `https://{name}.example.com/` or `{name}.example.com:22`. For an administrator the clone form is filled in with them, and you can change them there. A user who is no administrator gets all but the VM group and the redundancy without being asked.

For a new configuration, enter the name and size, then the disk, network and installation media, then options such as firmware and host devices. **Another machine type, a template or XML** is a link above the form. Additional new disks share the primary disk’s pool. Review the settings before submitting. Small, Medium and Large are offered as sizes until the cluster has flavors of its own, which administrators keep on the cluster's page under **More → Templates**.

The VM header contains the power controls. **Power** groups forced actions, which require confirmation. **Access** opens a console inline or in a separate window. **Migrate** opens the destination and storage choices directly. The disk and network tabs include filters for hosts with multiple devices.

Scheduled start, graceful shutdown and guest reboot use the job queue. Choose a time to come and optionally repeat every day: the time stays the same when the clocks change, in the time zone of `MOLNHEIM_TIMEZONE`. The worker skips runs more than ten minutes late and records them in the event timeline. Only a start is made up for, within twelve hours, unless the VM was to be shut down meanwhile. These jobs, and those of backup and snapshot schedules and of automatic balancing, are the panel's own, shown as by Molnheim: they go on when the administrator who made the schedule is disabled or deleted, as long as the panel has an active one. Remove the schedules of someone you no longer trust. A reboot job requests a reboot from libvirt. Verify guest uptime to confirm completion. Bulk power and snapshot jobs show the most recent batch's progress in the same session.

**Delete** puts a VM in the wastebasket for the days set in **Settings → Virtual machines** (7; 0 deletes at once). Its disks, settings, UEFI variables and TPM stay on the host and take their space until then. **Wastebasket** below the VM list puts it back or deletes it for good. Only who deleted a VM and administrators see it there. A VM with a TPM needs libvirt 8.9 on the host for this.

**Needed until** in a VM's **Settings → Options** gives it a last day. Its owners and the targets that send the event are told a week and a day before. From that day on the panel shuts it down each time it finds it running. It deletes nothing.

After a disk was enlarged, **Then enlarge in the guest** also enlarges the partition, the LVM volume and the file system on it, through the guest agent. It works in Linux guests with ext4, XFS or Btrfs, while they run. It leaves a partition alone that has another one behind it. The agent must be allowed to run programs, which some Red Hat systems turn off.

**Later** beside a finding hides it for some days, with a note, and shows it again when they are over. **Hidden for now** at the end of the page lists them.

Below the VM list, **List as CSV** exports the VMs with their size, use, last backup and owners. **Excel, with addresses** also asks the guests for their addresses and can take a minute.

The cloud-init editor accepts a YAML mapping beginning with `#cloud-config`. It checks syntax, without validating individual cloud-init modules. Download saved user-data or a NoCloud ISO with the VM name and UUID. Upload the ISO to storage and attach it as CD-ROM media for first boot. Saving does not apply the configuration to an existing guest or publish it to the unauthenticated metadata service. Notes and cloud-init are stored in the panel database and backups. Keep secrets out of both.

## System health

Superusers can open System health to check the worker heartbeat, jobs, recent log entries and free space. Data and backup volumes can share a filesystem. Their available space should never be added together.

Download diagnostics saves a JSON snapshot of software versions, database type, storage capacity, worker status and job counts. The download excludes job details, log messages and account information.

## Air-gapped installations

The [deployment kit](../deploy/offline/README.md) uses plain `KEY=value` lines. Set `MOLNHEIM_ENGINE` to `auto`, `docker` or `podman`. The default chooses Docker Compose when present. The configured local `MOLNHEIM_IMAGE` must already be loaded or included in the bundle. The update script never pulls it.

- `MOLNHEIM_DATA_DIR` defaults to `./data` for SQLite. `MOLNHEIM_CONFIG_DIR` defaults to `./config` for settings, identity, SSH, PKI, CA and TLS. `MOLNHEIM_LOGS_DIR` defaults to `./logs`.
- Daily backups go under `panel/` inside the backup directory.
- `MOLNHEIM_BACKUP_DIR` defaults to `./backups` outside the data directory. `MOLNHEIM_BACKUP_KEEP` defaults to 7 and applies to pre-update archives only.
- `MOLNHEIM_HTTPS_PORT` defaults to 8443. Update `MOLNHEIM_CSRF_TRUSTED_ORIGINS` to match the port. The offline kit publishes only port 443 from the container. Port 80 stays available internally for health checks and the cloud-init datasource.
- `MOLNHEIM_TLS=1` creates a self-signed P-256 certificate. `MOLNHEIM_TLS_DAYS` defaults to 3650 (range 1–3650). On startup the generated certificate renews when names change or the remaining lifetime falls below 30 days or half the configured duration, whichever is shorter. Set `MOLNHEIM_TLS_AUTO_RENEW=false` to disable renewal. Names come from localhost, 127.0.0.1, the configured hostname, allowed hosts and trusted origins. A catch-all host cannot be used as a certificate name. `config/tls/.generated` records the SHA-256 fingerprint and alternate names. Provide `molnheim.crt` and `molnheim.key` together under `config/tls/` for an operator certificate. Restart to reload. `MOLNHEIM_HTTPS` controls Django's secure cookies, redirects and HSTS separately.
- Put one PEM CA per `config/ca/*.crt` file. The system trust store refreshes on startup. `MOLNHEIM_LDAP_CA_FILE` overrides LDAP trust.
- The first generated Ed25519 public key appears in the logs. Use [SSH setup](compute-nodes.md#2-let-the-panel-connect) to authorize it. System health displays the public key, certificate expiration and fingerprint, local CA file names and most recent daily backup. These details stay out of the diagnostics download.
- `VERSION` supplies the application version. Optional build arguments `MOLNHEIM_REVISION` and `MOLNHEIM_CREATED` supply the source commit and UTC build timestamp for OCI labels. Omitted values default to `unknown`. The public `/healthz` endpoint includes `version` and `commit` even on failure.
