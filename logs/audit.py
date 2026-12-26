import ipaddress
import logging
from contextlib import contextmanager
from dataclasses import dataclass

import libvirt
from django.db import transaction

from accounts.lockout import client_ip
from logs.models import Logs
from molnheim.log_context import redact

logger = logging.getLogger("logs.audit")


def write(user, host, instance, message, success=None, ip=None, uuid=""):
    """
    Save one Logs row. A failure is written to the log file instead and never
    raised, so an audit write cannot break the action it records.
    """
    # Redact each field before adding punctuation. An action ending in
    # "password" must not consume the failure reason as a credential.
    parts = message if isinstance(message, tuple) else (message,)
    message = ": ".join(redact(_shown(part)) for part in parts)
    user, host, instance, uuid = _shown(user)[:150], _shown(host)[:255], _shown(instance)[:255], _shown(uuid)[:36]
    try:
        with transaction.atomic():
            Logs.objects.create(user=user, host=host, instance=instance, instance_uuid=uuid, message=message,
                                success=success, ip=ip)
    except Exception as e:
        try:
            line = f"audit row not saved ({e!r}): {user} {host} {instance} {uuid} success={success} ip={ip} {message}"
            logger.warning(line.replace("\r", "\\r").replace("\n", "\\n"))
        except Exception:
            pass


def request_ip(request):
    """The client address of the request, or None if it is empty or not a plain IP address."""
    value = client_ip(request)
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return None
    # a scoped IPv6 address (fe80::1%eth0) is valid for ipaddress but not for GenericIPAddressField
    return None if "%" in value else value


@dataclass
class Entry:
    action: str
    skip: bool = False
    uuid: str = ""


def host_of(compute):
    """The host column for a Compute, or for a host name already at hand."""
    if compute is None:
        return "-"
    return compute if isinstance(compute, str) else compute.name


def reason(exc, user):
    """Why an action failed, as text for the audit row; unknown errors give only their class name."""
    from operations import claims
    from operations.utils import busy_message, safe_text
    from vrtManager.util import OperationError

    if isinstance(exc, claims.Busy):
        return busy_message(exc, user, named=False)  # a VM's owner may read its row
    if isinstance(exc, OperationError):
        return exc.args[0]  # English: str() is the reader's language
    if isinstance(exc, libvirt.libvirtError):
        return safe_text(exc.get_error_message() or str(exc))[:500]
    return type(exc).__name__


def _shown(value):
    """As text without the NUL that PostgreSQL takes in no text, for a name somebody made up may have one."""
    return str(value).replace("\x00", "\\0")


def _clean(value):
    from operations.utils import safe_text

    return safe_text(redact(_shown(value)))[:500]


def _begin(request, compute, subject, action, uuid):
    from uuid import uuid4

    from operations import claims, jobs

    user = request.user
    if not getattr(user, "pk", None) or not user.is_authenticated:
        return None
    resource = claims.instance_key(uuid) if uuid else (
        claims.compute_key(compute.pk) if getattr(compute, "pk", None) else "panel:settings")
    label = _clean(subject)
    if uuid and user.is_superuser:
        label = f"{host_of(compute)}/{label}"
    op = jobs.submit("panel.change", user, {
        "resource": resource, "label": label[:255], "action": _clean(action)
    }, uuid4().hex)
    op.phase = op.params["action"][:255]
    op.client_ip = request_ip(request)
    op.save(update_fields=["phase", "client_ip"])
    if transaction.get_connection().in_atomic_block:
        raw = getattr(request, "_request", request)
        raw.__dict__.setdefault("_transaction_jobs", []).append(op)
    return op


def _end(request, op, user, host, instance, subject, entry, failure=None):
    from operations import claims, jobs, utils
    from operations.models import Operation

    if op is not None and transaction.get_connection().needs_rollback:
        # A broken outer transaction cannot accept any writes until it exits.
        return
    message = (subject, entry.action)
    if failure is not None:
        message += (failure,)
    with transaction.atomic():
        if op is not None:
            action = _clean(entry.action)
            if entry.uuid and op.resource != claims.instance_key(entry.uuid):
                op.resource = claims.instance_key(entry.uuid)
                op.save(update_fields=["resource"])
            outcome = jobs.Outcome(Operation.SUCCEEDED if failure is None else Operation.FAILED,
                                   result={"action": action},
                                   error=[] if failure is None else utils.say(_clean(failure)))
            if not jobs.finish(op, outcome):
                return
        write(user, host, instance, message, failure is None, op.client_ip if op else request_ip(request), entry.uuid)


def recover_rollbacks(request):
    """Record attempts whose surrounding transaction rolled back, without replaying effects."""
    from operations import jobs, utils
    from operations.models import Operation

    pending = [op for op in request.__dict__.pop("_transaction_jobs", []) if op.pk]
    if not pending:
        return
    saved = set(Operation.objects.filter(pk__in=[op.pk for op in pending]).values_list("pk", flat=True))
    for op in pending:
        if op.pk in saved:
            continue
        with transaction.atomic():
            op.state = Operation.RUNNING
            op.finished_at = None
            op.save(force_insert=True)
            reason = "The database transaction rolled back. Check any external effects."
            jobs.finish(op, jobs.Outcome(Operation.FAILED, result={"action": op.params["action"]},
                                         error=op.error or utils.say(reason)))
            write(op.username, "-", "", (op.resource_label, op.params["action"], reason), False, op.client_ip)


@contextmanager
def audit(request, compute, subject, action, instance="", uuid=""):
    """Run an authorized change as a request job. Never persist raw form data."""
    entry = Entry(action, uuid=uuid)
    user, host = request.user.get_username(), host_of(compute)
    op = _begin(request, compute, subject, action, uuid)
    try:
        yield entry
    except Exception as exc:
        _end(request, op, user, host, instance, subject, entry, reason(exc, request.user))
        raise
    if entry.skip:
        if op is not None:
            op.delete()
    else:
        _end(request, op, user, host, instance, subject, entry)


def failed(request, compute, subject, action, why, instance="", uuid=""):
    """An explicitly refused change has its own failed job."""
    from vrtManager.util import OperationError

    if isinstance(why, OperationError):
        why = why.args[0]
    op = _begin(request, compute, subject, action, uuid)
    _end(request, op, request.user.get_username(), host_of(compute), instance, subject, Entry(action, uuid=uuid), str(why))


def audit_vm(request, instance, action):
    """audit() for an operation on a VM: the row names the VM and carries its UUID."""
    return audit(request, instance.compute, f"VM {instance.name}", action, instance=instance.name, uuid=instance.uuid)


def failed_vm(request, instance, action, why):
    """failed() for an operation on a VM, such as one whose error came back as a reply."""
    failed(request, instance.compute, f"VM {instance.name}", action, why, instance=instance.name, uuid=instance.uuid)


def snapshot(obj):
    """The field values of a model object, for changed_fields; a many-to-many field gives its related pks."""
    values = {f.attname: getattr(obj, f.attname) for f in obj._meta.concrete_fields}
    for f in obj._meta.many_to_many:
        values[f.name] = frozenset(o.pk for o in getattr(obj, f.name).all()) if obj.pk else frozenset()
    return values


def changed_fields(before, after):
    """The sorted names of the fields whose values differ between two snapshots."""
    return sorted(key.removesuffix("_id") for key in before if before[key] != after[key])
