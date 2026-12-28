# Availability

What happens when a host fails, a VM crashes or the power goes, and how to be ready for it. Start with [redundancy groups](#redundancy-groups), then check [readiness](#readiness).

## Cluster availability and balancing

A VM is **redundant** when it is in a **redundancy group**: the panel starts it again when it crashes, and on another host of the group when its host is lost. A VM in no group waits until its host is back. You make the groups on **Infrastructure → Cluster → Availability**, which also holds the rules and what happened when a host was lost. [Readiness](#readiness) checks beforehand whether all of it would work. The cluster's overview says how many of its VMs are redundant and links there. **Balance** keeps automatic balancing and the recommended moves.

Redundant does not mean that the VM runs on without a gap. When its host crashes it stops, and starts again, as after a power cut. After a crash of the VM that takes a minute or two, after the loss of a host the time you set and some minutes more. What the guest had only in memory is gone. How the panel makes sure that no VM runs twice is under [If a host fails](#if-a-host-fails). For planned work nothing stops: VMs move live.

### Redundancy groups

A group has its hosts, its VMs and its own rules. The same hosts can be in several groups, and a VM is in one at most. So two hosts can keep room for the two VMs that must always run, in one group, and start the others only as far as there is room, in another: see [Several groups on the same hosts](#several-groups-on-the-same-hosts).

**New redundancy group** opens at the side of the page, as **Edit** on a group does. It asks four things. **Add or remove VMs** opens the group's list of VMs alone. Beside a VM on the page, the arrows move it to another group of its host and the cross takes it out. You can also drag a VM onto the card of another group, open or not. **VMs in no group** lists the others, each with **Add to group**.

**1. Which hosts take over.** Drag the hosts into the group. Or select a host and then the square, as on a phone, or move it with the arrow keys.

| Kind | Where VMs run | When a host is lost |
| --- | --- | --- |
| **A and B** | On both sides. New VMs are offered the side with the most memory left first, and balancing goes across | Its VMs start on the other side |
| **A, with B standing by** | On A. New VMs are offered its hosts first, and balancing keeps to it | The VMs start on B, and move home when A is back |
| **Any host** | On all of them, there are no sides | Its VMs start on any other host of the group |

An example with four hosts: `kvm1` and `kvm2` are A, `kvm3` and `kvm4` are B. Both hosts of A may then be lost at once, and their VMs start on `kvm3` and `kvm4`. With three hosts, or when it does not matter which one takes over, choose **Any host**.

**2. Which VMs.** **Only those I add** (default), or **All on these hosts**, also those made or moved there later, but not those added to another group. When you make, clone or import a VM on a host of a group, its form asks for the **Redundancy group**: one of the host's, or **None**. A VM can be added or taken out in its own settings too, under **Redundancy**, or several at once in the VM list. In a group with all VMs, **None: left out of the group** leaves one out. A **rule by tag** on the Availability page does the same for all VMs with a tag, such as `production`, names the group when there are several, and can also say that the panel does not move them. A VM's own setting goes before a rule, and a rule before the group.

**3. Room for the VMs.**

* **As far as there is room**: the hosts may be filled, and may differ. When one is lost, its redundant VMs start in the [start order](#power-cuts-and-start-order), and those that do not fit wait. The VMs of groups that always keep room get theirs first.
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
* Standing by is no lock: you can still start or move a VM to B by hand. The page then says how many VMs are there, and **Balance** offers to move them home.
* **A VM belongs to the group it was added to**, or was in with all others on its hosts, also when it is moved. Balancing and maintenance keep a redundant VM on the hosts of its group. If you migrate one to another host by hand, the form warns you: it is not redundant there. Its badge then says **Outside its redundancy group**, **Health** lists it, and **Balance** offers to bring it back. When its group is deleted, or its host is taken out of the group, the VM is in none.
* **The panel does not move it**, in a VM's settings, keeps the VM where it is, for balancing and maintenance. That has nothing to do with redundancy: if it is redundant and its host is lost, it still starts on another.
* A host without a working BMC is marked while you place the hosts: if it is lost, you start its VMs elsewhere yourself.
* A host that leaves the cluster leaves its groups. A group that has no hosts left to take over is removed.
* The wizard for a new cluster can make one group with all VMs on its hosts.
* Clusters from before had a policy instead. High availability became a group **Any host** with all VMs that always keeps room. Capacity scaling became one, as far as there is room, where VMs had remote restart turned on, with those VMs in it.

A badge by the VM's name shows administrators where it stands: **Redundant**, **Redundant, not ready** with what is missing when you point at it, **Outside its redundancy group**, or **Stays on its host**. It opens the setting. The VM list can show the same in a column, under **Display**, and filter by it.

**Its disks elsewhere.** Every 15 minutes, and soon after a change here, the panel looks on each host that a VM may start again on for the VM's disks and networks. Each disk must be there, on storage that hosts share, and be the same file: the panel compares the file's number (inode), so an old copy at the same path is not taken for the disk. File systems without lasting numbers, such as CIFS, are compared by path alone. The VM's settings list the answers. When no host has everything, the VM's badge says **Redundant, not ready**, **Health → Needs attention** lists it with the reason, and the event **VM could not start on another host** is sent. The panel looks again right before it starts the VMs of a lost host, and uses only hosts that have everything.

**Which host a VM starts again on** is the one under **It starts again on** in the VM's settings, if you chose one. The VM then starts on no other, and waits when that host cannot take it. While the VM runs on that host itself, or without such a choice, it is a host that its redundancy group allows.

### Several groups on the same hosts

Make a second group with the same hosts, choose its VMs and give it other answers. The form begins with the hosts of the first one. An example with two hosts:

| Group | VMs | Room | When something fails |
| --- | --- | --- | --- |
| **Critical** | `db-01`, `mail-01` | Always kept | On another host at once |
| **Main** | All on these hosts | As far as there is room | On its host first |

* **Room is kept only for the VMs of groups that always keep it.** Several such groups on the same hosts keep it together: the VMs of all of them fit at once. A VM of another group, or of none, may take what is left, and after a crash it is not started on a host where it would take kept room.
* When a host is lost, the VMs of groups that keep room get their place first. The others follow, in the start order.
* **All on these hosts** can be said by one group of a host. It then has all VMs that are in no other.
* A host is lost for all its groups at once: it is switched off. So the shortest time under **A host is lost after** counts, and the other group's card says so. **Move the VMs back by itself** goes by each VM's group.
* The sides may differ. With A and B the other way round in the second group, each host stands by for the VMs of the other.
* A host at the DR site of one group is at the DR site of all its groups, since no VM is to run there.
* What is done with VMs in no group, when they crash, follows the groups of their host: they start again if one of these says so. A frozen one is forced off only when all of them do that.

With several groups on the page, each is one line that opens to its picture. **Room on the hosts** above them counts all groups together: what is in use on each host, what is kept for which group, and what the other groups may need there at most when a host or side is lost.

### Placement rules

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

### Protection

**Backups → Protection** on a cluster's page shows for each VM, side by side, its last backup, its schedules, whether it is redundant and its number in the start order. Choose above the table to see only the VMs that lack one of them. **Look at these** are those whose backup is missing, overdue or without a schedule, or that would not start on another host now; the rest is a choice, not a fault. **Backups → Protection** in the main menu shows the same for an organization, a VM group or for all.

Tick VMs to add them to a backup schedule or a snapshot schedule, or to give them a number in the start order. A schedule that is for a VM group, a tag or a host is not offered: it chooses its VMs by itself. A VM has the same under **Protection** in its menu, with a link to each schedule it is in, or to a new one with the VM chosen. **Details** of a VM tell why its backup is overdue or why it is not redundant, and lead to where it is set right.

### Resource pool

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

A VM that is being made counts from the moment its job is asked for, with its new disks or those of a VMware export. Of two that would both fit alone, the second is refused.

**What if** tries more VMs, more hosts or one host less, and tells how many VMs fit, where, and whether every host could still be lost. Nothing is changed.

A redundancy group that **always keeps room** refuses more in every mode: also a rule, a tag or a VM group that would make more VMs redundant than it has room for.

**Storage.** Disks grow as they are written to. The page shows what the disks of each storage pool may grow to, read every half hour. With a number under **Disks may grow to**, a new or larger disk is refused once all disks of the pool could grow to more than that percentage of it. 150 is usual; 0 never refuses. What is done past the panel, as with `virsh`, cannot be refused, but it is counted.

### Recovery plan

**Availability → Recovery plan** of a cluster is written for the day the panel may be down too: the hosts with their addresses and BMCs, which hosts take over, the VMs in start order with their newest backup, where the backups are, and the steps when everything was off, a host is lost or a VM's disks are. **Print** it, or **Download** it as one file, and keep it where you reach it without these hosts. It has logins but no passwords. It is as of the day it was made: print it anew when hosts, VMs or backups have changed. **E-mail** sends it by itself each month, and about an hour after the last change of hosts, redundancy groups, start order or backup targets. Choose a mailbox that is not on these hosts.

### Readiness

**Availability → Readiness** of a cluster asks, when you press **Check now**, all that a failover, a power cut or a restore will need, and lists what to fix first:

- whether each host answers, and its BMC, so that a lost host can be switched off
- whether the other hosts reach it over SSH and can tell that it is really gone
- whether its clock agrees with the panel's
- whether there is room for the redundant VMs, and whether another host has their disks and networks, as last looked at
- whether its UPS answers, and its battery is good
- whether each VM has a new enough backup, and the panel too
- whether anybody is told when something happens

- whether a failover was tried for real, and how the last one went

The check runs as a job: you can leave the page while it asks.

Nothing is changed, moved or restarted. **Commands to start with** under a finding look closer or put it right. They are for openSUSE and SLES; RHEL has the same but for `zypper`.

The panel asks again every week by itself. When something that was in order is not any more, the event **Cluster no longer ready to lose a host** tells the notification targets that have it.

When nothing is left to fix, try it for real: [the failover drill](#if-a-host-fails) forces one VM off and starts it on another host. What came of the last ten is on the host's **If this host fails** page.

### Which VMs a schedule is for

Backup schedules and snapshot schedules choose their VMs in the same way: single VMs, every VM in a VM group of the inventory (with the groups inside it), every VM with a tag, or every VM of a host. The form tells which VMs that is now, and which of them another schedule has already. **New VM** tells which schedule will back the VM up, or lets you choose one. The list of schedules warns of one that has no VM now. The last three follow by themselves: a new VM in the group is backed up from the next night. When you rename or move a VM group, they follow; one that is used by any of them cannot be removed. The placement rules and redundancy rules of a cluster choose their VMs in this way too, by VM group or by tag; a placement rule also single VMs. **Edit** changes a rule. When a VM matches several redundancy rules, the first one decides: drag them into order. The page names the VMs that an earlier rule decides about.

### Switching a host off and on

**Power** on a host's page shuts a host down or restarts it, once it is in maintenance and no VM runs on it. It goes over SSH, and the SSH user must be allowed to. A host with a BMC can be switched on there too, and asked to shut down if SSH does not do it. A host switched off this way opens no alarm. There is no schedule for it.

**Find it through the host** in the host's form asks the host over SSH, with `ipmitool` or `ipmiutil`, for the address and the login of its BMC. This also happens by itself when you open **Advanced** and no address is written. The password you write yourself: a BMC does not tell it. The panel still talks to the BMC over the network, because a host that is off or has failed cannot be asked. For that it uses its own `ipmitool`, so switching the power does not need the tools on the host. Give a BMC with an address from DHCP a fixed one.

**Test the BMC** in the host's form tells whether the address, login and password work before you save.

### If a host fails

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

The second row is read over SSH from `/var/lib/libvirt/qemu/nvram` and `/var/lib/libvirt/swtpm`, so the SSH user must be root or may use `sudo` without a password. It is kept in the panel's database, encrypted as the [stored passwords](configuration.md#stored-passwords) are, and deleted when the VM no longer needs it. A TPM can hold the keys of an encrypted disk: guard the panel and its backups accordingly. **Redundancy** in the VM's settings shows what is saved and what is missing.

You do nothing for this but add the VM to a redundancy group. A VM that never started has no such files yet: nothing is missing, and it starts elsewhere as a new one would.

A VM without such a copy takes the TPM of its newest backup, as does one whose backup is newer than the copy. What the guest put in its TPM since is gone, so have the BitLocker recovery key of a Windows VM at hand. A VM with a TPM and neither copy nor backup, a host device, an encrypted disk or a disk that is no file cannot be started elsewhere. Without a copy of its UEFI settings it starts with new ones. It gets a new console password, and no media that the new host does not have. The disks are never copied: they must be on storage that both hosts reach.

The lost host is put in maintenance. **Keep it away from the shared storage when you start it again**, until the panel reaches it: libvirt starts VMs with autostart as soon as the host boots. Once it answers, the panel turns off the autostart of the VMs that moved, tells at once if one runs on both hosts, and offers to remove the old copies. Their disks stay.

The inventory warning triangle identifies an external snapshot limitation detected during host sampling. Open the VM to check its current disk definitions. A qcow2 format alone does not establish a file-backed disk.

Once a day the panel asks this of every host with redundant VMs, while all hosts of the cluster answer and none is in maintenance. **Health → Needs attention** then lists a host with running VMs that fit on no other, and why is behind **See why**. It asks again each hour while there are some. **Acknowledge** hides a host until other VMs of it no longer fit.

## Power cuts and start order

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
