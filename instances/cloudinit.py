"""Cloud-init templates (models.CloudTemplate): what a new VM installs and runs at its first start. Written under
Administration, chosen when a VM is created, and a start for the user-data of a VM (its settings)."""
import re

import yaml
from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods

from admin.decorators import superuser_only
from logs.audit import audit
from vrtManager import util

from .models import CloudTemplate

LONGEST = 65536
HEADER = "#cloud-config"
# examples to start a template from; packages by their names in openSUSE, SLES and most other distributions
STARTERS = {
    "base": (gettext_lazy("Base server"), gettext_lazy("Updates, the guest agent and a few tools"), """#cloud-config
hostname: {{ hostname }}
package_update: true
package_upgrade: true
packages:
  - qemu-guest-agent
  - curl
  - vim
runcmd:
  - systemctl enable --now qemu-guest-agent
"""),
    "containers": (gettext_lazy("Container host"), gettext_lazy("Docker, started with the VM"), """#cloud-config
hostname: {{ hostname }}
package_update: true
packages:
  - qemu-guest-agent
  - docker
runcmd:
  - systemctl enable --now qemu-guest-agent docker
"""),
    "web": (gettext_lazy("Web server"), gettext_lazy("nginx with a first page that names the VM"), """#cloud-config
hostname: {{ hostname }}
package_update: true
packages:
  - qemu-guest-agent
  - nginx
write_files:
  - path: /srv/www/htdocs/index.html
    content: |
      <h1>{{ vm_name }}</h1>
runcmd:
  - systemctl enable --now qemu-guest-agent nginx
"""),
}


def clean(text):
    """The user-data with one kind of line end, "" when blank; refused (ValidationError) unless cloud-init takes it."""
    text = text.replace("\r\n", "\n")
    if not text.strip():
        return ""
    try:
        # the words filled in at the creation are not YAML yet
        if text.splitlines()[0].strip() == HEADER and isinstance(yaml.safe_load(fill(text, "vm", "vm")), dict):
            return text
    except (yaml.YAMLError, ValueError, RecursionError):
        pass
    raise forms.ValidationError(_("Start with #cloud-config and provide a YAML mapping."))


def fill(text, name, hostname):
    return re.sub(r"\{\{ *(vm_name|hostname) *\}\}", lambda word: {"vm_name": name, "hostname": hostname}[word[1]], text)


def chosen(data):
    """The template a new VM's form names, None without one."""
    key = str(data.get("cloud_template") or "")
    if not key:
        return None
    template = CloudTemplate.objects.filter(pk=int(key)).first() if re.fullmatch(r"[0-9]{1,18}", key) else None
    if template is None:
        raise util.OperationError(_("The chosen cloud-init template is no longer there."))
    return template


def user_data(template, keys, name, hostname):
    """The template for one VM, with the SSH keys chosen for it beside its own."""
    content = yaml.safe_load(fill(template.data, name, hostname))
    own = content.get("ssh_authorized_keys") or []
    if keys or own:
        content["ssh_authorized_keys"] = list(dict.fromkeys([*keys, *(own if isinstance(own, list) else [own])]))
    return HEADER + "\n" + yaml.safe_dump(content, sort_keys=False, allow_unicode=True, width=1000)


class TemplateForm(forms.ModelForm):
    data = forms.CharField(max_length=LONGEST, strip=False, label=gettext_lazy("User-data"),
                           widget=forms.Textarea(attrs={"rows": 20, "class": "form-control font-monospace", "spellcheck": "false"}))

    class Meta:
        model = CloudTemplate
        fields = ["name", "description", "data"]

    def clean_data(self):
        return clean(self.cleaned_data["data"])


@superuser_only
@never_cache
@require_GET
def templates(request):
    return render(request, "instances/cloud_templates.html", {
        "templates": CloudTemplate.objects.all(),
        "starters": [{"key": key, "name": name, "text": text} for key, (name, text, _data) in STARTERS.items()]})


@superuser_only
@sensitive_post_parameters("data")
@never_cache
@require_http_methods(["GET", "POST"])
def template(request, pk=None):
    row = get_object_or_404(CloudTemplate, pk=pk) if pk else None
    if request.method == "POST" and row and "delete" in request.POST:
        with audit(request, None, f"Cloud-init template {row.name}", "delete"):
            row.delete()
        messages.success(request, _("Template deleted. The VMs made with it stay as they are."))
        return redirect("instances:cloud_templates")
    initial = {}
    if not row and (start := STARTERS.get(request.GET.get("start"))):
        initial = dict(zip(("name", "description", "data"), start))
    form = TemplateForm(request.POST or None, instance=row, initial=initial)
    if request.method == "POST" and form.is_valid():
        form.instance.updated_by = request.user.username
        with audit(request, None, f"Cloud-init template {form.cleaned_data['name']}", "change" if row else "create"):
            form.save()
        messages.success(request, _("Template saved."))
        return redirect("instances:cloud_templates")
    return render(request, "instances/cloud_template.html", {"form": form, "template": row})
