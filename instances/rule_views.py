"""The Rules tab of the Health page: the rules (rules.py) listed, turned on and off, changed, tried and made."""
import json
from types import SimpleNamespace

from django import forms
from django.contrib import messages
from django.db import transaction
from django.db.models import Max
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from lxml import etree

from admin.decorators import superuser_only
from logs.audit import audit
from vrtManager.instance.fixes import XML_PATH

from . import rules
from .models import HealthRule, Instance, SavedConfig

MOST_CONDITIONS = 20
SHOWN = 50  # VMs a test names


class RuleForm(forms.Form):
    """A rule. base: the built-in one it changes, whose words stay the panel's, in every language, when they are left as they are."""
    name = forms.CharField(label=gettext_lazy("Name"), max_length=80)
    text = forms.CharField(label=gettext_lazy("Advice"), max_length=1000, required=False, widget=forms.Textarea(attrs={"rows": 3}))
    level = forms.ChoiceField(label=gettext_lazy("Severity"), choices=list(rules.LEVELS.items()))
    page = forms.ChoiceField(label=gettext_lazy("Shown under"), choices=list(rules.PAGES.items()))
    each = forms.ChoiceField(label=gettext_lazy("Looks at"), choices=list(rules.EACH.items()))
    match_any = forms.ChoiceField(choices=[("", gettext_lazy("all of these are so")), ("1", gettext_lazy("any of these is so"))], required=False)
    on_vm = forms.BooleanField(label=gettext_lazy("Also in the VM's notifications and the VM list"), required=False)
    action = forms.ChoiceField(label=gettext_lazy("Remediate"), choices=[(name, action.label) for name, action in rules.ACTIONS.items()], required=False)
    wanted = forms.CharField(max_length=300, required=False)
    conditions = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args, base=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.base = base
        if base:  # its findings are known by what it looks at
            self.fields["page"].required = self.fields["each"].required = False

    def clean_conditions(self):
        try:
            given = json.loads(self.cleaned_data["conditions"])
        except ValueError:
            given = None
        if not isinstance(given, list) or not given or len(given) > MOST_CONDITIONS or not all(isinstance(row, dict) for row in given):
            raise forms.ValidationError(_("Add at least one condition."))
        each = self.base.each if self.base else self.cleaned_data.get("each")
        return [self._condition(row, each) for row in given]

    @staticmethod
    def _condition(row, each):
        field = rules.FIELDS.get(row.get("field"))
        if field is None or field.each not in ("vm", "any", each) or row.get("op") not in rules.OPS[field.kind]:
            raise forms.ValidationError(_("Choose what each condition asks."))
        found, value = {"field": row["field"], "op": row["op"], "value": None}, row.get("value")
        if row["field"] == "xml":
            path = str(row.get("path") or "").strip()
            try:
                etree.XPath(path)
            except etree.XPathError:
                raise forms.ValidationError(_("The XML path %(path)s is not a valid XPath.") % {"path": path or "—"}) from None
            found["path"] = path[:300]
        if row["op"] in ("set", "unset"):
            return found
        if field.kind == "number":
            try:
                number = float(str(value).replace(",", "."))
            except ValueError:
                number = -1
            if not 0 <= number < 1e9:
                raise forms.ValidationError(_("%(field)s needs a number.") % {"field": field.label})
            return {**found, "value": int(number) if number.is_integer() else number}
        if field.kind == "bool":
            return {**found, "value": value in (True, "true")}
        values = [part.strip()[:200] for part in (value if isinstance(value, list) else str(value or "").split(",")) if str(part).strip()]
        if not values or field.kind == "choice" and not set(values) <= set(field.choices):
            raise forms.ValidationError(_("%(field)s needs a value.") % {"field": field.label})
        return {**found, "value": values}

    def clean(self):
        data = super().clean()
        action, each = rules.ACTIONS.get(data.get("action", "")), self.base.each if self.base else data.get("each")
        if action is None or not each:
            return data
        wanted = data.get("wanted", "").strip()
        if action.each not in ("vm", "any", each):
            self.add_error("action", _("This change is not of what the rule looks at."))
        elif action.wanted is None:
            wanted = ""
        elif action.wanted == "number":
            if not wanted.isdecimal() or not 0 < int(wanted) < 10**9:
                self.add_error("wanted", _("Enter a whole number."))
        elif action.wanted == "xml":
            path = wanted.partition("=")[0].strip()
            if "=" not in wanted or not XML_PATH.fullmatch(path) or path.startswith("devices/hostdev"):
                self.add_error("wanted", _("Write the path and the value, as devices/memballoon/@model=none."))
            wanted = path + "=" + wanted.partition("=")[2].strip()
        elif wanted not in action.wanted:
            self.add_error("wanted", _("Choose the value to change it to."))
        data["wanted"] = wanted
        return data

    def values(self):
        """What a HealthRule keeps of the form: of a built-in rule what differs from the panel's."""
        data = self.cleaned_data
        found = {name: data[name] for name in ("name", "text", "conditions", "action", "wanted", "level", "on_vm")}
        found["match_any"] = bool(data["match_any"])
        found["text"] = found["text"].replace("\r\n", "\n").strip()
        if self.base is None:
            return {**found, "page": data["page"], "each": data["each"]}
        base = {name: getattr(self.base, name) for name in rules.KEPT}
        base.update(name=str(base["name"]), text=str(base["text"]), conditions=list(base["conditions"]))
        return {name: value for name, value in found.items() if value != base[name]}


