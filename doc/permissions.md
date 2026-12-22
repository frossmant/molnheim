<!-- Modified for Molnheim. -->
# Users, Roles and Permissions

Molnheim combines three kinds of access rights:

- **Superuser** (`is_superuser`): full administration — computes, storage pools, networks, interfaces, nwfilters, secrets, app settings, users, and every VM.
- **Global permissions** (Django permissions, set per user or group in the admin pages):
  - `instances.view_instances` — **read-only auditor role**: sees every VM in lists and detail pages, but cannot change them and cannot open their consoles.
  - `instances.clone_instances` — may clone VMs (see the table for which ones).
  - `instances.snapshot_instances` — may create, revert and delete snapshots of VMs they may change.
  - `instances.backup_instances` — may back up the VMs they may change (see the table).
  - `instances.passwordless_console` — the console page fills in the VNC password automatically, and the `.vv` file holds it (ticked by default on the Users page's new-user form; a user made otherwise, such as from LDAP, does not get it).
  - `accounts.change_password` — may change their own password (a local one; LDAP users change theirs in LDAP).
  - `accounts.monitor_hosts` gives read access to all host names, health history, certificate warnings and hardware sensors. Live process details remain administrator-only.
  - `accounts.view_events` shows system alerts and recent audit entries across users, including resource names.
  - `accounts.download_diagnostics` allows downloading the sanitized system report.

## VM roles

In **Settings → Users → Add owner**, choose Viewer, Power operator, Console user or Power and console. These are presets for one user on one VM. Use **Edit rights** to change individual flags. Existing owners retain their power and console access. A viewer can see VM details. All global and group permissions still apply, including cloning visible templates where allowed.

Use **Groups** to grant reusable sets of global permissions. For example, a monitoring group can inspect host health without administrator access. Use separate groups for system events and diagnostics when different people need them. Recheck `GET /api/v1/instances/{id}/access/` when displaying VM controls.

| Action on a VM | Superuser | Owner | Owner flag / permission needed | `view_instances` only |
|---|---|---|---|---|
| Create a VM; the VM report (Excel) | ✅ | ❌ | — | ❌ |
| See the VM (list, detail) | ✅ | ✅ | — | ✅ |
| Start, shut down, power cycle, force off | ✅ | ✅ | `is_power` | ❌ |
| Open the console (noVNC or, when it is on, the serial console; `.vv` file for virt-viewer, VDI URL) | ✅ | ✅ | `is_console` | ❌ |
| Resize CPU/memory/disk, set root password, add SSH key, change title/description | ✅ | ✅ | `is_change` | ❌ |
| Change console settings (type, VNC password, keymap) | ✅ | ✅ | `is_change`, `is_console` and `is_vnc`, with [limits](#console-settings) | ❌ |
| Snapshots | ✅ | ✅ | `is_change` and `instances.snapshot_instances` | ❌ |
| Clone | ✅ | ✅ | `is_change` and `instances.clone_instances` (templates: viewing the template is enough) | templates only, with `instances.clone_instances` |
| Delete the VM, with its disk files when chosen | ✅ | ✅ | `is_delete` | ❌ |
| Disks and media (add, attach, edit, detach, delete volumes; CD-ROM/ISO) | ✅ | ❌ | — | ❌ |
| Network interfaces, host devices (PCI/USB), boot options, vCPU hotplug, autostart, guest agent, video, RNG, TPM, crash and hang action, disk I/O limits, free unused space (fstrim), suspend/resume, migrate, disk moves, protection, raw XML, owners | ✅ | ❌ | — | ❌ |
| Set tags (owners and `view_instances` see them) | ✅ | ❌ | — | ❌ |
| Backups: back up (within the backup quota), restore over the VM or as a new VM (within the VM quota), into and from targets open to VM owners | ✅ | ✅ | `is_change` and `instances.backup_instances` | ❌ |
| Delete a backup one took by hand (not a schedule's) on a target open to VM owners | ✅ | ✅ | `instances.backup_instances` (ownership not needed) | ❌ |
| Verify a backup; restore one of its disks as a new volume | ✅ | ❌ | — | ❌ |
| Backup targets and schedules | ✅ | ❌ | — | ❌ |

## Templates

A template VM is changed (resize, root password, SSH keys, title and description, snapshots) only by superusers and by staff owners with `is_change`, deleted only by superusers and staff owners with `is_delete`, and backed up only by superusers. Other owners keep view, console and power (power on and power cycle of a template are refused with a warning). Cloning a template needs only view access and `instances.clone_instances`.

## Console settings

The listen address, and removing the password of a console that listens beyond localhost, are a superuser's. Nobody changes the console settings of a template.

## Other rules

- Only superusers choose disk names and MAC addresses when cloning; for other users the server derives them.
- `is_staff` gives no access to VMs and does not reveal console settings or VNC passwords by itself.
- A VM an administrator paused stays paused for its owners: their power actions on it are refused.
- A protected VM (a superuser's setting on its Settings tab) is neither deleted nor restored over, by anyone, until the protection is turned off.
- The VM list's bulk start, shut down, force off and snapshot follow the rows above for each chosen VM (templates take no bulk snapshot); bulk tagging is a superuser's.
- The Jobs page shows a user the jobs they started; superusers see every job.
- Finding VMs by IP or MAC address searches a user's own VMs; superusers and `view_instances` users search every host.
- An API token acts with its user's rights: the API allows what the pages allow, with dedicated backup endpoints reserved for superusers and owner workflows available through the feature catalog.
- On VM pages, users without ownership or `view_instances` get **404** (the VM's existence is not revealed), and users who can see a VM but lack the right for an action get **403**. Superuser-only pages answer **403** to everyone else; the console page answers **403** both for a missing VM and for a VM the user may not open.
