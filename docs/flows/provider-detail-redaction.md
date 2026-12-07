# Hide provider details from customer API responses

The plant forecast serializer projects its result and outage result by explicit field allowlists after outage calculation. Every Django REST Framework (DRF) response of a project view is rendered by `CustomerJSONRenderer`. The renderer first rebuilds the payload with `public_source_data`, which drops private fields, removes or renames provider-named keys and replaces provider names inside technical strings with `null`. Stored rows are never changed; only the bytes sent to the client are.

## Entry points

- `pyracast.api.renderers` `CustomerJSONRenderer.render`: the only production caller. It is the sole entry of `DEFAULT_RENDERER_CLASSES` in `pyracast.settings`, and no project view overrides `renderer_classes`, so it renders every project DRF view, success and error alike (error bodies come from `pyracast.api.errors` `exception_handler`). It applies to every path and ignores the request.
- `pyracast.api.public` `public_source_data`: the recursive provider scrub. The same module provides `projected`, which applies an allowlist to mappings and the items in lists.
- Not covered: allauth headless routes under `/api/auth/` including the project overrides (allauth views, not DRF), the social login callbacks, the JSON answers built by `pyracast.api.errors` `error_json` (session lock, session tag and the error handlers), the `JsonResponse` of `pyracast.platform_admin.historical`, the Django admin console, health checks, email and the browser-built CSV.
- Actor: none; it runs for every authenticated or anonymous API caller. No route serves operator data through DRF: the console is Django views, and unlisted `/api/platform/...` and `/api/schema/` paths answer 404.

## Sequence

```mermaid
sequenceDiagram
    actor U as Client
    participant V as DRF view
    participant H as exception_handler
    participant R as CustomerJSONRenderer
    participant P as public_source_data
    U->>V: "GET or POST /api/..."
    opt view raises
        V->>H: "exception (APIView.handle_exception)"
        H-->>V: "Response with code and message, or None"
    end
    V-->>R: "Response.rendered_content calls render(data, context)"
    R->>P: data
    P->>P: "walk Mapping, list and tuple, build new containers"
    Note over P: "drop private keys, drop or rename solcast keys, rewrite technical strings"
    P-->>R: projected copy
    R-->>U: "JSON bytes"
```

## Data

| Table | R/W | What |
| --- | --- | --- |
| None | - | Pure in-memory transformation of the response payload. It reads and writes no table, queue or external service. It projects JSON columns that other flows store, such as `MethodIssue.payloads`. |

## Authorization

- None in this flow. Access control is the view's (`tenant-authorization`); the renderer only shapes what an already authorized caller sees.
- There is no exemption by path or by user: platform administrators receive the same projection on any DRF route. Provider detail for operators lives in the console (`pyracast.platform_admin`, Django templates), which this flow does not touch.

## Failure paths

| Condition | Result |
| --- | --- |
| Private key at any depth (`_PRIVATE_FIELDS`) | Key and value removed, no marker |
| `provider` key whose value is not a string (also `None`), or is `solcast` or `fixture` (case-folded) | Key removed; any other string is kept |
| Key containing `solcast` other than `solcast_ghi_wm2`, `solcast_kwh_m2` | Key removed; those two become `reference_ghi_wm2`, `reference_kwh_m2` |
| String containing `solcast` inside a technical subtree | Whole string equal to `solcast_forecast` or `solcast_estimated_actuals` becomes `forecast` or `estimated_actuals` (under any technical key); a string directly under `quality_flags` gets `reference` for the word; anything else becomes `null` |
| Redacted string | Becomes `null`, not a marker text; a technical string inside a list becomes a `null` item |
| Provider name in an unlisted field outside a technical subtree (for example `label`) | Passes through unchanged |
| Error body | `code` and `message` come from catalogued text; `code` is technical, `message` is not, so catalogued messages pass unchanged |
| View raises an unmapped exception other than `SuspiciousOperation` or `BadRequest` | The handler answers 500 `{code: "server_error", message, request_id}`, which passes through this renderer like any other body |
| Redaction raises inside `render` | Not handled by the exception handler; Django answers 500 (reasoned, not exercised by any test) |

## Rules and invariants

- The forecast serializer allowlists fields in the main result, outage result and incidents. The renderer then drops names in `_PRIVATE_FIELDS` and rewrites provider strings below `_TECHNICAL_FIELDS`. It matches case-folded keys and walks mappings, lists and tuples.
- `technical` is sticky: once inside a technical subtree every descendant string is rewritten. Exempt and copied verbatim, even if they say "Solcast": `name`, `username`, `email`, `recipient` while `technical` is false, and any `source` key whose value is a string (text a customer or operator entered for a production value) at any depth, technical or not.
- Inside a technical subtree user-text keys are rewritten too (`{"result": {"name": "Solcast"}}` yields `null`); `tests/test_public_data.py` pins this.
- The projection builds new dicts and lists; the stored payload stays intact (pinned by `tests/test_public_data.py`). The renderer projects only the bytes, so anything that reads `response.data` (test client, middleware) sees the unredacted value.
- The renderer projects `capacity_normalization` and `reference_import` through their own allowlists. Forecast results omit provenance before the renderer receives them.
- Two keys that map to the same public key (`solcast_ghi_wm2` and `reference_ghi_wm2`) overwrite each other in iteration order.
- `authorized_by_id`, `site_id` and `resource_id` are private. Internal numeric ids such as `binding_id` and `snapshot_id` and the `binding_revision` value are not private (no recorded decision).
- Pyracast-supplied tenant responses, workbook text and web catalogs omit weather data source, weather model and forecast method names. Serializers leave those fields out, including the outage candidate's expected energy source and detector identifier. The renderer's Solcast projection provides a second check for technical data.

## Tests

- `tests/test_public_data.py`: user text and production attribution preserved, the two provider-named `source_kind` values mapped to public names and any other removed, `quality_flags` rewrite, user text rewritten inside a technical subtree, `provider: None` dropped, the allowlisted provenance subtrees, the renderer giving the same bytes with no request and on any path (built with `APIRequestFactory`), credential removal at any depth. Its email test checks `notifications.mail` `build_message`, which does not use this projection.
- `tests/test_public_schema.py`: the generated schema validates and contains no provider name. `web/tests/public-site.spec.ts` checks marketing pages only.
- `tests/test_customer_confidentiality.py` exercises every customer GET in English and Turkish with stored provider records, including the comparison workbook. It scans decoded keys and strings in the schema, JSON responses and both web catalogs, along with workbook text, for names from source, model and method vocabularies. The guard reads detector names from the code and refuses the `algorithm_version` key. `tests/test_method_only_reads.py` checks the forecast body and both live and archived outage results on PostgreSQL.
