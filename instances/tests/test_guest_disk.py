import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parent.parent / "guest_disk.py"

# A stand-in for libguestfs: the guest's operating systems ("roots", each with
# its mountpoints), its files, and what is mounted live in a JSON file.
FAKE_GUESTFS = '''
import json, os
STATE = os.environ["FAKE_GUESTFS_STATE"]
def _load():
    with open(STATE) as f:
        return json.load(f)
def _save(state):
    with open(STATE, "w") as f:
        json.dump(state, f)
class GuestFS:
    def __init__(self, **kwargs):
        if _load().get("crash"):
            import sys
            sys.stderr.write("guestfs: the appliance crashed\\n")
            os._exit(3)
        self.launched = False
    def add_domain(self, name, **kwargs):
        if _load().get("fail_add"):
            raise RuntimeError("no domain named " + name)
    def launch(self):
        import time
        if _load().get("appliance"):
            # a stand-in for the appliance: a child process, like qemu
            import subprocess
            child = subprocess.Popen(["sleep", "60"])
            state = _load(); state["appliance_pid"] = child.pid; _save(state)
        time.sleep(_load().get("launch_seconds", 0))
        state = _load(); state["backend"] = os.environ.get("LIBGUESTFS_BACKEND"); _save(state)
        self.launched = True
    def inspect_os(self): return list(_load()["roots"])
    def inspect_get_mountpoints(self, root): return _load()["roots"][root]
    def mount(self, device, mountpoint):
        state = _load()
        if device in state.get("broken", []):
            raise RuntimeError("mount: wrong fs type on " + device)
        # a mountpoint needs its parent filesystem mounted first
        if mountpoint != "/" and "/" not in state["mounted"]:
            raise RuntimeError("mount: " + mountpoint + " does not exist")
        state["mounted"].append(mountpoint); state["history"].append([device, mountpoint]); _save(state)
    def umount_all(self):
        if not self.launched:
            raise RuntimeError("umount_all: call launch before using this function")
        state = _load(); state["mounted"] = []; _save(state)
    def shutdown(self):
        if not self.launched:
            raise RuntimeError("shutdown: call launch before using this function")
    def close(self):
        state = _load(); state["closed"] = True; _save(state)
    def _guest(self):
        if "/" not in _load()["mounted"]:
            raise RuntimeError("the guest root is not mounted")
    def is_file(self, path): self._guest(); return path in _load()["files"]
    def is_dir(self, path): self._guest(); return path in _load()["dirs"]
    def cat(self, path): self._guest(); return _load()["files"][path]
    def write(self, path, content):
        self._guest()
        import time
        time.sleep(_load().get("write_seconds", 0))
        state = _load()
        if state.get("fail_write"):
            raise RuntimeError("write: read-only file system")
        state["files"][path] = content; state["writes"] += 1; _save(state)
    def mkdir(self, path):
        self._guest(); state = _load(); state["dirs"].append(path); _save(state)
    def chmod(self, mode, path): self._guest()
    def feature_available(self, names): return not _load().get("no_selinuxrelabel")
    def selinux_relabel(self, specfile, path, force=None):
        self._guest(); state = _load()
        if specfile not in state["files"]:
            raise RuntimeError("selinux_relabel: " + specfile + ": No such file or directory")
        # with the number of writes before it: labels are set on written files
        state.setdefault("relabels", []).append([specfile, path, force, state["writes"]]); _save(state)
'''


