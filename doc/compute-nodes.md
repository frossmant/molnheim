<!-- Modified for Molnheim. -->
# Adding a Compute Node

A compute node is a KVM host the panel manages. The panel reaches it over SSH, for libvirt, consoles, uploads, hardware readings and power, so only the SSH port has to be open to the panel. A panel on the KVM host itself reaches it over SSH too; one added earlier as Local keeps using libvirt's socket.

## Placement and storage

Choose a datacenter when adding a host. Existing unassigned hosts appear under Default. Use Inventory to assign a customer or cluster. A host without a cluster cannot participate in live migration. Balance considers peers within the same datacenter, customer and cluster. Clearing a VM checkbox keeps it on its current host and recalculates the proposal.

Under Storage pools, select New pool beside a cluster member. For directory, network filesystem and Ceph pools you can apply the same definition to all listed hosts. A local directory on each host does not provide shared storage. Verify the backing storage separately. If a host fails during creation, successful pools remain in place. Check each host before retrying. Use the pool detail page to designate an existing file pool for ISO uploads.

## 1. Install KVM and libvirt

The bootstrap script installs QEMU, libvirt and the tools the panel uses, and starts libvirt. It handles openSUSE and SLES, Debian and Ubuntu, and the RHEL family with Fedora and openEuler. It opens no port:

```bash
curl -fsSL https://raw.githubusercontent.com/frossmant/molnheim/master/dev/libvirt-bootstrap.sh | sudo sh
# or, from a cloned repository: sudo sh ./dev/libvirt-bootstrap.sh
```

