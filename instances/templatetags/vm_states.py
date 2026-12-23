from django import template
from django.utils.crypto import salted_hmac

from accounts.rights import vm_rights
from instances.states import allowed_actions, state_label

register = template.Library()


@register.simple_tag
def vm_state(state):
    """{% vm_state state as label_color %}: label and Bootstrap color."""
    return state_label(state)


@register.simple_tag(takes_context=True)
def vm_actions(context, instance):
    """{% vm_actions instance as actions %}: the actions this user may use now."""
    if not instance.info:
        return set()
    return allowed_actions(context["request"].user, instance, instance.info[0])


@register.simple_tag(takes_context=True)
def vm_may(context, instance):
    """{% vm_may instance as may %}: the user's rights on the VM (accounts.rights.VM_RIGHTS)."""
    return vm_rights(context["request"].user, instance) or frozenset()


@register.filter
def disk_seen(disk):
    """{{ disk|disk_seen }}: the fingerprint of the disk's file as the page
    shows it, which a form sends back; the file is not shown. Keyed: an owner
    cannot try likely paths against it."""
    return salted_hmac("instances.disk_seen", disk["path"] or "", algorithm="sha256").hexdigest()


@register.filter
def next_gib(disk):
    """{{ disk|next_gib }}: the smallest whole number of GiB above the disk's size."""
    return (disk["size"] or 0) // 2**30 + 1


@register.filter
def grows(disk, instance):
    """{{ disk|grows:instance }}: the disk of the next start is the one resize_disk would grow now.
    One replaced since the VM started is not, nor one outside a pool."""
    return disk.get("size") is not None and any(
        now["dev"] == disk["dev"] and now["path"] == disk["path"] for now in instance.disks)


@register.filter
def running_limit(disk, instance):
    """{{ disk|running_limit:instance }}: the running VM's I/O limit of disk, (IOPS, MiB/s, set in the
    XML), when it differs from the next start's the Disks tab shows; else None."""
    running = instance.live_iotune.get(disk["dev"])
    if running is None or running == (disk.get("iops", 0), disk.get("mibps", 0), disk.get("iotune_custom", False)):
        return None
    return running

