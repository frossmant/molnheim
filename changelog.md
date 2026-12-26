# Changelog

## 0.1

### Fixes

- The panel's own backup can be copied into a backup target too, encrypted with a password of yours, so that it is not lost with the panel's machine.
- The panel checks the readiness of each cluster every week and tells what is no longer in order. The page shows the commands that put things right, and asks about shared disks at once.
- Failovers that were tried for real are kept with their host, and shown on **Readiness** and in the recovery plan.
- Disks of VMs that are being made count against the storage limit of the resource pool.
- **Save** in a VM's general settings also notices what was typed while the page was still loading.
- Where a VM is given more memory or vCPUs stands what is left of its VM group's share.
- **Availability → Readiness** checks with one button whether a cluster is ready to lose a host or the power: hosts, BMCs, clocks, shared disks, UPSes and backups. It lists what to fix first and changes nothing.
- Each backup of the panel is tested right after it is made: it opens, belongs to this version, and its key reads the passwords in it. **Health** tells when it would not do, or when there is no new one.
- Two VMs that are made at the same moment both count in the resource pool, so that they cannot take the same room.
- Restoring a backup as a new VM and importing from VMware ask for the **VM group**. A restored VM goes to the group of the original unless you say otherwise.
- Users who make their own VMs see what is left of their VM group's share.
- **Health** tells when a VM group has 90% of its share.
- **Start order** has a tab of its own under **Availability**.
- A VM group can have a share of the resource pool, so that it cannot take the room of the others.
- **What if** tries more VMs, another host or one host less on the resource pool, without changing anything.
- The resource pool tells when it will be full, and which VMs each of its numbers is made of. It can refuse new disks beyond a percentage of a storage pool.
- Balancing, maintenance and Rolling maintenance plan by what the resource pool has left, so that no move is refused halfway. A host in maintenance can give its VMs away though VMs that are off count.
- **New VM**, clone and import tell how many vCPUs are left, and what the VM group has left of its share. The wizard for a new cluster asks about the resource pool.
- **Availability** has the redundancy, the resource pool and the recovery plan under one tab. **Protection** can show one VM group.
- **Resource pool** for each cluster, under **Availability**: one account of memory, processors and storage that VMs, redundancy groups and the hosts take from. It can only tell, or refuse a VM that does not fit, wherever it is made, started, moved or given more.
- Making VMs redundant by a rule, a tag or a VM group is refused where the redundancy group would lose the room it keeps.
- Placement and redundancy rules can be changed, and redundancy rules put in order. The page tells which VMs an earlier rule decides about.
- The recovery plan can be mailed, each month and after a change.
- **Protection** shows all organizations at once, with one line for each VM and the reasons at the side.
- A template can also give a start number and service checks.
- **Practice** at a UPS shows what a power cut would shut down, in which order, and whether the battery lasts for it.
- **New VM** warns when two schedules would back a VM up on the same day.
- The form of a backup schedule is shorter, with the rest under **More options**, and has buttons for every day, weekdays and the weekend.
- **Recovery plan** for a cluster: hosts and their BMCs, the start order, the backups and the steps to take, to print or to keep as a file.
- Redundancy rules and placement rules can be for a VM group, as well as for a tag. Placement rules can be for single VMs too.
- Backup schedules run on the weekdays you choose.
- A template keeps the VM group, tags, backup schedule and redundancy that a VM made from it gets. **New VM**, clone and import ask for tags.
- **Protection** tells why a VM has no new enough backup or is not redundant, with a link to where it is set right.
- Planned patches and Rolling maintenance no longer stop when the administrator who started them is disabled or deleted.
- VMs with a start number start within about a minute after their host is back, not up to five. Those that the host shut down just before its restart start again too.
- Long help texts are one sentence, with the rest under **How it works**.
- One start order for a whole cluster. A VM keeps its number on whichever host it runs, and hosts that start together wait for each other's lower numbers.
- A number in the start order turns autostart off, so that the host does not start the VM out of order.
- Schedules for backups, snapshots and power, and automatic balancing, no longer stop when the administrator who made them is disabled or deleted.
- Daily starts and shutdowns keep their time when the clocks change. A start that was missed is made up for within twelve hours.
- A schedule's form warns of VMs that another schedule already backs up. The list tells how many VMs each schedule is for now, and warns of none.
- New VM, Clone and Import tell which schedule backs the VM up, or let you choose one.
- All that starts a VM is in one part of its settings: When it starts.
- Protection is the first page under Backups of a cluster.
- Power saving is taken out for now: the groups that shut VMs down at night are gone. What a group had shut down is started again after the update. Power cuts and UPSes are as before.
- Add several VMs to a backup or snapshot schedule, or to the start order, from the Protection page.
- A schedule's form tells which VMs a VM group, a tag or a host is now.
- Drag VMs into their start order.
- Protection, for a cluster and for a VM: backups, snapshots, redundancy and start order side by side, and what is lacking.
- Backup schedules and snapshot schedules choose VMs in the same way: single ones, a VM group, a tag or a host. New VMs in the VM group are included by themselves.
- The start order is on the Availability page of the cluster.
- Health has three parts: what to fix, how it is going, and rules.
- VMs of a redundancy group with all VMs on its hosts are also missed when they are moved out of it.
- A rule by tag says apart whether its VMs are redundant and whether the panel may move them.
- A VM belongs to the redundancy group it was added to, wherever it runs. Balancing keeps it on the hosts of its group, the migration form warns when it would leave them, and Health lists those that are outside.
- Whether a VM is redundant, and whether the panel may move it, are two settings.
- A host of another redundancy group, or of none, that does not answer no longer keeps the VMs of a lost host off, as long as the group's other hosts reach each other.
- See which hosts have no working BMC while you place them in a redundancy group.
- A VM's own answer for a crash also counts when it is not redundant: it is started again on its host.
- See while you choose the VMs of a redundancy group how much more the other hosts have room for, and which VMs are too big. The form and the group say so when no VM is chosen.
- Changes are told in the corner in a few words; the whole line is in Activity.
- A form at the side that does not come offers to read the page again.
- In Safari, an empty "Needed until" no longer looks like today, and rows of tabs have no scrollbar on a phone.
- In Safari, the form at the side closes when it is saved, and the page shows what was saved.
- Save the general settings of a VM with one button, whatever you changed in them.
- With several organizations, sites or clusters on the dashboard, only the graphs of those with a problem are open. Those you open stay open.
- A host's page shows the storage pool with its VMs' disks first.
- See the free space of each storage pool where you choose one. A new VM's disk starts in a pool meant for disks, a shared one first.
- Choose the ISO file of a new VM, without choosing a CD-ROM drive first.
- See when a disk is in no storage pool before you clone its VM, and get a clean file name for the copy.
- The filters of the VM list are behind one button, those chosen show beside it, and a saved view keeps them.
- See on the dashboard how many VMs are redundant and how many are shut down to save power.
- Copy the UUID, IP and MAC addresses of a VM with a button.
- Redundancy groups: add VMs to a group, and the panel starts them again when they crash or their host is lost. Choose for each group which hosts take over, whether room is always kept for its VMs, and what is done when something fails.
- See how much room a host has for a new VM while you choose its size, and which other hosts have more. Hosts show the memory that is kept for their redundancy group, and a group lists its VMs and says how many more it takes.
- Make a VM in five steps instead of ten. A new one starts with 2 vCPUs and 4 GiB. Another machine type, templates and XML are behind a link.
- See for each service check how it answered on each of the last 30 days, also through Prometheus and the API.
- Take Small, Medium or Large as the size of a new VM without making flavors first, and give memory in GiB when you resize, clone or import one.
- See the IP address, operating system, last backup and groups of a VM beside its screen.
- Be told in the corner only of the panel's own jobs that failed.
- The Balance page shows its settings in short, and they open at the side. The forms of the inventory for organizations, sites and VM groups do too.
- Choose the redundancy group when you make, clone or import a VM. A group keeps room for all its VMs on every host, also for those that are off, and a VM outside it that would take the room is refused.
- Make sure through the BMC of a lost host that it is off before its VMs start on another.
- Show by a VM's name whether it is redundant, or what is missing for it.
- Let a VM stay on its host, whatever its group is.
- Keep room for the VMs of a group where you want that: refuse to start, make, import, clone or move in a VM that would take it.
- Drag the hosts of a group to its sides. VMs run on A and B, or on A while B stands by, or any host takes over for any other. The page shows whether there is room for the VMs of a lost side.
- A DR site as the third side, C: it only takes VMs that neither A nor B can start after a loss, and never any for balancing or planned work.
- Choose one host that a single VM starts again on.
- An Availability page for each cluster with its redundancy groups and rules, and a line about it on the cluster's overview.
- A failover drill: ask now whether everything is in place if a host is lost, or try it for real with one VM.
- Keep what happened when a host was lost, step by step.
- Move the VMs back when a lost host is back, with one button or by itself.
- Restart VMs that are frozen, or only tell of them.
- Make all VMs with a tag redundant, and set what is done after a crash of them.
- Ask every BMC each half hour, and tell when one does not answer.
- Check that a VM's disk on another host is the same file, not only one with the same name.
- Wait for the guest agent of a VM before the next in the start order.
- Call an address outside every few minutes, so that a monitor there tells you when the panel itself is down.
- Show redundancy as a column of the VM list, and filter by it.
- Choose for each redundancy group after how many minutes a host is lost, 15 at first, and what is done when a VM crashes: start it on its host, there first and then on another, or on another at once.
- Look every 15 minutes whether the disks and networks of these VMs are on their other hosts, and warn when they are not.
- Placement rules: VMs on different hosts, on different sides, together on one host, or preferably, only or never on some hosts or sides.
- Start the VMs of a lost host in the start order.
- Save the UEFI settings and the TPM of these VMs in the panel, encrypted, so that they start on another host with them. Their settings show what is saved.
- Create a cluster in steps at the side of the page: name, hosts, redundancy group, automation. Editing it and its hosts opens there too.
- Set the mail server in the panel or in `.env`, without encryption, with STARTTLS or with TLS, and send a test.
- Check a web page, a port or a certificate in a VM, and tell when it fails and when it is back.
- Mail last month's usage report on the first of each month, and read it through the API.
- Replace a host's changed key in its form, with the old and the new one side by side.
- Import from VMware from the New VM menu and from a file in a storage pool.
- Encrypt the stored passwords of hosts, BMCs, patch servers and notification targets.
- Find the address and login of a host's BMC through the host itself, and test it, in the host's form.
- Shut down, restart or switch on a host in maintenance.
- Let the consoles of new VMs listen on their host alone, and close those of older VMs from Health.
- Add a host without a terminal: its form has the command that lets the panel in, and shows the host's key to approve.
- Check a file downloaded from an address against its checksum.
- Import a VM from VMware: an OVA, an OVF or a VMDK.
- Report what each organization's VMs had in a month, with prices of your own, as a table, on paper and as CSV.
- Reach hosts over SSH only. Hosts added over TCP or TLS become SSH hosts, and libvirt passwords are no longer stored.
- Set root's password and SSH keys of shut-off VMs over SSH. The gstfsd service is gone.
- Tell which tools a host lacks for its hardware to be read, and how to install them.
- Enlarge the partition and file system in a Linux guest after its disk.
- Keep a deleted VM in a wastebasket for some days, from which it can be put back.
- Give a VM a last day: its owners are told before, and then it is shut down.
- Send notifications to browsers and phones.
- Hide a finding for some days, with a note.
- Join the host and storage forecasts to one resource forecast of processors, memory, storage and network: physical, from all organizations down to a host and each storage pool, and logical, down to a VM.
- Count a volume that several hosts or pools share once in the forecast.
- Draw a cluster's ports, networks, VLANs and VMs as a map.
- Show what is planned in the coming week, and what meets.
- Export the VM list and the use of each cluster as CSV, and show the button of the Excel report, which had none.
- Set up two-factor sign-in on the profile, with recovery codes, and turn it off there.
- Switch two-factor sign-in, passkeys, browser notifications and the serial console on and off in the settings, and choose who must use two factors.
- Switch a lost host off through its BMC before its VMs start elsewhere, and start none while the BMC says that it is on.
- Start a VM with a TPM of a lost host elsewhere, with the TPM of its newest backup.
- Tell once a day which hosts have running VMs that would fit on no other host.
- Tell of file systems that are almost full inside the guests, read through the guest agent.
- Watch the disk arrays (Linux RAID, ZFS) of a host, and let a fan have a lowest speed.
- Let an alarm of a network port or a clock be a warning, which waits for quiet hours, and show alarms in the reader's language.
- Show since when a VM runs, on its page and as a column of the VM list.
- Show the actions on VMs in plain words on the Logs page too.
- Show a host's sensors in groups with what warns first and the cores as one row, each with its last week and a limit of its own.
- Watch the health of a host's disks (SMART), the errors and links of its network ports, and its clock.
- Show which VMs fit on the other hosts if one fails, and start a lost host's VMs there after its power is off.
- Hold what is not critical in a notification target's quiet hours, and send it as one message when they end.
- Show a VM's log in plain words and in the reader's language, by kind and failed only.
- Give several VMs to a user, or take them away, from the VM list; show their size, group and last backup there when asked for.
- Raise no alarm for a BMC temperature sensor that measures nothing: show "No reading".
- Read the temperature of network modules (SFP+, QSFP), warn at the module's own limit, and show it on the host's interfaces.
- Show a row that warns so that it can be read in the dark themes.
- Keep a VM's state, logo and progress the same on its page and in the inventory during a job.
- Show each action once in Recent activity, in plain words.
- Show the state of hosts, jobs, backups and VMs with the same dot everywhere, and a page's buttons in one size.
- List the hosts as the VMs are listed.
- Put all of a VM's power actions behind one button.
- Put a cluster's templates, balance and maintenance behind More, and tell what is wrong with a shared pool in its row only.
- Open the fix of a finding at the side.
- Show a network, storage pool, interface and filter as a host is shown, and shared pools and networks of a cluster as lists.
- Open the remaining small forms of hosts, networks, pools and VMs at the side.
- Tell what was done once, in plain words: in the corner only when the page does not say it.
- Name the hidden sections at the end of the dashboard, each a click from coming back.
- Show the settings and disks of a VM a job holds as rows.
- Keep only two of a host's buttons in sight on a phone, the others behind a menu.
- Say host, storage and virtual machine the same way everywhere.
- Open the backups of a VM at the side, from Operations, as its snapshots.
- Open the forms for a new network, storage pool, volume, interface, filter and secret at the side, and ask before what was typed is lost.
- Show a host's networks and storage pools as lists, with their actions on the row.
- Put a host's interfaces, filters, secrets and devices behind More.
- Start a host's graphs with its last hour.
- Keep a VM's name, buttons and tabs in place while a job holds it, and open its page on the tab it was left on.
- Leave the VM's name out of its own log lines.
- Use the same tabs on all pages.
- Say how the setup checklist comes back when it is hidden, with an Undo.
- Do not say that no device matches the search when the host has none.
- Open a host's diagnostics, its maintenance and bulk migration, and the question before it is removed beside the page one is on.
- Say "Remove from panel" and not "Delete" when a host is removed.
- Tell a reason that several hosts have for not taking a VM once.
- Show a VM's logs on its own page while a job holds the VM too.
- Show the same event several times after another as one row of Recent activity, with how many there were and since when.
- Show each host of the list of VMs on one line on a phone.
- Mark every button that has the keyboard's focus, let "Skip to content" go past the inventory too, tell links in text by an underline, and name all columns and tabs for screen readers.
- Put the button that closes the panels for a new VM and a host back at the right.
- Bring the website and its pictures up to date.
- Open a job, a restore, the files of a backup and your profile in a panel over the page you are on. A restore's job follows in the same panel.
- Give a backup schedule two tabs, Settings and Runs, with the settings first.
- Show jobs, changes and alarms in one list on the dashboard, Recent activity, with a filter; a job there opens. Those who may not see events keep the list of their jobs.
- Leave empty boxes out of the dashboard, such as favorites when there are none. The Widgets menu shows them.
- Name all settings plainly, in place of names such as "Show Access Root Pass" and "Disk IO Type".
- Put the head of the list of VMs on fewer lines on a phone.
- Ask before a panel or a VM's settings close with changes that are not saved: keep editing, or discard them.
- Set up backup schedules, snapshot schedules and backup targets in a panel over the page you are on, with a tab each.
- Go from page to page in Administration without flicker: the next page is shown when it has come.
- Save the language, the theme and the lists under Settings, General, with one button, and give three settings plainer names.
- Show jobs by their names and in the reader's language on System health, the dashboard and in the activity list.
- Show the CPU and memory in use under each VM's name on a phone, and the ten busiest VMs of the heatmap with a button for the rest.
- Keep the figures of a group's overview and of System health in even boxes, and the user of a job on the line with its time on a phone.
- Open Administration in a panel at the right, over the page you are on, as a VM's settings do. Its menu and all its pages are in the panel; closed, you are where you were. "Open as a page" shows the same page by itself, and saved addresses still work.
- Show what each VM reads and writes, and how long its storage takes for a request, in the list of VMs.
- Keep the CPU use in the list of VMs when the job worker starts again, such as at an update. It was empty until the second reading.
- Say times shorter: the time alone today, "yesterday 23:05", else the date. The whole time, also in UTC, is shown on hover. Logs and a job's own page keep whole times.
- Show when a job was made and how long it ran in the list of jobs, instead of three times. The list sorts by duration too.
- Shorten the dashboard on a phone: use is shown two by two, the graphs of each organization, site or cluster open with a button, and events are cards.
- Show the four boxes of use on one line, or two by two, never three and one.
- Sort a network's DHCP leases by when they end.

