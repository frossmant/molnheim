"""SNMP traps (v2c and v3) written by hand: a trap is one packet, and an SNMP library would be a dependency of every
offline installation. BER (X.690), RFC 3416 (the PDU), RFC 3414 (users) and RFC 3826 (AES)."""
import hashlib
import hmac
import os
import re
import time

INTEGER, OCTETS, NULL, OID, SEQUENCE, TIMETICKS, TRAP = 0x02, 0x04, 0x05, 0x06, 0x30, 0x43, 0xA7
UPTIME, TRAP_OID = "1.3.6.1.2.1.1.3.0", "1.3.6.1.6.3.1.1.4.1.0"
# protocol: (the hash, the bytes of its authentication code that are sent) (RFC 3414, RFC 7860)
AUTH = {"SHA": ("sha1", 12), "SHA-256": ("sha256", 24), "SHA-512": ("sha512", 48)}
OID_TEXT = re.compile(r"[0-2](\.(0|[1-9][0-9]{0,9})){2,60}")
_started = time.monotonic()


def _length(n):
    if n < 0x80:
        return bytes([n])
    data = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(data)]) + data


def tlv(tag, data):
    return bytes([tag]) + _length(len(data)) + data


def integer(value, tag=INTEGER):
    return tlv(tag, value.to_bytes(value.bit_length() // 8 + 1, "big", signed=True))


def octets(value):
    return tlv(OCTETS, value.encode() if isinstance(value, str) else value)


def oid(text):
    parts = [int(part) for part in text.split(".")]
    data = bytearray()
    for part in (parts[0] * 40 + parts[1], *parts[2:]):
        chunk = [part & 0x7F]
        while part := part >> 7:
            chunk.append(0x80 | part & 0x7F)
        data.extend(reversed(chunk))
    return tlv(OID, bytes(data))


def sequence(*items):
    return tlv(SEQUENCE, b"".join(items))


def pdu(trap, values, request_id):
    """The SNMPv2-Trap: when the sender started, which trap it is, and values: [(oid, an int or text)]."""
    binds = [sequence(oid(UPTIME), integer(int((time.monotonic() - _started) * 100) & 0xFFFFFFFF, TIMETICKS)),
             sequence(oid(TRAP_OID), oid(trap))]
    binds += [sequence(oid(name), integer(value) if isinstance(value, int) else octets(value)) for name, value in values]
    return tlv(TRAP, integer(request_id) + integer(0) + integer(0) + sequence(*binds))


def _request_id():
    return int.from_bytes(os.urandom(4), "big") >> 1


def v2c(trap, values, community):
    return sequence(integer(1), octets(community), pdu(trap, values, _request_id()))


def engine_id(seed):
    """The sender's engine ID, the same for an installation always: v3 receivers know the user by it."""
    return bytes.fromhex("80001f8805") + hashlib.sha256(b"molnheim-snmp:" + seed.encode()).digest()[:12]


def localized_key(name, password, engine):
    """RFC 3414 A.2: a megabyte of the password hashed, then for this engine."""
    data = password.encode()
    digest = hashlib.new(name, (data * (1048576 // len(data) + 1))[:1048576]).digest()
    return hashlib.new(name, digest + engine + digest).digest()


def v3(trap, values, *, user, engine, since, auth="", auth_key="", private=False, private_key=""):
    """A trap of a user. The sender's engine is the one that counts: its boots stay 1 and its time is that since
    `since` (seconds since 1970), so neither goes back when the panel restarts."""
    from cryptography.hazmat.decrepit.ciphers.modes import CFB
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

    boots, seconds = 1, max(0, int(time.time() - since)) & 0x7FFFFFFF
    scoped = sequence(octets(engine), octets(""), pdu(trap, values, _request_id()))
    name, size = AUTH[auth] if auth else ("", 0)
    salt = b""
    if auth and private:
        salt = os.urandom(8)
        key = localized_key(name, private_key, engine)[:16]
        encryptor = Cipher(algorithms.AES(key), CFB(boots.to_bytes(4, "big") + seconds.to_bytes(4, "big") + salt)).encryptor()
        scoped = octets(encryptor.update(scoped) + encryptor.finalize())
    flags = bytes([(1 if auth else 0) | (2 if salt else 0)])

    def message(code):
        security = sequence(octets(engine), integer(boots), integer(seconds), octets(user), octets(code), octets(salt))
        return sequence(integer(3), sequence(integer(_id), integer(65507), octets(flags), integer(3)), octets(security), scoped)

    _id = _request_id()
    if not auth:
        return message(b"")
    blank = message(bytes(size))
    code = hmac.new(localized_key(name, auth_key, engine), blank, name).digest()[:size]
    return message(code)


def mib(base):
    """The MIB of the traps below base, for the receiver to name them."""
    from .events import EVENTS

    def camel(slug):
        first, *rest = re.split(r"[._]", slug)
        return first + "".join(part.capitalize() for part in rest)

    names = [("Event", "The event, as vm.fault."), ("Level", "critical, warning or info."), ("Resolved", "Whether it is over."),
             ("Subject", "The event in one line."), ("Text", "What happened."), ("Host", "The host it is of."), ("Vm", "The virtual machine it is of."),
             ("VmUuid", "The UUID of the virtual machine."), ("User", "Who did it."), ("Time", "When, ISO 8601."), ("Url", "The page of the panel that tells more.")]
    objects = "\n\n".join(
        f"molnheim{name} OBJECT-TYPE\n    SYNTAX      {'TruthValue' if name == 'Resolved' else 'SnmpAdminString'}\n    MAX-ACCESS  accessible-for-notify\n"
        f'    STATUS      current\n    DESCRIPTION "{text}"\n    ::= {{ molnheimValues {n} }}' for n, (name, text) in enumerate(names, 1))
    held = ", ".join(f"molnheim{name}" for name, _text in names)
    traps = "\n\n".join(
        f"molnheim{camel('.' + slug)} NOTIFICATION-TYPE\n    OBJECTS     {{ {held} }}\n    STATUS      current\n"
        f'    DESCRIPTION "{event.name}. {event.help}"\n    ::= {{ molnheimTraps {event.number} }}' for slug, event in EVENTS.items())
    return f"""MOLNHEIM-MIB DEFINITIONS ::= BEGIN

IMPORTS
    MODULE-IDENTITY, OBJECT-TYPE, NOTIFICATION-TYPE FROM SNMPv2-SMI
    MODULE-COMPLIANCE, OBJECT-GROUP, NOTIFICATION-GROUP FROM SNMPv2-CONF
    TruthValue FROM SNMPv2-TC
    SnmpAdminString FROM SNMP-FRAMEWORK-MIB;

molnheim MODULE-IDENTITY
    LAST-UPDATED "202612240000Z"
    ORGANIZATION "Molnheim"
    CONTACT-INFO "The administrator of this Molnheim panel"
    DESCRIPTION  "The notifications a Molnheim panel sends."
    REVISION     "202612240000Z"
    DESCRIPTION  "First version."
    ::= {{ {' '.join(['iso', *base.split('.')[1:]])} }}

molnheimTraps  OBJECT IDENTIFIER ::= {{ molnheim 0 }}
molnheimValues OBJECT IDENTIFIER ::= {{ molnheim 1 }}
molnheimGroups OBJECT IDENTIFIER ::= {{ molnheim 2 }}

{objects}

{traps}

molnheimValueGroup OBJECT-GROUP
    OBJECTS     {{ {held} }}
    STATUS      current
    DESCRIPTION "What every notification has."
    ::= {{ molnheimGroups 1 }}

molnheimTrapGroup NOTIFICATION-GROUP
    NOTIFICATIONS {{ {', '.join('molnheim' + camel('.' + slug) for slug in EVENTS)} }}
    STATUS      current
    DESCRIPTION "The notifications."
    ::= {{ molnheimGroups 2 }}

molnheimCompliance MODULE-COMPLIANCE
    STATUS      current
    DESCRIPTION "A panel sends those chosen for the target."
    MODULE
        MANDATORY-GROUPS {{ molnheimValueGroup, molnheimTrapGroup }}
    ::= {{ molnheimGroups 3 }}

END
"""
