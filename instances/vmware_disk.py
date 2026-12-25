"""Runs on a host, sent there over SSH (instances.vmware): reads an OVA, an OVF or a VMDK in a storage pool, and converts a disk of it.
The request is one line of JSON on the input; when the input ends, the work is stopped and what it wrote is deleted.

A VMDK can name other files, which QEMU would open and copy into the new disk. One that came from elsewhere could so take
a file of the host with it: only disks that hold their own data are taken, or those whose parts lie beside them."""
import json
import os
import re
import select
import signal
import subprocess
import sys
import tarfile
import threading

MOST_OVF = 2 * 1024 * 1024
SPARSE = b"KDMV"
KINDS = ("monolithicSparse", "streamOptimized", "monolithicFlat", "vmfs", "twoGbMaxExtentSparse", "twoGbMaxExtentFlat", "vmfsSparse")


def say(word, value):
    print("@%s %s" % (word, json.dumps(value)), flush=True)


def beside(source, name):
    """The file of that name in the source's folder, and nowhere else."""
    if not name or os.path.basename(name) != name or name in (".", ".."):
        raise ValueError("%s names a file in another folder" % os.path.basename(source))
    path = os.path.join(os.path.dirname(source), name)
    if os.path.islink(path) or not os.path.isfile(path):
        raise ValueError("%s is missing: put it in the same pool" % name)
    return path


def members(source):
    """{name: (offset, size)} of the files in an OVA."""
    found = {}
    with tarfile.open(source, "r:") as archive:
        for item in archive:
            if item.isreg() and not item.issparse():
                found[item.name] = (item.offset_data, item.size)
    return found


def check(path, offset=0, alone=True):
    """Refuses a VMDK that leads to other files. alone: it is in an OVA, so it has no parts beside it."""
    with open(path, "rb") as stream:
        stream.seek(offset)
        head = stream.read(64 * 1024)
        if head[:4] == SPARSE:
            capacity, start = int.from_bytes(head[12:20], "little"), int.from_bytes(head[28:36], "little")
            stream.seek(offset + start * 512)
            if not capacity or b"parentFileNameHint" in head or b"parentFileNameHint" in stream.read(20 * 512):
                raise ValueError("the disk builds on another one, such as a snapshot's: export the VM without snapshots")
            return
    if head[:2] == b"\x1f\x8b":
        raise ValueError("the disk is packed with gzip: export it without compression")
    if alone or b"# Disk DescriptorFile" not in head[:512]:
        raise ValueError("the disk is no VMDK the host can convert")
    text = head.split(b"\0", 1)[0].decode("utf-8", "replace")
    if "parentFileNameHint" in text:
        raise ValueError("the disk builds on another one, such as a snapshot's: export the VM without snapshots")
    lines = re.findall(r'^(?:RW|RDONLY|NOACCESS)\s+\d+\s+(\w+)(?:\s+"([^"]*)")?', text, re.M)
    if not lines or len(re.findall(r"^(?:RW|RDONLY|NOACCESS)\s", text, re.M)) != len(lines):
        raise ValueError("the disk names no file with its data")
    for kind, name in lines:
        if kind not in ("FLAT", "SPARSE", "VMFS", "VMFSSPARSE", "ZERO") or kind != "ZERO" and not beside(path, name):
            raise ValueError("the disk is no VMDK the host can convert")


def image(path, member):
    """What qemu-img is told of a disk: a file, or a part of the OVA it is in."""
    if member is None:
        return {"driver": "vmdk", "file": {"driver": "file", "filename": path}}
    offset, size = member
    return {"driver": "vmdk", "file": {"driver": "raw", "offset": offset, "size": size, "file": {"driver": "file", "filename": path}}}


def find(source, name):
    """(the file, its place in it or None) of a disk of the source, checked."""
    if source.lower().endswith(".ova"):
        found = members(source)
        if name not in found:
            raise ValueError("%s is not in the OVA" % name)
        check(source, found[name][0])
        return source, found[name]
    path = source if name == os.path.basename(source) else beside(source, name)
    check(path, alone=False)
    return path, None