- Bring the alarms together: what is wrong now is on Health, Needs attention, with acknowledged alarms and recent recoveries at its end and a badge on Health in the menu; what was sent is under Administration, Notifications, Sent. The Alarms page is gone; its address leads to Needs attention. An acknowledged alarm no longer counts in the menu.
- Keep the VM's page as it is while a backup or another job works on the VM: its last use, settings, disks, history and backups stay in view, the console opens during a backup, and only what cannot be used now is locked.
- Show several findings of one VM under its name on the Needs attention page, with the job that works on it once.
- Split the Backups page into tabs: Protection, Scheduled backups (failed ones first) and All backups. Each reads only what it shows. Protection lists the 25 least protected VMs first, and the rest when asked.
- Show the buttons for several VMs in a bar at the bottom, and only while something is chosen: on Backups, on Health for remediations and for patches, as in the list of VMs.
- Show when a backup was verified under its state. The state of a verified backup began with a piece of the page's code.
- Show notification targets, UPSes, the start order, backups, their schedules and targets, and the logs as cards on a phone, with every value they have on a wide screen.
- Put the pages of Administration in a menu beside the page, in four groups, with the parts of Settings and of Users and access under theirs. On a phone it folds behind a button.
- Add Backups to the main menu.
- Show the address under the user and the host under the VM in the logs, so that the message has room.
- Tell of hosts that cannot be reached in one line that opens to their names and reasons, above the VM list and on the Infrastructure page. Hosts with the same reason share it.
- Tell of storage the hosts of a cluster cannot use in one box for all clusters. A host that is down or busy is no longer said to lack storage.
- Gather the VMs that could not be checked in one row of the Health page, by host, with one Retry button for all.
- Shut VMs down before a UPS's battery is empty (Administration, Power cuts). The panel reads UPSes from a NUT server, such as a Synology or QNAP NAS, stops the VMs of the hosts they feed, can power the hosts off, and starts the VMs again when the power is back.
- Give VMs a start order. When their host has restarted, the panel starts those that ran before, one number after the other.
- Download single files or folders out of a VM's backup (a backup's Restore menu, Single files). A host of the backup's target opens it read-only with guestfish.
- Install patches at a chosen time, once or every week. Snapshots taken before patches are deleted a week after the installation went well; a setting changes the days, or keeps them.
- Patch all hosts of a cluster by itself in a round of Rolling maintenance: each host's VMs move off, its patches are installed, it restarts if a patch needs it, and the VMs come back before the next host. Anything unexpected stops the round.
- Measure how long the disks of hosts and VMs take to answer. It is in the graphs, the heatmap, the Prometheus metrics and the rules, and Health lists VMs whose storage takes 50 ms or more.
- Send a weekly summary on Monday morning to the notification targets that choose it: backups, storage that fills, missing patches, alarms and what needs attention.
- Log the address of the client behind a reverse proxy, once the proxy is named in `MOLNHEIM_TRUSTED_PROXIES`. System health shows the address the panel sees, and warns while it is the proxy's.
- Open the dashboard on the cluster when there is only one organization, with lower count tiles and storage graphs that begin at their first reading.
- Fold the Health filters on a phone, scroll its tabs, and show patches as cards there.
- Install patches from Health, Patches (once allowed under Administration, Patch management): the security patches or all of them on the chosen VMs and hosts, or chosen patches of one. SUSE Multi-Linux Manager or Uyuni installs them; the panel takes a snapshot of the VM first and restarts it if a patch needs it, when asked to. A host must be in maintenance.
- Three or more findings with one cause are one line of the Needs attention list. It opens to each of them, and can be acknowledged as a whole.
- Choose the hosts whose hardware is read over SSH on the Settings page, under Monitoring, or on the host's form. The ones `MOLNHEIM_HARDWARE_HOSTS` named are taken over by the update; the variable is no longer used.
- Show administrators what a new installation still lacks, on the dashboard, until all of it is done or the list is hidden.
- Tell storage space from disk I/O on the dashboard: what is used in the storage pools, and what the VMs read and write in MB/s and IOPS, each with its graph.
- A new VM is made in the panel at the right, beside the page it was asked from, as a host is added. Opened by its address, or in a new tab, it is a page as before.
- Set how fast the backups into a target copy at most, together (Backup targets, Load on the storage). It holds for running VMs, also for a backup under way.
- A schedule's backup that failed is tried again 15 minutes later, up to three times in its six hours. The notice of a failure tells when.
- A host that is up but answers late, as during a backup, is shown as busy with the job that holds it up, no longer as not connected.
- Backups under way show their present speed and the time left on the Health and Backups pages and on the VM's page.
- Pages load faster: the bundled nginx compresses pages, styles and scripts, browsers keep styles and scripts until an update changes them, and the inventory and the Backups page ask the database once for all VMs and hosts instead of once for each.
- Back up a running VM that has a TPM. Its TPM state is read just before and just after the moment the disks are taken at, and the backup fails when the guest changed it between them.
- Connect SUSE Multi-Linux Manager (SUSE Manager) or Uyuni under Administration, Patch management, and see which patches the VMs and hosts miss: on Health, Patches, with the CVEs of the security patches, on the pages of the VMs and hosts, in Needs attention and in notifications. The rules can ask for missing patches too.
- Tell on the Health page which hosts with NFS storage have no low limit for unwritten data (`vm.dirty_bytes`), with the commands that set one. A backup could fill many GiB of a host's memory, and libvirt then waited until the NAS had it all. It is read over SSH from the hosts in `MOLNHEIM_HARDWARE_HOSTS`.
- Leave the vCPUs and Memory size columns out of the VM lists: the CPU and Memory columns show both. The host is not repeated under the name while its column is shown.
- Do not show a host as unreachable while one of its VMs is slow to answer. A backup to slow storage can keep QEMU from answering for minutes; the panel no longer asks a VM for anything its QEMU must answer while a job works on it, does not measure the host's storage meanwhile, and keeps what the host itself told. The host's pages open at once, also those of its pools, devices and network filters.
- Go on with a backup whose progress libvirt cannot tell for a while.
- Show each part of a dashboard level in a row of its own: its summary, then graphs of its CPU and memory over 24 hours and its storage over 30 days. The hosts have meters, with their CPUs and memory.
- Show a heatmap of the virtual machines' CPU or memory on the dashboard: the busiest of all, or those of the organization, site or cluster chosen.
- Show the memory in use of every VM in the lists. Most guests were never asked for it; the worker now has QEMU ask the running ones, and for a guest that does not answer the memory held on the host is shown.
- Add and change hosts in a panel beside the list, in one form for every connection type, with the organization, site and cluster chosen from those there are. A host's connection type and cluster can be changed there. The local connection is no longer offered.
- Link the website and the repository in the foot of each page.
- Send notifications to as many targets as needed (Administration, Notifications): Rocket.Chat, webhooks, e-mail, syslog and SNMP traps, each with its own events, clusters and VM tag. The former alert addresses and webhook become targets.
- Set the CPU, memory and storage limits of the hosts on the Settings page, under Monitoring.
- Back up a VM, or the chosen ones, from the Backups pages of a group, a host and a cluster, and schedule them from there.
- Tell why a VM is skipped when several are started or shut down: already running, already shut off, suspended.
- Keep what the Health page looks for as rules (Health, Rules): change the built-in ones, turn them off or remove them, and make new ones from conditions on a VM's settings, its use or its XML, each with the change its Remediate button makes. A rule can be tried on every VM before it is saved.
- Show a button per problem on the Health page in the place of the list: pressed, it shows that problem's findings alone and chooses them all.
- Tell on the Host forecast tab (it was Host resources) when a host's CPU or memory is full.
- Save the switches of a VM's settings with a Save button. They were applied as they were flipped.
- Move TPM and the random number generator to Firmware and boot.
- Queue a backup by hand while its target takes another one, and start it by itself when the target is free. It was refused. The VM is not held while it waits.
- Set how many backups a backup target takes at once on its page (1 by default). The free-space check counts what the other running backups are yet to write.
- Offer no new VM in the empty VM list of a host in maintenance.
- Tick "Require frozen file systems" by default for a backup by hand when the guest agent answers.
- Update the image's locked packages, which were behind conf/requirements.txt.