def _initial(rule):
    return {"name": str(rule.name), "text": str(rule.text), "level": rule.level, "page": rule.page, "each": rule.each,
            "match_any": "1" if rule.match_any else "", "on_vm": rule.on_vm, "action": rule.action, "wanted": rule.wanted,
            "conditions": json.dumps(list(rule.conditions))}


def _catalog():
    """What the form's script draws the conditions and the values of a change from."""
    return {
        "fields": [{"id": name, "each": field.each, "label": str(field.label), "kind": field.kind, "choices": list(field.choices), "unit": str(field.unit)}
                   for name, field in rules.FIELDS.items()],
        "each": {name: str(label) for name, label in rules.EACH.items()},
        "ops": {kind: [[op, str(label)] for op, label in ops.items()] for kind, ops in rules.OPS.items()},
        "actions": {name: {"each": action.each, "wanted": list(action.wanted) if isinstance(action.wanted, tuple) else action.wanted}
                    for name, action in rules.ACTIONS.items()},
        "words": {"yes": _("yes"), "no": _("no"), "remove": _("Remove the condition"), "field": _("What it asks"), "op": _("Comparison"),
                  "value": _("Value"), "path": _("XPath, as devices/memballoon/@model"), "several": _("Several values are separated by commas."),
                  "auto": _("The best one the host has"), "xml": _("path=value, as devices/memballoon/@model=none")},
    }


@never_cache
@superuser_only
@require_GET
def rules_list(request):
    found = list(rules.all_rules().values())
    for rule in found:
        object.__setattr__(rule, "words", rules.described(rule))
        object.__setattr__(rule, "fix", rules.ACTIONS[rule.action].label if rule.action else "")
    return render(request, "health_rules.html", {
        "tab": "rules", "removed": [rule for rule in found if rule.removed],
        "groups": [(label, [rule for rule in found if rule.page == page and not rule.removed]) for page, label in rules.PAGES.items()]})


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def edit(request, slug=None):
    """Changes a rule, or makes one; ?from=, as a copy of another."""
    known = rules.all_rules()
    rule = known.get(slug)
    if slug and rule is None:
        raise Http404
    base = rules.BUILTIN.get(slug)
    if request.method == "POST":
        form = RuleForm(request.POST, base=base)
        if form.is_valid():
            values = form.values()
            title = values.get("name") or str(rule.name)
            with audit(request, None, f"Health rule {title}", "change" if rule else "add"), transaction.atomic():
                if base:
                    row, _made = HealthRule.objects.get_or_create(builtin=slug)
                else:
                    row = HealthRule.objects.select_for_update().get(pk=rule.pk) if rule else HealthRule()
                row.changes = values
                row.save()
            messages.success(request, _("The rule is saved. The VM list and the VMs' notifications follow within five minutes."))
            return redirect("health_rules")
    else:
        source = rule or known.get(request.GET.get("from"))
        initial = _initial(source) if source else {"level": "recommendation", "on_vm": True, "each": "vm", "conditions": "[]"}
        if source and not rule:
            initial["name"] = _("%(name)s (copy)") % {"name": source.name}
        form = RuleForm(initial=initial, base=base)
    return render(request, "health_rule.html", {"tab": "rules", "form": form, "rule": rule, "catalog": _catalog(),
                                                "each": rules.EACH[base.each] if base else "", "page_name": rules.PAGES[base.page] if base else ""})


@superuser_only
@require_POST
def change(request, slug):
    """Turns a rule on or off, removes it, or gives a built-in one back as the panel has it."""
    rule, action = rules.all_rules().get(slug), request.POST.get("action")
    if rule is None or action not in ("on", "off", "remove", "reset"):
        raise Http404
    with audit(request, None, f"Health rule {rule.name}", {"on": "turn on", "off": "turn off"}.get(action, action)), transaction.atomic():
        if action == "reset" or action == "remove" and not rule.builtin:
            HealthRule.objects.filter(pk=rule.pk).delete()
        else:
            row = HealthRule.objects.get(pk=rule.pk) if rule.pk else HealthRule(builtin=slug)
            if action == "remove":
                row.removed = True
            else:
                row.enabled = action == "on"
            row.save()
    return redirect("health_rules")


@never_cache
@superuser_only
@require_POST
def test(request):
    """What the rule of the form would find: judged by the VMs' settings as last kept, so no host is asked."""
    base = rules.BUILTIN.get(request.POST.get("slug"))
    form = RuleForm(request.POST, base=base)
    if not form.is_valid():
        return render(request, "health_rule_test.html", {"errors": [error for errors in form.errors.values() for error in errors]})
    values = form.values()
    row = SimpleNamespace(pk=0, builtin=base.slug if base else "", enabled=True, removed=False, changes=values)
    rule = rules.of_row(row)
    vms = Instance.objects.filter(is_template=False).select_related("compute").prefetch_related("tags").order_by("name")
    last = SavedConfig.objects.order_by().values("instance").annotate(last=Max("pk")).values("last")
    saved = dict(SavedConfig.objects.filter(pk__in=last).values_list("instance", "xml"))
    found, read = [], 0
    for vm in vms:
        if vm.pk in saved:
            read += 1
            vm.inst_xml = saved[vm.pk]
            found.extend((vm, finding) for finding in rules.check(rules.Facts(vm), [rule]))
    return render(request, "health_rule_test.html", {"found": found[:SHOWN], "count": len(found), "read": read,
                                                     "vms": len({vm.pk for vm, _finding in found})})
