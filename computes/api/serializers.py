from copy import copy

from computes.models import Compute, Datacenter
from drf_spectacular.utils import OpenApiParameter
from rest_framework import serializers
from vrtManager.connection import CONN_SSH


# a VM's or host's tags, by name: set on the web pages only
TAGS = {"many": True, "read_only": True, "slug_field": "name"}
TAG_PARAMETER = OpenApiParameter("tag", str, description="Only those with this tag")


def with_tag(queryset, request):
    """queryset's VMs or hosts with the ?tag= of request, all without one; their tags read at once."""
    tag = request.query_params.get("tag", "").strip().lower()  # the names are kept in lower case
    return (queryset.filter(tags__name=tag) if tag else queryset).prefetch_related("tags")


class ComputeSerializer(serializers.ModelSerializer):
    datacenter = serializers.CharField(max_length=80, required=False)
    customer = serializers.CharField(required=False, allow_blank=True, max_length=80)
    cluster = serializers.CharField(required=False, allow_blank=True, max_length=80)

    def validate_datacenter(self, value):
        return serializers.ChoiceField(choices=Datacenter.names()).run_validation(value)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["datacenter"] = instance.site_name
        return data

    tags = serializers.SlugRelatedField(**TAGS)
    # a host is added over SSH; the panel's own machine (4, its socket) stays as it is
    type = serializers.ChoiceField(choices=[(CONN_SSH, "SSH")], required=False)

    def validate_type(self, value):
        return self.instance.type if self.instance else value

    def validate(self, attrs):
        # as the web form: the connection is tried and its host checked (Compute.clean)
        compute = copy(self.instance) if self.instance else Compute()
        for field, value in attrs.items():
            setattr(compute, field, value)
        if compute.type == CONN_SSH and not compute.login:
            attrs["login"] = compute.login = "root"
        compute.clean()
        return {**attrs, "host_uuid": compute.host_uuid}

    class Meta:
        model = Compute
        fields = ["id", "name", "hostname", "login", "type", "details", "migration_address", "migration_tls",
                  "tags", "datacenter", "customer", "cluster"]
