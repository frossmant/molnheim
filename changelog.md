# Changelog

## 0.1

The first release of Molnheim. This is what it can do.

### Virtual machines

- Create a VM from an ISO file, a template, a cloud image or an existing disk.
- Import a VM from VMware as an OVA, an OVF or a VMDK.
- Clone a VM, also while it runs.
- Open the VNC, SPICE or serial console in the browser.
- Start, shut down, restart, pause or force off one VM or many at once.
- Change processors, memory, disks, network cards, firmware, TPM and devices, many of them while the VM runs.
- Set up a guest with cloud-init.
- Take snapshots by hand or on a schedule, and go back to one.
- See every saved version of a VM's settings, compare two and restore one.
- Keep deleted VMs in a wastebasket for some days.
- Give a VM an end day, a tag, a note or a place in a VM group.
- Save templates with a group, tags, backup schedule and other choices for the VMs made from them.

### Hosts, storage and networks

- Manage KVM hosts over SSH, in organizations, sites and clusters.
- Add a host with a command to copy, and approve its key in the browser.
- Manage storage pools, volumes and ISO files, and download an image from an address.
- Manage networks, interfaces, filters and secrets.
- See the networks, VLANs and ports of a cluster as a map.
- Move a running VM to another host, with its disks when the hosts share no storage.
- Empty a host for maintenance, bring its VMs back afterwards, and do a whole cluster host by host.
- Balance a cluster by hand or automatically.
- Shut down, restart or switch on a host, over SSH or through its BMC.

### Backups

- Back up running VMs, full or incremental, also those with a TPM.
- Back up on a schedule, for single VMs, a VM group, a tag or a host.
- Copy each VM's newest backup to a second place.
- Restore a backup as a new VM, over the original, one disk of it, or single files.
- Verify backups, and restore some every week as a test.
- Limit how fast backups copy.
- See for every VM what protects it and what is missing.
- Back up the panel itself every day, test each backup, and copy it encrypted to a second place.

### When something fails

- Put hosts in redundancy groups, with a DR site if you have one. The same hosts can be in several, each with its own VMs and rules, such as whether room is always kept. When a host is lost, the panel switches it off through its BMC and starts its redundant VMs on the others.
- Start VMs again when they crash or freeze.
- Set the order in which VMs start.
- Keep VMs together, apart, or on certain hosts with rules.
- Shut VMs down in order when a UPS runs low, and start them when the power is back.
- Count memory, processors and storage of a cluster in one resource pool, and refuse what does not fit.
- Give a VM group a share of that pool, and try out what would happen with more VMs or fewer hosts.
- Check whether a cluster is ready to lose a host, and try a failover with one VM.
- Print a recovery plan or get it by e-mail.

### Watching over it all

- See the use of processors, memory, storage and disks on a dashboard, from all organizations down to one VM.
- Find the busiest VMs on a heatmap.
- See a year of history for each VM, and when a storage pool, the memory or the processors will be full.
- Get a list of what needs attention, and fix many settings with one click.
- Change the rules it looks for, or write your own.
- Read sensors, disks, RAID arrays, network ports and clocks of the hosts.
- Be told when a host is slow to answer, and see which part is slow.
- Check web pages, ports and certificates in the VMs.
- See missing patches from SUSE Multi-Linux Manager or Uyuni, and install them.
- Send events to Rocket.Chat, a webhook, e-mail, syslog, SNMP, or browsers and phones, with quiet hours.
- Get a weekly summary.
- Report what each organization used in a month, with your own prices.
- Read the numbers with Prometheus.

### Users and access

- Give users and groups roles, for one VM, a VM group or a cluster, with an end date if you like.
- Let users make their own VMs within a quota.
- Sign in with a password, two-factor codes, passkeys, LDAP or OpenID Connect.
- See your own VMs, their last backup and what is left of your quota on the dashboard.
- Read who changed what, when and from where.
- Use the REST API with personal tokens, also to put VMs in redundancy groups.

### The panel

- Runs in one container, with Docker Compose or Podman, also without internet access.
- Uses SQLite or PostgreSQL.
- Encrypts the passwords and two-factor keys it stores.
- Tries an update on a copy of itself first, without touching the running panel.
- Speaks English, Swedish, German, French, Turkish, Ukrainian and Chinese.
- Has light and dark themes, and works on a phone.
