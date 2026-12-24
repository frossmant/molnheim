"""The statistics of a host's VMs in one call, but for those a job of the panel works on.

libvirt asks QEMU itself for most of them, and waits for as long as it takes. A backup lets such a call in, and one
that writes to slow storage can keep QEMU from answering for minutes: the call then holds the VM's lock, every other
call for that VM waits for it, and a host with one such VM looks as if it did not answer. So a VM at work is not asked:
libvirt knows its state, memory, vCPUs and CPU time by itself."""
import libvirt

OWN = libvirt.VIR_DOMAIN_STATS_STATE  # what libvirt tells of every VM without asking its QEMU


def domain_stats(wvm, kinds, busy=(), flags=0):
    """getAllDomainStats' records of the kinds; of the VMs whose UUIDs are in busy what libvirt knows by itself."""
    if not busy or not kinds & ~OWN:
        return wvm.getAllDomainStats(kinds, flags)
    active = flags & libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_RUNNING
    domains = wvm.listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_RUNNING if active else 0)
    working = [domain for domain in domains if domain.UUIDString() in busy]
    quiet = [domain for domain in domains if domain.UUIDString() not in busy]
    # the flags that choose among all domains are not for a list of them
    records = wvm.domainListGetStats(quiet, kinds, flags & libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_NOWAIT) if quiet else []
    return records + [record for domain in working if (record := _known(domain))]


def _known(domain):
    try:
        state, reason = domain.state()
        _state, _most, memory, vcpus, cpu = domain.info()
    except libvirt.libvirtError:
        return None  # gone meanwhile
    known = {"state.state": state, "state.reason": reason, "balloon.current": memory, "vcpu.current": vcpus}
    return domain, {**known, "cpu.time": cpu} if cpu else known
