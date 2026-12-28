#!/usr/bin/env python3
"""A panel full of invented hosts and VMs, to look at and to take the website's pictures of (dev/pictures.py).

    python dev/demo.py /tmp/demo            fills a new folder and serves it on http://127.0.0.1:8123
    python dev/demo.py /tmp/demo --lost     the same with a host that was lost

Sign in as demo, password demo. The hosts are libvirt's test driver: nothing is connected to, and the database of this checkout is not used.
Every name in it is invented. Keep it so: the pictures are published."""
import argparse
import json
import math
import os
import random
import sys
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

ROOT = Path(__file__).resolve().parent.parent
GIB = 2**30
FLEET = {
    ("Drakkar Systems", "Bergen", "Production"): {"ber-prod-01": "web-01 files-01 db-01 web-03 build-01 mail-02", "ber-prod-02": "web-02 mail-01 cache-01 db-02 files-02 cache-02", "osl-dr-01": "", "osl-dr-02": ""},
    ("Drakkar Systems", "Bergen", "Staging"): {"ber-stag-01": "build-02 web-04 db-03 mail-03", "ber-stag-02": "cache-03 build-03 files-03", "ber-stag-03": "web-05 build-04 cache-04 web-06"},
    ("Drakkar Systems", "Tromsø", "Recovery"): {"tro-reco-01": "files-04 mail-04 db-04 web-07 build-05", "tro-reco-02": "cache-05 mail-05 files-05 web-08"},
    ("Longship Retail", "Aarhus", "Stores"): {"aar-stor-01": "web-09 mail-06 cache-06 build-06 db-05", "aar-stor-02": "files-06 build-07 mail-07 web-10", "aar-stor-03": "cache-07 mail-08 db-06 files-07 web-11"},
    ("Midgard Labs", "Uppsala", "Research"): {"upp-rese-01": "db-07 build-08 mail-09 cache-08 files-08", "upp-rese-02": "web-12 cache-09 build-09 db-08 mail-10"},
}
GROUPS = {"web": "Web", "db": "Databases", "files": "Storage", "mail": "Mail", "cache": "Web", "build": "CI"}
SIZES = {"web": (4, 8), "db": (8, 32), "files": (2, 8), "mail": (4, 12), "cache": (6, 24), "build": (8, 16)}  # vCPUs, GiB
BUSY = {"db-05": 95, "cache-07": 84, "build-08": 79, "build-02": 71}  # percent; the others are calmer
LOST = "ber-stag-03"
SENSORS = """@sensors
coretemp-isa-0000
Package id 0:  +57.0°C  (high = +86.0°C, crit = +96.0°C)
Core 0:  +56.0°C  (high = +86.0°C, crit = +96.0°C)
Core 1:  +57.0°C  (high = +86.0°C, crit = +96.0°C)
Core 2:  +55.0°C  (high = +86.0°C, crit = +96.0°C)
@modules
== eth0
        Module temperature                        : 55.11 degrees C / 131.20 degrees F
        Module temperature high warning threshold : 73.00 degrees C / 163.40 degrees F
== eth1
        Module temperature                        : 74.50 degrees C / 166.10 degrees F
        Module temperature high warning threshold : 73.00 degrees C / 163.40 degrees F
@ipmitool
FAN3 | 5700.000 | RPM | ok
VCCP | 1.850 | Volts | ok
@arrays
md0 : active raid1 sdb1[1] sda1[0](F)
      976630464 blocks super 1.2 [2/1] [_U]
"""
DISKS = {"nvme0": {"model_name": "Example NVMe 1TB", "smart_status": {"passed": True}, "temperature": {"current": 44}, "power_on_time": {"hours": 2839},
                   "nvme_smart_health_information_log": {"critical_warning": 0, "percentage_used": 7, "available_spare": 100, "available_spare_threshold": 10, "media_errors": 0}},
         "sda": {"model_name": "Example HDD 4TB", "smart_status": {"passed": True}, "rotation_rate": 5400, "temperature": {"current": 38}, "power_on_time": {"hours": 41200},
                 "ata_smart_attributes": {"table": [{"id": 5, "name": "Reallocated_Sector_Ct", "value": 100, "raw": {"value": 0}}, {"id": 197, "name": "Current_Pending_Sector", "value": 100, "raw": {"value": 8}}]}}}