def details(path, member):
    done = subprocess.run(["qemu-img", "info", "--output=json", "json:" + json.dumps(image(path, member))], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    if done.returncode:
        raise ValueError(reason(done.stderr))
    told = json.loads(done.stdout.decode())
    kind = told.get("format-specific", {}).get("data", {}).get("create-type")
    if "backing-filename" in told or kind not in KINDS:
        raise ValueError("the disk is no VMDK the host can convert")
    return told["virtual-size"]


def reason(text):
    lines = text.decode("utf-8", "replace").strip().splitlines()
    return lines[-1][:300] if lines else "qemu-img failed"


def look(data):
    """The OVF as it is, and the size of each disk; what cannot be converted says why."""
    source, ovf = data["source"], None
    if source.lower().endswith(".ova"):
        names = members(source)
        described = sorted(name for name in names if name.lower().endswith(".ovf"))
        if described:
            offset, size = names[described[0]]
            if size > MOST_OVF:
                raise ValueError("the OVF is too large")
            with open(source, "rb") as stream:
                stream.seek(offset)
                ovf = stream.read(size)
        disks = [name for name in names if not name.lower().endswith((".ovf", ".mf", ".cert", ".nvram", ".iso", ".xml"))]
    elif source.lower().endswith(".ovf"):
        if os.path.getsize(source) > MOST_OVF:
            raise ValueError("the OVF is too large")
        with open(source, "rb") as stream:
            ovf = stream.read()
        folder = os.path.dirname(source)
        disks = [name for name in sorted(os.listdir(folder)) if name.lower().endswith(".vmdk") and name.encode() in ovf]
    else:
        disks = [os.path.basename(source)]
    found = []
    for name in disks[:64]:
        try:
            found.append({"name": name, "size": details(*find(source, name))})
        except (ValueError, OSError, subprocess.SubprocessError) as err:
            found.append({"name": name, "error": str(err)})
    return {"ovf": None if ovf is None else ovf.decode("utf-8", "replace"), "disks": found}


def convert(data):
    """Writes the disk to target, which must not be there yet, telling how far it is."""
    path, member = find(data["source"], data["name"])
    details(path, member)
    target = data["target"]
    os.umask(0o077)
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    done = False
    try:
        process = subprocess.Popen(["qemu-img", "convert", "-p", "-O", "qcow2", "json:" + json.dumps(image(path, member)), target],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        threading.Thread(target=watch, args=(process,), daemon=True).start()
        text, last = b"", -1
        while True:
            chunk = os.read(process.stdout.fileno(), 4096)
            if not chunk:
                break
            text = (text + chunk)[-64:]
            shown = re.findall(rb"\((\d+)\.\d+/100%\)", text)
            if shown and int(shown[-1]) != last:
                last = int(shown[-1])
                say("progress", last)
        errors = process.stderr.read()
        if process.wait():
            raise ValueError(reason(errors) if process.returncode > 0 else "the conversion was stopped")
        done = True
    finally:
        if not done:
            os.unlink(target)
    return {}


def watch(process):
    """Stops the work when the panel is gone, which tells it by ending the input."""
    while process.poll() is None:
        if select.select([0], [], [], 1)[0] and not os.read(0, 4096):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            return


def main():
    line = b""
    while not line.endswith(b"\n") and len(line) < 65536:
        chunk = os.read(0, 4096)
        if not chunk:
            return 1
        line += chunk
    data = json.loads(line.decode())
    try:
        say("reply", {"return": "success", **{"look": look, "convert": convert}[data["do"]](data)})
    except FileNotFoundError as err:
        say("reply", {"return": "error", "message": "qemu-img is not installed on the host" if err.filename == "qemu-img" else str(err)})
    except (ValueError, OSError, tarfile.TarError, subprocess.SubprocessError) as err:
        say("reply", {"return": "error", "message": str(err)})
    return 0


if __name__ == "__main__":
    sys.exit(main())
