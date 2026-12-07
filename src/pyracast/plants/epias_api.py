from typing import Any

from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import access_of
from pyracast.metering.status import ProductionSource, production_source
from pyracast.plants.api import ScopedView
from pyracast.plants.models import Plant


class ProductionSourceOutput(serializers.Serializer[ProductionSource]):
    connected = serializers.BooleanField()
    update_failed = serializers.BooleanField()


class EpiasConnectionView(ScopedView[Plant]):
    @extend_schema(responses=ProductionSourceOutput)
    def get(self, request: Request, **_kwargs: Any) -> Response:
        result = production_source(self.plant().pk, access=access_of(request._request))
        return Response(ProductionSourceOutput(result).data)