def set_up(folder):
    """Django with a database in the folder, whatever the environment says of a real one."""
    for name in list(os.environ):
        if name.startswith("MOLNHEIM_"):
            del os.environ[name]
    os.environ.update(SECRET_KEY="a demo has no secrets", DJANGO_SETTINGS_MODULE="molnheim.settings", MOLNHEIM_LOG_FILE=str(folder / "molnheim.log"), TZ="UTC")
    home = folder / "home"  # the key a host lets in is read there
    if not home.exists():
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh" / "id_ed25519.pub").write_bytes(Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH) + b" demo\n")
    os.environ["HOME"] = str(home)
    sys.path.insert(0, str(ROOT))
    import django
    from django.conf import settings

    settings.DATABASES["default"].update(ENGINE="django.db.backends.sqlite3", NAME=str(folder / "db.sqlite3"))
    settings.DEBUG, settings.ALLOWED_HOSTS = False, ["127.0.0.1"]
    django.setup()
    import molnheim.bootstrap_icons  # noqa: F401 (it reads the icons of the checkout)

    settings.BASE_DIR = folder  # what the panel writes from here on


def size_of(vm):
    return SIZES[vm.name.split("-")[0]]


def domain(vm):
    """The VM as libvirt has it: a few have what the Health page finds."""
    cpus, memory = size_of(vm)
    old = vm.name in ("web-01", "files-01")
    media = "<disk type='file' device='cdrom'><driver name='qemu' type='raw'/><source file='/srv/iso/debian-13.iso'/><target dev='sda' bus='sata'/><readonly/></disk>" if vm.name == "web-01" else ""
    agent = "" if vm.name == "files-01" else "<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0' state='connected'/></channel>"
    return f"""<domain type='test' xmlns:test='http://libvirt.org/schemas/domain/test/1.0'><name>{vm.name}</name><uuid>{vm.uuid}</uuid><memory>{memory << 20}</memory><vcpu>{cpus}</vcpu>
<os><type arch='x86_64' machine='q35'>hvm</type></os><devices><disk type='file' device='disk'><driver name='qemu' type='qcow2'/><source file='/srv/vm-disks/{vm.name}.qcow2'/><target dev='vda' bus='virtio'/></disk>{media}
<interface type='network'><mac address='52:54:00:00:{vm.pk % 256:02x}:01'/><source network='default'/><model type='{"e1000" if old else "virtio"}'/></interface>{agent}<graphics type='vnc'/>
</devices><test:runstate>1</test:runstate></domain>"""


def node(host):
    ports = "".join(f"<interface type='ethernet' name='eth{n}'><start mode='onboot'/><mac address='aa:bb:cc:dd:{host.pk:02x}:0{n}'/><mtu size='1500'/></interface>" for n in range(3))
    disks = "".join(f"<volume type='file'><name>{vm.name}.qcow2</name><capacity>{120 * GIB}</capacity><allocation>{60 * GIB}</allocation><target><path>/srv/vm-disks/{vm.name}.qcow2</path><format type='qcow2'/></target></volume>" for vm in host.instance_set.all())
    pools = "".join(f"<pool type='dir'><name>{name}</name><capacity>{size << 40}</capacity><allocation>{size << 39}</allocation><available>{size << 39}</available><target><path>/srv/{name}</path></target>{disks if name == 'vm-disks' else ''}</pool>"
                    for name, size in (("vm-disks", 4), ("iso", 1), ("backup", 8)))
    return f"""<node><cpu><mhz>3200</mhz><model>x86_64</model><active>64</active><nodes>2</nodes><sockets>1</sockets><cores>16</cores><threads>2</threads></cpu><memory>{256 << 20}</memory>
{''.join(map(domain, host.instance_set.filter(is_template=False)))}<network><name>default</name><bridge name='br0'/><forward mode='bridge'/></network>{ports}{pools}</node>"""


