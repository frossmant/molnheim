# Modified for Molnheim.
from django.utils.translation import gettext_noop
import contextlib
import ipaddress
from libvirt import VIR_DOMAIN_XML_SECURE
from xml.etree import ElementTree
from lxml import etree
from vrtManager import util
from . import PERSISTENT_XML


class ConsoleMixin:
    def get_telnet_port(self):
        telnet_port = None
        service_port = None
        tree = ElementTree.fromstring(self._XMLDesc(0))
        for console in tree.findall("devices/console"):
            if console.get("type") == "tcp":
                for elm in console:
                    if elm.tag == "source":
                        if elm.get("service"):
                            service_port = elm.get("service")
                    if elm.tag == "protocol":
                        if elm.get("type") == "telnet":
                            if service_port is not None:
                                telnet_port = service_port
        return telnet_port

    def get_console_listener_addr(self, config=False):
        listener_addr = util.get_xml_path(
            self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/devices/graphics[1]/@listen"
        )
        if listener_addr is None:
            listener_addr = util.get_xml_path(
                self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/devices/graphics[1]/listen/@address"
            )
            if listener_addr is None:
                return "127.0.0.1"
        return listener_addr

    def console_listens_locally(self):
        """True if the persistent definition binds the console to loopback
        addresses or a Unix socket only. Anything the XML does not pin down
        counts as not local: listen type network, or no address at all (the
        host's default in qemu.conf)."""
        graphic = etree.fromstring(self._XMLDesc(PERSISTENT_XML)).find("devices/graphics")
        if graphic is None:
            return True  # no console
        addresses = [graphic.get("listen")]
        local_types = 0
        for listen in graphic.findall("listen"):
            if listen.get("type") == "address":
                addresses.append(listen.get("address"))
            elif listen.get("type") in ("socket", "none"):
                local_types += 1
            else:
                return False
        addresses = [a for a in addresses if a]
        if not addresses:
            return local_types > 0
        try:
            return all(ipaddress.ip_address(a).is_loopback for a in addresses)
        except ValueError:  # a host name
            return False

    def get_console_listen_type(self, config=False):
        """address, network, socket or none; None for a console without a listen element"""
        return util.get_xml_path(self._XMLDesc(PERSISTENT_XML if config else 0), "/domain/devices/graphics[1]/listen/@type")

    def set_console_listener_addr(self, listener_addr):
        root = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        # The console is the first graphics device of the definition being
        # edited; the running VM may still have another type.
        graphic = root.find("devices/graphics")
        if graphic is None:
            return False
        listen = graphic.find("listen[@type='address']")
        if listen is None:
            raise util.OperationError(
                gettext_noop("The console listens on no address (on a network, a socket or nowhere); "
                             "change it in the XML editor"))
        if listener_addr:
            graphic.set("listen", listener_addr)
            listen.set("address", listener_addr)
        else:
            with contextlib.suppress(Exception):
                graphic.attrib.pop("listen")
                listen.attrib.pop("address")

        newxml = etree.tostring(root).decode()
        return self._defineXML(newxml)

    def set_console_type(self, console_type):
        """VNC: a VNC graphics device on localhost; "pty": no graphics, so the
        serial console opens (libvirt adds the serial port for the console)."""
        root = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        devices = root.find("devices")
        console = devices.find("console")
        if console_type == "pty" and console is not None and console.get("type") != "pty":
            raise util.OperationError(
                gettext_noop("The serial console is a %(type)s one, the browser opens only a pty one; "
                             "change it in the XML editor"), type=console.get("type"))
        graphics = devices.findall("graphics")
        for graphic in graphics:
            devices.remove(graphic)
        # libvirt refuses SPICE channels, USB redirection and smartcards
        # without SPICE graphics; SPICE audio goes silent
        for device in devices.xpath("channel[@type='spicevmc' or @type='spiceport'] | redirdev[@type='spicevmc']"
                                    " | smartcard[@type='spicevmc']"):
            devices.remove(device)
        for audio in devices.findall("audio[@type='spice']"):
            audio.set("type", "none")
        if console_type == "vnc":
            vnc = etree.SubElement(devices, "graphics", type="vnc", port="-1", autoport="yes", listen="127.0.0.1")
            # a SPICE console's keymap and password stay, a password VNC cannot take is replaced
            if graphics and graphics[0].get("keymap"):
                vnc.set("keymap", graphics[0].get("keymap"))
            passwd = graphics[0].get("passwd") if graphics else None
            if passwd is not None:
                fits = len(passwd) <= 8 and all(" " <= c <= "~" for c in passwd)
                vnc.set("passwd", passwd if fits else util.randomPasswd(8))
        elif console is None:
            etree.SubElement(devices, "console", type="pty")
        return self._defineXML(etree.tostring(root).decode())

    def get_console_socket(self):
        socket = util.get_xml_path(self._XMLDesc(0), "/domain/devices/graphics[1]/@socket")
        return socket

    def get_console_type(self, config=False):
        xml = self._XMLDesc(PERSISTENT_XML if config else 0)
        console_type = util.get_xml_path(xml, "/domain/devices/graphics[1]/@type")
        if console_type is None:
            console_type = util.get_xml_path(xml, "/domain/devices/console/@type")
        return console_type

    def get_console_port(self, console_type=None):
        if console_type is None:
            console_type = self.get_console_type()
        port = util.get_xml_path(
            self._XMLDesc(0),
            "/domain/devices/graphics[1][@type='%s']/@port" % console_type,
        )
        return port

    def get_console_passwd(self, config=False):
        return util.get_xml_path(
            self._XMLDesc(PERSISTENT_XML if config else VIR_DOMAIN_XML_SECURE), "/domain/devices/graphics[1]/@passwd"
        )

    def set_console_passwd(self, passwd):
        root = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        graphic = root.find("devices/graphics")
        if graphic is None:
            return False
        if passwd:
            graphic.set("passwd", passwd)
        else:
            graphic.attrib.pop("passwd", None)
        # an expiry set elsewhere would leave the new password unusable
        graphic.attrib.pop("passwdValidTo", None)

        newxml = etree.tostring(root).decode()
        return self._defineXML(newxml)

    def set_console_keymap(self, keymap):
        root = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        graphic = root.find("devices/graphics")
        if graphic is None:
            return False
        if keymap != "auto":
            graphic.set("keymap", keymap)
        else:
            with contextlib.suppress(Exception):
                graphic.attrib.pop("keymap")

        newxml = etree.tostring(root).decode()
        self._defineXML(newxml)

    def get_console_keymap(self, config=False):
        return (
            util.get_xml_path(
                self._XMLDesc(PERSISTENT_XML if config else VIR_DOMAIN_XML_SECURE), "/domain/devices/graphics[1]/@keymap"
            )
            or ""
        )
