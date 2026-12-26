from django.db import migrations


def to_groups(apps, schema_editor):
    """The cluster's policy is that of its redundancy groups now. Where VMs were to start again on any host, their hosts are such a group."""
    Cluster, Compute, Instance = apps.get_model("computes", "Cluster"), apps.get_model("computes", "Compute"), apps.get_model("instances", "Instance")
    for cluster in Cluster.objects.all():
        high, hosts = cluster.goal == "all", []
        for host in Compute.objects.filter(cluster=cluster.name, customer=cluster.customer).order_by("name").prefetch_related("tags"):
            site = host.datacenter if host.datacenter is not None else next((tag.name[3:] for tag in host.tags.all() if tag.name.startswith("dc-") and tag.name[3:]), "")
            if (site or "Default") == cluster.datacenter:
                hosts.append(host.pk)
        groups = [{**group, "room": high, "everyone": high or bool(group.get("everyone"))} for group in cluster.redundancy]
        taken = {pk for group in groups for side in group["sides"] for pk in side["hosts"]}
        loose, failover = [pk for pk in hosts if pk not in taken], dict(cluster.failover)
        followed = Instance.objects.filter(compute__in=loose, is_template=False, remote_restart=True).exists() or cluster.restart_rules.filter(restart=True).exists()
        if len(loose) > 1 and (high or followed):
            names, name = {group["name"] for group in groups}, "Redundancy group"
            while name in names:
                name += " 2"
            groups.append({"name": name, "mode": "pool", "same": False, "both": False, "everyone": high, "room": high, "sides": [{"hosts": loose}], "behaviour": {
                field: getattr(cluster, field) for field in ("on_crash", "crash_others", "on_hang", "lost_after", "failback")}})
            failover[name] = [name]
            Compute.objects.filter(pk__in=loose).update(host_group=name)
        if groups != cluster.redundancy:
            Cluster.objects.filter(pk=cluster.pk).update(redundancy=groups, failover=failover)


class Migration(migrations.Migration):
    dependencies = [("computes", "0045_redundancy"), ("instances", "0055_failover_host")]
    operations = [
        migrations.RunPython(to_groups, migrations.RunPython.noop),
        migrations.RemoveField(model_name="cluster", name="goal"),
        migrations.RemoveField(model_name="cluster", name="tolerate"),
    ]
