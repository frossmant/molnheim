# Modified for Molnheim.
"""Where the VMs of a bulk migration or a balance can migrate without a disk
copy, each host and each directory a pair of hosts may share asked once:
the pages ask it for every VM and destination."""

import os

from django.utils.translation import gettext_lazy as _
from lxml import etree
from libvirt import VIR_DOMAIN_XML_INACTIVE, libvirtError
from vrtManager.connection import definition
from vrtManager.network import migration_requirements
from vrtManager.instance import file_disks, wvmInstances
from vrtManager.instance.migration import qemu_of, refuse_unmovable
from molnheim.middleware import error_text


class Reach:
    def __init__(self, request):
        self.request = request
        self.conns = {}  # compute pk: its connection
        self.hosts = set()  # (source pk, target pk) a VM of the source was found able to go to
        self.cards = {}
        self.network_checks = {}
        self.qemus = {}  # VM pk: what its host runs it with (qemu_of)
        self.emulators = {}  # (target pk, qemu_of): why the target's QEMU cannot run it, or None
        self.shared = {}  # (source pk, target pk, directory): whether both hosts see it as one, or why not known
        self.directories = {}  # VM pk: the directories of its file disks, or the error that read them

    def _conn(self, compute):
        if compute.pk not in self.conns:
            self.conns[compute.pk] = wvmInstances(compute.hostname, compute.login, compute.type)
        return self.conns[compute.pk]

    def refusal(self, instance, target):
        """Why the VM cannot migrate to target in a bulk migration, or None:
        target is another host the panel reaches, whose QEMU runs the VM, and
        both hosts see every disk file of the VM, now and at its next start (one
        they do not takes a copy, chosen on the VM's Migrate tab)."""
        from computes.apart import forbidden
        from instances.jobs import migration_target

        if not instance.compute.shares_cluster(target) and not (instance.info and instance.info[0] == 5):
            return _("Live migration requires both hosts to be in the same cluster.")
        pair = (instance.compute_id, target.pk)
        if pair not in self.hosts:
            # kept once it passed: a refusal may be the VM's own (gone meanwhile), not the hosts'
            try:
                migration_target(instance, target.pk)
                self.hosts.add(pair)
            except libvirtError as err:
                return error_text(self.request, err)
        if rule := forbidden(instance.pk, target):
            return _("The rule %(rule)s does not let the VM run on %(host)s") % {"rule": rule.name, "host": target.name}
        if instance.pk not in self.directories:
            try:
                domain = instance.proxy.instance
                xmls = (definition(domain), domain.XMLDesc(VIR_DOMAIN_XML_INACTIVE))
                refuse_unmovable(domain, instance.info[0] if instance.info else None, xmls)
                self.qemus[instance.pk] = list(dict.fromkeys(map(qemu_of, xmls)))
                self.cards[instance.pk] = [card for xml in xmls for card in etree.fromstring(xml).findall("devices/interface")]
                self.directories[instance.pk] = {os.path.dirname(path) for xml in xmls for _disk, path in file_disks(xml)}
            except libvirtError as err:
                self.directories[instance.pk] = error_text(self.request, err)
        if isinstance(self.directories[instance.pk], str):
            return self.directories[instance.pk]
        for qemu in self.qemus[instance.pk]:
            key = (target.pk, qemu)
            if key not in self.emulators:
                try:
                    self._conn(target).check_emulator(*qemu)
                    self.emulators[key] = None
                except libvirtError as err:
                    self.emulators[key] = error_text(self.request, err)
            if self.emulators[key]:
                return self.emulators[key]
        cards = self.cards[instance.pk]
        requirements = migration_requirements(cards)
        if any(requirements):
            key = (*pair, *requirements)
            if key not in self.network_checks:
                try:
                    self._conn(target).check_migration_networks(self._conn(instance.compute), cards)
                    self.network_checks[key] = None
                except libvirtError as err:
                    self.network_checks[key] = error_text(self.request, err)
            if self.network_checks[key]:
                return self.network_checks[key]
        for directory in sorted(self.directories[instance.pk]):
            key = (*pair, directory)
            if key not in self.shared:
                try:
                    self.shared[key] = self._conn(target).shares(self._conn(instance.compute), directory)
                except libvirtError as err:  # a host's pools could not be read: not that destination
                    self.shared[key] = error_text(self.request, err)
            if isinstance(self.shared[key], str):
                return self.shared[key]
            if not self.shared[key]:
                return _("A disk file is not on storage both hosts share: migrate it from its page")
        return None
