# Modified for Molnheim.
from libvirt import VIR_DOMAIN_RUNNING, VIR_DOMAIN_SHUTDOWN_ACPI_POWER_BTN, VIR_DOMAIN_XML_INACTIVE, libvirtError
from lxml import etree
from vrtManager.nodedevs import check_hostdevs
from . import VIR_ERR_AGENT_COMMAND_FAILED


class PowerMixin:
    def start(self, flags=0):
        self.instance.createWithFlags(flags)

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
