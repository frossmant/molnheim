"""What a VM needs to start on another host when its own is gone (computes.lost). Its settings (SavedConfig) are kept of every VM each time the monitor
reads its host. This keeps the rest, which is only in files of its host: the UEFI settings and what the TPM holds, of the VMs that are to start
elsewhere (computes.focus). The worker reads them over SSH, one session for each host, and keeps them encrypted in the panel's database."""
import base64
import hashlib
import logging
import re
import subprocess
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from os.path import dirname

from django.core.exceptions import ValidationError
from django.db import close_old_connections, connections
from django.db.models import Max
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from lxml import etree

from computes import bmc, focus
from computes.models import Cluster
from computes.remote import ssh, words
from operations.utils import say
from operations.utils import words as told
from vrtManager.connection import CONN_SSH, NVRAM_DIR, SWTPM_DIR

from .activity import busy_vms
from .models import Instance, RestartCopy, SavedConfig

logger = logging.getLogger(__name__)
EVERY = timedelta(minutes=15)
AT_ONCE = 8  # hosts
MOST = 4 << 20  # bytes of a file, compressed
_running = None

# one line for each file: "same <n>", "file <n> <sha256> <base64>", or why not. Read twice: one that is written meanwhile is left for the next time.
SCRIPT = r"""export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
[ "$(id -u)" = 0 ] && sudo= || sudo="sudo -n"
sum() { $sudo sha256sum -- "$1" 2>/dev/null | cut -d' ' -f1 | tr -d '\\'; }
one() {
  before=$(sum "$2")
  if [ -z "$before" ]; then echo "gone $1"; return; fi
  if [ "$before" = "$3" ]; then echo "same $1"; return; fi
  data=$($sudo gzip -c -- "$2" 2>/dev/null | head -c @MOST@ | base64 | tr -d '\n')
  if [ "$(sum "$2")" = "$before" ]; then echo "file $1 $before $data"; else echo "busy $1"; fi
}
all() {
  if ! $sudo test -d "$2"; then echo "none $1"; return; fi
  $sudo find "$2" -maxdepth 1 -type f ! -name '.*' ! -name 'TMP*' 2>/dev/null | sort | while IFS= read -r path; do one "$1 $(printf %s "${path##*/}" | base64 | tr -d '\n')" "$path" ""; done
  echo "end $1"
}
$sudo true 2>/dev/null || { echo refused; exit; }
""".replace("@MOST@", str(MOST + 1))


def parts(xml):
    """(the path of the UEFI settings in libvirt's own directory or None, whether it has a TPM of libvirt's)"""
    tree = etree.fromstring(xml)
    nvram = tree.xpath("string(os/nvram/source/@file)") or (tree.findtext("os/nvram") or "").strip()
    return nvram if nvram and dirname(nvram) == NVRAM_DIR else None, bool(tree.xpath("devices/tpm[backend/@type='emulator']"))


def wanted():
    """{host: its VMs that are to start elsewhere}, of the hosts that have a second one beside them."""
    found = {}
    for cluster in Cluster.objects.all():
        hosts = focus.members(cluster)
        if len(hosts) < 2:
            continue
        vms = focus.restarted(hosts)
        by_pk = {host.pk: host for host in hosts}
        for vm in vms.only("pk", "uuid", "name", "compute_id", "running_id"):
            found.setdefault(by_pk[vm.compute_id], []).append(vm)
    return found


def _plain(packed):
    """The bytes of a file as the host sent it; ValueError when it is not whole."""
    raw = base64.b64decode(packed, validate=True)
    if len(raw) > MOST:
        raise ValueError
    try:
        return zlib.decompress(raw, 31)
    except zlib.error:
        raise ValueError from None