- **UEFI, Secure Boot and TPM:** the new VM form offers UEFI, UEFI Secure Boot (with Microsoft's keys, for Windows 11) and a TPM 2.0 only when the host's libvirt finds the UEFI firmware and swtpm: install `ovmf swtpm-tools` (Debian / Ubuntu) or `edk2-ovmf swtpm swtpm-tools` (RHEL family, openEuler) if they are missing.

## 2. Let the panel connect

The panel logs in with its SSH key. It runs in a container, so use the host address even if Docker and KVM run on the same machine.

**In the host's form** (Add host), **Let the panel in** has both steps:

1. Copy the command and run it on the host as the SSH user. It adds the panel's public key to `~/.ssh/authorized_keys`.
2. Press **Read the host's key**. Compare the fingerprint with what the command beside it prints on the host itself, then trust it. The panel writes the key to `config/ssh/known_hosts`. A host whose key has changed is refused. If it was installed again, press **Read the host's key** in its form: it shows the old and the new fingerprint side by side. Compare the new one on the host itself and press **It is the same: replace the old key**.

Then press **Test SSH connection**.

**Or on the command line:**

Run these commands in the directory containing `docker-compose.yml`. Replace `<compute-node-ip>` with the host address. The container creates a key if needed. Verify the host key independently before connecting. On the KVM host console, run `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. Copy the public key from that host through a trusted channel. Confirm its fingerprint matches and put a line such as `192.0.2.11 ssh-ed25519 BASE64_PUBLIC_KEY` in the panel’s `config/ssh/known_hosts`. Use the same address you register. Existing installations should review previously accepted host keys.

New SSH registrations use strict host key checking and run `true` over SSH. If verification or login fails, the wizard, web form and API refuse registration. Startup skips the unverified entry and logs a warning. Fix the trust file or login and restart to retry. The private key used by the panel for authentication is separate from the remote server’s host key.

```bash
docker compose exec -u www-data molnheim cat /var/www/.ssh/id_ed25519.pub
docker compose exec -u www-data molnheim ssh-copy-id root@<compute-node-ip>
docker compose exec -u www-data molnheim ssh root@<compute-node-ip> true   # no password or prompt: ready
```

SFTP uploads of ISO images use the SSH key configured for the host. If an explicitly configured key fails, the upload stops without trying another identity.

### Register hosts at startup

Put the following settings in the deployment’s private `.env` or in the service’s Compose `environment` section. The standard Compose files already load `.env`.

```dotenv
MOLNHEIM_COMPUTES=kvm01=192.0.2.11,kvm02=192.0.2.12
MOLNHEIM_COMPUTES_LOGIN=root
MOLNHEIM_COMPUTES_KEY=id_ed25519
MOLNHEIM_COMPUTES_KEYS=kvm02=kvm02_ed25519
```

The example uses `id_ed25519` for kvm01 and overrides it for kvm02. Omit the last line to share one key. To override several hosts, separate `name=filename` entries with commas. Omit both key settings to use normal OpenSSH key selection.

Place private keys directly in the [configuration mount](install.md#storage) under `ssh/` before startup. For `MOLNHEIM_CONFIG_DIR=./storage/config`, use `./storage/config/ssh/`. The offline kit defaults to `./config/ssh/`. Use dedicated keys that work without a passphrase. Install the matching public key in the remote account’s `authorized_keys`. Keep private key contents out of Git, Compose and environment variables.

Recreate the container after edits. Startup checks selected files and refuses missing keys, links and invalid keys. Missing hosts are added. Existing entries stay unchanged by default. Set `MOLNHEIM_COMPUTES_SYNC=true` to update addresses and logins for matching SSH names at startup. The panel verifies host identity and refuses conflicts. It never removes hosts. Disable sync again before editing those endpoints manually. SSH rules match the configured address, so keep it in sync with the panel. Existing user SSH configuration is preserved. To check selection without connecting, run `docker compose exec -u www-data molnheim ssh -G root@192.0.2.12 | grep identityfile`.

## 3. Root password and SSH keys of shut-off VMs

The panel can set root's password, or add an SSH key, in the disk of a Linux VM that is shut off. The host does that with libguestfs.

It needs only the Python bindings of libguestfs: `python3-libguestfs`, or `python3-guestfs` on Debian and Ubuntu. The panel's SSH user must be root, or allowed to run `python3` by sudo without a password. No service runs on the host and no port is open. If an earlier version had you install gstfsd there, remove it:

```bash
sudo systemctl disable --now molnheim-gstfsd
sudo rm -f /usr/local/bin/gstfsd /etc/systemd/system/molnheim-gstfsd.service /etc/default/molnheim-gstfsd
sudo systemctl daemon-reload
```

Close TCP 16510 in the firewall if you opened it.

A running VM gets its password and keys through its QEMU guest agent instead. On RHEL-family guests, SELinux lets the agent add SSH keys only after `sudo setsebool -P virt_qemu_ga_manage_ssh on` inside the guest.

## 4. Add the compute

Press **Add host** on the panel's Hosts page and enter the host's address and SSH user.

You can test the connection before saving the compute. After saving, administrators can open **Diagnostics** from the host overview. Select **Check Linux host over SSH** to retrieve the kernel version, uptime and interface addresses.

If libvirt warns `Host SMBIOS information is not available`, install `dmidecode` (`apt-get`, `dnf` or `zypper install -y dmidecode`) and restart `libvirtd` (`virtqemud` on the RHEL family 10).

## Import a VM from VMware

Export the VM in vSphere as an OVF or OVA template, after it is shut down there. Put the OVA, the OVF with its disks, or a single VMDK in a storage pool of the host: upload an OVA or VMDK to the media pool, download it from an address, or copy the files into the pool's folder. Then choose **New virtual machine**, the host, and **Import a VM from VMware**.

The panel reads the name, processors, memory, disks, network cards and firmware from the export, and you can change them. The host converts the disks to qcow2 with `qemu-img`; the export stays as it is. The disks and network cards start as SATA and e1000e, which guests know without another driver. Once the guest has VirtIO drivers, Health tells how to change to them. Snapshots, encrypted disks and disks packed with gzip are not imported. A disk that names other files of the host is refused.

## Read-only hosts

Set `MOLNHEIM_READ_ONLY_HOSTS=192.0.2.11,kvm02.example.com` and recreate the container. Use the exact registered addresses, including every alias you use. This applies to all users, including administrators. Molnheim opens read-only libvirt connections and blocks interactive consoles, ISO uploads and guest credential changes. Inventory and panel metadata remain available. Some operations that require privileged XML may also be unavailable. Use a restricted account on the KVM host for independent enforcement.

## Migration

- **Shared storage:** define it as a storage pool on every host. A VM migrates when its disk, backing and ISO files and block devices are volumes of the destination's pools.
- Named volumes can migrate live when the same pool and volume resolve to the same shared data on both hosts. Matching names alone do not prove this. Molnheim offers disk copying for file sources with a path. Changing a disk reference does not move its data.
- **Without shared storage:** after choosing the destination, the **Disks** list shows each disk and the destination pools that can take a copy (directory, filesystem and NFS pools; a pool with a file of the same name refuses it); a disk on storage both hosts share can stay there. Plain raw or qcow2 disks without a backing file are copied, through the destination's migration port range (49152-49215 by default). **Delete the source files of copied disks** removes them after the migration, unless another VM or volume uses them.
- **Shut-off VMs:** a shut-off VM moves offline, with its NVRAM file (UEFI). When its disks are copied or it has a TPM, it is started paused for the migration instead (its CPUs never run) and shut off on the destination.
- **Hosts that differ:** the Computes page's box above the hosts names a host that lacks an active network, a network filter or a secret the VMs of another host use, or has a filter of that name with other rules: the migration check refuses moving those VMs there.
- **Address:** a migrating VM goes to the destination's address on the Computes page; for a dedicated migration network, set the compute's **Migration address** on its edit page.
- **Bandwidth:** **Settings → Jobs and history** gives libvirt a limit in MiB/s, so a migration leaves room for the VMs' own traffic. It applies to the memory transfer until the final switchover and to each copied disk on its own (two disks may take twice it); a shut-off VM's UEFI variables file is not limited. 0 leaves libvirt's default, no limit unless one was set on the host.
- **Encryption:** QEMU sends a VM's memory and copied disks in the clear. With **Encrypt migrations (TLS)** ticked on both hosts' edit pages (Advanced), it sends them over TLS. Each host then needs:
  - QEMU's certificates from one CA in `/etc/pki/qemu`: `ca-cert.pem`, `server-cert.pem`, `server-key.pem`, `client-cert.pem` and `client-key.pem`
  - readable by QEMU: owner `root`, group the one QEMU runs as (`qemu` on the RHEL family and openSUSE, `kvm` on Debian and Ubuntu), keys `0640`
  - a server certificate naming the host's migration address (or the address the panel reaches it at) as it is written there, a name or an IP

  A host without them refuses the migration before anything moves: `Unable to access credentials /etc/pki/qemu/ca-cert.pem`.