def pretend(folder, lost):
    """Hosts of libvirt's test driver in place of real ones, and answers of BMCs and SSH that nobody is asked for."""
    import libvirt

    import computes.bmc
    import computes.hardware
    import computes.rescue
    import computes.sensors  # noqa: F401 (it reads the hosts' hardware, as the dashboard)
    import computes.views
    import instances.dashboard  # noqa: F401
    import networks.map
    import vrtManager.connection as connection
    from computes import ready
    from computes.models import Compute
    from instances import vmware
    from instances.tests.test_vmware import OVF
    from molnheim.tests.test_browser import CAPABILITIES
    from vrtManager.create import wvmCreate
    from vrtManager.storage import wvmStorages

    nodes, opened, real = folder / "nodes", {}, libvirt.open
    nodes.mkdir(exist_ok=True)
    for host in Compute.objects.all():
        (nodes / f"{host.hostname}.xml").write_text(node(host))

    def connect(self):
        if self.host not in opened:
            opened[self.host] = real(f"test://{nodes / self.host}.xml")
        return opened[self.host]

    connection.wvmConnection._wvmConnection__connect_socket = connect
    libvirt.virDomain.interfaceAddresses = lambda self, *_args: {}
    plain, status = libvirt.virNetwork.XMLDesc, Compute.status
    libvirt.virNetwork.XMLDesc = lambda self, flags=0: plain(self, 0)
    asked = status.func if hasattr(status, "func") else status.fget
    Compute.status = property(lambda host: False if lost and host.name == LOST else host.__dict__["_status_set"] if "_status_set" in host.__dict__ else asked(host),
                              lambda host, value: host.__dict__.__setitem__("_status_set", value))
    for target, name, value in (
        (connection.wvmConnect, "get_dom_cap_xml", lambda *_args, **_more: CAPABILITIES), (connection.wvmConnect, "get_nwfilters", lambda *_args: []),
        (connection.wvmConnect, "get_secrets_info", lambda *_args: []), (wvmStorages, "get_secrets_info", lambda *_args: []),
        (wvmCreate, "get_firmwares", lambda *_args: ["BIOS", "UEFI", "UEFI Secure Boot"]), (wvmCreate, "get_machine_types", lambda *_args: ["q35"]),
        *((module, "enabled", lambda host: host.name == "ber-prod-01") for module in list(sys.modules.values()) if getattr(module, "enabled", None) is computes.hardware.enabled),
        (computes.views, "CONN_SSH", 4), (computes.views.diagnostics, "identity", lambda _address: {}),
        (computes.bmc, "state", lambda host: "off" if lost and host.name == LOST else "on"), (computes.rescue, "reached_by", lambda peer, host: True),
        (ready, "_clock", lambda host: 74 if host.name == "osl-dr-02" else 0), (ready.elsewhere, "look", lambda cluster: None),
        (vmware, "exports", lambda *_args: ["iso/webshop-01.ova", "vm-disks/legacy-dc.vmdk"]), (vmware, "source_path", lambda _host, source: source),
        (vmware, "ask", lambda *_args, **_more: {"ovf": OVF.replace("web 01 (old)", "webshop-01"), "disks": [{"name": "d1.vmdk", "size": 40 * GIB}, {"name": "d2.vmdk", "size": 100 * GIB}]}),
    ):
        patch.object(target, name, value, create=True).start()
    read = networks.map.read

    def bridged(host):
        nets, _ports = read(host)
        return [{**net, "device": "br0"} for net in nets or []], [
            {"name": "br0", "type": "bridge", "link": "up", "members": [{"name": "eth0", "link": "up"}, {"name": "eth1", "link": "up"}]},
            {"name": "br-dmz", "type": "bridge", "link": "up", "members": [{"name": "eth2", "link": "up"}]}]

    networks.map.read = bridged


def at(model, rows, field="at"):
    """Rows with the times they were given, not that of now."""
    times = [getattr(row, field) for row in rows]
    made = model.objects.bulk_create(rows, batch_size=500)
    for row, moment in zip(made, times):
        setattr(row, field, moment)
    model.objects.bulk_update(made, [field], batch_size=500)
    return made