- Read dark themes throughout: the inventory tree, chart legends, alerts and outline buttons kept a light theme's colours.
- Save a running VM's settings also when no recommendation is open for it.
- Drop acknowledged findings from Needs attention, the inventory and the VM list, which now counts the same notifications as the VM's page. A guest agent that is not connected can be acknowledged too.
- Show the reader's own time under a host's charts.
- List the newest 100 failed jobs on Needs attention and link to the rest.
- Key the hashes that name a VM's disks in the delete form.

- Keep only the latest success of each every-minute worker task, outside the audit log. An idle panel added 8,640 jobs and as many audit rows a day.
- Balance skips a VM that cannot move, and says why. The page lists such VMs.
- Migrate to a host whose default emulator has another path when it can run the VM. A host without the VM's machine type is refused before anything is copied.
- A user without the right to see a VM's details no longer reads its vCPUs, memory and disks in the VM list or the API. The SSH keys of its owners need the right to change it.
- Write the PCIe slots a start adds to the audit log.
- Run a daily panel backup up to six hours late when the panel was down at its minute.
- Record changes of the cluster automation settings in Jobs and the audit log.
- Resolve a host alarm by hand when no reading will clear it, as after replacing a disk.
- Name the fields of the VM creation form in its error summary in every language.
- Show a migration's network check under Network, not Storage, and warn when the destination lacks the interface.
- Rewrite the Swedish, German and French translations, which were poor machine output, with one set of terms in each language.

