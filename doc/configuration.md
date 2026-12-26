<!-- Modified for Molnheim. -->
# Configuration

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
| `MOLNHEIM_HOST_INTERFACES=0` | do not read the interfaces of a host whose libvirt has no interface driver over SSH (see [Host interfaces without the interface driver](configuration.md#host-interfaces-without-the-interface-driver)) |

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

The database holds the passwords of hosts, BMCs, patch servers and notification targets encrypted, with a key made from `MOLNHEIM_PASSWORD_KEY` or, without it, from the secret key. Those stored before are encrypted at the first migration.

A copy of the database alone therefore no longer gives them away. A **panel backup** does: it holds the secret key beside the database, so that it can be restored. To keep them apart, set `MOLNHEIM_PASSWORD_KEY` to a long random text and store it elsewhere. The panel encrypts the passwords again with it within a few minutes. Without that text a restored panel cannot read the passwords; it says so under **Health → Needs attention**, and you type them again.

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

## Notifications

**Administration → Notifications** holds the targets Molnheim tells what happens. Add as many as you need, also several of a kind. Each has its own events, its own hosts and VMs, and its own way of sending. The job worker sends within a minute and tries a failed target again, ten times. A target that fails does not hold up the others.

| Target | How |
| --- | --- |
| Rocket.Chat | A bot user over the REST API (user ID and personal access token), to several channels or users, or an incoming webhook |
| Webhook | JSON with every field, a Slack or Mattermost message, or JSON of your own; more headers; the body signed with HMAC-SHA256 in `X-Molnheim-Signature` |
| E-mail | Through the SMTP relay, see [E-mail](#e-mail) |
| Syslog | RFC 5424 or RFC 3164, over UDP, TCP or TLS |
| SNMP traps | v2c, or v3 with SHA, SHA-256 or SHA-512 and AES-128; the target's page has the MIB and the engine ID for the receiver |

For each target choose:

- **Events**: VMs (crashed, restarted after a crash, started, stopped, restarted, created, deleted, migrated, changed, short of CPU or memory), hosts and clusters (unreachable, short of CPU, memory or storage, hardware faults, changes), backups and snapshots, and the panel (failed and uncertain jobs, certificates, users and settings, sign-ins). **The usual** and **Problems only** choose a set.
- **Which VMs and hosts**: only the hosts of some clusters, or only VMs with a tag.
- **How**: whether the end of a problem is told too, and for how long the same event of the same VM or host is not sent again.

- **Quiet hours**: between two times of the panel's time zone only what is critical is sent. The rest waits until they end, and then comes as one message in Rocket.Chat, Slack, Mattermost and by e-mail; other targets get each. The end of a problem waits too.

**Save and send a test** tries a target. UDP gives no answer, so look at the receiver for a syslog or SNMP test. Tokens, passwords and webhook addresses are not shown again after they are saved.

**Weekly summary** is an event as the others, chosen for no target at first. On Monday from 07:00, in the panel's time zone, it tells of the past week: backups taken and failed, VMs without a current backup, storage pools that fill, what grew the most, missing security patches, host alarms, and how much needs attention.

The alert addresses and webhook of earlier versions became targets with the update.

For a Rocket.Chat bot: make a user with the role `bot`, add it to the channels, and make a token on its **My Account → Personal Access Tokens** page with **Ignore Two Factor Authentication**.

### In the browser and on the phone

Under **Profile → Notifications in the browser**, **Turn on here** signs up the browser one is using. It shows what happens also while no page of the panel is open. Administrators hear of all events the target **Browsers and phones** sends, others only of their own VMs. That target is made with the first administrator's sign-up; its events and quiet hours are set like those of the others. **Settings → General** turns all of it off.

It needs the panel on HTTPS with a certificate the browser trusts, and a way out to the push service of the browser's maker (Google, Mozilla, Apple or Microsoft). What is sent is encrypted for that browser. On an iPhone or iPad, add the panel to the home screen first and turn it on from there.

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

### Host monitoring

The dashboard opens after sign-in. Use **Widgets** to choose sections and drag them into order, and star VMs on **Instances** to pin them. The browser remembers those choices per user. While the dashboard is visible it refreshes cached information every minute. It does not open a new libvirt connection on each page visit.

The dashboard goes from the organizations to the sites, the clusters and their hosts. Each part has its CPU and memory of the last 24 hours, and its storage of the last 30 days: pools are measured once a day. The heatmap shows each VM's CPU or memory, averaged over the last hour. The first level has the 25, 50 or 100 busiest VMs, the levels below all of theirs.

A VM's memory in use is what its guest reports through the virtio balloon driver. The worker has QEMU ask each running guest every ten seconds, for that run of the VM alone; its saved settings do not change. For a guest that reports nothing, the memory held on the host is shown, which is often close to all of it. Hosts in read-only mode are left alone.

Administrators can select a host and view 24 hours or seven days of samples. The worker samples each host about every five minutes. CPU is a short utilization sample. Memory uses host statistics. Disk I/O is what the host's virtual machines read and write together, in MB/s: the average since the sample before. Space in the fullest active storage pool is on the Health page, where hosts that share a pool show the same value. A gap means no reading. Hosts without a reading in the last 15 minutes appear stale. Connection changes and system events appear alongside jobs and audit records. Samples expire after seven days and monitoring events after 30 days.

Choose who is told, and of what, under **Administration → Notifications** (see [Notifications](#notifications)). The worker checks local PEM certificates in `config/tls`, `config/ca` and `config/pki`. Certificate reminders repeat at most daily per warning. Use external monitoring for a stopped worker or database outage.

What is wrong now is on **Health → Needs attention**: host outages, CPU, memory, storage and hardware alarms, failed jobs, backups and more. The badge on **Health** in the menu counts the host alarms nobody has acknowledged, hosts without recent readings and jobs that ended uncertain. Acknowledging an alarm leaves monitoring active and moves it to **Acknowledged host alarms** at the end of the page, where recent recoveries are too. A subsequent healthy reading clears it and queues a recovery notice. Missing readings leave the alarm open. Use **Resolve** to close one that no reading will clear, such as the alarm of a replaced disk or of a host whose hardware monitoring was turned off. If the condition is still there, the next reading opens a new alarm. The page flags hosts without samples for 15 minutes. Resolved incidents and notification records expire after 30 days.

**Administration → Notifications → Sent** shows what was sent, and to which target. After ten attempts, **Retry** queues the notice for the targets that did not get it. With no targets, host alarms are still recorded locally.

The CPU, memory and storage limits are on **Settings → Monitoring**. Their environment variables below give the first values only.

| Variable | Default | Meaning |
| --- | --- | --- |
| `MOLNHEIM_CPU_THRESHOLD` | 90 | Host CPU usage (%) |
| `MOLNHEIM_MEMORY_THRESHOLD` | 90 | Host memory usage (%) |
| `MOLNHEIM_STORAGE_THRESHOLD` | 85 | Active storage pool usage (%) |
| `MOLNHEIM_CERT_WARNING_DAYS` | 30 | Days before certificate expiration |
| `MOLNHEIM_TEMPERATURE_THRESHOLD` | 85 | Upper bound in °C for each temperature sensor |

**Diagnostics** downloads a ZIP containing the build, database type, worker status, thresholds, job counts, certificate warning count and anonymous host resource readings. It excludes names, addresses, identifiers, raw logs, hardware inventory, credentials, notes, cloud-init and VM XML.

#### When the panel itself is down

A panel that is down cannot tell you, and starts no VM of a lost host. Write an address under **Administration → Settings → Monitoring → Tell when the panel itself is down**, and the worker calls it about every five minutes. Give it one of a service such as [healthchecks.io](https://healthchecks.io), or of a monitor of your own on another machine, that alarms when the calls stop.

### VM history and resource forecast

The worker keeps each running VM's CPU, memory, disk and network use: every five minutes for a week, per hour for 60 days and per day for a year. Choose the time on the VM's **Performance** page, or select VMs in the list and choose **Compare**.

**Health → Resource forecast** draws a straight line through the mean of each day and tells where it leads in 30, 90 and 180 days, for processors, memory, storage and network. **Physical** is about the hosts: start with everything and go down to an organization, a site, a cluster, a host and a storage pool. **Logical** is about the VMs: down to a VM group and a VM, whose pages show what it was given, its mean, its busiest hour and its highest reading. It needs seven days of readings first, and it does not know of what you plan.

- Hosts count by their size. A cluster whose redundancy groups always keep room also shows how full the others would be without its largest host.
- Each storage pool has a page of its own. Where there are eight or fewer, their graphs are on the Storage page too.
- A volume that several hosts or several pools share counts once.
- Network shows what the VMs move, and for hosts with [hardware monitoring](#hardware-monitoring-over-ssh) the use of each physical port.
- **Use of each cluster as CSV** gives what the VMs of each cluster were given and used in the chosen days.

### Usage of the organizations

**Health → Usage** shows what the VMs of each organization were given in a month: vCPUs, memory, storage and backups, on the mean of its days, and the hours in which each VM ran. The worker counts several times a day and keeps the days for three years, also those of a VM that is deleted or moves to another organization. An organization is that of the VM's host. The first time, the last 30 days are filled in with what the VMs have now.

Under **Prices** you write what a month of each costs. Every day costs its part of the month. Changed prices apply to the months before too. Processors and memory can count only in the hours in which the VM ran. **CSV** has a row for each VM.

Under **By e-mail** you write who gets last month's report: the organizations in the text and every VM in a CSV file. It goes out on the first of the month, as soon as the last day is counted. If the [mail server](#e-mail) does not take it, the page tells why and the panel tries again. **Send … now** sends the month you look at. Programs read the same from [`/api/v1/usage/`](api.md#client-resources).

### Service checks

A VM may run while its service does not answer. On a VM's overview, **Service checks** makes the panel try the service itself:

| Check | Good when |
| --- | --- |
| Web page | The answer is 200 to 399 and has the text you ask for. Redirects are not followed. For https the certificate is checked too |
| Port | A TCP connection opens |
| Certificate | A TLS connection opens, the certificate is trusted and does not end soon |

The panel's worker makes the connection, so the address must be reachable from the panel. A check is tried every five minutes and told after two failures in a row; both can be changed. When a VM is shut off, or its host switched off, its checks rest and nothing is told. What fails is in **Health → Needs attention**, and goes out as the event **Service does not answer** or **Certificate in a VM ends soon**. **Health → Services** lists all checks with the share of tries answered in 30 days and a strip of these days: green when every try was answered, yellow when some were, red when none was. Point at a day for its numbers. The same is in [Prometheus](#prometheus) and at `services/` in the [API](api.md). Only administrators add and change checks, as they make the panel open an address. Whoever sees the VM's details sees how its checks are.

### The week ahead

**Jobs → The week ahead** shows the backups, restore tests, snapshots, planned patches, power actions and end days of the next seven days. It marks those that meet on one VM or one backup target.

### Network map

**Map** on a cluster's Networking page draws which ports of the hosts carry which networks and VLANs, and which VMs are on them. Point at one to see its paths.

### Prometheus

`/metrics` gives the hosts, VMs, service checks, storage pools, backups, alarms and jobs in Prometheus' text format, from what the worker has read: a scrape asks no host. Make an API token on the profile of a user with **See host health**; only the VMs that user sees are listed.

```yaml
scrape_configs:
  - job_name: molnheim
    scrape_interval: 1m
    scheme: https
    authorization:
      type: Bearer
      credentials: mol_...
    static_configs:
      - targets: ["panel.example.com"]
```

The names begin with `molnheim_`: for example `molnheim_host_up`, `molnheim_vm_cpu_percent`, `molnheim_pool_used_bytes`, `molnheim_vm_backup_last_timestamp_seconds` and `molnheim_worker_last_seen_timestamp_seconds`. The worker reads about every five minutes, so a value can be that old.

### Cluster availability and balancing

A VM is **redundant** when it is in a **redundancy group**: the panel starts it again when it crashes, and on another host of the group when its host is lost. A VM in no group waits until its host is back. You make the groups on **Infrastructure → Cluster → Availability**, which also holds the rules and what happened when a host was lost. [Readiness](#readiness) checks beforehand whether all of it would work. The cluster's overview says how many of its VMs are redundant and links there. **Balance** keeps automatic balancing and the recommended moves.

Redundant does not mean that the VM runs on without a gap. When its host crashes it stops, and starts again, as after a power cut. After a crash of the VM that takes a minute or two, after the loss of a host the time you set and some minutes more. What the guest had only in memory is gone. How the panel makes sure that no VM runs twice is under [If a host fails](#if-a-host-fails). For planned work nothing stops: VMs move live.

#### Redundancy groups

**New redundancy group** opens at the side of the page, as **Edit** on a group does. It asks four things.

**1. Which hosts take over.** Drag the hosts into the group. Or select a host and then the square, as on a phone, or move it with the arrow keys.

| Kind | Where VMs run | When a host is lost |
| --- | --- | --- |
| **A and B** | On both sides. New VMs are offered the side with the most memory left first, and balancing goes across | Its VMs start on the other side |
| **A, with B standing by** | On A. New VMs are offered its hosts first, and balancing keeps to it | The VMs start on B, and move home when A is back |
| **Any host** | On all of them, there are no sides | Its VMs start on any other host of the group |

An example with four hosts: `kvm1` and `kvm2` are A, `kvm3` and `kvm4` are B. Both hosts of A may then be lost at once, and their VMs start on `kvm3` and `kvm4`. With three hosts, or when it does not matter which one takes over, choose **Any host**.

**2. Which VMs.** **Only those I add** (default), or **All on these hosts**, also those made or moved there later. When you make, clone or import a VM on a host of a group, its form asks for the **Redundancy group**: the one of the host, or **None**. A VM can be added or taken out in its own settings too, under **Redundancy**, or several at once in the VM list. In a group with all VMs, **None: left out of the group** leaves one out. A **rule by tag** on the Availability page does the same for all VMs with a tag, such as `production`, and can also say that the panel does not move them. A VM's own setting goes before a rule, and a rule before the group.

**3. Room for the VMs.**

* **As far as there is room**: the hosts may be filled, and may differ. When one is lost, its redundant VMs start in the [start order](#power-cuts-and-start-order), and those that do not fit wait.
* **Always keep room** (default): the redundant VMs of any one host, and of a whole side, always fit on the others, also those that are off. What would take that room is refused, whether the VM is in the group or not: making, importing or cloning a VM, starting it, giving it more memory, and migrating one into the group.

An example: two hosts of 64 GiB, and two VMs of 20 GiB in their group. Then 40 GiB on each host are for these two, wherever they run, and about 23 GiB are left on each for VMs outside the group (1 GiB is the host's own). A new VM of 30 GiB is refused on both, in the group or not. One of 20 GiB outside the group can be made: it needs room on its own host only.

While you choose the size of a new VM, or of a clone or an import, the form says how much this host still takes, in the group and outside it, and which other hosts have room when it is too much. On the Availability page and on the host's own page, the striped part of a host's memory is free but kept for the group. The group also says for about how many more VMs of its usual size there is room, and lists its VMs.

Only memory is counted, the most each VM may take, not CPU load. A VM of the group has its room whether it runs or not. One outside the group takes room on its own host while it runs, and none elsewhere. So it is checked when it is made and again when it starts. A backup can always be restored, and only starting the restored VM is checked. A start that was allowed keeps its room for two minutes, so two that come at the same time cannot both take the last of it. A group cannot be saved with this choice as long as there is no room for it. While a host of the group is away or in maintenance, its room is in use and nothing is refused. A VM started outside the panel is not stopped: **Health** tells when the room is gone.

To keep room, every host needs an equal: another of the group with as many CPUs and the same memory, which can take all that it carried. Two hosts of 2 TiB and two of 4 TiB will do; two of 2 TiB and one of 4 TiB will not. A difference of up to 2% of the memory counts as equal, as the firmware keeps a part. **Health → Needs attention** tells when an equal is gone.

**4. When something fails.**

A VM that **crashes** while its host runs on, which libvirt reports as crashed, starts again:

* **On its host first, then on another** (default): on another when it crashes again within an hour.
* **On its host only**.
* **On another host at once**.

A VM can have its own answer in its settings, under **After a crash**. One that cannot move, as with snapshots, a saved state or a host device, starts on its own host. One with a TPM moves too, and its TPM with it. After three times within an hour the panel leaves it off and tells you. A VM that is shut down, from inside or outside, or forced off is not started again. **Start VMs that are not redundant again too, on their own host** does the same for the others, but never on another host. A VM that is not redundant but has an answer of its own under **After a crash**, or one of a rule by tag, is started again on its host.

A VM that is **frozen**, such as one that shows a blue screen, has not crashed for libvirt. The panel counts a redundant VM as frozen when its guest agent, which answered before, no longer does, and the VM has used neither its disks nor sent anything on the network for five minutes. **Only tell** (default) sends an event. **Force it off and start it again** does so on its host, at most once an hour, after the agent was asked once more. A VM without a guest agent, or one that hangs but still sends or writes, is not found this way.

**A host is lost after** 15 minutes at first, and **Move the VMs back by itself** brings them home: see [If a host fails](#if-a-host-fails).

**A DR site.** A group with sides can have a third one, **C**, for disaster recovery. It only takes redundant VMs that were lost, or crashed, and that neither A nor B can start:

* No VM is balanced to it, moved there when a host is emptied for maintenance or patches, or offered it when it is new. If A and B have no room for planned work, the VM stays where it is and the panel says so. A VM that runs on C is balanced back to A or B. You can still migrate one there by hand.
* **It needs the same shared storage.** The panel copies no disks to it. If the storage is lost with A and B, C has nothing to start: for that you need storage that replicates itself, or [copies of your backups](backups.md).
* When A and B are **both** lost, the panel tells you, and you start the VMs from the page of each lost host. **Start the VMs on the DR site by itself when A and B are both lost** leaves that to the panel. It then still makes sure through their BMCs that the hosts are off, and switches off those that are on. Turn it on only if a cut network between the sites cannot look like a loss of both, or if that is what you want then too.
* Whether C has room for A and B together is shown, but nothing is refused for it.

**Good to know**

* Each side shows its hosts, how full they are, and whether the others have room for its redundant VMs. This is worked out again while you drag and choose.
* **If only one host is lost, try the other hosts of its own side first**: the VMs cross to another side only when their own has no room.
* A cluster can have several groups. A host is on one side of one group.
* Standing by is no lock: you can still start or move a VM to B by hand. The page then says how many VMs are there, and **Balance** offers to move them home.
* **A VM belongs to the group it was added to**, or was in with all others on its hosts, also when it is moved. Balancing and maintenance keep a redundant VM on the hosts of its group. If you migrate one to another host by hand, the form warns you: it is not redundant there. Its badge then says **Outside its redundancy group**, **Health** lists it, and **Balance** offers to bring it back. When its group is deleted, or its host is taken out of the group, the VM is in none.
* **The panel does not move it**, in a VM's settings, keeps the VM where it is, for balancing and maintenance. That has nothing to do with redundancy: if it is redundant and its host is lost, it still starts on another.
* A host without a working BMC is marked while you place the hosts: if it is lost, you start its VMs elsewhere yourself.
* A host that leaves the cluster leaves its group. A group that has no hosts left to take over is removed.
* The wizard for a new cluster can make one group with all VMs on its hosts.
* Clusters from before had a policy instead. High availability became a group **Any host** with all VMs that always keeps room. Capacity scaling became one, as far as there is room, where VMs had remote restart turned on, with those VMs in it.

A badge by the VM's name shows administrators where it stands: **Redundant**, **Redundant, not ready** with what is missing when you point at it, **Outside its redundancy group**, or **Stays on its host**. It opens the setting. The VM list can show the same in a column, under **Display**, and filter by it.

**Its disks elsewhere.** Every 15 minutes, and soon after a change here, the panel looks on each host that a VM may start again on for the VM's disks and networks. Each disk must be there, on storage that hosts share, and be the same file: the panel compares the file's number (inode), so an old copy at the same path is not taken for the disk. File systems without lasting numbers, such as CIFS, are compared by path alone. The VM's settings list the answers. When no host has everything, the VM's badge says **Redundant, not ready**, **Health → Needs attention** lists it with the reason, and the event **VM could not start on another host** is sent. The panel looks again right before it starts the VMs of a lost host, and uses only hosts that have everything.

**Which host a VM starts again on** is the one under **It starts again on** in the VM's settings, if you chose one. The VM then starts on no other, and waits when that host cannot take it. While the VM runs on that host itself, or without such a choice, it is a host that its redundancy group allows.

#### Placement rules

**Placement rules** on the Availability page say where VMs run:

| Rule | Such as | When it cannot be kept |
| --- | --- | --- |
| **On different hosts** | Two domain controllers | Rather two on one host than one off |
| **On different sides** | The nodes of a database cluster | The same |
| **Together on one host** | An application and its database. They also start on the same host after a failure | Rather apart than off |
| **Preferably on some hosts or sides** | A VM near its data | It runs on another host rather than not at all |
| **Only on some hosts or sides** | Software licensed for certain hosts | Refused on any other: the VM neither starts nor moves there. If it has no other host, it waits for its own |
| **Never on some hosts or sides** | A test VM kept off two large hosts | Refused there |

Use **Preferably** where you can: **Only** and **Never** can leave a VM off when hosts are lost. Balancing moves VMs to where the rules want them. Maintenance and the start after a failure follow them, and a new VM can join a rule when its host is chosen. **Health → Needs attention** lists what is not where it should be. A rule moves no VM by itself.

**Automatic balancing** is on the cluster's Balance page, and off at first. The worker checks every five minutes and submits its moves as jobs under the administrator who turned it on.

* Automatic balancing requires two readings in 15 minutes with source memory at least 85%, destination memory at most 65% and destination CPU below 80%. It queues at most one live move per cluster every 30 minutes. The destination must retain at least 10% memory after accommodating the guest’s maximum RAM. Only moves that improve allocation balance qualify.
* It skips templates and protected guests. An unavailable, read-only or maintenance host pauses the cluster check. Automatic moves also exclude snapshots, host devices, TPM, NVRAM, direct interfaces and disks without confirmed shared file storage.
* The memory reserve estimate subtracts the largest host from aggregate spare capacity. It does not guarantee that each VM fits or that network and storage paths work.

#### Protection

**Backups → Protection** on a cluster's page shows for each VM, side by side, its last backup, its schedules, whether it is redundant and its number in the start order. Choose above the table to see only the VMs that lack one of them. **Look at these** are those whose backup is missing, overdue or without a schedule, or that would not start on another host now; the rest is a choice, not a fault. **Backups → Protection** in the main menu shows the same for an organization, a VM group or for all.

Tick VMs to add them to a backup schedule or a snapshot schedule, or to give them a number in the start order. A schedule that is for a VM group, a tag or a host is not offered: it chooses its VMs by itself. A VM has the same under **Protection** in its menu, with a link to each schedule it is in, or to a new one with the VM chosen. **Details** of a VM tell why its backup is overdue or why it is not redundant, and lead to where it is set right.

#### Resource pool

**Availability → Resource pool** on a cluster's page is one account of what its hosts have, and of all that takes from it:

- **VMs that are on**, each with the most memory and vCPUs it may take.
- **VMs that are off.** They are always shown, and counted when you choose so.
- **Kept for redundancy:** what the VMs of a redundancy group that always keeps room would need on the other hosts, whichever host or side is lost.
- **Left to the hosts:** memory for the host itself, 1 GiB unless you say more. Give a host with many VMs 4 GiB or more.

Click a number to see which VMs it is made of. Below it stands when the pool is full if it goes on as it did lately, once it was watched for a week.

What is left is free. Hosts that stand by or are in maintenance are listed, but not in the sum. **Edit** sets what happens when there is not enough:

| | What it does |
|---|---|
| **Only tell** (default) | Nothing is refused. The page and Health tell. |
| **Refuse, counting the VMs that are on** | A VM is not made, started, moved or given more where it does not fit beside those that run. |
| **Refuse, counting all VMs** | Those that are off count too. All VMs can then be on at once, and a redundancy group keeps its room beside them. Choose this to be sure that nothing is given away twice. |

A processor may have 4 vCPUs unless you choose another number; 0 sets no limit. The same account is asked everywhere: new VM, clone, import, restore, the wastebasket, start, migration, more memory or vCPUs, and a changed XML. VMs that start again after a failure are not refused by it: they have the room of their group. Balancing and maintenance plan by the same account. While a host is in maintenance, only VMs that are on count where its VMs go, so that VMs that are off do not hold it up.

**VM groups.** Under **Share** a VM group gets a limit of memory, vCPUs or both, for its VMs on or off and those of the groups inside it. It is refused more in every mode: a new VM, a clone, a restored one from the wastebasket, more memory or vCPUs, and a VM that is moved into the group. A share is a limit, not a reservation: nothing is kept free for the group. Health tells when a group has 90% of its share, and a user who makes VMs in it sees what is left.

A VM that is being made counts from the moment its job is asked for, with its new disks. Of two that would both fit alone, the second is refused.

**What if** tries more VMs, more hosts or one host less, and tells how many VMs fit, where, and whether every host could still be lost. Nothing is changed.

A redundancy group that **always keeps room** refuses more in every mode: also a rule, a tag or a VM group that would make more VMs redundant than it has room for.

**Storage.** Disks grow as they are written to. The page shows what the disks of each storage pool may grow to, read every half hour. With a number under **Disks may grow to**, a new or larger disk is refused once all disks of the pool could grow to more than that percentage of it. 150 is usual; 0 never refuses. What is done past the panel, as with `virsh`, cannot be refused, but it is counted.

#### Recovery plan

**Availability → Recovery plan** of a cluster is written for the day the panel may be down too: the hosts with their addresses and BMCs, which hosts take over, the VMs in start order with their newest backup, where the backups are, and the steps when everything was off, a host is lost or a VM's disks are. **Print** it, or **Download** it as one file, and keep it where you reach it without these hosts. It has logins but no passwords. It is as of the day it was made: print it anew when hosts, VMs or backups have changed. **E-mail** sends it by itself each month, and about an hour after the last change of hosts, redundancy groups, start order or backup targets. Choose a mailbox that is not on these hosts.

#### Readiness

**Availability → Readiness** of a cluster asks, when you press **Check now**, all that a failover, a power cut or a restore will need, and lists what to fix first:

- whether each host answers, and its BMC, so that a lost host can be switched off
- whether the other hosts reach it over SSH and can tell that it is really gone
- whether its clock agrees with the panel's
- whether there is room for the redundant VMs, and whether another host has their disks and networks, as last looked at
- whether its UPS answers, and its battery is good
- whether each VM has a new enough backup, and the panel too
- whether anybody is told when something happens

- whether a failover was tried for real, and how the last one went

Nothing is changed, moved or restarted. **Commands to start with** under a finding look closer or put it right. They are for openSUSE and SLES; RHEL has the same but for `zypper`.

The panel asks again every week by itself. When something that was in order is not any more, the event **Cluster no longer ready to lose a host** tells the notification targets that have it. Targets made earlier do not have it until you tick it.

When nothing is left to fix, try it for real: [the failover drill](#if-a-host-fails) forces one VM off and starts it on another host. What came of the last ten is on the host's **If this host fails** page.

#### Which VMs a schedule is for

Backup schedules and snapshot schedules choose their VMs in the same way: single VMs, every VM in a VM group of the inventory (with the groups inside it), every VM with a tag, or every VM of a host. The form tells which VMs that is now, and which of them another schedule has already. **New VM** tells which schedule will back the VM up, or lets you choose one. The list of schedules warns of one that has no VM now. The last three follow by themselves: a new VM in the group is backed up from the next night. When you rename or move a VM group, they follow; one that is used by any of them cannot be removed. The placement rules and redundancy rules of a cluster choose their VMs in this way too, by VM group or by tag; a placement rule also single VMs. **Edit** changes a rule. When a VM matches several redundancy rules, the first one decides: drag them into order. The page names the VMs that an earlier rule decides about.

#### Switching a host off and on

**Power** on a host's page shuts a host down or restarts it, once it is in maintenance and no VM runs on it. It goes over SSH, and the SSH user must be allowed to. A host with a BMC can be switched on there too, and asked to shut down if SSH does not do it. A host switched off this way opens no alarm. There is no schedule for it.

**Find it through the host** in the host's form asks the host over SSH, with `ipmitool` or `ipmiutil`, for the address and the login of its BMC. This also happens by itself when you open **Advanced** and no address is written. The password you write yourself: a BMC does not tell it. The panel still talks to the BMC over the network, because a host that is off or has failed cannot be asked. For that it uses its own `ipmitool`, so switching the power does not need the tools on the host. Give a BMC with an address from DHCP a fixed one.

**Test the BMC** in the host's form tells whether the address, login and password work before you save.

#### If a host fails

A host's **More → If this host fails** shows, for each VM that runs there, which other host of the cluster could take it now, by memory, disks, networks and devices. Nothing is moved. The links are on the **Availability** page too.

**Failover drill** on the same page asks now, without stopping anything, all that the panel needs when the host is lost: whether its BMC answers, whether another host can tell that it is gone, and where each VM would start and in which order. **Try it for real with one VM** forces off one VM that you choose, as in a crash, and starts it on the other host. Use one that nobody needs at the time.

**By itself** the panel starts the redundant VMs of a [redundancy group](#redundancy-groups) when a host has been silent for 15 minutes, or what you set under **A host is lost after** (3 to 240 minutes) for the redundancy group of the host. Set it longer than your hosts take to restart. A VM that runs on two hosts destroys its disks, so all of this must be true first:

* no other host is silent, but for those of the same side of the redundancy group, or of A and B where you turned that on for C, and those outside the group while the hosts of the group that answer reach each other;
* another host of the cluster, asked over SSH, does not reach it either;
* none of its VMs' disks was written to since;
* its BMC says that it is switched off. When it is on, the panel switches it off, at once, as if its cable were pulled.

The host is then put in maintenance, and its VMs start on the others:

* **Where**: on the hosts that the placement rules, networks, disks and memory allow, the one with the most memory left first.
* **In which order**: that of [the start order](#power-cuts-and-start-order), such as DNS and domain controllers first. The next place waits until the VMs of the one before run and its seconds are over. VMs without a place come last. The first also get their room first. A VM that does not start keeps none waiting.

If the panel itself runs as a VM in such a cluster, it cannot start itself: run it elsewhere.

**When the host is back** it stays in maintenance. **End maintenance** on its page removes the old copies of the VMs and moves them back live. With **Move the VMs back by itself** for its redundancy group the panel does that once the host has answered for ten minutes.

**What happened** is kept, step by step with the times, on the Availability page and on the host's page.

A VM that did not start is tried again, up to three times. When something is missing, the panel does nothing and sends the event **VMs of a lost host started elsewhere, or not** with the reason. **Without a BMC, or with one that does not answer, you do it yourself.** That is so too when the whole host has no power. An hour after that time the panel no longer starts by itself.

**Put a host in maintenance before you restart it by hand.** The panel cannot tell a slow restart from a failure, and would switch the host off when the time is over. A host that is in maintenance, or that you shut down or restart from the panel, is left alone.

By hand, the same page starts the VMs you choose, once its BMC says that it is off or you confirm it. Before each VM starts, whoever asked for it, the panel checks that

* nothing of the host answers, neither libvirt nor its SSH port;
* the VM is on no other host the panel knows, and the new host has its networks and can run it;
* every disk is a file on network storage (NFS, CephFS, GFS2, OCFS2, Lustre or CIFS), read over SSH on the new host;
* no disk was written to more than a minute after the host was lost.

These checks do not replace switching the power off: an idle VM may not write for a long time.

**With a BMC** (IPMI over the network), the panel switches the power itself. It asks every BMC every 30 minutes, and **Health → Needs attention** and the event **BMC does not answer** tell when one no longer does, or its password no longer works: that is better known before the host is lost. Write the BMC's address, login and password under **Advanced** in the host's form. The page then shows whether the BMC answers, and once the host is lost it offers **Switch the host off**, at once, as if its cable were pulled. No VM starts elsewhere while the BMC says that the host is on. When it says that the host is off, you no longer have to confirm it. A BMC that does not answer, as when the whole host has no power, leaves that to you. The BMC's user needs the operator or administrator role, and IPMI over LAN turned on. IPMI's own protection is weak: keep the BMC on a management network the panel reaches. Its password is kept in the panel's database, as the hosts' passwords are, and is not shown again.

**What a VM starts with.** When its host is gone, so are the files that define the VM there. The panel keeps them itself:

| What | Of which VMs | When it is read |
| --- | --- | --- |
| Its settings (the libvirt XML), without the console's password | All | When a host is added, about every five minutes, and after a change in the panel. The last 50 versions are kept |
| Its UEFI settings (NVRAM) and what its TPM holds | The redundant ones | Within about a minute after you add them to a group, then every 15 minutes |

The second row is read over SSH from `/var/lib/libvirt/qemu/nvram` and `/var/lib/libvirt/swtpm`, so the SSH user must be root or may use `sudo` without a password. It is kept in the panel's database, encrypted as the [stored passwords](#stored-passwords) are, and deleted when the VM no longer needs it. A TPM can hold the keys of an encrypted disk: guard the panel and its backups accordingly. **Redundancy** in the VM's settings shows what is saved and what is missing.

You do nothing for this but add the VM to a redundancy group. A VM that never started has no such files yet: nothing is missing, and it starts elsewhere as a new one would.

A VM without such a copy takes the TPM of its newest backup, as does one whose backup is newer than the copy. What the guest put in its TPM since is gone, so have the BitLocker recovery key of a Windows VM at hand. A VM with a TPM and neither copy nor backup, a host device, an encrypted disk or a disk that is no file cannot be started elsewhere. Without a copy of its UEFI settings it starts with new ones. It gets a new console password, and no media that the new host does not have. The disks are never copied: they must be on storage that both hosts reach.

The lost host is put in maintenance. **Keep it away from the shared storage when you start it again**, until the panel reaches it: libvirt starts VMs with autostart as soon as the host boots. Once it answers, the panel turns off the autostart of the VMs that moved, tells at once if one runs on both hosts, and offers to remove the old copies. Their disks stay.

The inventory warning triangle identifies an external snapshot limitation detected during host sampling. Open the VM to check its current disk definitions. A qcow2 format alone does not establish a file-backed disk.

Once a day the panel asks this of every host with redundant VMs, while all hosts of the cluster answer and none is in maintenance. **Health → Needs attention** then lists a host with running VMs that fit on no other, and why is behind **See why**. It asks again each hour while there are some. **Acknowledge** hides a host until other VMs of it no longer fit.

### Hardware monitoring over SSH

Install the tools on the KVM hosts. The configured SSH user needs permission to read the sensors and local BMC. Molnheim uses the host's configured SSH identity and requires a trusted host key. It never prompts for sudo, and does not use the BMC login of [If a host fails](#if-a-host-fails).

Turn it on for each host under **Administration → Settings → Monitoring → Hardware of the hosts**, or on the host's form. An update from a version that used `MOLNHEIM_HARDWARE_HOSTS` turns it on for the hosts named there; the variable is not read after that. `MOLNHEIM_TEMPERATURE_THRESHOLD` in `.env` sets the limit of the temperatures.

Use **Dashboard → Host health → Hardware sensors** or the host’s **Diagnostics** page. Alternatively, run `docker compose exec molnheim molnheim hosts hardware kvm01` to see the last sample. Allow one sampling interval. The probe also tells which tools the host has. **Diagnostics** names those that are missing, what is not read without them and the command that installs them. A host that has a BMC but neither `ipmitool` nor `ipmiutil` is listed under **Health → Needs attention** too, and the button that finds its BMC's address is off. Insufficient permissions can leave readings unavailable as well.

- `sensors` supplies CPU, chipset, adapter and drive temperatures, fans and voltages.
- `ethtool -m` supplies the temperature of each network module (SFP+, QSFP) that measures itself, and the limit the module gives. It needs root. The host's **Interfaces** page shows it too. Copper cables usually have no reading.
- `ipmiutil sensor` supplies numeric BMC readings. When unavailable, Molnheim tries `ipmitool sdr`. Empty slots are skipped. A BMC temperature of exactly 0 °C is shown as **No reading** and raises no alarm: a board often lists a sensor it does not have. A sensor that fails and tells 0 is therefore not reported either. The collector keeps reported alarms, including low readings, and applies the lower of the configured ceiling and a reported high limit.
- `ipmiutil lan` supplies only interface mode, address assignment mode and serial-over-LAN status. `ipmitool` also provides manufacturer, model, FRU checksum, chassis faults, BMC firmware, controller availability, supported capabilities and system event log (SEL) usage where available. SEL overflow or use at 90% or more raises a warning.
- `smartctl` (package `smartmontools`, version 7 or later, as root) supplies the health of the host's own disks once an hour: SMART's verdict, the life an SSD or NVMe disk has used, its spare space and data it could not read. A sleeping disk is left asleep. An alarm opens when a disk says that it fails, at 90% of its life, at its own limit of spare space, and for data it could not read.
- `/proc/mdstat` and `zpool list` supply the state of the host's disk arrays (Linux RAID and ZFS). An alarm opens when an array works without one of its disks, or is not in order.
- The kernel's counters supply each physical network port's link, errors and dropped packets. An alarm opens when a port that had a link loses it, when it lost it between two readings, and after ten or more new errors; the last two stay for an hour. Dropped packets are shown and raise no alarm: some are normal.
- The host's clock is compared with the panel's. An alarm opens when it differs by more than 3 seconds, or when the host says that nothing keeps it in time (`timedatectl`), for ten minutes.
- Probes use fixed read commands with Linux `timeout` and `head`. The dashboard keeps up to 128 numeric readings per sample. No controller accounts, addresses, serial numbers or raw command output are saved. The monitoring never changes BMC settings, clears logs or issues IPMI power commands.

Choose a sensor's name on the **Diagnostics** page for its last week and for a limit of its own, which takes the place of the sensor's and of `MOLNHEIM_TEMPERATURE_THRESHOLD`. A fan's limit is the lowest speed it may have. The cores of a processor are one row and share a limit. What a sensor itself reports as a fault still warns.

A sensor, a disk and a disk array are **critical** alarms. A network port, the clock and a probe that did not work are **warnings**, which wait for a notification target's quiet hours to end.

The same probe reads how much written data the host may keep in memory (`vm.dirty_bytes` or `vm.dirty_ratio`). **Health** lists a host with NFS storage where that is more than 1 GiB, and shows the commands that set a limit. While a backup is written to NFS, asking for the size of its file waits until all of that data is sent, and libvirt waits with it. Molnheim does not change the setting itself.

On the dashboard, select one or more hosts and choose **Apply** to compare their resource history. **All hosts** resets the selection.

### Patches from SUSE Multi-Linux Manager or Uyuni

Under **Administration → Patch management**, connect a SUSE Multi-Linux Manager (SUSE Manager) or Uyuni server. The panel then tells which patches the VMs and hosts registered there miss: on **Health → Patches**, in **Needs attention**, on the pages of the VMs and hosts, and to the notification targets.

- Make a user for the panel there, with the API-only option, and the read-only one too while the panel is to install nothing. The panel sees the systems that user sees. The password is kept in the panel's database, as the hosts' passwords are, and is not shown again.
- When the server's certificate is signed by its own CA, paste that CA certificate. On the server it is `/srv/www/htdocs/pub/RHN-ORG-TRUSTED-SSL-CERT`. An untrusted certificate is refused.
- The worker reads every six hours, half an hour after a failed reading, and when **Read now** is pressed. It needs HTTPS from the panel to the server.
- A VM is found by its UUID, or by its name (`web` or `web.example.com`) when the server does not know it as a guest. A host is found by its name or address in the panel.
- **Needs attention** lists what misses security patches (a warning) or waits for a restart (a notice). An acknowledged one comes back when another security patch is missing.
- To install patches from the panel, turn on **Install patches from the panel** and give the user there the right to schedule actions on the systems (it must not be read-only). Then choose VMs and hosts on **Health → Patches**, or single patches on a system's page. Only superusers can.
  - Each system is a job. Two run at a time and the others wait. The job asks the server to install, follows it there, and reads anew what is missing. It can be cancelled until the system has begun.
  - **Take a snapshot of the VM first** makes an external snapshot named `before-patches-…`; when that fails, nothing is installed. Delete it when all is well: it grows with every write.
  - **Restart it if a patch needs it** has the server restart the system when a patch asks for it.
  - A host must be in maintenance, and it is restarted only while none of its VMs runs.
  - A system that has not begun within 45 minutes is off or does not report to the server: the installation is withdrawn, and the job fails.
  - **Start at** plans the installation for a time in the panel's time zone, and **Repeat every week** does it again each week. The page lists what is planned. One that cannot start within six hours of its time, as while another job holds the VM, is left out and told of. It runs for the superuser who planned it, while that user is active.
  - A snapshot taken before patches is deleted 7 days after an installation that went well. **Keep patch snapshots** on the Settings page changes the days; 0 keeps them. The snapshot of a failed installation stays, and one the VM was taken back to.
- To patch all hosts of a cluster, open **Infrastructure → Cluster → Rolling maintenance** and let the panel do all of it. For each host in turn it moves the running VMs to the others, installs the patches, restarts the host if a patch needs it, waits until it answers, and brings the VMs back. It stops, with the host left in maintenance, when a VM cannot move, an installation fails or a host has not answered for 45 minutes. The page tells why, and lets you go on or finish by hand.
- Rules can ask for **Missing security patches**, **Missing patches** and **Restart needed after patches**.

### Power cuts and start order

**Administration → Power cuts** is for superusers. The job worker does the work, apart from the jobs, so a queue of backups does not hold it up. Run the panel on a machine that is not one of the hosts it stops: one that runs there would be stopped itself, and could start nothing.

**Availability → Start order** of a cluster is one for all its hosts: a VM keeps its number on whichever host it runs. Hosts that start at the same time, as after a power cut, wait for each other's lower numbers, at most ten minutes in all. When several hosts are lost at once and their VMs start on others, those of each host start in order, but the hosts do not wait for each other. A VM with a number has no autostart: the panel turns it off, as the host would start the VM at once, and can turn it on again when you take the number away. Drag the VMs into order, or move them with the arrows; under **Settings** a VM can start together with the one above it. When their host has restarted, the panel starts those that ran before, number 1 first, and waits the given seconds before the next number. With **Wait for its guest agent** it also waits until the guest has started and its agent answers, for at most ten minutes. The same order holds for the VMs of a lost host. It tries a VM for five minutes, as its storage may come up after the host. The panel asks these hosts every minute whether they have restarted. VMs that stopped in the quarter of an hour before the restart start again too, as a host that restarts in good order shuts its VMs down first; one that was shut down in the panel stays off. VMs that were off before stay off, and a host in maintenance is left alone. Turn off autostart of these VMs, or libvirt starts them at once. Without the panel nothing starts them.

**Practice** beside a UPS shows on paper what the panel would do if the power went now: when the VMs are shut down, in which order on each host, and whether the battery lasts for it. Nothing is shut down.

**UPS.** The panel reads a UPS every minute from a NUT server (Network UPS Tools, TCP port 3493), without a password.

- On a Synology NAS: **Control Panel → Hardware & Power → UPS → Enable network UPS server**, then add the panel's address under **Permitted DiskStation Devices**. The UPS is called `ups`. On a QNAP NAS it is `qnapups`.
- On battery, the VMs of the hosts are shut down after the minutes you choose, or once the battery lasts for fewer minutes than you choose, or when the UPS says that its battery is low. Also when the NUT server goes silent for three minutes while on battery. Choose less than the NAS itself waits before it stops, so that storage and panel outlive the VMs.
- VMs without a number go first, then the highest number, and number 1 last. Each number waits until its VMs are off, for at most the seconds you choose. A VM that does not shut down is left running, not forced off, and is named on the page.
- **Power off the hosts too** runs `systemctl poweroff` over SSH as root, or with `sudo -n`. Hosts with another connection type are not powered off. For the hosts to come back by themselves, set their BIOS to start when power returns.
- When mains power has been back for two minutes and the host answers, the VMs that were stopped start again, number 1 first and those without a number last. **Stop here** on the page leaves them off.
- A host fed by two UPSes is stopped only when both say so.

Try it with a UPS that feeds a test host before you rely on it. Notification targets can choose **UPS runs on battery**, **Shutting down for a power cut**, **UPS does not answer** and **VMs started in order**.

### Live host statistics

Open **Dashboard → Host health → Live statistics** as an administrator. It is there for the hosts whose hardware is read (**Settings → Monitoring**). Enable only trusted hosts with verified SSH host keys.

The visible page requests a one-second Linux sample every five seconds. Pause to stop refreshing. Each sample uses one SSH connection. Live per-core, load, memory, swap, filesystem, disk I/O, network and process readings stay out of the database. The process panel shows executable names and lifetime average CPU usage. It omits command arguments. The host needs readable `/proc`, `awk`, `ps`, `df`, `timeout`, `sed` and `head` for full coverage.

When available, `tuned-adm active` supplies the current TuneD profile on the live page and in periodic hardware readings. No profile is changed.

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
- The first generated Ed25519 public key appears in the logs. Use [SSH setup](compute-nodes.md#ssh) to authorize it. System health displays the public key, certificate expiration and fingerprint, local CA file names and most recent daily backup. These details stay out of the diagnostics download.
- `VERSION` supplies the application version. Optional build arguments `MOLNHEIM_REVISION` and `MOLNHEIM_CREATED` supply the source commit and UTC build timestamp for OCI labels. Omitted values default to `unknown`. The public `/healthz` endpoint includes `version` and `commit` even on failure.
