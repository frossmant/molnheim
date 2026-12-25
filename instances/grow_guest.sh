# Enlarges the file system mounted at $1 to the free space right after its partition, or its volume group's new space. Run in a guest as root through
# its agent, on its standard input nothing. It says what it did as the last line of its output: "grown", "same", or "no <why>", and why in stderr.
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
no() { echo "no $1"; exit 0; }
has() { command -v "$1" >/dev/null 2>&1; }
source=$(findmnt -nro SOURCE --mountpoint "$1" | head -n 1)
[ -n "$source" ] || no unmounted
kind=$(findmnt -nro FSTYPE --mountpoint "$1" | head -n 1)
source=${source%%\[*}
[ -b "$source" ] || no device
case $kind in
    ext2|ext3|ext4) has resize2fs || no tools ;;
    xfs) has xfs_growfs || no tools ;;
    btrfs) has btrfs || no tools
        [ "$(btrfs filesystem show "$1" | grep -cw devid)" = 1 ] || no several ;;
    *) no kind ;;
esac
# the partition the device is, made as large as it can be; a whole disk is as large already
grow_partition() {
    name=$(basename "$(readlink -f "$1")") at=/sys/class/block/$(basename "$(readlink -f "$1")")
    [ -d "$at/dm" ] && no layers
    [ -d "$at/md" ] && no layers
    [ -r "$at/partition" ] || return 0
    number=$(cat "$at/partition") disk=/dev/$(basename "$(dirname "$(readlink -f "$at")")")
    before=$(cat "$at/size") end=$(($(cat "$at/start") + before))
    # what starts next after it, or the disk's end
    next=$(cat "/sys/class/block/${disk#/dev/}/size")
    for other in "/sys/class/block/${disk#/dev/}/"*/start; do
        [ -r "$other" ] && from=$(cat "$other") && [ "$from" -ge "$end" ] && [ "$from" -lt "$next" ] && next=$from
    done
    [ $((next - end)) -gt 20480 ] || return 0  # 10 MiB: less is not worth a new table
    has sfdisk || no tools
    echo ',+' | sfdisk --no-reread --no-tell-kernel --force -N "$number" "$disk" >&2 || no table
    if has partx; then partx -u --nr "$number" "$disk" >&2; else blockdev --rereadpt "$disk" >&2; fi
    [ "$(cat "$at/size")" -gt "$before" ] || no table
}
if has lsblk && [ "$(lsblk -dnro TYPE "$source")" = lvm ]; then
    has lvextend || no tools
    group=$(lvs --noheadings -o vg_name "$source" | tr -d ' ')
    case $(lvs --noheadings -o segtype "$source" | tr -d ' ') in linear|striped) ;; *) no layers ;; esac
    free=$(vgs --noheadings -o vg_free_count "$group" | tr -d ' ')
    for physical in $(pvs --noheadings -o pv_name -S "vg_name=$group"); do
        grow_partition "$physical"
        pvresize "$physical" >&2 || no table
    done
    now=$(vgs --noheadings -o vg_free_count "$group" | tr -d ' ')
    # only what is new: free space that was there may be kept for snapshots
    if [ "$now" -gt "$free" ]; then lvextend -l "+$((now - free))" "$source" >&2 || no table; fi
else
    grow_partition "$source"
fi
size() { stat -f -c '%b' "$1"; }
before=$(size "$1")
case $kind in
    ext*) resize2fs "$source" >&2 || no resize ;;
    xfs) xfs_growfs "$1" >&2 || no resize ;;
    btrfs) btrfs filesystem resize max "$1" >&2 || no resize ;;
esac
[ "$(size "$1")" -gt "$before" ] && echo grown || echo same