### Features

- Keep each VM's CPU, memory, disk and network use for a year, and show 24 hours, a week, a month or a year on its Performance page. A month of little use is told under Health, VM resources, with the size that would do.
- Compare the graphs of several VMs in one view.
- Forecast when each storage pool is full, and list the VMs that grew most (Health, Storage forecast).
- Warn under Needs attention of pools that fill within 30 days and of old snapshots.
- Keep chosen VMs of a cluster on different hosts. Balancing, maintenance and the choice of a new VM's host follow the rule.
- Take snapshots by a schedule that deletes its own older ones.
- Test restores: a backup schedule restores a backup without a network, starts it, waits for the guest agent and removes the copy.
- Copy each VM's newest backup to a second target, which keeps copies by its own numbers.
- Read hosts, VMs, storage pools, backups and alarms with Prometheus at /metrics (doc/configuration.md).
- Sign in with OpenID Connect single sign-on or with a passkey (doc/sso.md).
- Save the VM list's filters, columns and sorting under a name.
- Add two themes of the panel's own, Molnheim light and Molnheim dark, and make the light one the default in place of Zephyr. An install that showed Zephyr as its default changes to it; the other themes stay.
- Show each running VM's CPU and memory use in the VM list, as bars that follow the readings. The tiles above it are one line, the host stands under the VM's name, and Views and Display (rows per page, columns) share the filters' row. The host, vCPU and memory size columns are off until chosen.
- Lead each page with one solid button, use one set of sizes for text, corners and gaps, and take the frames off Settings, Profile and the schedule forms.
- List what needs attention in one list, the gravest first, with what to do about it on each row. A filter chooses the kind.
- Do things from the search (Ctrl K): "restart web-03", "open console web-03", or a VM's name alone for all it can do. It offers what the reader may do and what the VM's state allows.
- Show a VM's job as a thin line with how far it is, on its page and under its name in the VM list.
- Ask for the one-time code on a page of its own after the password, and only a user who has set it up.
- Show grey lines where something is being read, and say on an empty page what it is for, with one button to begin.
- Keep a VM's name, state, buttons and tabs in view while its page scrolls. The Console button is among them, Suspend is under Power, and Settings opens at the side with the page behind it, as Snapshots, Migrate and Clone do.
- Keep the migration panel's width when its options open. They are a list with a switch at the end of each row, those that can lose data last; what is on shows beside the closed heading, and the Migrate button stays in reach.
- Add the project's website, plain PHP, under public-web.
- Give the dashboard levels: every organization, its sites, their clusters and a cluster's hosts, each with the CPU, memory and storage in use below it, its alarms and the last day.
- Show a backup or another job that runs on a VM on its row under Needs attention, and drop the row once the finding no longer holds.
- Break up a VM's Manage page: notes and cloud-init are in its settings, Scheduled tasks and Settings history open from Operations, and snapshots to review are marked in Snapshots. The comparison with a saved baseline is gone; Settings history and the notifications tell of changes.
- Keep cloud-init templates under Administration, and choose one to set a new VM up at its first start.
- Line up the menu's icons, also when it shows icons only, and give the top bar the same entries as the sidebar.
- Give the display adapter a Graphics section of its own in a VM's settings, name the console's Console, and align the menu and the sections.
- Open a VM's settings beside the Health page rather than leave it, and read the VM again when they are closed.
- Offer a change for every recommendation on the Health page: i440FX to Q35, required CPU features, a host-specific CPU, a shared Open vSwitch interface ID, more vCPUs or memory than the VM uses, and how to connect the guest agent.
- Show on a migration job the host the VM came from, the one it went to, where it is now and how it was moved.
- Save the theme, language and workspace preferences on the profile as they are chosen, and show a theme at once. They are left out of Jobs and the audit log.
- Show each host on the dashboard as a card with trend lines of its last 24 hours. Its full graphs open when it is chosen; none is at first.
- Fade menus, dialogs and changes of page, except for people who ask for less motion.
- Follow the computer's light or dark mode, with a theme for each.
- Drag the dashboard's sections into the order you want.
- Hide empty inventory branches until they are asked for.

