# Monitoring and notifications

What the panel watches on hosts and VMs, how it tells you, and what it can report.

## Notifications

**Administration → Notifications** holds the targets Molnheim tells what happens. Add as many as you need, also several of a kind. Each has its own events, its own hosts and VMs, and its own way of sending. The job worker sends within a minute and tries a failed target again, ten times. A target that fails does not hold up the others.

| Target | How |
| --- | --- |
| Rocket.Chat | A bot user over the REST API (user ID and personal access token), to several channels or users, or an incoming webhook |
| Webhook | JSON with every field, a Slack or Mattermost message, or JSON of your own; more headers; the body signed with HMAC-SHA256 in `X-Molnheim-Signature` |
| E-mail | Through the SMTP relay, see [E-mail](configuration.md#e-mail) |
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

### Events that came later

An update can bring new events. A target does not get them by itself. **Administration → Notifications** names those that are new since you chose the target's events, and adds them with **Tell it of these too**. **No** leaves them out.

### In the browser and on the phone

Under **Profile → Notifications in the browser**, **Turn on here** signs up the browser one is using. It shows what happens also while no page of the panel is open. Administrators hear of all events the target **Browsers and phones** sends, others only of their own VMs. That target is made with the first administrator's sign-up; its events and quiet hours are set like those of the others. **Settings → General** turns all of it off.

It needs the panel on HTTPS with a certificate the browser trusts, and a way out to the push service of the browser's maker (Google, Mozilla, Apple or Microsoft). What is sent is encrypted for that browser. On an iPhone or iPad, add the panel to the home screen first and turn it on from there.

## Host monitoring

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

### When the panel itself is down

A panel that is down cannot tell you, and starts no VM of a lost host. Write an address under **Administration → Settings → Monitoring → Tell when the panel itself is down**, and the worker calls it about every five minutes. Give it one of a service such as [healthchecks.io](https://healthchecks.io), or of a monitor of your own on another machine, that alarms when the calls stop.

## VM history and resource forecast

The worker keeps each running VM's CPU, memory, disk and network use: every five minutes for a week, per hour for 60 days and per day for a year. Choose the time on the VM's **Performance** page, or select VMs in the list and choose **Compare**.

**Health → Resource forecast** draws a straight line through the mean of each day and tells where it leads in 30, 90 and 180 days, for processors, memory, storage and network. **Physical** is about the hosts: start with everything and go down to an organization, a site, a cluster, a host and a storage pool. **Logical** is about the VMs: down to a VM group and a VM, whose pages show what it was given, its mean, its busiest hour and its highest reading. It needs seven days of readings first, and it does not know of what you plan.

- Hosts count by their size. A cluster whose redundancy groups always keep room also shows how full the others would be without its largest host.
- Each storage pool has a page of its own. Where there are eight or fewer, their graphs are on the Storage page too.
- A volume that several hosts or several pools share counts once.
- Network shows what the VMs move, and for hosts with [hardware monitoring](#hardware-monitoring-over-ssh) the use of each physical port.
- **Use of each cluster as CSV** gives what the VMs of each cluster were given and used in the chosen days.

## Usage of the organizations

**Health → Usage** shows what the VMs of each organization were given in a month: vCPUs, memory, storage and backups, on the mean of its days, and the hours in which each VM ran. The worker counts several times a day and keeps the days for three years, also those of a VM that is deleted or moves to another organization. An organization is that of the VM's host. The first time, the last 30 days are filled in with what the VMs have now.

Under **Prices** you write what a month of each costs. Every day costs its part of the month. Changed prices apply to the months before too. Processors and memory can count only in the hours in which the VM ran. **CSV** has a row for each VM.

Under **By e-mail** you write who gets last month's report: the organizations in the text and every VM in a CSV file. It goes out on the first of the month, as soon as the last day is counted. If the [mail server](configuration.md#e-mail) does not take it, the page tells why and the panel tries again. **Send … now** sends the month you look at. Programs read the same from [`/api/v1/usage/`](api.md#client-resources).

## Service checks

A VM may run while its service does not answer. On a VM's overview, **Service checks** makes the panel try the service itself:

| Check | Good when |
| --- | --- |
| Web page | The answer is 200 to 399 and has the text you ask for. Redirects are not followed. For https the certificate is checked too |
| Port | A TCP connection opens |
| Certificate | A TLS connection opens, the certificate is trusted and does not end soon |

The panel's worker makes the connection, so the address must be reachable from the panel. A check is tried every five minutes and told after two failures in a row; both can be changed. When a VM is shut off, or its host switched off, its checks rest and nothing is told. What fails is in **Health → Needs attention**, and goes out as the event **Service does not answer** or **Certificate in a VM ends soon**. **Health → Services** lists all checks with the share of tries answered in 30 days and a strip of these days: green when every try was answered, yellow when some were, red when none was. Point at a day for its numbers. The same is in [Prometheus](#prometheus) and at `services/` in the [API](api.md). Only administrators add and change checks, as they make the panel open an address. Whoever sees the VM's details sees how its checks are.

## The week ahead

**Jobs → The week ahead** shows the backups, restore tests, snapshots, planned patches, power actions and end days of the next seven days. It marks those that meet on one VM or one backup target.

## Network map

**Map** on a cluster's Networking page draws which ports of the hosts carry which networks and VLANs, and which VMs are on them. Point at one to see its paths.

## Hosts that are slow

At each reading the worker times two things on every host: a small question to its libvirt, and how long the host takes to look up its own name. When one is slow twice in a row, **Health → Needs attention** tells, and the event **Host is slow to answer** goes out. An answer is slow from one second, or from 0.3 seconds when it takes five times as long as on the other hosts of the cluster. A lookup is slow from two seconds.

**Find the slow part** there, or **Diagnostics** on the host's page, has **Measure now**. It times each part of the way: the panel looking up the host's address, signing in over SSH, libvirt, and the host looking up its own name. It says what to check for the part that is slow. The page also compares how long VMs take to start here and on the other hosts.

A job's page shows how long each of its steps took, so for a slow start you see whether the check or the host's own part took the time.

## Prometheus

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

## Hardware monitoring over SSH

Install the tools on the KVM hosts. The configured SSH user needs permission to read the sensors and local BMC. Molnheim uses the host's configured SSH identity and requires a trusted host key. It never prompts for sudo, and does not use the BMC login of [If a host fails](availability.md#if-a-host-fails).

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

## Patches from SUSE Multi-Linux Manager or Uyuni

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

## Live host statistics

Open **Dashboard → Host health → Live statistics** as an administrator. It is there for the hosts whose hardware is read (**Settings → Monitoring**). Enable only trusted hosts with verified SSH host keys.

The visible page requests a one-second Linux sample every five seconds. Pause to stop refreshing. Each sample uses one SSH connection. Live per-core, load, memory, swap, filesystem, disk I/O, network and process readings stay out of the database. The process panel shows executable names and lifetime average CPU usage. It omits command arguments. The host needs readable `/proc`, `awk`, `ps`, `df`, `timeout`, `sed` and `head` for full coverage.

When available, `tuned-adm active` supplies the current TuneD profile on the live page and in periodic hardware readings. No profile is changed.
