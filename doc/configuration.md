<!-- Modified for Molnheim. -->
# Configuration

## Environment variables

| Variable | Effect |
| --- | --- |
| `MOLNHEIM_BIND` | Docker Compose host address and port, default `127.0.0.1:8080`. Set `MOLNHEIM_BIND=127.0.0.1:8088` in the shell or project `.env` file for a local panel. |
| `MOLNHEIM_ALLOWED_HOSTS` | extra host names/IPs the panel answers to (comma-separated, `*` for any; a network such as `192.0.2.0/24` is refused at start); other hosts get 400 |
| `MOLNHEIM_CSRF_TRUSTED_ORIGINS` | extra trusted origins, e.g. `https://molnheim.example.com` |
| `MOLNHEIM_HTTPS=1` | HTTPS profile, see [HTTPS and reverse proxy](#https-and-reverse-proxy) |
| `MOLNHEIM_SERIAL_CONSOLE=1` | serial console, see [Serial console](#serial-console) |
| `MOLNHEIM_DEBUG=1` | Django debug mode: error pages show the traceback and settings; for trying things out only, never on a panel others use |
| `MOLNHEIM_DB_HOST` | use PostgreSQL instead of sqlite (new installs); `MOLNHEIM_DB_PORT`/`_NAME`/`_USER`/`_PASSWORD` default to 5432/webvirtcloud/webvirtcloud/empty |
| `MOLNHEIM_EMAIL_HOST`, `MOLNHEIM_EMAIL_PORT`, `MOLNHEIM_EMAIL_HOST_USER`, `MOLNHEIM_EMAIL_HOST_PASSWORD`, `MOLNHEIM_EMAIL_USE_TLS`, `MOLNHEIM_DEFAULT_FROM_EMAIL` | SMTP for e-mail OTP; `MOLNHEIM_EMAIL_USE_TLS` is 1 (STARTTLS, the default) or 0; the sender `MOLNHEIM_DEFAULT_FROM_EMAIL` defaults to `MOLNHEIM_EMAIL_HOST_USER` |
| `MOLNHEIM_TIMEZONE` | time zone of the panel's dates and times and, in Docker, of the container (its daily backup), e.g. `Europe/Istanbul`; default UTC |
| `MOLNHEIM_LOG_FILE` | log file (default `data/molnheim.log`; a relative path is from the panel's directory; rotated at 10 MB × 5) |
| `MOLNHEIM_SECRET_KEY` | Django secret key (default: the `data/secret_key` file) |
| `MOLNHEIM_ADMIN_USERNAME`, `MOLNHEIM_ADMIN_PASSWORD` | the first superuser, read by the first `migrate` only, see [First login](install.md#first-login) |
| `MOLNHEIM_COMPUTES`, `MOLNHEIM_COMPUTES_LOGIN` | SSH computes added by each `migrate` when the panel does not have them yet (by name or address), e.g. `kvm01=192.0.2.11,kvm02=192.0.2.12`; the login defaults to `root`. Existing computes are not changed |
| `MOLNHEIM_LDAP_ENABLED=true`, `MOLNHEIM_LDAP_*` | LDAP / Active Directory sign-in, see [LDAP from the environment](ldap.md#from-the-environment) |
| `MOLNHEIM_HOST_INTERFACES=0` | do not read the interfaces of a host whose libvirt has no interface driver over SSH (see [Host interfaces without the interface driver](configuration.md#host-interfaces-without-the-interface-driver)) |

Legacy switches take `1` or `0`. The corresponding `MOLNHEIM_*` switches also accept `true` and `false`.

### Where to set them

Use [Docker configuration](install.md#configuration) for new installations. Set variables in `.env`. Existing `docker-compose.override.yml` files are supported. `MOLNHEIM_*` aliases take precedence over their legacy names. For example, `MOLNHEIM_HTTPS=true` corresponds to `WEBVIRTCLOUD_HTTPS=1`. Recreate the container after edits.

```bash
docker compose up -d
```

### Workers

The container runs four Gunicorn workers by default. To change the count, set `GUNICORN_CMD_ARGS=--workers 2` in `.env` and recreate the container.

## Local settings

Options that are not environment variables (LDAP, `OTP_ENABLED`, `LOGIN_TRUSTED_PROXIES` or any other setting of `molnheim/settings.py`) go into `data/local_settings.py`. `settings.py` runs it after its own defaults, with their names at hand, so it sets or changes any of them (`ALLOWED_HOSTS += [...]`). Updates replace `settings.py` and leave this file alone. For example:

```python
TIME_ZONE = "Europe/Istanbul"
ALLOWED_HOSTS += ["molnheim.example.com"]
OTP_ENABLED = True
```

- It uses the names of `settings.py`, not of the environment variables: a line `MOLNHEIM_HTTPS = 1` does nothing; `SERIAL_CONSOLE_ENABLED = True` sets what `MOLNHEIM_SERIAL_CONSOLE=1` sets.
- Its values win over the environment's.
- A value `settings.py` derives from another is not derived again: with `EMAIL_HOST_USER` set here, set `DEFAULT_FROM_EMAIL` here too. The log file is set only with `MOLNHEIM_LOG_FILE` in the environment.
- Use mode 600 for local settings that contain passwords.

Docker keeps it in the data volume. Write it next to the compose file, then (the start makes it the panel user's):

```bash
docker compose cp local_settings.py molnheim:/srv/molnheim/data/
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
- **A proxy in front of the bundled nginx:** set nginx's `set_real_ip_from` / `real_ip_header` for that proxy, or all clients share its address.
- **A proxy that replaces the bundled nginx:** it sets `X-Real-IP` itself. On another machine (gunicorn bound beyond 127.0.0.1), it must also be in `LOGIN_TRUSTED_PROXIES` in [`data/local_settings.py`](#local-settings).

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

Set `OTP_ENABLED = True` in [`data/local_settings.py`](#local-settings) to ask for a one-time code at login. It is per user: a user without a confirmed device signs in with the password alone.

The QR code is mailed as a link to a page that shows it, good for one hour: the mail does not hold the code's secret. Email OTP QR code on a user's page (Users) sends it; Lost OTP? on the login page sends it to an enrolled user who gives their address.

## Alerts

On the Settings page (Alerts), **Alert e-mail addresses** get a mail, through the server's SMTP settings (`EMAIL_HOST` and the others, as for OTP), and **Alert webhook** a JSON POST (`subject`, `text`, `time`; Slack and Mattermost take it) when a backup job fails, a scheduled backup is not taken (not for a host in maintenance), the daily target check finds backups missing, a verification finds a backup damaged, a job ends uncertain, or a fault stops or pauses a VM (a disk error, a crash, a kernel panic: the reasons the VM page shows; once a fault, read every minute from each host, so told within two minutes). The job worker sends them within a minute and tries a failed channel again for ten minutes.

## Health check

`/healthz`, without a login, answers 200 while the database answers and the job worker runs, 503 otherwise: point a monitor at it. The Docker image's health check reads it too.

## Serial console

A VM without graphics (no `<graphics>` device, a `<console type='pty'>`) opens a serial console (xterm.js) instead of VNC. It is off by default. To turn it on, set `MOLNHEIM_SERIAL_CONSOLE=true` in `.env` and run `docker compose up -d --wait`.

- The VM page's Settings → Console switches a shut-off VM between VNC and serial (Console type). A new VNC console takes the form's other fields; on a TCP or TLS compute it needs Listen on: All interfaces (SSH and socket computes reach a localhost console).
- The guest must use its serial port: a login prompt needs `systemctl enable --now serial-getty@ttyS0`, boot messages need the kernel parameter `console=ttyS0,115200`. The console shows only what the guest writes after it opens; press Enter for a new prompt.
- socketiod listens on 127.0.0.1:6081; the page reaches it through nginx's `/socket.io/` location on the panel's own address.
- It accepts the console page's signed token, which expires after 120 s, only from a session of the user it was given to, as noVNC does. An open console checks its user's access about every 10 s and closes once it is lost.
- One console per VM, at most 20 at a time; a second one is refused with the reason, except a superuser's, which takes the console over.
- View console logs with `docker compose logs molnheim`.

## Dashboard and favorites

The Instances page summarizes the machines you can access. CPU and memory figures compare running VMs with all VMs that returned readings. They show allocations, not live CPU load or guest memory use. Search and filters change the list. The overview keeps the full totals.

Use the star beside a VM to add it to Favorites. Stars are saved per account in this browser. Select several VMs to see their combined resources in the bulk action bar. Hidden rows are excluded.

On wide screens, use the button beside the Molnheim logo to switch between the sidebar and the top menu. Small screens use the collapsible menu.

## System health

Superusers can open System health to check the worker heartbeat, jobs, recent log entries and free space. Data and backup volumes can share a filesystem. Their available space should never be added together.

Download diagnostics saves a JSON snapshot of software versions, database type, storage capacity, worker status and job counts. The download excludes job details, log messages and account information.

## Air-gapped installations

The [deployment kit](../deploy/offline/README.md) uses plain `KEY=value` lines. Set `MOLNHEIM_ENGINE` to `auto`, `docker` or `podman`. The default chooses Docker Compose when present. The configured local `MOLNHEIM_IMAGE` must already be loaded or included in the bundle. The update script never pulls it.

- `MOLNHEIM_DATA_DIR` defaults to `./data`. The panel keeps SSH keys under `ssh/`, compute certificates under `pki/`, daily backups under `backups/`, internal CA certificates under `ca/` and HTTPS credentials under `tls/`. Explicit mounts still take precedence for SSH, PKI and daily backups.
- `MOLNHEIM_BACKUP_DIR` defaults to `./backups` outside the data directory. `MOLNHEIM_BACKUP_KEEP` defaults to 7 and applies to pre-update archives only.
- `MOLNHEIM_HTTPS_PORT` defaults to 8443. Update `MOLNHEIM_CSRF_TRUSTED_ORIGINS` to match the port. The offline kit publishes only port 443 from the container. Port 80 stays available internally for health checks and the cloud-init datasource.
- `MOLNHEIM_TLS=1` or `WEBVIRTCLOUD_TLS=1` creates a self-signed P-256 certificate. `MOLNHEIM_TLS_DAYS` defaults to 3650 (range 1–3650). On startup the generated certificate renews when names change or the remaining lifetime falls below 30 days or half the configured duration, whichever is shorter. Set `MOLNHEIM_TLS_AUTO_RENEW=false` to disable renewal. Names come from localhost, 127.0.0.1, the configured hostname, allowed hosts and trusted origins. A catch-all host cannot be used as a certificate name. `data/tls/.generated` records the SHA-256 fingerprint and alternate names. Provide `molnheim.crt` and `molnheim.key` together under `data/tls/` for an operator certificate. Restart to reload. `MOLNHEIM_HTTPS` controls Django's secure cookies, redirects and HSTS separately.
- Put one PEM CA per `data/ca/*.crt` file. The system trust store refreshes on startup. `MOLNHEIM_LDAP_CA_FILE` or `WEBVIRTCLOUD_LDAP_CA_FILE` overrides LDAP trust.
- The first generated Ed25519 public key appears in the logs. Use [SSH setup](compute-nodes.md#ssh) to authorize it. System health displays the public key, certificate expiration and fingerprint, local CA file names and most recent daily backup. These details stay out of the diagnostics download.
- `VERSION` supplies the application version. Optional build arguments `MOLNHEIM_REVISION` and `MOLNHEIM_CREATED` supply the source commit and UTC build timestamp for OCI labels. Omitted values default to `unknown`. The public `/healthz` endpoint includes `version` and `commit` even on failure.