class FakeGuest(unittest.TestCase):
    """A guest behind the stand-in for libguestfs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        Path(self.tmp.name, "guestfs.py").write_text(FAKE_GUESTFS)
        self.state = Path(self.tmp.name, "state.json")
        self.state.write_text(json.dumps({
            # one Linux guest with its root on LVM and a separate /boot
            "roots": {"/dev/vg/root": {"/": "/dev/vg/root", "/boot": "/dev/sda1"}},
            "files": {"/etc/shadow": "root:x:1::::::\n", "/root/.ssh/authorized_keys": "ssh-rsa OLD old@host\n"},
            "dirs": ["/root/.ssh"],
            "mounted": [],
            "history": [],
            "writes": 0,
        }))

    def _env(self, **extra):
        return dict(
            os.environ,
            PYTHONPATH=self.tmp.name,
            FAKE_GUESTFS_STATE=str(self.state),
            **extra,
        )


class GuestDiskTests(FakeGuest):
    """What the host does (guest_disk), with a stand-in for libguestfs."""

    def request(self, env, data):
        done = subprocess.Popen([sys.executable, "-c", "import sys; exec(sys.argv[1])", SCRIPT.read_text(), "--once"], env=self._env(**env),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(done.stdout.close)
        done.stdin.write(json.dumps(data) + "\n")
        done.stdin.flush()
        done.wait(15)
        done.stdin.close()
        (line,) = done.stdout.read().splitlines()
        return json.loads(line.removeprefix("@reply "))

    def test_public_key_is_appended_not_overwritten(self):
        reply = self.request({}, {"action": "publickey", "vname": "vm", "key": "ssh-ed25519 NEW new@host"})
        self.assertEqual(reply["return"], "success")
        keys = json.loads(self.state.read_text())["files"]["/root/.ssh/authorized_keys"]
        self.assertEqual(keys.splitlines(), ["ssh-rsa OLD old@host", "ssh-ed25519 NEW new@host"])

    def _update_state(self, **values):
        state = json.loads(self.state.read_text())
        state.update(values)
        self.state.write_text(json.dumps(state))

    def test_root_password_is_set_on_the_guest_root(self):
        reply = self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$new"})
        self.assertEqual(reply, {"return": "success"})
        state = json.loads(self.state.read_text())
        self.assertEqual(state["files"]["/etc/shadow"], "root:$6$new:1::::::\n")
        self.assertEqual(state["mounted"], [])
        self.assertTrue(state["closed"])

    def test_no_or_several_operating_systems_give_one_error(self):
        for roots in ({}, {"/dev/sda1": {"/": "/dev/sda1"}, "/dev/sdb1": {"/": "/dev/sdb1"}}):
            with self.subTest(roots=list(roots)):
                self._update_state(roots=roots)
                reply = self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$x"})
                self.assertEqual(reply["return"], "error")
                self.assertEqual(json.loads(self.state.read_text())["files"]["/etc/shadow"], "root:x:1::::::\n")

    def test_a_failed_change_gives_one_error_and_cleans_up(self):
        self._update_state(fail_write=True)
        reply = self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$x"})
        self.assertEqual(reply["return"], "error")
        self.assertIn("read-only", reply["message"])
        state = json.loads(self.state.read_text())
        self.assertEqual(state["mounted"], [])
        self.assertTrue(state["closed"])

    def test_a_long_key_arrives_whole(self):
        # longer than one read of the daemon (4096 bytes)
        key = "ssh-rsa " + "A" * 6000 + " long@host"
        reply = self.request({}, {"action": "publickey", "vname": "vm", "key": key})
        self.assertEqual(reply, {"return": "success"})
        keys = json.loads(self.state.read_text())["files"]["/root/.ssh/authorized_keys"]
        self.assertEqual(keys.splitlines()[-1], key)

    def test_the_root_is_mounted_before_the_filesystems_under_it(self):
        self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$x"})
        self.assertEqual(
            json.loads(self.state.read_text())["history"], [["/dev/vg/root", "/"], ["/dev/sda1", "/boot"]]
        )

    def test_a_broken_unrelated_filesystem_does_not_block_the_change(self):
        self._update_state(broken=["/dev/sda1"])  # /boot
        reply = self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$y"})
        self.assertEqual(reply, {"return": "success"})
        self.assertEqual(json.loads(self.state.read_text())["files"]["/etc/shadow"], "root:$6$y:1::::::\n")

    def test_a_broken_filesystem_on_the_path_blocks_the_change(self):
        state = json.loads(self.state.read_text())
        state["roots"]["/dev/vg/root"]["/root"] = "/dev/vg/home"
        state["broken"] = ["/dev/vg/home"]
        self.state.write_text(json.dumps(state))
        reply = self.request({}, {"action": "publickey", "vname": "vm", "key": "ssh-ed25519 K k@host"})
        self.assertEqual(reply["return"], "error")
        self.assertEqual(json.loads(self.state.read_text())["writes"], 0)

    def test_root_is_found_anywhere_in_shadow(self):
        self._update_state(files={"/etc/shadow": "daemon:*:1::::::\nroot:x:1::::::\n"})
        reply = self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$z"})
        self.assertEqual(reply, {"return": "success"})
        self.assertEqual(
            json.loads(self.state.read_text())["files"]["/etc/shadow"], "daemon:*:1::::::\nroot:$6$z:1::::::\n"
        )

    def test_a_shadow_without_root_is_an_error(self):
        self._update_state(files={"/etc/shadow": "daemon:*:1::::::\n"})
        reply = self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$z"})
        self.assertEqual(reply["return"], "error")
        self.assertEqual(json.loads(self.state.read_text())["writes"], 0)

    def test_an_early_failure_keeps_its_own_message(self):
        self._update_state(fail_add=True)
        reply = self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$x"})
        self.assertEqual(reply["return"], "error")
        self.assertIn("no domain named vm", reply["message"])

    def test_a_slow_write_is_stopped_at_the_deadline(self):
        # the whole change is bounded, not only its start: a write still
        # running at the deadline is killed with the appliance
        env = {"MOLNHEIM_GUEST_DEADLINE": "1"}
        self._update_state(write_seconds=3)
        start = time.monotonic()
        reply = self.request(env, {"action": "password", "vname": "vm", "passwd": "$6$late"})
        self.assertLess(time.monotonic() - start, 2.5)
        self.assertEqual(reply["return"], "error")
        time.sleep(3)  # longer than the write would have taken
        self.assertEqual(json.loads(self.state.read_text())["writes"], 0)

    def test_a_key_needs_no_shadow_file(self):
        self._update_state(files={"/root/.ssh/authorized_keys": ""})
        reply = self.request({}, {"action": "publickey", "vname": "vm", "key": "ssh-ed25519 K k@host"})
        self.assertEqual(reply, {"return": "success"})

    def _selinux_guest(self, selinuxtype="targeted", quote="", mode="enforcing"):
        state = json.loads(self.state.read_text())
        state["files"]["/etc/selinux/config"] = "SELINUX=%s\nSELINUXTYPE=%s%s%s\n" % (mode, quote, selinuxtype, quote)
        state["files"]["/etc/selinux/%s/contexts/files/file_contexts" % selinuxtype] = ""
        self.state.write_text(json.dumps(state))

    def test_a_key_gets_the_selinux_labels_of_the_guest(self):
        # a file libguestfs creates has no label, and sshd may not read an unlabeled authorized_keys
        for i, quote in enumerate(("", '"', "'")):
            with self.subTest(quote=quote):
                self._selinux_guest("mls", quote)
                reply = self.request({}, {"action": "publickey", "vname": "vm", "key": "ssh-ed25519 K%d k@host" % i})
                self.assertEqual(reply, {"return": "success"})
                state = json.loads(self.state.read_text())
                # once, after the key is written
                self.assertEqual(len(state.get("relabels", [])), i + 1)
                self.assertEqual(
                    state["relabels"][-1], ["/etc/selinux/mls/contexts/files/file_contexts", "/root/.ssh", True, state["writes"]]
                )

    def test_a_guest_without_selinux_is_not_relabeled(self):
        reply = self.request({}, {"action": "publickey", "vname": "vm", "key": "ssh-ed25519 K k@host"})
        self.assertEqual(reply, {"return": "success"})
        self.assertNotIn("relabels", json.loads(self.state.read_text()))

    def test_a_guest_with_selinux_disabled_is_not_relabeled(self):
        # enabling SELinux again relabels the whole guest
        self._selinux_guest(mode="disabled")
        self._update_state(no_selinuxrelabel=True)
        reply = self.request({}, {"action": "publickey", "vname": "vm", "key": "ssh-ed25519 K k@host"})
        self.assertEqual(reply, {"return": "success"})
        self.assertNotIn("relabels", json.loads(self.state.read_text()))

    def test_a_key_for_a_selinux_guest_needs_a_host_that_can_label(self):
        self._selinux_guest()
        self._update_state(no_selinuxrelabel=True)
        reply = self.request({}, {"action": "publickey", "vname": "vm", "key": "ssh-ed25519 K k@host"})
        self.assertEqual(reply["return"], "error")
        self.assertIn("SELinux", reply["message"])
        self.assertEqual(json.loads(self.state.read_text())["writes"], 0)

    def test_a_password_keeps_the_label_of_the_existing_shadow(self):
        # rewriting /etc/shadow keeps its file and label: no labelling needed
        self._selinux_guest()
        self._update_state(no_selinuxrelabel=True)
        reply = self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$x"})
        self.assertEqual(reply, {"return": "success"})
        self.assertNotIn("relabels", json.loads(self.state.read_text()))

    def test_nothing_is_written_after_the_deadline(self):
        # the panel gives up after its timeout; the host must not write later
        env = {"MOLNHEIM_GUEST_DEADLINE": "1"}
        self._update_state(launch_seconds=2)
        reply = self.request(env, {"action": "password", "vname": "vm", "passwd": "$6$late"})
        self.assertEqual(reply["return"], "error")
        state = json.loads(self.state.read_text())
        self.assertEqual(state["writes"], 0)
        self.assertEqual(state["mounted"], [])

    def test_the_appliance_runs_where_the_deadline_can_kill_it(self):
        # a libvirt-started appliance is no child of the worker: killing the
        # worker's process group would leave it writing to the disks
        env = {"LIBGUESTFS_BACKEND": "libvirt"}
        reply = self.request(env, {"action": "password", "vname": "vm", "passwd": "$6$d"})
        self.assertEqual(reply, {"return": "success"})
        self.assertEqual(json.loads(self.state.read_text())["backend"], "direct")

    def test_a_crashed_worker_tells_why(self):
        self._update_state(crash=True)
        reply = self.request({}, {"action": "password", "vname": "vm", "passwd": "$6$c"})
        self.assertEqual(reply["return"], "error")
        self.assertIn("the appliance crashed", reply["message"])

    def test_the_reply_waits_until_the_appliance_is_gone(self):
        env = {"MOLNHEIM_GUEST_DEADLINE": "1"}
        self._update_state(appliance=True, launch_seconds=3)
        reply = self.request(env, {"action": "password", "vname": "vm", "passwd": "$6$late"})
        self.assertEqual(reply["return"], "error")
        pid = json.loads(self.state.read_text())["appliance_pid"]
        try:
            with open("/proc/%d/stat" % pid) as f:
                state = f.read().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError:
            state = "gone"
        self.assertIn(state, ("gone", "Z"))


class OverSshTestCase(FakeGuest):
    """The same change without the service: the panel runs the file on the host over SSH."""

    def setUp(self):
        super().setUp()
        from computes.models import Compute

        # what sshd does: the user's shell runs the command, and may say something first; it goes on when the panel's side is killed
        shell = Path(self.tmp.name, "ssh")
        shell.write_text('#!/bin/sh\necho welcome\nsh -c "$1"\n')
        shell.chmod(0o755)
        Path(self.tmp.name, "id").write_text("#!/bin/sh\necho 0\n")
        Path(self.tmp.name, "id").chmod(0o755)
        os.symlink(sys.executable, Path(self.tmp.name, "python3"))
        env = self._env()
        env["PATH"] = f"{self.tmp.name}:{env['PATH']}"
        for one in (patch.dict(os.environ, env), patch("instances.guest_access.ssh", return_value=[str(shell), "sh", "-s"])):
            one.start()
            self.addCleanup(one.stop)
        self.host = Compute(name="kvm01", hostname="192.0.2.1", login="root", type=2)

    def ask(self, **data):
        from instances.guest_access import change_guest

        return change_guest(self.host, {"vname": "it's; a vm", **data})

    def test_it_sets_the_password_and_adds_a_key(self):
        self.ask(action="password", passwd="$6$new'hash")
        self.ask(action="publickey", key="ssh-ed25519 NEW tommy's")
        files = json.loads(self.state.read_text())["files"]
        self.assertEqual(files["/etc/shadow"], "root:$6$new'hash:1::::::\n")
        self.assertEqual(files["/root/.ssh/authorized_keys"], "ssh-rsa OLD old@host\nssh-ed25519 NEW tommy's\n")

    def test_what_went_wrong_is_told(self):
        from vrtManager.util import OperationError

        state = json.loads(self.state.read_text())
        self.state.write_text(json.dumps({**state, "fail_add": True}))
        with self.assertRaisesRegex(OperationError, "no domain named it's; a vm"):
            self.ask(action="password", passwd="x")
        Path(self.tmp.name, "guestfs.py").write_text("raise ImportError")
        with self.assertRaisesRegex(OperationError, "python3-libguestfs"):
            self.ask(action="password", passwd="x")
        Path(self.tmp.name, "id").write_text("#!/bin/sh\necho 1000\n")
        Path(self.tmp.name, "sudo").write_text("#!/bin/sh\necho 'sudo: a password is required' >&2; exit 1\n")
        Path(self.tmp.name, "sudo").chmod(0o755)
        with self.assertRaisesRegex(OperationError, "must be root"):
            self.ask(action="password", passwd="x")

    def test_it_stops_when_the_panel_no_longer_waits(self):
        from vrtManager.util import OperationError

        self.state.write_text(json.dumps({**json.loads(self.state.read_text()), "write_seconds": 3}))
        with patch("instances.guest_access.TIMEOUT", 1.5), self.assertRaisesRegex(OperationError, "in time"):
            self.ask(action="password", passwd="LATE")
        time.sleep(3)
        self.assertEqual(json.loads(self.state.read_text())["writes"], 0)
