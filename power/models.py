"""What the panel does in a power cut: the UPSes it reads, the order the VMs stop and start in, and where each host is."""
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from computes.models import Compute
from instances.models import Instance


class Ups(models.Model):
    """A UPS, as a NUT server (Network UPS Tools) tells of it."""
    name = models.CharField(max_length=64, unique=True)
    server = models.CharField(max_length=253)
    port = models.PositiveIntegerField(default=3493, validators=[MinValueValidator(1), MaxValueValidator(65535)])
    unit = models.CharField(max_length=64, default="ups")  # its name on that server
    enabled = models.BooleanField(default=True)
    hosts = models.ManyToManyField(Compute, blank=True, related_name="upses")  # what it feeds
    # on battery the hosts' VMs are shut down once either is reached; 0: not by it
    after = models.PositiveIntegerField(default=5, validators=[MaxValueValidator(1440)])  # minutes on battery
    left = models.PositiveIntegerField(default=10, validators=[MaxValueValidator(1440)])  # minutes the battery still lasts
    guest = models.PositiveIntegerField(default=120, validators=[MinValueValidator(10), MaxValueValidator(1800)])  # seconds a VM has to shut down
    power_off = models.BooleanField(default=False)  # the hosts too, once their VMs are off
    # what was read
    status = models.CharField(max_length=64, blank=True, default="")
    charge = models.FloatField(null=True)
    runtime = models.PositiveIntegerField(null=True)  # seconds
    load = models.FloatField(null=True)
    read_at = models.DateTimeField(null=True)
    error = models.JSONField(default=list)  # messages (operations.utils.say)
    lost_since = models.DateTimeField(null=True)  # not read since
    lost_told = models.BooleanField(default=False)
    battery_since = models.DateTimeField(null=True)
    mains_since = models.DateTimeField(null=True)

    class Meta:
        ordering = ["name"]


class StartOrder(models.Model):
    """The VM's place among those of its cluster when its host starts again: 1 first. Those of a number start together."""
    instance = models.OneToOneField(Instance, on_delete=models.CASCADE, related_name="start_order")
    place = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(999)])
    wait = models.PositiveIntegerField(default=30, validators=[MaxValueValidator(3600)])  # seconds before the next number
    agent = models.BooleanField(default=False)  # and not before its guest agent answers, at most AGENT_WAIT

    autostart = models.BooleanField(default=False)  # its host started it by itself before it got a number

    AGENT_WAIT = 600  # seconds


class HostPower(models.Model):
    """What ran on the host when it was last read, and what the panel is doing with it."""
    IDLE, STOPPING, WAITING, STARTING = "", "stopping", "waiting", "starting"
    compute = models.OneToOneField(Compute, on_delete=models.CASCADE, related_name="power")
    uptime = models.PositiveBigIntegerField(null=True)  # seconds
    read_at = models.DateTimeField(null=True)
    running = models.JSONField(default=list)  # uuids
    autostart = models.JSONField(default=list)  # uuids of those libvirt starts by itself
    stopped = models.JSONField(default=dict)  # {uuid: when} of those that ran at the reading before and no longer did: as when the host shuts its VMs down
    phase = models.CharField(max_length=10, blank=True, default="")
    since = models.DateTimeField(null=True)
    vms = models.JSONField(default=list)  # uuids to start again
    off = models.BooleanField(default=False)  # the host itself was told to power off
    problems = models.JSONField(default=list)  # messages (operations.utils.say)