def fetch(host, asked):
    """asked: [(uuid, path of the UEFI settings or None, their sha256 as kept, whether it has a TPM)]. Returns {uuid: {"nvram": ("same",) or
    ("file", sha256, packed) or (why not,), "tpm": {name: packed} or why not}}; None when the host could not be asked."""
    lines = []
    for n, (uuid, nvram, known, tpm) in enumerate(asked):
        if nvram:
            lines.append(f"one {words(f'{n} nvram', nvram, known)}")
        if tpm:
            lines.append(f"all {words(f'{n} tpm', f'{SWTPM_DIR}/{uuid}/tpm2')}")
    script = SCRIPT + "\n".join(lines) + "\necho whole\n"
    try:
        done = subprocess.run(ssh(host), input=script.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.SubprocessError, ValidationError):
        return None
    text = done.stdout.decode("ascii", "replace")
    if text.strip() == "refused":
        return {uuid: {"nvram": ("refused",), "tpm": "refused"} for uuid, *_rest in asked}
    if not text.endswith("whole\n"):
        return None
    found = {uuid: {"nvram": ("gone",), "tpm": {}} for uuid, *_rest in asked}
    for line in text.splitlines():
        match = re.match(r"(same|gone|busy|none|end|file) (\d+) (nvram|tpm)(?: (.*))?$", line)
        if not match:
            continue
        kind, n, part, rest = match.groups()
        row, rest = found[asked[int(n)][0]], (rest or "").split(" ")
        if part == "nvram":
            row["nvram"] = (kind, *rest) if kind == "file" else (kind,)
        elif kind in ("busy", "gone"):
            row["tpm"] = "busy"
        elif kind == "none":
            row["tpm"] = "none"
        elif kind == "file" and isinstance(row["tpm"], dict):
            name, digest, packed = rest
            row["tpm"][base64.b64decode(name).decode()] = (digest, packed)
    return found


WHY = {"refused": gettext_noop("Its host lets the panel's SSH user read no files as root"), "none": gettext_noop("Its host has no files of its TPM"),
       "gone": gettext_noop("Its host has no file with its UEFI settings"), "busy": None}


def _checked(digest, packed):
    if hashlib.sha256(_plain(packed)).hexdigest() != digest:
        raise ValueError
    return packed


def note(vm, copy, nvram, tpm, got):
    """Keeps what was read of the VM. What could not be read leaves what is kept, and says why."""
    files, errors = {**copy.files} if copy else {}, []
    # libvirt makes them at the first start: a VM that is off and has none never started, and nothing is missing
    files["blank"] = [part for part, missing in (("nvram", got["nvram"][0] == "gone"), ("tpm", got["tpm"] in ("none", {})))
                      if missing and vm.running_id == "" and not files.get(part)]
    if not nvram:
        files.pop("nvram", None)
    elif got["nvram"][0] == "file":
        try:
            files["nvram"] = _checked(*got["nvram"][1:])
            files["nvram_sum"] = got["nvram"][1]
        except (ValueError, TypeError):
            errors.append(say(gettext_noop("Its UEFI settings could not be read whole")))
    elif "nvram" not in files["blank"] and got["nvram"][0] != "same" and WHY[got["nvram"][0]]:
        errors.append(say(WHY[got["nvram"][0]]))
    if not tpm:
        files.pop("tpm", None)
    elif isinstance(got["tpm"], dict) and got["tpm"]:
        try:
            files["tpm"] = {name: _checked(*pair) for name, pair in got["tpm"].items()}
        except ValueError:
            errors.append(say(gettext_noop("What its TPM holds could not be read whole")))
    elif "tpm" not in files["blank"] and (why := WHY["none" if got["tpm"] == {} else got["tpm"]]):
        errors.append(say(why))
    busy = got["nvram"][0] == "busy" and nvram or tpm and got["tpm"] == "busy"
    values = {"files": files, "tried_at": timezone.now(), "error": errors[0] if errors else []}
    if not errors and not busy:
        values["at"] = values["tried_at"]
    if Instance.objects.filter(pk=vm.pk).exists():
        RestartCopy.objects.update_or_create(instance_id=vm.pk, defaults=values)


def look(host, vms):
    """Reads those of the host's VMs that are due."""
    busy, now = busy_vms(), timezone.now()
    vms = [vm for vm in vms if vm.uuid not in busy]
    copies = {copy.instance_id: copy for copy in RestartCopy.objects.filter(instance__in=vms)}
    newest = SavedConfig.objects.filter(instance__in=vms).order_by().values("instance").annotate(last=Max("pk")).values("last")
    settings = dict(SavedConfig.objects.filter(pk__in=newest).values_list("instance", "xml"))
    asked, about = [], {}
    for vm in vms:
        copy = copies.get(vm.pk)
        if vm.pk not in settings or copy and now - copy.tried_at < EVERY:
            continue
        nvram, tpm = parts(settings[vm.pk])
        if not nvram and not tpm:
            if copy:
                copy.delete()
            continue
        asked.append((vm.uuid, nvram, copy.files.get("nvram_sum", "") if copy else "", tpm))
        about[vm.uuid] = (vm, copy, nvram, tpm)
    if not asked or not host.status:
        return
    got = fetch(host, asked)
    for uuid, args in about.items():
        if got is None:
            RestartCopy.objects.update_or_create(instance_id=args[0].pk, defaults={"tried_at": now, "error": say(gettext_noop("Its host could not be asked over SSH"))})
        else:
            note(*args, got[uuid])