def fleet(now):
    from computes import redundancy
    from computes.models import Cluster, Compute, Tag
    from instances.models import Instance, SavedConfig

    number = 0
    Tag.objects.create(name="prod")
    for (customer, site, name), hosts in FLEET.items():
        paths = sorted({GROUPS[vm.split("-")[0]] for vms in hosts.values() for vm in vms.split()} | ({"Finance"} if name == "Production" else set()))
        Cluster.objects.create(customer=customer, datacenter=site, name=name, vm_groups=paths)
        for host_name, vms in hosts.items():
            number += 1
            address = f"192.0.2.{100 + number}"
            host = Compute.objects.create(name=host_name, hostname=f"192.0.2.{number}", login="molnheim", type=4, datacenter=site, customer=customer, cluster=name, iso_pool="iso", watch_hardware=False,
                                          bmc_address=address, bmc_login="molnheim", bmc_seen={"at": now.timestamp(), "address": address, "error": []})
            for vm_name in vms.split():
                vm = Instance.objects.create(name=vm_name, uuid=str(UUID(int=random.getrandbits(128), version=4)), compute=host, vm_group=GROUPS[vm_name.split("-")[0]])
                Instance.objects.filter(pk=vm.pk).update(created=now - timedelta(days=90), running_since=now - timedelta(days=vm.pk % 30 + 1, hours=3))
                SavedConfig.objects.create(instance=vm, digest="demo", xml=domain(vm).replace(" xmlns:test='http://libvirt.org/schemas/domain/test/1.0'", "").replace("<test:runstate>1</test:runstate>", ""))
    keys = dict(Compute.objects.values_list("name", "pk"))
    for name, mode, sides in (("Production", "spread", (("ber-prod-01",), ("ber-prod-02",), ("osl-dr-01", "osl-dr-02"))), ("Staging", "pool", (("ber-stag-01", "ber-stag-02", "ber-stag-03"),))):
        group = [{"name": "Main", "mode": mode, "same": False, "both": False, "everyone": mode == "pool", "room": False, "sides": [{"hosts": [keys[host] for host in side]} for side in sides]}]
        if name == "Production":  # the same two hosts once more, for the VMs that must always find room
            group.insert(0, {**group[0], "name": "Critical", "room": True, "sides": group[0]["sides"][:2], "behaviour": {"on_crash": "away", "on_hang": "restart", "lost_after": 5, "failback": True, "crash_others": False}})
        Cluster.objects.filter(name=name).update(redundancy=group, failover=redundancy.derive(group)[1])
    redundancy.tidy()
    production = Cluster.objects.get(name="Production")
    Cluster.objects.filter(pk=production.pk).update(pool={"mode": "running", "own": 4, "cpu": 4}, shares={"Finance": {"memory": 96, "cpus": 0}, "Web": {"memory": 128, "cpus": 64}}, pool_seen={
        "at": now.timestamp(), "wrong": [], "storage": [{"name": "vm-disks", "where": "nas.example.com:/export/vm", "capacity": 8000 * GIB, "used": 4200 * GIB, "promised": 7100 * GIB}]})
    vms = Instance.objects.filter(compute__cluster="Production")
    vms.filter(name__in=("mail-01", "db-02", "files-02")).update(vm_group="Finance")
    vms.exclude(name__in=("build-01", "cache-02")).update(remote_restart=True, redundancy_group=Cluster.objects.get(pk=production.pk).redundancy[1]["id"])
    vms.filter(name__startswith="db-").update(redundancy_group=Cluster.objects.get(pk=production.pk).redundancy[0]["id"])
    for vm in vms.filter(remote_restart=True):
        wrong = [{"text": "On %(host)s the disk %(path)s is not on storage that hosts share: it may be another file", "values": {"host": "ber-prod-02", "path": "/srv/local/files-01.qcow2"}}]
        Instance.objects.filter(pk=vm.pk).update(elsewhere={"at": now.timestamp(), "files": {}, "hosts": {str(keys["ber-prod-02"]): wrong if vm.name == "files-01" else []}})
    vms.get(name="web-01").tags.add(Tag.objects.get(name="prod"))
    Compute.objects.filter(name="ber-prod-01").update(drills=[{"at": (now - timedelta(days=10)).timestamp(), "good": True, "vm": "web-01", "target": "ber-prod-02", "seconds": 34, "why": []}])


