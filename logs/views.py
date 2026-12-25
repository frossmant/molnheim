from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext as _

from admin.decorators import superuser_only
from instances.models import Instance
from logs.models import Logs
from logs.words import told

# the rows of a VM on its Stats tab; the Logs page has them all
VM_LOG_ROWS = 50
LOOKED = 2000  # of the newest, for those of one kind


@superuser_only
def vm_logs(request, pk):
    """The rows of a VM, found by its UUID: a rename keeps them, and a VM on two computes is one VM."""
    vm = get_object_or_404(Instance, pk=pk)
    results = {None: _("Unknown"), True: _("Done"), False: _("Failed")}
    logs, rows = [], Logs.objects.filter(instance_uuid=vm.uuid)
    if request.GET.get("failed") == "1":
        rows = rows.filter(success=False)
    kind = request.GET.get("kind", "")
    for log in rows.order_by("-date", "-id")[:LOOKED if kind else VM_LOG_ROWS]:
        said, of = told(log.message, f"VM {log.instance}")
        if kind not in ("", of):
            continue
        logs.append({
            "user": log.user,
            "host": log.host,
            "instance": log.instance,
            "message": log.message,
            "said": said,
            "result": results[log.success],
            "failed": log.success is False,
            "at": log.date.isoformat(),
            "date": timezone.localtime(log.date).strftime("%Y-%m-%d %H:%M:%S"),
        })
        if len(logs) == VM_LOG_ROWS:
            break
    return JsonResponse(logs, safe=False)
