from django.db import migrations


def populate(apps, schema_editor):
    db = schema_editor.connection.alias
    clusters = apps.get_model("computes", "Cluster").objects.using(db)
    hosts = apps.get_model("computes", "Compute").objects.using(db)
    orgs = apps.get_model("computes", "Organization").objects.using(db)
    apps.get_model("computes", "Datacenter").objects.using(db).get_or_create(name="Default")
    # Keep the existing empty customer identifier for Default in saved URLs.
    orgs.get_or_create(site="Default", name="")
    scope = {"datacenter": "Default", "customer": ""}
    clusters.get_or_create(**scope, name="Default")
    # 0020 generated a cluster named after each unassigned host. Leave
    # multi-host clusters, custom policies, groups and custom placements intact.
    members = {}
    for host in hosts.filter(customer="").prefetch_related("tags"):
        site = host.datacenter
        if site is None:
            site = next((t.name[3:] for t in host.tags.all() if t.name.startswith("dc-") and t.name[3:]), "")
        if not site or site == "Default":
            members.setdefault(host.cluster, []).append(host)
    grouped = set(apps.get_model("instances", "Instance").objects.using(db).exclude(vm_group="").values_list("compute_id", flat=True))
    for name, group in members.items():
        if name == "Default" or len(group) != 1 or name != group[0].name.strip()[:80]:
            continue
        old = clusters.filter(**scope, name=name, placement_rule="balanced").first()
        if old and not old.vm_groups and group[0].pk not in grouped:
            hosts.filter(pk=group[0].pk).update(cluster="Default")
            old.delete(using=db)


class Migration(migrations.Migration):
    dependencies = [("computes", "0021_cluster_placement"), ("instances", "0025_vm_group")]
    operations = [migrations.RunPython(populate, migrations.RunPython.noop)]