def samples(now):
    """What the graphs, the heatmap and the forecasts are drawn from."""
    from computes import hardware, health
    from computes.models import Compute
    from instances.models import HostSample, HostTraffic, Instance, PoolSample, VMSample

    today = now.date()
    hosts, pools, traffic, usage = [], [], [], []
    for n, host in enumerate(Compute.objects.order_by("pk")):
        cpu, memory, grows = 24 + 9 * (n % 5), 44 + 6 * (n % 4), (.25, .05, -.05, .4, .1)[n % 5]
        moments = [now - timedelta(minutes=10 * k) for k in range(150)] + [now - timedelta(days=d, hours=h) for d in range(2, 60) for h in (0, 6, 12, 18)]
        for k, moment in enumerate(moments):
            back = (now - moment).days
            hosts.append(HostSample(compute=host, online=True, at=moment, cores=64, ram=256 * GIB, storage=50 + 4 * (n % 5), disk_iops=900, disk_ms=2.1, disk_io=max(2, 60 + 20 * (n % 4) + 45 * math.sin((k + 9 * n) / 17) + random.uniform(-15, 15)),
                                    cpu=int(max(3, cpu - grows * back + 12 * math.sin((k + 20 * n) / 23) + random.uniform(-4, 4))), memory=int(min(96, memory - .1 * back * (n % 3) + 3 * math.sin(k / 40) + random.uniform(-1, 1)))))
        for back in range(60):
            for name, capacity, used, gain in (("vm-disks", 4000, 1500 + 160 * n, 7 * (n % 3)), ("backup", 8000, 3000, 20)):
                pools.append(PoolSample(compute=host, name=name, day=today - timedelta(days=back), capacity=capacity * GIB, used=int((used + gain * (60 - back)) * GIB)))
            for port, speed in (("eth0", 10000), ("eth1", 1000)):
                mean = (300 if speed > 1000 else 60) * (1 + n % 3) + 4 * (60 - back) * (n % 2) + random.uniform(-20, 20)
                traffic.append(HostTraffic(compute=host, port=port, day=today - timedelta(days=back), speed=speed, mean=mean, peak=mean * 2.2, readings=200))
    at(HostSample, hosts)
    PoolSample.objects.bulk_create(pools, batch_size=500)
    HostTraffic.objects.bulk_create(traffic, batch_size=500)
    for vm in Instance.objects.all():
        cpu, memory = BUSY.get(vm.name) or random.choice((4, 6, 9, 14, 18, 25, 33, 41, 55)), random.uniform(30, 80)
        for k in range(300):
            usage.append(VMSample(instance=vm, at=now - timedelta(minutes=5 * k), cpu=max(1, min(99, cpu + (0 if vm.name in BUSY else 6 * math.sin(k / 9)) + random.uniform(-2, 2))), memory=min(97, memory + random.uniform(-1, 1)),
                                  disk_io=max(.1, cpu / 4 + random.uniform(-2, 2)), network=cpu / 3, disk_ms=1.5 + cpu / 30, disk_bytes=60 * GIB))
    VMSample.objects.bulk_create(usage, batch_size=800)
    told = "".join(f"@disk /dev/{name}\n{json.dumps(row)}\n" for name, row in DISKS.items())
    data = {"readings": hardware.parse(SENSORS), "disks": health.disks(told), "arrays": health.arrays(SENSORS), "ports": health.ports("port eth0 up 1 0 0 0 0\nport eth1 up 1 0 0 0 0\n"), "clock": {"offset": 0, "synced": True}}
    data["ports"][1]["new"] = 160
    data["problems"] = health.problems(data)
    HostSample.objects.filter(pk=HostSample.objects.filter(compute__name="ber-prod-01").order_by("-at").first().pk).update(hardware=data, warnings=["hardware"], temperature=74.5)
    if not HostSample.objects.exclude(hardware={}).exists():
        raise SystemExit("the hardware of ber-prod-01 was not kept")


