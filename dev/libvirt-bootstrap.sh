#!/bin/sh
# Makes this machine a KVM host for Molnheim: installs QEMU, libvirt and the
# host tools the panel uses, and starts libvirt. The panel comes in over SSH,
# so nothing here listens on the network.
#
#   sudo sh dev/libvirt-bootstrap.sh
#
# openSUSE and SLES, Debian and Ubuntu, and the RHEL family (RHEL, CentOS
# Stream, Rocky Linux, AlmaLinux, Fedora, openEuler).

say() { printf ' * %s\n' "$*"; }
fail() { printf ' * ERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "Run it as root, for example with sudo"
[ -r /etc/os-release ] || fail "There is no /etc/os-release: install QEMU and libvirt yourself"
. /etc/os-release

# what it cannot do without, then what only a part of the panel needs:
# UEFI and TPM, shut-off guests, the BMC, sensors and disk health
case " $ID ${ID_LIKE:-} " in
    *" suse "* | *" opensuse "* | *" sles "*)
        install() { zypper -n install -l "$@"; }
        needed="qemu-kvm libvirt libvirt-client"
        wanted="qemu-ovmf-x86_64 swtpm python3-libguestfs ipmitool sensors smartmontools dmidecode" ;;
    *" debian "* | *" ubuntu "*)
        export DEBIAN_FRONTEND=noninteractive
        apt-get update || fail "apt-get update failed"
        install() { apt-get install -y "$@"; }
        needed="qemu-system-x86 qemu-utils libvirt-daemon-system libvirt-clients"
        [ "$(uname -m)" = x86_64 ] || needed="qemu-system qemu-utils libvirt-daemon-system libvirt-clients"
        wanted="ovmf swtpm-tools python3-guestfs ipmitool lm-sensors smartmontools dmidecode" ;;
    *" rhel "* | *" fedora "* | *" centos "* | *" openEuler "*)
        install() { dnf -y install "$@"; }
        needed="qemu-kvm libvirt"
        [ "$ID" != openEuler ] || needed="qemu libvirt"
        wanted="edk2-ovmf swtpm swtpm-tools python3-libguestfs ipmitool lm_sensors smartmontools dmidecode" ;;
    *) fail "${PRETTY_NAME:-This system} is not one this script knows: install QEMU and libvirt yourself" ;;
esac

say "Installing $needed"
# shellcheck disable=SC2086
install $needed || fail "The packages could not be installed"
missing=""
for package in $wanted; do
    install "$package" > /dev/null 2>&1 || missing="$missing $package"
done

has() { systemctl cat "$1" > /dev/null 2>&1; }

# one libvirtd, or a daemon for each driver: what the system started already, else what it ships
if ! systemctl is-enabled --quiet libvirtd.socket libvirtd.service 2> /dev/null && has virtqemud.socket && has virtstoraged.socket; then
    for driver in qemu interface network nodedev nwfilter secret storage; do
        ! has "virt${driver}d.socket" || systemctl enable --now "virt${driver}d.socket" || fail "virt${driver}d did not start"
    done
elif has libvirtd.socket; then
    systemctl enable --now libvirtd.socket || fail "libvirtd did not start"
else
    systemctl enable --now libvirtd.service || fail "libvirtd did not start"
fi
! has libvirt-guests.service || systemctl enable --now libvirt-guests.service

virsh -c qemu:///system version || fail "libvirt does not answer"
[ -z "$missing" ] || say "Not found, and needed only by a part of the panel:$missing"
say "Done. Let the panel's SSH key in, and add this host in the panel."
