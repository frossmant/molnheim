# Modified for Molnheim.
from django.utils.translation import gettext_noop
from libvirt import VIR_DOMAIN_AFFECT_CONFIG, VIR_DOMAIN_AFFECT_LIVE, VIR_DOMAIN_XML_SECURE
from lxml import etree
from vrtManager import util
from . import PERSISTENT_XML


class NetworkMixin:
    def add_network(
        self, mac_address, source, source_type="net", model="virtio", nwfilter=None
    ):

        if source_type == "net":
            interface_type = "network"
        elif source_type == "bridge":
            interface_type = "bridge"
        else:
            interface_type = "direct"

        # Built with lxml so posted values are escaped, never parsed as XML.
        iface = etree.Element("interface", type=interface_type)
        if mac_address:  # otherwise libvirt generates one
            etree.SubElement(iface, "mac", address=mac_address)
        if interface_type == "network":
            etree.SubElement(iface, "source", network=source)
        elif interface_type == "direct":
            etree.SubElement(iface, "source", dev=source, mode="bridge")
        else:
            etree.SubElement(iface, "source", bridge=source)
        if model and model != "default":  # default: no model, libvirt chooses
            etree.SubElement(iface, "model", type=model)
        if nwfilter:
            etree.SubElement(iface, "filterref", filter=nwfilter)
        self.check_card(iface)
        self._attach_device(etree.tostring(iface).decode())

    def check_card(self, iface):
        """Refuses a network card whose network or filter this host does not have."""
        networks, filters = self.unknown_networks([iface])
        if networks:
            raise util.OperationError(gettext_noop("This host has no network %(name)s"), name=networks[0])
        if filters:
            raise util.OperationError(gettext_noop("This host has no network filter %(name)s"), name=filters[0])

    def _attach_device(self, xml):
        """Attach to the persistent definition and, when the VM is active, to
        the running one, in one call. QEMU checks a copy of the persistent
        definition before the hotplug, so a conflict there (a disk target or
        an agent channel already pending) changes neither, and a NIC without
        a MAC gets the same one in both. Still possible: a failure after a
        successful hotplug leaves the device in the running VM only, and a
        SCSI controller added for a disk that then fails to plug stays. An
        error never proves that a new volume is unused."""
        flags = VIR_DOMAIN_AFFECT_CONFIG
        if self.instance.isActive():
            flags |= VIR_DOMAIN_AFFECT_LIVE
        self.instance.attachDeviceFlags(xml, flags)

    def _definitions(self):
        """(XMLDesc flags, affect flag) of the definitions a device edit applies to:
        the running one when the VM is active (running or paused), and the
        persistent one. Each is edited from its own XML."""
        definitions = [(PERSISTENT_XML, VIR_DOMAIN_AFFECT_CONFIG)]
        if self.instance.isActive():
            definitions.insert(0, (VIR_DOMAIN_XML_SECURE, VIR_DOMAIN_AFFECT_LIVE))
        return definitions

    def _nic(self, xml_flags, mac_address):
        found = etree.fromstring(self._XMLDesc(xml_flags)).xpath(
            "./devices/interface[mac/@address=$mac]", mac=mac_address
        )
        return found[0] if found else None

    def delete_network(self, mac_address):
        """Detach the NIC; returns its persistent XML, or None if there is none."""
        removed = None
        for xml_flags, affect in self._definitions():
            nic = self._nic(xml_flags, mac_address)
            if nic is not None and nic.get("type") == "hostdev":
                raise util.OperationError(gettext_noop("A network interface that is a host device is removed in the XML editor"))
            if nic is not None:
                removed = etree.tostring(nic).decode()
                self.instance.detachDeviceFlags(removed, affect)
        return removed

    def change_network(self, old_mac, mac, source, source_type, model, nwfilter):
        """Edit the NIC with old_mac in the persistent definition, in place.

        Settings this form does not edit (QoS, link state, driver, PCI address)
        stay, and so does the source when source is None. A running VM gets
        the change at its next start.
        """
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        found = tree.xpath("./devices/interface[mac/@address=$mac]", mac=old_mac)
        if not found:
            raise util.OperationError(gettext_noop("No network interface with MAC %(old_mac)s"), old_mac=old_mac)
        iface = found[0]
        if iface.get("type") == "hostdev":
            raise util.OperationError(gettext_noop("A network interface that is a host device is changed in the XML editor"))

        if source is not None:
            iface_type = {"net": "network", "bridge": "bridge"}.get(source_type, "direct")
            iface.set("type", iface_type)
            for old_source in iface.findall("source"):
                iface.remove(old_source)
            source_attrs = {"network": {"network": source}, "bridge": {"bridge": source}}.get(
                iface_type, {"dev": source, "mode": "bridge"}
            )
            iface.insert(1, etree.Element("source", **source_attrs))

        iface.find("mac").set("address", mac)
        for old_model in iface.findall("model"):
            iface.remove(old_model)
        if model and model != "default":  # default: no model, libvirt chooses
            etree.SubElement(iface, "model", type=model)
        # the same filter keeps its parameters (clean-traffic's IP, for one)
        for old_filter in iface.findall("filterref"):
            if old_filter.get("filter") != nwfilter:
                iface.remove(old_filter)
        if nwfilter and iface.find("filterref") is None:
            etree.SubElement(iface, "filterref", filter=nwfilter)
        self.check_card(iface)

        self._defineXML(etree.tostring(tree).decode())

    def set_link_state(self, mac_address, state):
        found = False
        for xml_flags, affect in self._definitions():
            nic = self._nic(xml_flags, mac_address)
            if nic is None:
                continue
            found = True
            for link in nic.findall("link"):
                nic.remove(link)
            etree.SubElement(nic, "link", state=state)
            self.instance.updateDeviceFlags(etree.tostring(nic).decode(), affect)
        if not found:
            raise util.OperationError(gettext_noop("The VM has no network interface %(mac)s"), mac=mac_address)

    @staticmethod
    def _persistent_nic(tree, mac):
        """Refuses a MAC no NIC of the persistent definition has: a form
        loaded before the NIC changed."""
        if not tree.xpath("/domain/devices/interface[mac/@address=$mac]", mac=mac):
            raise util.OperationError(gettext_noop("Network interface %(mac)s is not in the definition"), mac=mac)

    def set_qos(self, mac, direction, average, peak, burst):
        if direction not in ("inbound", "outbound"):
            raise ValueError("Direction must be inbound or outbound")

        average = int(average)
        peak = int(peak)
        burst = int(burst)

        xml = f"<{direction} average='{average}' peak='{peak}' burst='{burst}'/>"

        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        self._persistent_nic(tree, mac)

        macs = tree.xpath("/domain/devices/interface/mac")
        for cur_mac in macs:

            if cur_mac.get("address") == mac:
                interface = cur_mac.getparent()
                band = interface.find("bandwidth")
                if band is None:
                    xml = "<bandwidth>" + xml + "</bandwidth>"
                    interface.append(etree.fromstring(xml))
                else:
                    direct = band.find(direction)
                    if direct is not None:
                        # keep what the form does not post (an inbound floor)
                        direct.attrib.update(etree.fromstring(xml).attrib)
                    else:
                        band.append(etree.fromstring(xml))
        new_xml = etree.tostring(tree).decode()
        self._defineXML(new_xml)

    def unset_qos(self, mac, direction):
        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        self._persistent_nic(tree, mac)
        for direct in tree.xpath(
            "/domain/devices/interface/bandwidth/{}".format(direction)
        ):
            band_el = direct.getparent()
            interface_el = (
                band_el.getparent()
            )  # parent bandwidth,its parent is interface
            parent_mac = interface_el.xpath("mac/@address")
            if parent_mac[0] == mac:
                band_el.remove(direct)

        self._defineXML(etree.tostring(tree).decode())
