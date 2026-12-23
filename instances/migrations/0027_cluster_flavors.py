from django.db import migrations, models
import instances.models


def distribute(apps, schema_editor):
    db = schema_editor.connection.alias
    clusters = apps.get_model("computes", "Cluster").objects.using(db)
    flavors = apps.get_model("instances", "Flavor").objects.using(db)
    default = clusters.filter(is_default=True).first()
    if not default:
        default, _ = clusters.update_or_create(customer="", datacenter="Default", name="Default",
                                               defaults={"is_default": True})
    originals = list(flavors.values("label", "memory", "vcpu", "disk"))
    flavors.update(cluster_id=default.pk)
    for pk in clusters.exclude(pk=default.pk).values_list("pk", flat=True):
        flavors.bulk_create([flavors.model(cluster_id=pk, **data) for data in originals])


def merge(apps, schema_editor):
    flavors = apps.get_model("instances", "Flavor").objects.using(schema_editor.connection.alias)
    seen, copies = {}, []
    for item in flavors.order_by("pk"):
        values = (item.memory, item.vcpu, item.disk)
        if item.label in seen:
            if seen[item.label] != values:
                raise RuntimeError("Resolve conflicting cluster presets before rollback: " + item.label)
            copies.append(item.pk)
        seen[item.label] = values
    flavors.filter(pk__in=copies).delete()


class Migration(migrations.Migration):
    dependencies = [("instances", "0026_host_history"), ("computes", "0023_default_identity")]
    operations = [
        migrations.AddField("flavor", "cluster", models.ForeignKey(
            null=True, on_delete=models.CASCADE, to="computes.cluster")),
        migrations.AlterField("flavor", "label", models.CharField(max_length=12, verbose_name="label")),
        migrations.RunPython(distribute, merge),
        migrations.AlterField("flavor", "cluster", models.ForeignKey(
            default=instances.models.default_flavor_cluster, on_delete=models.CASCADE, to="computes.cluster")),
        migrations.AlterUniqueTogether("flavor", {("cluster", "label")}),
    ]
