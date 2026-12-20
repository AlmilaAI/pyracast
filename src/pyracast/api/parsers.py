import codecs
import json
from collections.abc import Mapping
from decimal import Decimal, DecimalException
from typing import IO, Any, cast

from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser, get_encoding
from rest_framework.utils import json as drf_json


class DecimalJSONParser(JSONParser):
    def parse(
        self,
        stream: IO[Any],
        media_type: str | None = None,
        parser_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        encoding = get_encoding(parser_context or {})
        try:
            decoded_stream = codecs.getreader(encoding)(stream)
            return cast(
                dict[str, Any],
                json.load(
                    decoded_stream,
                    parse_float=Decimal,
                    parse_constant=drf_json.strict_constant,
                ),
            )
        except (ValueError, DecimalException) as exc:
            raise ParseError(f"JSON parse error - {exc}") from exc
