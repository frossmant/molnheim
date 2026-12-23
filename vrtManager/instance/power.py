# Modified for Molnheim.
import logging

from libvirt import VIR_DOMAIN_RUNNING, VIR_DOMAIN_SHUTDOWN_ACPI_POWER_BTN, VIR_DOMAIN_XML_INACTIVE, libvirtError
from lxml import etree
from vrtManager.nodedevs import check_hostdevs
from . import VIR_ERR_AGENT_COMMAND_FAILED


logger = logging.getLogger(__name__)

# the free PCIe slots a VM starts with, for the disks and network devices added while it runs
SPARE_PCIE_SLOTS = 4


class PowerMixin:
    def spare_pcie_slots(self):
        """A running PCIe machine gets no new slot, and each virtio disk and NIC needs one: one that
        starts with too few free gets more first. Not a VM resumed from its saved state, whose hardware
        that is; and a VM that cannot be given them starts all the same. The slots added."""
        try:
            if self.instance.hasManagedSaveImage(0):
                return 0
            slots = self.get_pcie_slots(config=True)
            if slots and slots[1] < SPARE_PCIE_SLOTS:
                self.add_pcie_slots(SPARE_PCIE_SLOTS - slots[1])
                return SPARE_PCIE_SLOTS - slots[1]
        except libvirtError as err:
            logger.warning("No spare PCIe slots for %s: %s", self.instance.name(), err)
        return 0

    def start(self, flags=0):
        """Starts the VM; the PCIe slots it was given first, for its log row (utils.started)."""
        added = self.spare_pcie_slots()
        self.instance.createWithFlags(flags)
        return added

    def check_start_hostdevs(self, restore=True):
        """Refuses a start whose host devices the host cannot give now
        (check_hostdevs): a device given while free may since be another
        VM's or the host's, and libvirt takes a managed one from its host
        driver as the VM starts. The definition checked is the one the VM
        starts from: its saved state's when restored."""
        dom = self.instance
        restore = restore and dom.hasManagedSaveImage(0)
        xml = dom.managedSaveGetXMLDesc(0) if restore else dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE)
        check_hostdevs(self, dom.name(), [etree.fromstring(xml)], restore)

    def shutdown(self):
        """libvirt asks a connected guest agent first and waits 60 s for one
        that hangs before it presses the ACPI power button: an agent that
        does not answer a ping in AGENT_TIMEOUT is passed over. One that
        answers with an error (guest-ping disabled) may still shut it down."""
        flags = 0
        if self.instance.state()[0] == VIR_DOMAIN_RUNNING and self.is_agent_ready():
            try:
                self.ping_agent()
            except libvirtError as err:
                if err.get_error_code() != VIR_ERR_AGENT_COMMAND_FAILED:
                    flags = VIR_DOMAIN_SHUTDOWN_ACPI_POWER_BTN
        self.instance.shutdownFlags(flags)

    def force_shutdown(self):
        self.instance.destroy()

    def suspend(self):
        self.instance.suspend()

    def resume(self):
        self.instance.resume()
