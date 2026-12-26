"""Jobs of the computes app (operations framework)."""

import time
from contextlib import suppress
from types import SimpleNamespace

from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.utils.translation import gettext_noop
from libvirt import VIR_DOMAIN_UNDEFINE_KEEP_NVRAM, VIR_DOMAIN_UNDEFINE_NVRAM, VIR_DOMAIN_UNDEFINE_TPM, VIR_ERR_NO_DOMAIN, libvirtError
from instances.models import Instance
from vrtManager import util
from vrtManager.connection import wvmConnect
from vrtManager.util import OperationError

from computes import lost, ready
from computes.models import Cluster, Compute
from computes.reach import Reach
from operations import claims, jobs, utils
from operations.jobs import Cancelled, Kind, Outcome, Plan, register
from operations.models import Claim, Operation
from operations.utils import say


# where a host is: a bulk migration stops if a host's record points elsewhere since it was asked
WHERE = ("hostname", "login", "type")


def _where(hosts):
    return [list(Compute.objects.filter(pk=pk).values_list(*WHERE).first() or []) for pk in sorted(hosts)]


def parallel_limit():
    """The most migrations a bulk migration runs at once: the worker gives a
    host's jobs half of its slots, and the bulk migration itself takes one."""
    slots = utils.concurrency()
    return min(max(1, slots // 2), slots - 1)


@register
class CheckReadiness(Kind):
    """Asks whether a cluster is ready to lose a host (computes.ready). It changes nothing, so that one that was cut off just ended."""

    name = "cluster.readiness"
    label = gettext_noop("Check readiness")

    def normalize(self, raw):
        return {"cluster": int(raw["cluster"])}

    def validate(self, user, params):
        if not user.is_superuser:
            raise PermissionDenied

    def plan(self, user, params):
        cluster = Cluster.objects.get(pk=params["cluster"])
        return Plan(claims={ready.key(cluster): Claim.EXCLUSIVE}, resource=ready.key(cluster), label=cluster.name, intent={"done": 0, "total": 1})

    def precheck(self, op, ctx):
        self.validate(op.user, op.params)

    def run(self, op, ctx):
        def step(done, total):
            ctx.note(done=done, total=total)

        ctx.set_phase(gettext_noop("Asking the hosts, BMCs and UPSes"))
        found = ready.check(Cluster.objects.get(pk=op.params["cluster"]), step)
        return {"open": reverse("readiness") + "?" + ready.scope(Cluster.objects.get(pk=op.params["cluster"])), "wrong": sum(row[1] == ready.BAD for row in found["rows"])}

    def progress(self, op):
        return op.intent.get("done", 0), op.intent.get("total", 1)

    def reconcile(self, op):
        return Outcome(Operation.FAILED, error=say(gettext_noop("The check was cut off")))


class Skipped(Exception):
    """An item a batch leaves out: why, a value of a job's message."""

    def __init__(self, reason):
        super().__init__(str(reason))
        self.reason = reason


class Batch(Kind):
    """Runs its items, each in a job of its own, at most parallel at once: one that fails leaves the
    rest to go on. It waits in a worker slot for them. A kind gives its items, tuples that start
    with the VM, and the job of each (start)."""

    cancellable = True
    phase = ""
    # what the job says when some of its items did not go, and when it stopped
    failed = stopped = slots = ""

    def items(self, params):
        raise NotImplementedError

    def start(self, op, item, index):
        """Submits the item's job; None leaves the item out, Skipped with a word on why."""
        raise NotImplementedError

    def changed(self, op):
        """Why no further item may start, or None."""

    def precheck(self, op, ctx):
        if op.user is None or not op.user.is_active or not op.user.is_superuser:
            raise PermissionDenied

    def run(self, op, ctx):
        p = op.params
        items = list(enumerate(self.items(p)))
        names = dict(Instance.objects.filter(pk__in=[item[0] for _index, item in items]).values_list("pk", "name"))
        waiting = [(index, item) for index, item in items if item[0] in names]  # one deleted meanwhile is left out
        started, refused, skipped = {}, [], []  # index: its job; the items whose job was refused or not asked for, and why
        ctx.record_intent()
        ctx.set_phase(self.phase)

        def stop(text, **values):
            """End the job failed; recovery, which the worker hands such a job, adds nothing."""
            ctx.record_intent(stopped=True)
            raise util.OperationError(text, **values)

        def why(item, reason):
            return util.message(gettext_noop("%(vm)s: %(reason)s"), vm=names[item[0]], reason=[reason] if isinstance(reason, dict) else reason)

        while True:
            running = list(Operation.objects.filter(pk__in=started.values(), state__in=Operation.ACTIVE)
                           .values_list("pk", flat=True))
            op.refresh_from_db(fields=["cancel_requested"])
            if op.cancel_requested:
                for pk in running:
                    with suppress(Exception):  # it ended meanwhile
                        jobs.cancel(pk, op.user)
                raise Cancelled
            # the worker's slots may have been lowered: this job waits in one, its items need others;
            # once it ends, the jobs it queued run
            if parallel_limit() < 1:
                stop(self.slots)
            if waiting and (text := self.changed(op)):
                stop(text)
            for entry in list(waiting):
                if len(running) >= min(p["parallel"], parallel_limit()):
                    break
                waiting.remove(entry)
                index, item = entry
                try:
                    child = self.start(op, item, index)
                except Skipped as skip:
                    skipped.append(why(item, skip.reason))
                except claims.Busy as busy:
                    if busy.blocker is not None and busy.blocker.state == Operation.UNCERTAIN:
                        # it holds its claims until someone resolves it
                        refused.append(why(item, utils.busy_message(busy, op.user, named=False)))
                    else:
                        waiting.append(entry)  # another job holds the VM or a host: asked again on the next round
                except Exception as err:
                    refused.append(why(item, util.message(err.text, **err.values) if isinstance(err, util.OperationError)
                                       else utils.safe_text(err)))
                else:
                    if child is not None:
                        started[index] = child.pk
                        running.append(child.pk)
                        ctx.record_intent(started={str(n): str(job) for n, job in started.items()})
            if not waiting and not running:
                break
            time.sleep(2)
        ended = {job.pk: job for job in Operation.objects.filter(pk__in=started.values())}
        for index, item in items:
            job = ended.get(started.get(index))
            if index in started and (job is None or job.state != Operation.SUCCEEDED):
                refused.append(why(item, [util.message(m["text"], **m["values"]) for m in job.error] if job and job.error else "-"))
        if refused:
            stop(self.failed, vms=refused + skipped)
        return {"warning": utils.say(gettext_noop("These VMs were skipped: %(vms)s"), vms=skipped)} if skipped else {}

    def progress(self, op):
        """(the items whose job ended, the items)."""
        return op.children.filter(state__in=Operation.TERMINAL).count(), len(self.items(op.params))

    def cancel(self, op):
        """run sees the cancel and cancels the jobs that run."""

    def reconcile(self, op):
        if op.intent.get("stopped"):
            return Outcome(Operation.FAILED)  # its own error says why
        return Outcome(Operation.FAILED, error=utils.say(self.stopped))


CHANGED = gettext_noop("A host was changed or deleted: the VMs not yet started stay where they are")


class Migrations(Batch):
    """Migrates VMs, each in a migrate job of its own: one that fails stays
    where it is and the rest go on. One such job at a time. A kind gives
    its moves, [(VM, source, target)], and the options of its migrations."""

    options = {}
    phase = gettext_noop("Migrating the VMs")
    failed = gettext_noop("These VMs did not migrate: %(vms)s")
    slots = gettext_noop("The worker now runs one job at a time: the VMs not yet started stay where they are")
    stopped = gettext_noop("The bulk migration stopped: the migrations it started go on as their own jobs; the other VMs stay")

    def moves(self, params):
        raise NotImplementedError

    def items(self, params):
        return self.moves(params)

    def hosts(self, params):
        return {host for _vm, source, target in self.moves(params) for host in (source, target)}

    def check_move(self, source, target):
        """Refuses (OperationError) a move to a host in maintenance, when the
        job is asked for and again before the VM's migration starts; the
        migrate job checks the rest."""
        if host := Compute.objects.filter(pk=target).first():
            host.refuse_new_vms()

    def validate(self, user, params):
        if not user.is_superuser:
            raise PermissionDenied
        if not self.moves(params):
            raise util.OperationError(gettext_noop("Choose the VMs to migrate"))
        if not 1 <= params["parallel"] <= parallel_limit():
            raise util.OperationError(gettext_noop("At most %(limit)s migrations can run at once"),
                                      limit=parallel_limit())
        for _vm, source, target in self.moves(params):
            self.check_move(source, target)

    def changed(self, op):
        return CHANGED if _where(self.hosts(op.params)) != op.intent["where"] else None

    def start(self, op, item, index):
        vm, source, target = item
        if not Instance.objects.filter(pk=vm, compute_id=source).exists():
            return None  # it left its host meanwhile
        self.check_move(source, target)
        pair = Compute.objects.in_bulk([source, target])
        if source not in pair or target not in pair:
            raise util.OperationError(CHANGED)
        self.look(op, vm, pair[target])
        live = pair[source].shares_cluster(pair[target])
        raw = {"instance": vm, "source": source, "target": target, "live": live,
               "offline": not live, "autoconverge": live, **self.options}
        return jobs.submit("instance.migrate", op.user, raw, f"bulk-{op.pk.hex}-{vm}", parent=op)

    def look(self, op, vm, target):
        """A last look at the VM before its job, for a kind that skips one that cannot move."""


@register
class BulkMigrate(Migrations):
    """Migrates the chosen VMs of a host to other hosts, one or several,
    for the host's maintenance: a running VM live, a shut-off one offline."""

    name = "host.bulk_migrate"
    label = gettext_noop("Bulk migrate")

    def normalize(self, raw):
        moves = {int(vm): int(target) for vm, target in raw["moves"]}
        # maintenance: the host was put in maintenance with the job (computes.views.bulk_migrate)
        return {"compute": int(raw["compute"]), "parallel": int(raw["parallel"]),
                "moves": [[vm, target] for vm, target in sorted(moves.items())],
                "maintenance": bool(raw.get("maintenance"))}

    def moves(self, params):
        return [(vm, params["compute"], target) for vm, target in params["moves"]]

    def validate(self, user, params):
        super().validate(user, params)
        targets = {target for _vm, target in params["moves"]}
        if params["compute"] in targets:
            raise util.OperationError(gettext_noop("A VM is already on its destination"))
        if Compute.objects.filter(pk__in=targets).count() != len(targets):
            raise util.OperationError(gettext_noop("A destination host was deleted"))

    def plan(self, user, params):
        compute = Compute.objects.get(pk=params["compute"])
        targets = {target for _vm, target in params["moves"]}
        names = Compute.objects.filter(pk__in=targets).order_by("name").values_list("name", flat=True)
        return Plan(claims={claims.bulk_migrate_key(): Claim.EXCLUSIVE}, resource=claims.compute_key(compute.pk),
                    label=f"{compute.name} -> {', '.join(names)}",
                    intent={"started": {}, "where": _where(self.hosts(params))})

    def log_entry(self, op, state):
        source, _sep, targets = op.resource_label.partition(" -> ")
        message = f"Bulk migrate to {targets}"
        return source, "", "", message if state == Operation.SUCCEEDED else f"{message} ({state})"


def brought_away(compute):
    """[(VM, host)]: the VMs that bulk migrations moved off the host since it went in maintenance, or that were started
    elsewhere when it was lost, and that are still where they went."""
    from instances.models import LostStart

    jobs_of = Operation.objects.filter(kind="host.bulk_migrate", resource=claims.compute_key(compute.pk),
                                       created_at__gte=compute.maintenance_since)
    went = {}
    for params in Operation.objects.filter(parent__in=jobs_of, kind="instance.migrate", state=Operation.SUCCEEDED).order_by(
            "created_at").values_list("params", flat=True):
        went[params["instance"]] = params["target"]
    # a lost host is put in maintenance before its VMs start elsewhere
    away = dict(LostStart.objects.filter(source=compute, at__gte=compute.maintenance_since).values_list("uuid", "target"))
    went |= {pk: away[uuid] for pk, uuid in Instance.objects.filter(uuid__in=away).values_list("pk", "uuid")}
    return [(pk, host) for pk, host in Instance.objects.filter(pk__in=went).order_by("pk").values_list("pk", "compute_id")
            if went[pk] == host != compute.pk]


@register
class BringBack(Migrations):
    """Migrates the VMs that a host's maintenance moved away back to it: one that cannot go now stays, skipped."""

    name = "host.bring_back"
    label = gettext_noop("Bring VMs back")

    def normalize(self, raw):
        moves = {int(vm): int(source) for vm, source in raw["moves"]}
        return {"compute": int(raw["compute"]), "parallel": int(raw["parallel"]),
                "moves": [[vm, source] for vm, source in sorted(moves.items())]}

    def moves(self, params):
        return [(vm, source, params["compute"]) for vm, source in params["moves"]]

    def look(self, op, vm, target):
        instance = Instance.objects.select_related("compute").get(pk=vm)
        if reason := Reach(SimpleNamespace(user=op.user)).refusal(instance, target):
            raise Skipped(reason)

    def plan(self, user, params):
        compute = Compute.objects.get(pk=params["compute"])
        return Plan(claims={claims.bulk_migrate_key(): Claim.EXCLUSIVE}, resource=claims.compute_key(compute.pk),
                    label=compute.name, intent={"started": {}, "where": _where(self.hosts(params))})

    def log_entry(self, op, state):
        message = f"Bring back {len(op.params['moves'])} VMs"
        return op.resource_label, "", "", message if state == Operation.SUCCEEDED else f"{message} ({state})"


@register
class Balance(Migrations):
    """Migrates running VMs between hosts, as the Balance page proposed, to
    even out what the hosts give their running VMs. Each migration takes
    only a running VM: one stopped since is left where it is."""

    name = "host.balance"
    label = gettext_noop("Balance")
    options = {"running_only": True}

    def look(self, op, vm, target):
        """A VM that cannot go there is skipped, not a failure: the hosts are only less even."""
        instance = Instance.objects.select_related("compute").get(pk=vm)
        if instance.proxy.get_status() != 1:
            raise Skipped(util.message(gettext_noop("The VM is not running")))
        if reason := Reach(SimpleNamespace(user=op.user)).refusal(instance, target):
            raise Skipped(reason)

    def normalize(self, raw):
        moves = {int(vm): (int(source), int(target)) for vm, source, target in raw["moves"]}
        return {"parallel": int(raw["parallel"]),
                "moves": [[vm, source, target] for vm, (source, target) in sorted(moves.items())]}

    def moves(self, params):
        return [tuple(move) for move in params["moves"]]

    def check_move(self, source, target):
        """Balance leaves a host in maintenance out: it takes no VM and gives none."""
        super().check_move(source, target)
        pair = Compute.objects.in_bulk([source, target])
        if source in pair and target in pair:
            pair[source].require_live_peer(pair[target])
        if host := Compute.objects.filter(pk=source, maintenance_since__isnull=False).first():
            raise util.OperationError(gettext_noop("%(compute)s is in maintenance: Balance leaves it out"),
                                      compute=host.name)

    def validate(self, user, params):
        super().validate(user, params)
        if any(source == target for _vm, source, target in self.moves(params)):
            raise util.OperationError(gettext_noop("A VM is already on its destination"))

    def plan(self, user, params):
        names = Compute.objects.filter(pk__in=self.hosts(params)).order_by("name").values_list("name", flat=True)
        return Plan(claims={claims.bulk_migrate_key(): Claim.EXCLUSIVE}, resource=claims.bulk_migrate_key(),
                    label=", ".join(names), intent={"started": {}, "where": _where(self.hosts(params))})

    def log_entry(self, op, state):
        message = f"Balance {op.resource_label}: {len(op.params['moves'])} VMs"
        return "", "", "", message if state == Operation.SUCCEEDED else f"{message} ({state})"


@register
class StartElsewhere(Kind):
    """Starts a VM of a lost host on another one, with its settings as last read (computes.lost)."""

    name = "instance.start_elsewhere"
    label = gettext_noop("Start on another host")

    def normalize(self, raw):
        return {key: int(raw[key]) for key in ("instance", "source", "target")}

    def validate(self, user, params):
        if not user.is_superuser:
            raise PermissionDenied
        Compute.objects.get(pk=params["target"]).refuse_new_vms()

    def plan(self, user, params):
        vm = Instance.objects.select_related("compute").get(pk=params["instance"])
        target = Compute.objects.get(pk=params["target"])
        if vm.compute_id != params["source"] or target.pk == vm.compute_id:
            raise OperationError(gettext_noop("The VM is no longer on the host that was lost"))
        return Plan(claims={claims.compute_key(target.pk): Claim.SHARED, claims.reconcile_key(target.pk): Claim.SHARED, claims.name_key(vm.name): Claim.EXCLUSIVE,
                            claims.instance_key(vm.uuid): Claim.EXCLUSIVE},
                    resource=claims.instance_key(vm.uuid), label=f"{vm.compute.name}/{vm.name}", intent={"uuid": vm.uuid, "target_name": target.name})

    def precheck(self, op, ctx):
        if op.user is None or not op.user.is_active or not op.user.is_superuser:
            raise PermissionDenied
        if Instance.objects.get(pk=op.params["instance"]).compute_id != op.params["source"]:
            raise OperationError(gettext_noop("The VM is no longer on the host that was lost"))

    def run(self, op, ctx):
        vm = Instance.objects.select_related("compute").get(pk=op.params["instance"])
        target = Compute.objects.get(pk=op.params["target"])
        ctx.set_phase(gettext_noop("Checking that it runs nowhere"))
        since = lost.refuse_alive(vm.compute)
        xml = lost.ready(vm, lost.latest_xml(vm), target, since)
        tpm = lost.tpm_for(wvmConnect(target.hostname, target.login, target.type), target, vm.uuid) if "<tpm" in xml else {}
        power = getattr(vm.compute, "power", None)
        autostart = power is not None and vm.uuid in power.autostart
        ctx.record_intent(starting=True)
        ctx.set_phase(gettext_noop("Starting the VM"))
        conn = wvmConnect(target.hostname, target.login, target.type)
        if tpm:
            lost.put_tpm(conn, vm.uuid, tpm)
        xml, nvram = lost.put_nvram(conn, target, vm.uuid, xml)
        ctx.record_intent(nvram=bool(nvram))
        dom = conn.wvm.defineXML(xml)
        try:
            dom.create()
            if not lost.wait_started(dom):
                raise OperationError(gettext_noop("The VM stopped as soon as it had started"))
        except libvirtError:
            self.take_back(dom, bool(nvram))
            raise
        notes = []
        if autostart:
            try:
                dom.setAutostart(1)
            except libvirtError as err:
                notes = say(gettext_noop("The VM runs, but autostart could not be set: %(error)s"), error=err)
        lost.record(op, vm, target)
        return {"warning": notes} if notes else {}

    @staticmethod
    def take_back(dom, nvram=False):
        """The definition of a VM that did not start; its disks stay. nvram: its UEFI settings were put there for it."""
        with suppress(libvirtError):
            if not dom.isActive():
                dom.undefineFlags((VIR_DOMAIN_UNDEFINE_NVRAM if nvram else VIR_DOMAIN_UNDEFINE_KEEP_NVRAM) | (VIR_DOMAIN_UNDEFINE_TPM if "<tpm" in dom.XMLDesc(0) else 0))

    def reconcile(self, op):
        failed = Outcome(Operation.FAILED, error=say(gettext_noop("The VM was not started")))
        if not op.intent.get("starting"):
            return failed
        target = Compute.objects.get(pk=op.params["target"])
        try:
            dom = wvmConnect(target.hostname, target.login, target.type).wvm.lookupByUUIDString(op.intent["uuid"])
        except libvirtError as err:
            if err.get_error_code() != VIR_ERR_NO_DOMAIN:
                raise
            return failed
        if not dom.isActive():
            self.take_back(dom, bool(op.intent.get("nvram")))
            return failed
        if vm := Instance.objects.filter(uuid=op.intent["uuid"]).order_by("pk").first():
            lost.record(op, vm, target)
        return Outcome(Operation.SUCCEEDED)

    def log_entry(self, op, state):
        source, _sep, name = op.resource_label.rpartition("/")
        message = f"VM {name}: start on {op.intent['target_name']} after its host was lost"
        return source, name, op.intent["uuid"], message if state == Operation.SUCCEEDED else f"{message} ({state})"