def protection(now, boss):
    """Backups and their schedules, snapshots, the start order and the UPSes."""
    from computes.models import Cluster, Compute
    from instances.models import Instance, PowerSchedule, SnapshotPolicy
    from power.models import StartOrder, Ups
    from vmbackups.models import Backup, BackupPolicy, BackupTarget, BackupTargetPool

    near, far = BackupTarget.objects.create(name="nas-bergen", checked_at=now), BackupTarget.objects.create(name="offsite-tromso", checked_at=now)
    for target in (near, far):
        BackupTargetPool.objects.bulk_create(BackupTargetPool(target=target, compute=host, pool="backup", pool_uuid=str(UUID(int=host.pk))) for host in Compute.objects.all())
    production = Cluster.objects.get(name="Production")
    ours, others = Instance.objects.filter(compute__cluster="Production"), Instance.objects.exclude(compute__cluster="Production")
    nightly = BackupPolicy.objects.create(name="Production, every night", target=near, copy_target=far, time=time(1, 30), keep=14, full_every=7, test_weekly=2, owner=boss)
    rest = BackupPolicy.objects.create(name="Everything else", target=near, time=time(2, 15), keep=7, full_every=7, owner=boss)
    nightly.instances.set(ours)
    rest.instances.set(others)
    for policy, vms in ((nightly, ours), (rest, others)):
        start = datetime.combine(now.date(), policy.time, tzinfo=now.tzinfo)
        start -= timedelta(days=1 if start > now else 0)
        for n, vm in enumerate(vms.select_related("compute")):
            parent = None
            for back in range(6, -1, -1):
                uid, moment = UUID(int=random.getrandbits(128), version=4), start - timedelta(days=back) + timedelta(minutes=4 * n % 50)
                row = Backup.objects.create(uuid=uid, target=near, instance=vm, vm_uuid=vm.uuid, vm_name=vm.name, compute_name=vm.compute.name, state=Backup.READY, consistency=Backup.FROZEN, policy=policy, parent=parent, prefix=f"{vm.name}-{uid}",
                                            size=int((random.uniform(1, 3) if parent else random.uniform(40, 70)) * GIB), finished_at=moment + timedelta(minutes=6), verified_at=moment + timedelta(hours=3))
                Backup.objects.filter(pk=row.pk).update(created_at=moment)
                parent = row
    snapshots = SnapshotPolicy.objects.create(name="Before work", time=time(6), weekdays="01234", keep=5, owner=boss)
    snapshots.instances.set(ours.filter(name__startswith="web"))
    SnapshotPolicy.objects.create(name="Finance, every night", time=time(2), keep=3, owner=boss, vm_groups=[[production.pk, "Finance"]])
    for place, name in ((1, "db-01"), (1, "db-02"), (2, "files-01"), (2, "files-02"), (3, "mail-01"), (4, "web-01"), (4, "web-02")):
        StartOrder.objects.create(instance=ours.get(name=name), place=place, agent=place == 1)
    vm = others.get(name="build-02")
    for action, hour in (("shutdown", 20), ("start", 5)):
        PowerSchedule.objects.create(instance=vm, owner=boss, action=action, due=(now + timedelta(days=1)).replace(hour=hour, minute=0, second=0), daily=True, uuid=vm.uuid)
    Instance.objects.filter(name="web-06").update(expires=(now + timedelta(days=4)).date())
    for name, server, unit, charge, runtime, hosts in (("Rack A", "nas.example.com", "ups", 98, 2460, ("ber-prod-01", "ber-prod-02")), ("Rack B", "192.0.2.240", "qnapups", 100, 1500, ("ber-stag-01", "ber-stag-02", "ber-stag-03"))):
        ups = Ups.objects.create(name=name, server=server, unit=unit, status="OL", charge=charge, runtime=runtime, read_at=now, power_off=name == "Rack A")
        ups.hosts.set(Compute.objects.filter(name__in=hosts))


