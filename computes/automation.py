"""Opt-in cluster policies. Never infer a stopped VM from a missing host."""
import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone
from django.utils.translation import gettext_noop
from libvirt import VIR_DOMAIN_SHUTOFF_CRASHED, VIR_DOMAIN_XML_INACTIVE, libvirtError
from lxml import etree

from instances.models import HostSample
from operations import claims, jobs
from vrtManager.instance import HOST_DEVICES
from . import focus
from .apart import Apart
from .balance import propose
from .models import Cluster
from .reach import Reach

logger = logging.getLogger(__name__)


def eligible(vm):
    return not (vm.is_template or vm.protected or vm.compute.maintenance or vm.compute.read_only)


def safe_destination(vm, target, reach):
    if reach.refusal(vm, target) or vm.proxy.instance.snapshotNum(0):
        return False
    trees = [etree.fromstring(vm.proxy.instance.XMLDesc(flag)) for flag in (0, VIR_DOMAIN_XML_INACTIVE)]
    for tree in trees:
        if tree.xpath(HOST_DEVICES) or tree.xpath("devices/interface[not(@type='network') or not(source/@network)]") or tree.xpath(
                "os/nvram | devices/tpm | devices/filesystem | devices/hostdev"):
            return False
        for disk in tree.findall("devices/disk"):
            if disk.get("device") == "cdrom" and disk.find("source") is None:
                continue
            if disk.get("type") != "file" or not disk.xpath("source/@file") or disk.find("backingStore/source") is not None:
                return False
    dest = reach._conn(target)
    return not dest.check_migration_networks(vm.proxy, trees)


def pressure(host, now):
    rows = list(HostSample.objects.filter(compute=host, at__gte=now - timedelta(minutes=15))
                .order_by("-at")[:2])
    if len(rows) != 2 or any(not row.online or row.memory is None or "hardware" in row.warnings for row in rows):
        return None
    if all(row.memory >= 85 for row in rows):
        return "high"
    if all(row.memory <= 65 and row.cpu is not None and row.cpu < 80 for row in rows):
        return "low"
    return None


def move_candidate(hosts, guests, loads, room, sizes, now):
    levels = {pk: pressure(host, now) for pk, host in hosts.items()}
    reach = Reach(None)
    candidates = []
    for vm in guests:
        if levels.get(vm.compute_id) != "high" or not eligible(vm) or vm.remote_restart is False or not vm.info or vm.info[0] != 1:
            continue
        targets = {pk for pk, host in hosts.items() if levels[pk] == "low"
                   and room[pk] - vm.info[1] >= sizes[pk][0] // 10
                   and safe_destination(vm, host, reach)}
        if targets:
            candidates.append((vm.pk, vm.compute_id, vm.info[2], vm.info[3], targets))
    moves, _ = propose(loads, candidates, room, sizes, Apart.read())
    return moves[0] if moves else None


def evaluate(cluster, owner, now):
    from .views import read_fleet

    config = cluster.automation.copy()
    members, hosts, guests, loads, room, sizes = read_fleet(cluster=cluster)
    tick = int(now.timestamp())
    recent = tick - config.get("checked", 0) <= 600
    previous = set(config.get("running", [])) if recent else set()
    config.update(checked=tick, running=[], status=gettext_noop("No action needed"))
    if not members or len(hosts) != len(members) or any(h.maintenance or h.read_only for h in members):
        config["status"] = gettext_noop("Paused · unavailable, read-only or maintenance host")
        return config
    if any(not guest.info for guest in guests):
        config["status"] = gettext_noop("Paused · incomplete VM inventory")
        return config
    if config.get("recover"):
        elsewhere = {vm.pk for vm, _answer in focus.crashing(cluster, members)} if len(members) > 1 else set()  # computes.rescue starts those again
        for vm in guests:
            if not eligible(vm) or not vm.info or vm.pk in elsewhere:
                continue
            identity = f"{vm.compute_id}/{vm.pk}/{vm.uuid}"
            if vm.info[0] == 1:
                config["running"].append(identity)
            elif vm.info[0] == 5 and identity in previous and vm.state_and_reason == (5, VIR_DOMAIN_SHUTOFF_CRASHED):
                if tick - config.get("last_restart", 0) < 1800:
                    config["status"] = gettext_noop("Crash restart limit reached · review VM")
                    continue
                jobs.submit("instance.recover_crash", owner, {"instance": vm.pk, "policy": cluster.pk},
                            f"recover-{cluster.pk}-{vm.pk}-{tick // 300}")
                config.update(last_restart=tick, status=gettext_noop("Crash recovery queued"))
    if (config.get("balance") and len(hosts) > 1 and tick - config.get("last_move", 0) >= 1800
            and config.get("last_restart") != tick):
        move = move_candidate(hosts, guests, loads, room, sizes, now)
        if move:
            vm, source, target = move
            jobs.submit("instance.auto_balance", owner, {"instance": vm, "source": source, "target": target,
                                                        "policy": cluster.pk, "live": True, "running_only": True},
                        f"balance-{cluster.pk}-{tick // 1800}")
            config.update(last_move=tick, status=gettext_noop("Live migration queued"))
    return config


def run():
    now = timezone.now()
    for cluster in Cluster.objects.exclude(automation={}):
        try:
            check_policy(cluster, now)
        except Exception:
            logger.exception("Could not check automation for cluster %s", cluster.pk)


def check_policy(cluster, now):
    policy = cluster.automation
    if not (policy.get("recover") or policy.get("balance")) or now.timestamp() - policy.get("checked", 0) < 300:
        return
    owner = get_user_model().objects.filter(pk=policy["owner"], is_superuser=True, is_active=True).first()
    try:
        if owner:
            updated = evaluate(cluster, owner, now)
        else:
            updated = dict(policy, status=gettext_noop("Paused · administrator unavailable"), running=[])
    except (libvirtError, claims.Busy, jobs.SubmissionConflict):
        logger.warning("Cluster %s automation check failed", cluster.pk, exc_info=True)
        updated = dict(policy, status=gettext_noop("Check failed or VM busy"), checked=int(now.timestamp()))
    Cluster.objects.filter(pk=cluster.pk, automation=policy).update(automation=updated)