- Leave a new VM off when its guest crashes or hangs, instead of restarting it. The recommendation for VMs that restart now sets the watchdog too. Existing VMs keep their setting until it is changed.
- Show a VM's notifications as one list, the warnings first.

- Pick the organization and site of a cluster from the existing ones when editing it.
- Show the memory a VM uses out of its total, with the share, on its overview and Performance pages. The guest's own figure comes first, else what the host holds for it.
- Grow each disk with its own button in one list of media and disks on the Storage tab.
- Preselect the saved CPU type under Settings, Resources.
- Show the disk I/O of each host's virtual machines on the dashboard in place of the space in its fullest storage pool, which is on the Health page.

- Sign in from a native client with a password and optional one-time code.

- Scan host and shared pools for disk references, sort by allocated space and preview targeted shared pool repairs.

- Users, groups, roles and permissions: fixed permissions, roles made of them, and groups that link users to roles and to an inventory, which is everything or chosen sites, clusters, VM groups with all they contain, and VMs. Updating keeps everyone's access (doc/permissions.md).
- Remediate every recommendation on the Optimization page with one button, or many of them on many VMs in jobs. New: a disk on LVM, RBD or iSCSI is copied into a file, media leaves USB and floppy drives, and a VM short of CPU or memory gets more.
- Compare the hosts' QEMU versions and machine types under Optimization, Host Resources.
- Users with the new permission create virtual machines on the hosts and in the VM groups of their group's inventory. Another new permission lets them add and remove disks and network cards.
- Show a running VM whose settings differ from its saved ones in amber in the inventory, and list the differences on its page, where the running values can be saved in place of the saved ones.
- Restart a VM to use its saved settings, now or later: its guest is asked to shut down and it starts again. Nothing is forced.
- Change the vCPUs and maximum memory of a running VM: it gets them after it is shut down and started.
- Settings history: the last 50 saved configurations of a VM, what changed in each, and rolling chosen settings back. Disks that changed since are left alone.
- Needs attention: one page for VMs that run with other settings than saved, disks to fix, VMs without a backup, failed jobs and host alarms.
- Rolling maintenance of a cluster: move the VMs off a host, patch it, bring its VMs back, then the next host.
- Times are in the reader's time zone and 24 hours, with UTC on hover. "Virtual machines" and "Hosts" are the names everywhere.
- The VM list starts higher, marks VMs with notifications and filters them. Empty inventory branches can be hidden. On a phone the inventory starts closed and tables are not cut off.
- The warnings of a VM are in a Notifications section under the meters of its overview. A badge by its name counts them and leads there.
- Quotas for groups, beside those of users.
- Roles can require two-factor sign-in. Users set it up themselves, on their profile or when a role asks for it.
- A last day of access for a user: they are blocked after it.
- What may this user do? A page with a user's rights on each VM and where each comes from.
- The setup wizard, device pairing, live host statistics, VM management and automation status are translated.
- Permissions for Molnheim's own administration: settings, users, audit log, tags, panel backups and system health.
- Pages show only the tabs and buttons the user may use.
- A VM can always be given to several users: the setting for it is gone. The Settings page has six tabs instead of eleven.
- Acknowledge a failed job, or all of them: the red count goes for every user. The Jobs table shows errors in full and fits its page.
- Mount and eject ISO images from the console.
- Clone is a tab of the VM page.
- Detach a SATA or IDE CD-ROM drive of a running VM: it goes at the next start.
- A VM started from the panel gets spare PCIe slots by itself, so disks and network devices can be added while it runs. The button for it is gone.
- Fix Settings on the Optimization page (was Performance) opens the VM's settings with the suggested changes already chosen, to apply in one save. It also makes disks ready for external snapshots.
- Move a disk on a block device, such as an LVM volume, into a storage pool of files.

