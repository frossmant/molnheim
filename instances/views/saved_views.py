"""The VM list's saved views, kept with the account: a name and what static/js/saved_views.js reads and applies."""
import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from accounts.models import UserAttributes

LIMIT = 20
TEXTS = {"search": 200, "state": 40, "tag": 40, "rows": 5, "restart": 10, "power": 20}


def cleaned(raw):
    """The view as the page may read it again: known keys, plain and short values; ValueError otherwise."""
    if len(raw) > 8000 or not isinstance(data := json.loads(raw), dict):
        raise ValueError
    view = {key: str(data.get(key) or "")[:size] for key, size in TEXTS.items()}
    view.update({key: data.get(key) is True for key in ("favorites", "noticed")})
    hidden, shown, sort = data.get("hidden") or [], data.get("shown") or [], data.get("sort")
    if not isinstance(hidden, list) or not isinstance(shown, list) or not (sort is None or isinstance(sort, list) and len(sort) == 2):
        raise ValueError
    return {**view, "hidden": [str(name)[:80] for name in hidden[:20]], "shown": [str(name)[:80] for name in shown[:20]], "sort": sort and [str(value)[:80] for value in sort]}


@require_POST
@login_required
def saved_views(request):
    name = request.POST.get("name", "").strip()[:40]
    with transaction.atomic():
        UserAttributes.objects.get_or_create(user=request.user)
        own = UserAttributes.objects.select_for_update().get(user=request.user)
        views = [row for row in own.vm_views if row["name"] != name]
        if "delete" in request.POST:
            own.vm_views = views
            own.save(update_fields=["vm_views"])
        else:
            try:
                view = cleaned(request.POST.get("view", ""))
            except ValueError:
                view = None
            if not name or view is None:
                messages.error(request, _("The view could not be saved. Reload the page and try again."))
            elif len(views) >= LIMIT:
                messages.error(request, _("At most %(limit)d views are kept: delete one first.") % {"limit": LIMIT})
            else:
                own.vm_views = sorted([*views, {"name": name, "view": view}], key=lambda row: row["name"].casefold())
                own.save(update_fields=["vm_views"])
                messages.success(request, _("The view %(name)s is saved.") % {"name": name})
    back = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        back = reverse("instances:index")
    return redirect(back)
