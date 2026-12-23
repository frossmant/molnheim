from django.db import models


class PoolSharing(models.Model):
    cluster = models.ForeignKey("computes.Cluster", on_delete=models.CASCADE)
    name = models.CharField(max_length=255)
    mode = models.CharField(max_length=12, default="auto")
    evidence = models.JSONField(default=dict)
    checked = models.DateTimeField(null=True)

    class Meta:
        unique_together = (("cluster", "name"),)


class ClusterStorage(models.Model):
    cluster = models.OneToOneField("computes.Cluster", primary_key=True, on_delete=models.CASCADE)
    backup = models.ForeignKey("vmbackups.BackupTarget", null=True, on_delete=models.PROTECT)
    media = models.CharField(max_length=255, blank=True)


def storage_for(host):
    if host.cluster:
        return ClusterStorage.objects.filter(cluster__customer=host.customer, cluster__datacenter=host.site_name,
                                             cluster__name=host.cluster).first()


def managed_pool(host, name):
    settings = storage_for(host)
    return bool(settings and (settings.media == name or (
        settings.backup_id and settings.backup.pools.filter(pool=name).exists())))