- Resume job updates on new activity, flag stale progress and reconnect automatically after network interruptions.

- Set current and maximum RAM independently, select a cluster ISO directly and cancel from any VM creation step.

- Review timestamped job phases, navigate related jobs and retry failed backup verification. Activity shows active jobs and suppresses successful maintenance notifications.
- Filter jobs by status or source, follow active jobs in place and see average transfer rates and estimated time remaining.
- Browse shared storage across hosts, review possible unused disks, start stopped pools and restore missing NFS or directory definitions.

- Cluster Templates with independent flavors, separate host membership and Edit Cluster dialogs, and System health under Administration.
- Shared and host storage pools show used, free and total capacity with a usage meter.

- Choose a guest OS and MB, GB or TB for memory and each new disk. Review settings by section and jump back to edit them before creating the VM.

- Create shared pools from Cluster Storage and verify directory pools such as GFS2 with a temporary file. Host storage still supports individual pools.
- Set one backup and one media pool per cluster. The shared storage table flags missing, stopped, changed and unreachable pools by host.

- Submit VM backups without reloading the VM page. Job progress explains when the worker cannot confirm backup status and is retrying.

- Create an external snapshot or check storage and migrate a VM from the inventory menu. Advanced options remain on the VM page.

- Set a new default cluster, move a cluster to another site or organization, and remove empty branches with confirmation. Create clusters directly in the inventory dialog.
- Manage VM backups from the cluster Backups tab. Tree counts have higher contrast and backup jobs appear as “Backup Virtual Machine”.

