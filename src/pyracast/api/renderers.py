from collections.abc import Mapping
from typing import Any

from rest_framework.renderers import JSONRenderer

from pyracast.api.public import public_source_data


class CustomerJSONRenderer(JSONRenderer):
    def render(
        self,
        data: Any,
        accepted_media_type: str | None = None,
        renderer_context: Mapping[str, Any] | None = None,
    ) -> bytes:
        answer = super().render(data, accepted_media_type, renderer_context)
        public = super().render(public_source_data(data), accepted_media_type, renderer_context)
        if public != answer:
            raise RuntimeError("The word filter would change this answer.")
        return answer
