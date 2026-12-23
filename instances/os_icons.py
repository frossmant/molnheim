"""Guest identity from the running agent or the configured libosinfo ID."""
import re

from django.templatetags.static import static
from django.utils.translation import gettext as _
from libvirt import libvirtError
from lxml.etree import XMLSyntaxError

from .addresses import defined_os


# Only these local assets may be selected by guest-supplied strings.
SYSTEMS = {
    "redhat": "rhel redhat redhatenterprise redhatenterpriselinux redhatenterpriseserver",
    "opensuse": "opensuse opensuseleap opensusetumbleweed opensuseslowroll",
    "suse": "suse sles sled sle slessap suselinuxenterprise",
    "ubuntu": "ubuntu kubuntu lubuntu xubuntu ubuntuserver",
    "debian": "debian", "fedora": "fedora", "centos": "centos centosstream",
    "almalinux": "alma almalinux", "rockylinux": "rocky rockylinux",
    "oracle": "ol oraclelinux", "amazonaws": "amzn amazonlinux",
    "linuxmint": "linuxmint mint", "alpinelinux": "alpine alpinelinux",
    "archlinux": "arch archlinux", "kalilinux": "kali kalilinux", "raspberrypi": "raspbian raspberrypios",
    "popos": "pop popos", "voidlinux": "void voidlinux", "elementary": "elementary elementaryos",
    "proxmox": "proxmox pve", "gentoo": "gentoo", "nixos": "nixos", "manjaro": "manjaro",
    "slackware": "slackware", "deepin": "deepin", "solus": "solus", "zorin": "zorin zorinos",
    "windows": "mswindows windows microsoftwindows win winxp winnt winvista winme winserver",
    "apple": "macos macosx osx darwin", "android": "android", "vmware": "esxi vmwareesxi",
    "solaris": "solaris opensolaris oraclesolaris sunos illumos openindiana",
    "freebsd": "freebsd", "netbsd": "netbsd", "openbsd": "openbsd",
    "beos": "beos", "haiku": "haiku haikuos", "dos": "dos msdos freedos pcdos",
    "linux": "linux gnulinux",
}
ALIASES = {alias: icon for icon, aliases in SYSTEMS.items() for alias in aliases.split()}


def identify(name):
    words = re.findall("[a-z0-9]+", str(name)[:120].lower())
    for end in range(len(words), 0, -1):
        key = "".join(words[:end])
        if key in ALIASES:
            return ALIASES[key]
        prefix = re.split("[0-9]", key, maxsplit=1)[0]
        if prefix in ALIASES:
            return ALIASES[prefix]
    return None


def guest_icon(instance):
    try:
        if instance.guest_agent_ready:
            info = instance.proxy.guest_identity()
            if not isinstance(info, dict):
                info = {}
            identity = info.get("name") or info.get("pretty-name") or info.get("id")
            version = info.get("version-id") or info.get("version")
            parts = [identity, version if version and str(version) not in str(identity) else None,
                     info.get("kernel-name"), info.get("kernel-release"), info.get("machine")]
            details = " · ".join(str(part)[:120] for part in parts if part)
            for field in ("id", "name", "pretty-name", "kernel-name"):
                icon = identify(info.get(field, ""))
                if icon:
                    label = info.get("pretty-name") or info.get("name") or info[field]
                    return {"src": static(f"os/{icon}.svg"), "label": str(label)[:120], "os": details}
            if details:
                return {"os": details}
    except libvirtError:
        pass
    try:
        name, family = defined_os(instance.inst_xml)
        icon = identify(name) or (identify(family) if family == "Windows" else None)
        if icon:
            return {"src": static(f"os/{icon}.svg"), "label": _("Configured OS · %(name)s") % {"name": name}}
    except (libvirtError, XMLSyntaxError, ValueError):
        pass
    return {}