- Open Logical for a VM overview and list across the entire cluster, including ungrouped guests.
- Start or shut down guests from the tree. VM overviews show OS and kernel details when the guest agent supplies them.
- See total, online and offline counts on the dashboard. Paused guests and unknown states appear separately.
- Verify or remove individual Molnheim backups in Administration.
- Search all Jobs columns in one field. Inventory job titles describe the action and the timeline shows the details.

- Drag a group onto another group or Logical within the same cluster to move its entire subtree.

- Renaming the default organization, site or cluster keeps its hosts and makes the renamed cluster the destination for new unassigned hosts.

- Move a VM to another group or the logical root of its cluster from the inventory menu.

- Show the connected QEMU guest agent version on VM Overview when available.

- Open the console popup, snapshot form, migration page or settings from a VM’s inventory menu.

- Show a guest OS icon beside the VM name using the agent or configured libosinfo metadata.

- Browse inventory capacity by organization, site and cluster, with individual hosts on the cluster page.

- Keep host connection status and management actions above every server tab.

- Group Overview, Virtual Machines and Backups include all subgroups. Host totals count only hosts with member VMs.

- Rename inventory branches in place. Nonempty VM groups cannot be removed. Create a VM directly in a group or rename a powered-off VM from Settings through Jobs.

- Create nested VM groups in a dialog. Overview shows CPU, resident memory and combined network and disk rates. Rate bars scale to the peak seen on the page.
- Compare pool availability across cluster members in Storage, including ISO and backup pools. Monitor scheduled VM backups by organization or cluster under Backups. Manage Molnheim backups in Administration.

- Right-click Inventory to create an organization, then create sites and clusters in their parent menus. Cluster menus offer VM creation and groups. Right-click a group to assign VMs from its cluster.
- Unassigned hosts join Default / Default / Default. Migration 0022 also moves single-host clusters in the default site and organization when their names match their hosts, placement is balanced and there are no VM groups. Review matching clusters before upgrading, since cluster membership affects live migration and balancing.
- Each cluster separates Physical hosts from Logical VMs. Drag a VM onto a group to assign it or onto Logical to ungroup it without changing hosts.
- Select a cluster for server statistics, VMs, storage, installation media, backups and balancing. The Backups tab links to the full backup history, including deleted VMs.
- Inventory stays visible across server tabs. Open Storage for the selected cluster or server. Search, Alarms and Storage pools leave the main sidebar. Notifications stack upward from the bottom right.
- Inventory collapses independently of the main sidebar. Both sidebars fill the desktop viewport. The compact menu retains the ship logo and keyboard search remains available with Ctrl or Cmd K.

- Administration settings now open one section per horizontal subtab, with a separate URL for each section.
- Navigation badges for active jobs, failed jobs and alarms. Inventory and search moved out of the bottom bar.
- Completion and failure toasts for visible jobs, with shared VM status and grouped maintenance successes.
- Change history in Jobs for synchronous edits, scheduled maintenance and panel backups, including the actor, resource, timing and outcome.
- Collapsible icon sidebar and a top bar with separate administration, API and profile controls.

