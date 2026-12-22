from django.db import migrations, models


def populate(apps, schema_editor):
    Compute = apps.get_model("computes", "Compute")
    Cluster = apps.get_model("computes", "Cluster")
    missing = []
    hosts = Compute.objects.using(schema_editor.connection.alias)
    clusters = Cluster.objects.using(schema_editor.connection.alias)
    for host in hosts.prefetch_related("tags").order_by("pk"):
        site = host.datacenter
        if site is None:
            site = next((t.name[3:] for t in host.tags.all() if t.name.startswith("dc-") and t.name[3:]), None)
        scope = dict(datacenter=site or "Default", customer=host.customer)
        if host.cluster.strip():
            clusters.get_or_create(**scope, name=host.cluster)
        else:
            missing.append((host, scope))
    for host, scope in missing:
        base = host.name.strip()[:80] or "Host"
        name = base
        number = 1
        while not clusters.get_or_create(**scope, name=name)[1]:
            number += 1
            suffix = f" ({number})"
            name = base[:80 - len(suffix)] + suffix
        hosts.filter(pk=host.pk).update(cluster=name)


class Migration(migrations.Migration):
    dependencies = [("computes", "0019_organization")]
    operations = [
        migrations.AddField(model_name="cluster", name="vm_groups", field=models.JSONField(default=list, editable=False)),
        migrations.RunPython(populate, migrations.RunPython.noop),
        migrations.AddConstraint(model_name="compute", constraint=models.CheckConstraint(
            condition=~models.Q(cluster=""), name="compute_has_cluster")),
    ]
