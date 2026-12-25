from django.db import migrations, models


def to_groups(apps, schema_editor):
    """A rack was a group of hosts, and "only in another rack" is each group that fails over to all others."""
    Cluster, Compute = apps.get_model("computes", "Cluster"), apps.get_model("computes", "Compute")
    apps.get_model("computes", "ApartRule").objects.filter(kind="racks").update(kind="groups")
    for cluster in Cluster.objects.filter(other_rack=True):
        names = sorted(set(Compute.objects.filter(cluster=cluster.name, customer=cluster.customer).exclude(host_group="").values_list("host_group", flat=True)))
        Cluster.objects.filter(pk=cluster.pk).update(failover={name: [other for other in names if other != name] for name in names if len(names) > 1})


class Migration(migrations.Migration):
    dependencies = [("computes", "0041_tolerate")]

    operations = [
        migrations.RenameField("compute", "rack", "host_group"),
        migrations.RenameField("apartrule", "racks", "groups"),
        migrations.AddField("cluster", "failover", models.JSONField(default=dict, editable=False)),
        migrations.RunPython(to_groups, migrations.RunPython.noop),
        migrations.RemoveField("cluster", "other_rack"),
    ]