- Cluster health and N+1 estimates, new VM placement preferences, bulk VM grouping, dashboard chart ranges and compact display density.

- Compact VM, host and cluster tabs, inventory shortcuts and status icons, navigation badges for Jobs and Alarms, and global search with Ctrl/⌘ K.

- Refresh host charts at a selected interval across ranges from 30 minutes to one year.

- Edit profile details, appearance and language on one page.

- Manage clusters, hosts and VM groups in one inventory tree and compare cluster resources.

- Open VMs on Overview and connect to the console on demand.

- Check SQLite rollback compatibility on a private copy during offline updates.

- Manage clusters and browse hosts, VMs, networks and storage in Infrastructure.
- Show each dashboard graph at full width.
- Separate configuration, instance and host metrics, and cluster migration plans in Performance tuning.
- Group user management and security under Administration and promote Storage pools.

- Show console controls across the full width of the Console tab.
- Filter hosts and VMs by inventory branch and balance each cluster independently.
- Update dashboard graphs as filters change and explain VM tuning recommendations.

- Align dashboard events by time, target and message.
- Manage pools by cluster and choose an existing ISO pool.
- Check cluster storage and restrict live migration to cluster peers.
- Open Balance from Performance tuning.

- Warn about unavailable named volumes in the migration preview.
- Open the API reference and Swagger UI from the account section.
- Run and schedule Molnheim backups from the Backups page.
- Name backup targets after their storage pools.
- Default new pool paths to `/var/lib/libvirt/pools/`.
- Manage templates and flavors on one page.
- Compare live host charts, CPU topology and vCPU overcommit.
- Organize hosts by datacenter, customer and cluster.
- Warn about unavailable cluster pools and VM volumes.
- Choose an existing storage pool for ISO uploads.
- Set profile language and appearance, and see job and alarm notifications.
- Review sustained VM load and Windows settings from the navigation bar.
- Choose hosts and configure disks and network adapters in the VM wizard.
- Open consoles automatically and use direct sidebar links.

- Review and acknowledge per-VM tuning suggestions.
- Browse inventory and follow jobs and alarms across pages.
- Review backup protection and host load, and reuse VM permission templates.
- Group VM settings, fit console windows and sort jobs by start or finish time.

- Create VMs in steps and review disks, installation media and host devices.
- Manage flavors from the sidebar and migrate VMs from their action bar.
- Compare host charts and open a console inside the VM page.
- Choose backup pools from the selected host.
- Use Swedish, French or German.

- Pair mobile and desktop apps with revocable device tokens.
- Read host and VM statistics and manage resources through the API.
- Assign power and console access separately for each VM.
- Grant monitoring, event and diagnostic permissions to users or groups.
- View live CPU, memory, disk, network and process statistics.
- Show the active TuneD profile when available.

- Customize the dashboard and pin favorite VMs.
- Track host health, resource history and system events.
- Monitor temperatures, fans, voltages and IPMI health over SSH.
- Receive alerts for host outages, failed backups and expiring certificates.
- Download anonymous diagnostics.
- Save VM notes and compare configurations.
- Schedule starts, shutdowns and guest reboots.
- Review snapshot trees and retention policies.
- Edit cloud-init and download NoCloud images.
- Filter disks and network devices.
- Track bulk job progress.

- Read passwords and the panel key from mounted secrets.
- Verify panel backups before replacing older copies.
- Schedule daily database maintenance.
- Limit container CPU, memory and process counts.
- Check panel status, test hosts and reset passwords from the CLI.

- Use per-host SSH keys for ISO uploads.
- Set refresh intervals for VM states and dashboard totals.
- Check backup availability when opening the Backups tab.
- Configure daily backup retention and preserve nested SSH files.
- Restore previous log and backup mounts during offline rollback.

- Manage Linux KVM hosts from a web browser.
- Register KVM hosts with shared or per-host SSH keys at startup.
- Create, clone, and migrate virtual machines.
- Open VNC and serial consoles.
- Monitor host and VM activity.
- Manage storage, networks, and host interfaces.
- Take snapshots and schedule backups.
- Set user permissions and resource quotas.
- Sign in with LDAP or Active Directory.
- Protect accounts with two-factor authentication.
- Automate VM management through the REST API.
- Deploy Molnheim with Docker Compose.
- Check settings, storage and SSH keys with `molnheim doctor`.
- Configure log rotation and retention.
- Verify backup files before recovery.
- Verify SSH host keys during registration.
- Monitor selected KVM hosts in read-only mode.
- Sign out other browser sessions from the profile.
- Mask credentials in application and audit logs.
- Create the first administrator with a one-time setup token.
- Configure the panel in a single `.env` file.
- Store data in Docker volumes or local directories.
- Deploy a prebuilt image on AMD64 or ARM64.
- Check first login, upgrades and SQLite recovery in Docker tests.
- Switch between a desktop sidebar and a responsive top menu.
- Preview themes and save a personal preference.
- Choose columns and page sizes for hosts and virtual machines.
- Refresh dashboard totals automatically.
- Test SSH connections before saving hosts.
- Check host uptime, kernel, network addresses and key fingerprints.
- Sync verified SSH host changes from the environment.
- Check storage mounts and retry compatible offline updates.
- Choose Catppuccin Latte, Frappé, Macchiato or Mocha.
- View running VMs, online hosts and allocated resources.
- Mark favorite VMs and filter the list.
- See CPU and memory totals for selected VMs.
- Check worker health, job failures, recent activity and free space.
- Download a system health report without credentials or host names.
- Install offline with Docker Compose or Podman.
- Configure separate storage for settings, data, logs and backups.
- Enable built-in HTTPS and trust local certificates.
- Create an SSH key on first startup.
- Back up and restore offline SQLite installations.
- Show build and certificate details in System health.
