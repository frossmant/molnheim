from django.db import migrations, models


def populate(apps, schema_editor):
    db = schema_editor.connection.alias
    clusters = apps.get_model("computes", "Cluster").objects.using(db)
    sites = apps.get_model("computes", "Datacenter").objects.using(db)
    for host in apps.get_model("computes", "Compute").objects.using(db).exclude(cluster="").prefetch_related("tags"):
        site = host.datacenter
        if site is None:
            site = next((t.name[3:] for t in host.tags.all() if t.name.startswith("dc-") and t.name[3:]), None)
        sites.get_or_create(name=site or "Default")
        clusters.get_or_create(datacenter=site or "Default", customer=host.customer, name=host.cluster)


class Migration(migrations.Migration):
    dependencies = [("computes", "0017_clusters")]
    operations = [
        migrations.CreateModel(name="Cluster", fields=[
            ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("datacenter", models.CharField(max_length=80)),
            ("customer", models.CharField(blank=True, default="", max_length=80)),
            ("name", models.CharField(max_length=80)),
        ], options={
            "ordering": ["datacenter", "customer", "name"],
            "constraints": [models.UniqueConstraint(fields=("datacenter", "customer", "name"), name="unique_cluster_placement")],
        }),
        migrations.RunPython(populate, migrations.RunPython.noop),
    ]
