"""A new cluster, in steps at the side of the page: where it is, what it is for, its hosts and what the panel does there by itself."""
from urllib.parse import parse_qs, urlencode

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from admin.decorators import superuser_only
from logs.audit import audit

from . import focus, pool, redundancy
from . import inventory as fleet_tree
from .models import Cluster, Compute, Organization

AUTOMATION = ("balance",)


def _place(text, places):
    asked = parse_qs(text, keep_blank_values=True)
    place = (asked.get("customer", [""])[0], asked.get("site", [""])[0])
    return place if place in places else None


def _read(data, hosts, places):
    """({what was chosen}, {field: why it cannot be})"""
    wrong, wanted = {}, {"name": data.get("name", "").strip(), "place": _place(data.get("place", ""), places), "rule": data.get("placement_rule", "balanced"),
                         "hosts": [host for host in hosts if str(host.pk) in data.getlist("hosts")], "group": None}
    if not wanted["name"] or len(wanted["name"]) > 80 or not wanted["name"].isprintable():
        wrong["name"] = _("Write a name of at most 80 characters.")
    if wanted["place"] is None:
        wrong["place"] = _("Choose where the cluster is.")
    elif Cluster.objects.filter(customer=wanted["place"][0], datacenter=wanted["place"][1], name=wanted["name"]).exists():
        wrong["name"] = _("This cluster already exists.")
    if wanted["rule"] not in dict(Cluster.POLICIES):
        raise Http404
    try:
        wanted["pool"] = pool.wanted(data) if "pool_mode" in data else {}
    except ValidationError as error:
        wrong["pool"] = " ".join(error.messages)
    try:
        wanted["group"] = redundancy.made(data, wanted["hosts"])
    except ValidationError as error:
        wrong["group"] = " ".join(error.messages)
    return wanted, wrong


def _make(request, wanted):
    (customer, site), modes = wanted["place"], {mode: request.POST.get(mode) == "on" for mode in AUTOMATION}
    place = " / ".join((customer or "Default", site, wanted["name"]))
    with transaction.atomic(), audit(request, None, f"Cluster {place}", "create cluster"):
        Organization.objects.get_or_create(name=customer, site=site)
        cluster = Cluster.objects.create(customer=customer, datacenter=site, name=wanted["name"], placement_rule=wanted["rule"], pool=wanted["pool"], automation={
            **modes, "owner": request.user.pk, "changed": timezone.now().timestamp(), "last_move": 0} if any(modes.values()) else {})
        for host in Compute.objects.select_for_update().filter(pk__in=[host.pk for host in wanted["hosts"]]):
            with audit(request, host, f"Host {host.name}", f"move {host.placement} → {place}"):
                Compute.objects.filter(pk=host.pk).update(customer=customer, datacenter=site, cluster=cluster.name)
        redundancy.tidy()  # the hosts have left the groups of their old cluster
        if wanted["group"]:
            redundancy.begin(request, cluster, wanted["group"])
    return redirect(reverse("computes") + "?" + urlencode({"site": site, "customer": customer, "cluster": cluster.name}))


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def create(request):
    hosts = list(Compute.objects.prefetch_related("tags").order_by("name"))
    places = sorted((place for place in fleet_tree.branches(hosts, Cluster.objects.all()) if place[1]), key=lambda place: (place[0].casefold(), place[1].casefold()))
    data, wrong = request.POST, {}
    if request.method == "POST":
        wanted, wrong = _read(data, hosts, places)
        if not wrong:
            try:
                return _make(request, wanted)
            except ValidationError as error:  # no room for its redundancy group
                wrong["group"] = " ".join(error.messages)
    at = _place(data.get("place", ""), places) if data else _place(request.GET.urlencode(), places) or next(
        (place for place in places if place[0] == request.GET.get("customer")), None)
    board = redundancy.asked(data, hosts)
    found = focus.sizes(hosts)
    for host in hosts:
        host.measure = found.get(host.pk)
        host.size = focus.size(host.measure) if host.measure else ""
        host.chosen = str(host.pk) in data.getlist("hosts")
    return render(request, "computes/cluster_new.html", {
        "places": [(urlencode({"customer": customer, "site": site}), f"{customer or 'Default'} / {site}", (customer, site) == at) for customer, site in places],
        "hosts": hosts, "wrong": wrong, "sent": data, "policies": Cluster.POLICIES, "modes": pool.MODES,
        "account": {"mode": data.get("pool_mode", pool.ALL), "own": data.get("pool_own", 2), "cpu": data.get("pool_cpu", 4), "disk": data.get("pool_disk", 0)},
        "board": board, "loose": [host for host in hosts if not any(host in side for side in board["sides"])]})
