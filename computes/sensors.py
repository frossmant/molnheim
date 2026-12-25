"""A host's sensors as its pages show them: what warns first, then by kind; and the page of one, with its last week and its limit."""
from datetime import timedelta
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from admin.decorators import superuser_only
from logs.audit import audit

from .hardware import CORE, enabled, key_of, limited
from .health import DRIFT, broken
from .models import Compute

KINDS = [(_("Temperatures"), {"°C"}), (_("Fans"), {"RPM"}), (_("Voltage and power"), {"V", "W", "A"})]


def together(rows):
    """The readings, the cores of a processor as one."""
    shown, cores = [], {}
    for row in rows:
        chip = CORE.match(row["name"])
        row = {**row, "key": key_of(row)}
        if not chip or row["value"] is None:
            shown.append(row)
        elif row["key"] in cores:
            one = cores[row["key"]]
            one["numbers"].append(int(chip[2]))
            one["low"], one["value"] = min(one["low"], row["value"]), max(one["value"], row["value"])
            if row["alarm"] and not one["alarm"]:
                one.update(alarm=True, status=row["status"])
        else:
            cores[row["key"]] = one = {**row, "low": row["value"], "numbers": [int(chip[2])], "chip": chip[1]}
            shown.append(one)
    for one in cores.values():
        if len(one["numbers"]) > 1:
            one["cores"] = f"{min(one['numbers'])}–{max(one['numbers'])}"
            if one["low"] == one["value"]:
                del one["low"]
        else:
            del one["low"]
    return shown


def arranged(host, sample):
    """What the template hardware.html shows of a sample; None without one."""
    if sample is None:
        return None
    data = sample.hardware
    rows = together(limited(data.get("readings", []), host.sensor_limits))
    for row in rows:
        row["url"] = f"{reverse('compute_sensor', args=[host.pk])}?{urlencode({'sensor': row['key']})}"
    groups = [(_("Warnings"), [row for row in rows if row["alarm"]])]
    groups += [(title, [row for row in rows if not row["alarm"] and row["unit"] in units and row["value"] is not None]) for title, units in KINDS]
    groups.append((_("No reading"), [row for row in rows if row["value"] is None]))
    bad = {what.split(" ")[0] + " " + what.split(" ")[1] for what, _text in data.get("problems", []) if " " in what}
    clock = data.get("clock")
    return {
        "groups": [(title, part) for title, part in groups if part], "count": len(data.get("readings", [])),
        "problems": [text for _what, text in data.get("problems", [])],
        "disks": [{**row, "bad": f"disk {row['name'].split(' ')[0]}" in bad} for row in data.get("disks", [])],
        "ports": [{**row, "bad": f"port {row['name']}" in bad} for row in data.get("ports", [])],
        "arrays": [{**row, "bad": broken(row)} for row in data.get("arrays", [])],
        "clock": clock and {**clock, "off": abs(clock["offset"]) > DRIFT},
    }


LIMITS = {"°C": 150, "RPM": 50000}  # the most a sensor's own limit may be; the other kinds have none


class LimitForm(forms.Form):
    limit = forms.IntegerField(min_value=1, required=False)

    def __init__(self, *args, unit, **kwargs):
        super().__init__(*args, **kwargs)
        self.most = LIMITS.get(unit, 0)

    def clean_limit(self):
        limit = self.cleaned_data["limit"]
        if limit and limit > self.most:
            raise forms.ValidationError(_("At most %(limit)s."), params={"limit": self.most})
        return limit


@superuser_only
def sensor(request, compute_id):
    """A sensor's last week, and from which temperature it warns."""
    from instances.models import HostSample

    host = get_object_or_404(Compute, pk=compute_id)
    key = request.GET.get("sensor", "")
    samples = HostSample.objects.filter(compute=host, at__gte=timezone.now() - timedelta(days=7)).exclude(hardware={}).order_by("at")
    last = samples.last()
    row = next((row for row in together(limited(last.hardware.get("readings", []), host.sensor_limits)) if row["key"] == key), None) if last else None
    if row is None:  # a sensor of an older reading, or none
        messages.info(request, _("The host's last reading has no such sensor."))
        return redirect("compute_diagnostics", host.pk)
    if request.GET.get("fragment") == "points":
        points = []
        for at, data in samples.values_list("at", "hardware").iterator():
            values = [r["value"] for r in data.get("readings", []) if r["value"] is not None and key_of(r) == key]
            if values:
                points.append([round(at.timestamp() * 1000), max(values)])
        return JsonResponse({"points": points})
    form = LimitForm(request.POST or None, unit=row["unit"], initial={"limit": host.sensor_limits.get(key)})
    if request.method == "POST" and row["unit"] in LIMITS and form.is_valid():
        limit = form.cleaned_data["limit"]
        said = f"{limit} {row['unit']}" if limit else "its own"
        with audit(request, host, f"Compute {host.name}", f"limit of {name_of(row)}: {said}"):
            limits = {k: v for k, v in host.sensor_limits.items() if k != key}
            if limit:
                limits[key] = limit
            Compute.objects.filter(pk=host.pk).update(sensor_limits=limits)
        messages.success(request, _("Saved. The next reading, in about five minutes, goes by it."))
        return redirect("compute_diagnostics", host.pk)
    return render(request, "computes/sensor.html", {"host": host, "row": row, "name": name_of(row), "form": form, "at": last.at, "read": enabled(host)})


def name_of(row):
    return f"{row['chip']} · Cores {row['cores']}" if row.get("cores") else row["name"]