def watching(now, boss):
    """Service checks, usage, patches, notifications, and what was done lately."""
    from appsettings.models import AppSettings, PanelBackup
    from computes.models import Compute
    from instances.models import Instance, ServiceCheck, ServiceDay, UsageDay, UsagePrice
    from logs.models import Logs
    from operations.events import EVENTS, PROBLEMS, USUAL
    from operations.models import NotifyTarget, Operation, WorkerLease
    from operations.utils import say
    from patches.models import Advisory, PatchServer, PatchState

    today, days = now.date(), []
    for name, vm, kind, url, host, port, state, said, took, ends in (
        ("Web shop", "web-01", "http", "https://shop.example.com/", "", None, "ok", [], 142, 64), ("Sign-in", "web-02", "http", "https://login.example.com/", "", None, "soon", say("The certificate ends on %(date)s", date=str(today + timedelta(days=9))), 88, 9),
        ("Database", "db-01", "tcp", "", "10.20.4.31", 5432, "ok", [], 3, None), ("Intranet", "web-04", "http", "http://intranet.example.com/", "", None, "down", say("The server answers %(status)s", status="503 Service Unavailable"), None, None),
        ("Mail", "mail-01", "tcp", "", "10.20.4.25", 25, "ok", [], 6, None), ("Directory", "db-02", "tls", "", "ldap.example.com", 636, "ok", [], 21, 212)):
        check = ServiceCheck.objects.create(instance=Instance.objects.get(name=vm), name=name, kind=kind, url=url, host=host, port=port)
        ServiceCheck.objects.filter(pk=check.pk).update(state=state, said=said, took=took, tried_at=now - timedelta(minutes=2), since=now - timedelta(minutes=26), ends=now + timedelta(days=ends) if ends else None)
        days += [ServiceDay(check_of=check, day=today - timedelta(days=back), tried=288, answered=288 - (random.choice((3, 20, 60)) if random.random() < .07 or state == "down" and not back else 0)) for back in range(30)]
    ServiceDay.objects.bulk_create(days)
    UsageDay.objects.bulk_create([UsageDay(day=today - timedelta(days=back), uuid=vm.uuid, name=vm.name, customer=vm.compute.customer, site=vm.compute.site_name, cluster=vm.compute.cluster, vcpus=size_of(vm)[0], memory=size_of(vm)[1] << 10,
                                           disk=(40 + 9 * n - back // 3) * GIB, backup=(90 + 6 * n - back) * GIB, hours=24) for back in range(62) for n, vm in enumerate(Instance.objects.select_related("compute"))], batch_size=500)
    UsagePrice.objects.update_or_create(pk=1, defaults={"currency": "EUR", "vcpus": 6, "memory": "2.5", "disk": "0.08", "backup": "0.03"})
    PatchServer.objects.create(url="https://manager.example.com", username="molnheim", password="demo", installs=True, read_at=now, tried_at=now)
    known = [("EXAMPLE-2026-4412", "Security update for the Linux Kernel", "security", True), ("EXAMPLE-2026-4398", "Security update for openssl-3", "security", False), ("EXAMPLE-2026-4371", "Security update for curl", "security", False),
             ("EXAMPLE-2026-4350", "Recommended update for systemd", "bugfix", False), ("EXAMPLE-2026-4322", "Recommended update for timezone", "bugfix", False)]
    for n, vm in enumerate(Instance.objects.order_by("name")[:18]):
        missing = [{"name": name, "synopsis": text, "kind": kind, "date": str(today - timedelta(days=3 + k)), "reboot": reboot} for k, (name, text, kind, reboot) in enumerate(known[:(0, 3, 2, 5)[n % 4]])]
        safe = sum(row["kind"] == "security" for row in missing)
        PatchState.objects.create(system=1000 + n, name=f"{vm.name}.example.com", instance=vm, security=safe, other=len(missing) - safe, packages=3 * len(missing), reboot=n % 5 == 1, patches=missing, read_at=now, checked_in=now - timedelta(minutes=30))
    Advisory.objects.create(name=known[0][0], cves=["CVE-2026-0001", "CVE-2026-0002"])
    for name, kind, config, events in (("On call", "email", {"to": "oncall@example.com"}, ["vm.fault", "host.offline", "host.hardware"]), ("Ops chat", "rocketchat", {"way": "api", "server": "https://chat.example.com", "user_id": "demo", "token": "demo", "channels": "#ops, #storage"}, USUAL),
                                       ("SIEM", "syslog", {"host": "siem.example.com", "port": 6514, "transport": "tls"}, list(EVENTS)), ("Zabbix", "snmp", {"host": "zabbix.example.com", "port": 162, "version": "3", "oid": "1.3.6.1.4.1.8072.9999"}, PROBLEMS)):
        NotifyTarget.objects.create(name=name, kind=kind, config=config, events=events, known=list(EVENTS), enabled=False)
    NotifyTarget.objects.update(enabled=True)
    for n, (kind, label, minutes) in enumerate((("backup.create", "ber-prod-01/web-01", 41), ("instance.migrate", "ber-prod-02/cache-01", 74), ("snapshot.create", "ber-prod-01/web-03", 96), ("backup.verify", "aar-stor-01/db-05", 133), ("instance.start", "upp-rese-02/web-12", 180))):
        moment = now - timedelta(minutes=minutes)
        op = Operation.objects.create(kind=kind, resource=f"demo:{n}", resource_label=label, state=Operation.SUCCEEDED, submission_key=f"demo-{n}", user=boss, username="demo", started_at=moment, finished_at=moment + timedelta(minutes=3))
        Operation.objects.filter(pk=op.pk).update(created_at=moment)
    Logs.objects.create(user="demo", host="ber-prod-02", instance="cache-01", message="migrate to ber-prod-01", success=True)
    WorkerLease.objects.update_or_create(name="worker", defaults={"holder": "demo", "host": "demo", "heartbeat_at": now + timedelta(days=1)})
    PanelBackup.objects.update_or_create(pk=1, defaults={"enabled": False, "copy": {"target": 1, "name": "demo", "at": now.timestamp(), "opened": now.timestamp()}, "tested": {
        "name": "demo", "at": now.timestamp(), "wrong": [], "notes": [], "hosts": Compute.objects.count(), "vms": Instance.objects.count(), "users": 4}})
    AppSettings.objects.filter(key="SETUP_CHECKLIST").update(value="False")


def fill(folder):
    from django.contrib.auth import get_user_model
    from django.core.management import call_command
    from django.db import transaction
    from django.utils import timezone

    call_command("migrate", verbosity=0)
    random.seed(4)
    now = timezone.localtime()
    users = get_user_model().objects
    boss = users.filter(username="demo").first() or users.create_superuser("demo", "demo@example.com", "demo")
    for name in ("astrid", "leif", "sigrid"):
        users.create_user(name, f"{name}@example.com")
    with transaction.atomic():
        fleet(now)
        samples(now)
        protection(now, boss)
        watching(now, boss)
    (folder / "demo").write_text("made by dev/demo.py\n")


def lose(now):
    """The host is away for nine minutes, with its VMs."""
    from computes.models import Compute
    from instances.models import HostSample
    from power.models import HostPower

    host = Compute.objects.get(name=LOST)
    HostSample.objects.filter(compute=host, at__gt=now - timedelta(minutes=12)).delete()
    row = HostSample.objects.create(compute=host, online=False)
    HostSample.objects.filter(pk=row.pk).update(at=now - timedelta(minutes=9))
    HostPower.objects.update_or_create(compute=host, defaults={"running": list(host.instance_set.values_list("uuid", flat=True))})


def main():
    asked = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    asked.add_argument("folder", type=Path)
    asked.add_argument("--port", type=int, default=8123)
    asked.add_argument("--lost", action="store_true", help=f"{LOST} was lost nine minutes ago")
    options = asked.parse_args()
    folder = options.folder.resolve()
    if folder.exists() and any(folder.iterdir()) and not (folder / "demo").exists():
        sys.exit(f"{folder} is not empty, and not a demo")
    folder.mkdir(parents=True, exist_ok=True)
    set_up(folder)
    from django.core.management import call_command
    from django.utils import timezone

    if not (folder / "demo").exists():
        fill(folder)
        fresh = True
    else:
        fresh = False
    pretend(folder, options.lost)
    from computes import ready
    from computes.models import Cluster
    from instances.models import Instance

    if fresh:
        from django.db import connections

        with patch.object(ready, "close_old_connections", lambda: connections.close_all()):
            ready.check(Cluster.objects.get(name="Production"))
    if options.lost:
        lose(timezone.now())
    print(f"http://127.0.0.1:{options.port}/ · demo / demo · {Instance.objects.count()} VMs", flush=True)
    call_command("runserver", f"127.0.0.1:{options.port}", use_reloader=False, insecure_serving=True)


if __name__ == "__main__":
    main()
