<!-- Modified for Molnheim. -->
# Users, Groups, Roles and Permissions

A **permission** is one thing the panel checks, such as *Start and stop virtual machines*. The list is fixed. A **role** is a named set of permissions, a **group** has one or more roles and an inventory, and a **user** has what their groups give. All three are under **Administration → Users and access**.

The panel shows a user only what they may do: tabs, buttons and Administration pages they have no permission for are not there.

## Permissions

**Virtual machines** (they count in the group's inventory, see below):

| Permission | Lets the user |
|---|---|
| See all virtual machines (`view_instances`) | see every VM and host in the lists, as the full inventory does |
| See virtual machine details and statistics (`details_instances`) | open the Overview and Stats tabs, addresses and guest system |
| Start and stop virtual machines (`power_instances`) | start, shut down, power cycle, force off |
| Open virtual machine consoles (`console_instances`) | see the screen and use the keyboard |
| Open consoles without a password (`passwordless_console`) | have the VNC password filled in |
| Mount ISO images (`media_instances`) | insert an ISO image into the VM's CD-ROM drives, or eject it, from the console's CD-ROM menu |
| Edit virtual machine settings and resources (`change_instances`) | change vCPUs, memory, disk size, root password, SSH keys, title and description |
| Add and remove disks and network cards (`hardware_instances`) | add a new disk in a VM storage pool of the host, within the disk quota, delete a disk with its volume, and add and remove cards on the host's networks; also needs editing the VM. A new card gets the network filter of the VM's others |
| Change console settings (`console_settings`) | change the console's type, password and keymap; also needs opening consoles and editing |
| Snapshot, back up, clone (`snapshot_instances`, `backup_instances`, `clone_instances`) | do that; also needs editing the VM (a template is cloned by whoever sees it) |
| Create virtual machines (`create_instances`) | make VMs with **New virtual machine** on the VM list: on the hosts of the group's full inventory, sites and clusters, and in its VM groups. Such a VM has one new disk, one network card and at most an ISO image of the cluster's media pool. It is given to its maker and counts in the quotas. A group without an inventory gives this nowhere |
| Delete virtual machines (`delete_instances`) | delete the VM, with its disks when chosen |
| Edit templates (`edit_templates`) | edit and delete templates, not only clone them |

**Monitoring and account:** change their own password, see host health, read events, download diagnostics.

**Molnheim administration:** change the panel's settings, manage users, read the audit log, manage tags, manage panel backups, see system health.

**Superusers only:** hosts, storage pools, networks (who controls a host can read every disk on it), the full VM creation wizard, existing volumes and other media, host devices, XML, migration, groups and roles, and giving a user a VM.

## Roles and groups

A new installation has these. An update adds those whose name is not taken, without members.

| Group | Role | Inventory |
|---|---|---|
| Users (ticked for a new user) | User: change their password, consoles without a password | the VMs given to each member |
| Virtual machine administrators | Virtual machine administrator: every VM permission | full |
| Auditors | Auditor: VM details, host health, events, audit log | full |
| Template editors | Template editor | the VMs given to each member |
| Panel administrators | Panel administrator: all of Molnheim administration | none |

*Virtual machine operator* and *Console user* are roles without a group, to use in your own.

A group's **inventory** is where its VM permissions count, and the VMs its members see:

- **The virtual machines given to each member:** each user's own VMs.
- **The full inventory:** every VM.
- **Chosen sites, clusters, VM groups and virtual machines:** those, with everything inside them. A VM group includes the groups nested in it. A VM or nested group added later is included, and one that moves out is not. A renamed or moved VM group stays chosen.

Two groups do not mix: someone in *operators of cluster A* and in *Auditors* starts VMs in cluster A and only looks at the others. The [quota](configuration.md) of a user limits the VMs given to them, not those they reach through a group's inventory.

A **group's quota**, on its form, limits what its VMs may have together: those of its inventory, or without one those given to its members. Each member's own quota counts too. An empty field is no limit.

A role can **require two-factor sign-in**. Its users set up a one-time code before they can use the panel or the API. This works only while two-factor sign-in is on in **Settings → Login**, where it can also be asked of all administrators or everyone. Any user can set up a code on their profile.

A user's **last day of access**, on their form, suits a consultant. The day after, the user is signed out and blocked and their API tokens and passkeys are deleted. Unblocking them takes the date away. It does not apply to superusers.

**What may this user do?** in the user list's menu shows the user's rights on each VM and which group or setting gives each, where they may create VMs, and their panel permissions.

## A VM given to a user

A superuser gives a VM on its **Settings → Users** tab or on the user's profile, with a role. The role's VM permissions are copied to that user's rights on that VM: later changes of the role do not change them, **Edit rights** does. A VM can be given to any number of users.

## User managers

*Manage users* is not superuser. Its holder creates, edits, blocks and deletes users and resets passwords, but never touches a superuser, their own account, or a user with more access than they have. They put users only in groups they are in, or in groups whose permissions they all have. Resetting a password lets them sign in as that user, and so reach the VMs given to that user. A block or a reset also ends the user's sessions and deletes their API tokens, passkeys and, if they can sign in with a password, the single sign-on accounts they connected: someone who took the account over has no way back in.

*Change the panel's settings* is not superuser either, but close to it: its holder can turn two-factor sign-in off for everyone, and set the mail server through which one-time code links are sent. Give it only to those you would trust with that.

## Updating from VM roles

Each group that had permissions gets a role of the same name with exactly those. VM roles become roles. Users keep their own permissions (**Extra permissions for this user** on their form), the rights on their VMs and the template editor mark. Nobody gains or loses access.

## Who may do what

| Action on a VM | Superuser | User with access | Right needed (a flag on the VM, or the permission) | `view_instances` only |
|---|---|---|---|---|
| Create a VM | ✅ | ✅ | `create_instances`, by a group with an inventory | ❌ |
| See the VM (list, detail) | ✅ | ✅ | — | ✅ |
| Start, shut down, power cycle, force off | ✅ | ✅ | `is_power` / `power_instances` | ❌ |
| Open the console (noVNC or, when it is on, the serial console; `.vv` file for virt-viewer, VDI URL) | ✅ | ✅ | `is_console` / `console_instances` | ❌ |
| Resize CPU/memory/disk, set root password, add SSH key, change title/description | ✅ | ✅ | `is_change` / `change_instances` | ❌ |
| Change console settings (type, VNC password, keymap) | ✅ | ✅ | `is_change`, `is_console` and `is_vnc`, with [limits](#console-settings) | ❌ |
| Snapshots | ✅ | ✅ | `is_change` and `is_snapshot` / `snapshot_instances` | ❌ |
| Clone | ✅ | ✅ | `is_change` and `is_clone` / `clone_instances` (templates: viewing the template is enough) | templates only, with `instances.clone_instances` |
| Delete the VM, with its disk files when chosen | ✅ | ✅ | `is_delete` / `delete_instances` | ❌ |
| Add a new disk, delete a disk, add and remove network cards | ✅ | ✅ | `is_change` and `is_hardware` / `hardware_instances` | ❌ |
| Attach, edit and detach volumes; CD-ROM drives (mounting an ISO image: `is_media` / `media_instances`) | ✅ | ❌ | — | ❌ |
| Edit network interfaces, host devices (PCI/USB), boot options, vCPU hotplug, autostart, guest agent, video, RNG, TPM, crash and hang action, disk I/O limits, free unused space (fstrim), suspend/resume, migrate, disk moves, protection, raw XML, owners | ✅ | ❌ | — | ❌ |
| Set tags (owners and `view_instances` see them) | ✅ | ❌ | — | ❌ |
| Backups: back up (within the backup quota), restore over the VM or as a new VM (within the VM quota), into and from targets open to VM owners | ✅ | ✅ | `is_change` and `is_backup` / `backup_instances` | ❌ |
| Delete a backup one took by hand (not a schedule's) on a target open to VM owners | ✅ | ✅ | `instances.backup_instances` (ownership not needed) | ❌ |
| Verify a backup; restore one of its disks as a new volume | ✅ | ❌ | — | ❌ |
| Backup targets and schedules | ✅ | ❌ | — | ❌ |

## Templates

A template VM is changed (resize, root password, SSH keys, title and description, snapshots) only by superusers and by template editors (the `edit_templates` permission, or `is_staff`, which LDAP sets) with the change right, deleted only by superusers and template editors with the delete right, and backed up only by superusers. Others keep view, console and power (power on and power cycle of a template are refused with a warning). Cloning a template needs only view access and `instances.clone_instances`.

## Console settings

The listen address, and removing the password of a console that listens beyond localhost, are a superuser's. Nobody changes the console settings of a template.

## Other rules

- Only superusers choose disk names and MAC addresses when cloning; for other users the server derives them.
- `is_staff` gives no access to VMs and does not reveal console settings or VNC passwords by itself.
- A VM an administrator paused stays paused for its owners: their power actions on it are refused.
- A protected VM (a superuser's setting on its Settings tab) is neither deleted nor restored over, by anyone, until the protection is turned off.
- The VM list's bulk start, shut down, force off and snapshot follow the rows above for each chosen VM (templates take no bulk snapshot); bulk tagging is a superuser's.
- The Jobs page shows a user the jobs they started; superusers see every job. Whoever sees a failed job can acknowledge it. It is then no longer counted in red, for any user.
- Finding VMs by IP or MAC address searches a user's own VMs; superusers and `view_instances` users search every host.
- An API token acts with its user's rights: the API allows what the pages allow, with dedicated backup endpoints reserved for superusers and owner workflows available through the feature catalog.
- On VM pages, users without ownership or `view_instances` get **404** (the VM's existence is not revealed), and users who can see a VM but lack the right for an action get **403**. Superuser-only pages answer **403** to everyone else; the console page answers **403** both for a missing VM and for a VM the user may not open.
