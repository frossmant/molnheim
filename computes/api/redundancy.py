"""Redundancy groups: what they are, and which VMs are in them."""
from django.core.exceptions import ValidationError
from django.http import Http404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from admin.permissions import IsSuperUser
from computes import focus, redundancy
from computes.failover import does, key
from computes.models import Cluster
from instances.models import Instance


class PlaceSerializer(serializers.Serializer):
    organization = serializers.CharField()
    site = serializers.CharField()
    name = serializers.CharField()


class NamedSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class SideSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="A, B or C (DR site); empty for a group without sides")
    hosts = NamedSerializer(many=True)


class GroupSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    cluster = PlaceSerializer()
    mode = serializers.ChoiceField(choices=[redundancy.SPREAD, redundancy.STANDBY, redundancy.POOL])
    keeps_room = serializers.BooleanField()
    all_vms = serializers.BooleanField(help_text="All VMs on its hosts are in it that are in no other group")
    lost_after = serializers.IntegerField(help_text="Minutes without an answer until a host is lost")
    sides = SideSerializer(many=True)
    vms = NamedSerializer(many=True)


class ChangeSerializer(serializers.Serializer):
    instances = serializers.ListField(child=serializers.IntegerField(), min_length=1, max_length=500, help_text="The ids of the VMs")


class RedundancyViewSet(viewsets.ViewSet):
    """
    The redundancy groups of all clusters. VMs are added and taken out; the groups themselves are made in the panel.
    """

    permission_classes = [IsSuperUser]
    lookup_value_converter = "str"
    serializer_class = GroupSerializer

    def _told(self, cluster, groups):
        hosts = focus.members(cluster)
        names, said, inside = {host.pk: host.name for host in hosts}, focus.answers(hosts, cluster), {}
        for pk, name in Instance.objects.filter(pk__in=said).order_by("name").values_list("pk", "name"):
            inside.setdefault(said[pk].group, []).append({"id": pk, "name": name})
        return [{
            "id": key(group), "name": group["name"], "cluster": {"organization": cluster.customer, "site": cluster.datacenter, "name": cluster.name}, "mode": group["mode"],
            "keeps_room": bool(group.get("room")), "all_vms": bool(group.get("everyone")), "lost_after": does(cluster, group).lost_after,
            "sides": [{"name": "" if group["mode"] == redundancy.POOL else redundancy.SIDES[number], "hosts": [{"id": pk, "name": names[pk]} for pk in side["hosts"] if pk in names]}
                      for number, side in enumerate(group["sides"])],
            "vms": inside.get(key(group), [])} for group in groups]

    def _named(self, pk):
        cluster, group = focus.named(pk)
        if group is None:
            raise Http404
        return cluster, group

    @extend_schema(responses=GroupSerializer(many=True))
    def list(self, request):
        return Response([row for cluster in Cluster.objects.exclude(redundancy=[]).order_by("customer", "datacenter", "name") for row in self._told(cluster, cluster.redundancy)])

    @extend_schema(responses=GroupSerializer)
    def retrieve(self, request, pk=None):
        cluster, group = self._named(pk)
        return Response(self._told(cluster, [group])[0])

    def _change(self, request, pk, change):
        cluster, group = self._named(pk)
        form = ChangeSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        wanted = set(form.validated_data["instances"])
        vms = list(Instance.objects.filter(pk__in=wanted, compute__in=focus.members(cluster), is_template=False).select_related("compute"))
        if missing := wanted - {vm.pk for vm in vms}:
            return Response({"instances": [f"No VM of this cluster has the id {', '.join(map(str, sorted(missing)))}."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            change(cluster, group, vms)
        except ValidationError as error:
            return Response({"instances": error.messages}, status=status.HTTP_400_BAD_REQUEST)
        return self.retrieve(request, pk)

    @extend_schema(request=ChangeSerializer, responses={200: GroupSerializer, 400: dict})
    @action(detail=True, methods=["post"])
    def add(self, request, pk=None):
        """Puts VMs in the group. One that is in another leaves that. Nothing changes when the group keeps room and has none for all of them."""
        return self._change(request, pk, lambda _cluster, group, vms: focus.set_restart(request, vms, True, group=key(group)))

    @extend_schema(request=ChangeSerializer, responses={200: GroupSerializer, 400: dict})
    @action(detail=True, methods=["post"])
    def remove(self, request, pk=None):
        """Takes VMs out of the group. Those that are not in it stay as they are."""
        def out(cluster, group, vms):
            said = focus.answers(list({vm.compute for vm in vms}), cluster)
            for vm in vms:
                if said[vm.pk].group == key(group):
                    redundancy.take_out(request, cluster, vm)

        return self._change(request, pk, out)