def _alone(pair):
    try:
        look(*pair)
    except Exception as error:  # nothing of the files in the log
        logger.warning("The restart copies of host %s failed (%s)", pair[0].pk, type(error).__name__)
    finally:
        connections.close_all()


def run():
    """The worker's periodic task; the hosts are read in threads of their own, as one may take long to answer."""
    global _running
    if _running and _running.is_alive():
        return
    hosts = wanted()
    RestartCopy.objects.exclude(instance__in=[vm.pk for vms in hosts.values() for vm in vms]).delete()  # secrets that nothing needs any more
    todo = [(host, vms) for host, vms in hosts.items() if host.type == CONN_SSH and not host.off_since]
    if not todo:
        return

    def work():
        try:
            with ThreadPoolExecutor(AT_ONCE, "restart-copy") as pool:
                list(pool.map(_alone, todo))
        finally:
            close_old_connections()

    _running = threading.Thread(target=work, name="restart-copies", daemon=True)
    _running.start()


# -- what is kept ------------------------------------------------------------

def nvram_of(uuid):
    """(the bytes of the VM's UEFI settings, when they were last seen so), or None."""
    copy = RestartCopy.objects.filter(instance__uuid=uuid).first()
    return (_plain(copy.files["nvram"]), copy.at or copy.tried_at) if copy and copy.files.get("nvram") else None


def tpm_of(uuid):
    """({name: bytes} of the VM's TPM, when it was last seen so), or None."""
    copy = RestartCopy.objects.filter(instance__uuid=uuid).first()
    return ({name: _plain(packed) for name, packed in copy.files["tpm"].items()}, copy.at or copy.tried_at) if copy and copy.files.get("tpm") else None


def blank(uuid, part):
    """Whether the VM never started, so that there is no such file of it yet. One seen running since is no longer so."""
    copy = RestartCopy.objects.filter(instance__uuid=uuid, instance__running_id="").first()
    return bool(copy) and part in copy.files.get("blank", ())


def state(vm):
    """[(good, text)] of what the VM would need to start on another host, for its settings."""
    from computes.lost import stays

    saved = vm.saved_configs.first()
    if saved is None:
        return [(False, _("Its settings were not read yet"))]
    copy, (nvram, tpm) = RestartCopy.objects.filter(instance=vm).first(), parts(saved.xml)

    def when(at):
        return f"{timezone.localtime(at):%Y-%m-%d %H:%M}"
    rows = [(True, _("Settings saved, last changed %(time)s") % {"time": when(saved.at)})]
    files = copy.files if copy else {}
    for there, key, good, missing in ((nvram, "nvram", _("UEFI settings saved, seen %(time)s"), _("UEFI settings not saved yet: it would start with new ones")),
                                      (tpm, "tpm", _("TPM saved, seen %(time)s"), _("TPM not saved yet"))):
        if there and blank(vm.uuid, key):
            rows.append((True, _("Never started: it has no UEFI settings to save yet") if key == "nvram" else _("Never started: its TPM is still empty")))
        elif there:
            rows.append((True, good % {"time": when(copy.at or copy.tried_at)}) if files.get(key) else (False, missing))
    if copy and copy.error:
        rows.append((False, told(copy.error)))
    if why := stays(saved.xml, vm.uuid):
        rows.append((False, why))
    beside = {str(host.pk): host.name for host in focus.beside(vm.compute)}
    answers = {pk: why for pk, why in vm.elsewhere.get("hosts", {}).items() if pk in beside}
    if fine := [beside[pk] for pk, why in answers.items() if not why]:
        rows.append((True, _("Its disks and networks are there on: %(hosts)s") % {"hosts": ", ".join(sorted(fine))}))
    # while one host has all, another that does not is worth knowing and no more
    rows += [(None if fine else False, told(why)) for why in answers.values() if why]
    if vm.elsewhere and not answers:
        rows.append((False, _("No host of the cluster is chosen for it")))
    if not beside:
        rows.append((False, _("No other host of its redundancy group can take it.")))
    if why := bmc.trouble(vm.compute):
        rows.append((False, _("If its host is lost, you start the VM on another one yourself: %(reason)s") % {"reason": told(why)}))
    loss = vm.compute.loss
    if loss.get("at"):
        fits = vm.name not in loss.get("stuck", [])
        rows.append((fits, _("Fits on another host") if fits else _("Fits on no other host: see “If this host fails” on its host")))
    return rows
