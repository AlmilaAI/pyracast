# Data model

> Generated from the Django migrations; do not edit by hand. Regenerate with
> `uv run --locked python scripts/generate_er_diagram.py`; its `--check` option fails when this file is stale.

Column types are PostgreSQL types with every character outside letters, digits and
underscores replaced by `_`. Keys: `PK` primary, `FK` foreign, `UK` unique. Column
comments mark nullable columns and name the referenced column of a foreign key.
Relationship labels name the foreign key column on the child table. Constraint and
index definitions are the DDL Django emits, with whitespace other than spaces and
non-printing characters shown as `\uXXXX` escapes. Implicit indexes on foreign key
and `db_index` columns are not listed.

Foreign keys from model fields are `DEFERRABLE INITIALLY DEFERRED`.
Composite foreign keys and triggers exist only in `RunSQL` migrations; they are read
from the migration files and listed with the constraints of their table as written
there, under their latest name, not drawn as relationships. Schema changes made by
migration Python code are not visible to this document, and `django_migrations` has
no model and is not shown.

Four intervals stay independent across the model: each stored measurement row carries its
own interval (`15`, `30` or `60` minutes), forecast delivery follows the plant's interval
(`15` or `60` minutes, default `60`), the forecast method calculates hourly, and
market periods follow the published contract.

## accounts (`pyracast.accounts`)

```mermaid
erDiagram
    accounts_membership {
        bigint id PK
        varchar_6 role
        integer user_id FK "references auth_user.id"
        bigint tenant_id FK "references accounts_tenant.id"
    }
    accounts_servicecursor {
        bigint id PK
        varchar_64 scope
        bigint workspace_id
        bigint last_workspace_id
        bigint last_item_id
        bigint ordinary_claims
        bigint internal_claims
        timestamp_with_time_zone updated_at
    }
    accounts_supportchange {
        bigint id PK
        timestamp_with_time_zone at
        varchar_6 method
        varchar_100 resource
        bigint site_id "nullable"
        uuid mark
        bigint visit_id FK "references accounts_supportvisit.id"
    }
    accounts_supportediting {
        bigint id PK
        timestamp_with_time_zone at
        boolean editing
        bigint visit_id FK "references accounts_supportvisit.id"
    }
    accounts_supportread {
        bigint id PK
        bigint site_id "nullable"
        timestamp_with_time_zone read_at
        bigint visit_id FK "references accounts_supportvisit.id"
        varchar_100 resource
    }
    accounts_supportvisit {
        bigint id PK
        bigint tenant_id
        varchar_200 workspace
        varchar_200 reason
        varchar_64 session_digest
        timestamp_with_time_zone started_at
        timestamp_with_time_zone ends_at
        timestamp_with_time_zone closed_at "nullable"
        varchar_10 closing "nullable"
        integer user_id FK "references auth_user.id"
    }
    accounts_tenant {
        bigint id PK
        varchar_200 name
        integer designation_revision
        boolean is_internal
    }
    accounts_userlanguagepreference {
        bigint id PK
        varchar_2 language
        integer user_id FK, UK "references auth_user.id"
    }
    accounts_workspaceadminchange {
        bigint id PK
        timestamp_with_time_zone created_at
        integer actor_id FK "references auth_user.id"
        integer administrator_id FK "references auth_user.id"
        integer previous_administrator_id FK "nullable; references auth_user.id"
        bigint tenant_id FK "references accounts_tenant.id"
    }
    accounts_workspaceinvitation {
        bigint id PK
        varchar_254 email
        varchar_64 token_hash UK "nullable"
        timestamp_with_time_zone created_at
        timestamp_with_time_zone expires_at
        timestamp_with_time_zone accepted_at "nullable"
        varchar_9 delivery_status
        integer created_by_id FK "references auth_user.id"
        bigint tenant_id FK "references accounts_tenant.id"
        varchar_6 role
        timestamp_with_time_zone revoked_at "nullable"
        varchar_21 revoked_reason
        integer accepted_by_id FK "nullable; references auth_user.id"
    }
    accounts_workspacememberremoval {
        bigint id PK
        timestamp_with_time_zone created_at
        integer actor_id FK "references auth_user.id"
        bigint tenant_id FK "references accounts_tenant.id"
        integer user_id FK "references auth_user.id"
    }
    pyracast_authentication_cache {
        varchar_255 cache_key PK
        jsonb value
        timestamp_with_time_zone expires "nullable"
    }
    auth_user ||--o{ accounts_membership : "user_id"
    accounts_tenant ||--o{ accounts_membership : "tenant_id"
    accounts_supportvisit ||--o{ accounts_supportchange : "visit_id"
    accounts_supportvisit ||--o{ accounts_supportediting : "visit_id"
    accounts_supportvisit ||--o{ accounts_supportread : "visit_id"
    auth_user ||--o{ accounts_supportvisit : "user_id"
    auth_user ||--o| accounts_userlanguagepreference : "user_id"
    auth_user ||--o{ accounts_workspaceadminchange : "actor_id"
    auth_user ||--o{ accounts_workspaceadminchange : "administrator_id"
    auth_user |o--o{ accounts_workspaceadminchange : "previous_administrator_id"
    accounts_tenant ||--o{ accounts_workspaceadminchange : "tenant_id"
    auth_user ||--o{ accounts_workspaceinvitation : "created_by_id"
    accounts_tenant ||--o{ accounts_workspaceinvitation : "tenant_id"
    auth_user |o--o{ accounts_workspaceinvitation : "accepted_by_id"
    auth_user ||--o{ accounts_workspacememberremoval : "actor_id"
    accounts_tenant ||--o{ accounts_workspacememberremoval : "tenant_id"
    auth_user ||--o{ accounts_workspacememberremoval : "user_id"
```

### Constraints and indexes

#### `accounts_membership`

- `membership_platform_account_guard`: `TRIGGER BEFORE INSERT OR UPDATE OF user_id FOR EACH ROW EXECUTE FUNCTION guard_membership_platform_account()`
- `membership_role_chk`: `CHECK ("role" IN ('admin', 'viewer'))`
- `membership_tenant_administrator_uniq`: `UNIQUE INDEX ("tenant_id") WHERE "role" = 'admin'`
- `membership_tenant_user_uniq`: `UNIQUE ("tenant_id", "user_id")`

#### `accounts_servicecursor`

- `servicecursor_scope_chk`: `CHECK (NOT ("scope" = ''))`
- `servicecursor_scope_ws_uniq`: `UNIQUE ("scope", "workspace_id")`
- column check (name generated by PostgreSQL): `CHECK ("internal_claims" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("last_item_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("last_workspace_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("ordinary_claims" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("workspace_id" >= 0)`

#### `accounts_supportchange`

- `supportchange_insert_only`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_supportchange_change()`
- `supportchange_once_uniq`: `UNIQUE ("visit_id", "mark")`
- column check (name generated by PostgreSQL): `CHECK ("site_id" >= 0)`

#### `accounts_supportediting`

- `supportediting_insert_only`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_supportediting_change()`

#### `accounts_supportread`

- `supportread_insert_only`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_supportread_change()`
- `supportread_once_uniq`: `UNIQUE NULLS NOT DISTINCT ("visit_id", "resource", "site_id")`
- column check (name generated by PostgreSQL): `CHECK ("site_id" >= 0)`

#### `accounts_supportvisit`

- `supportvisit_close_once`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_supportvisit_change()`
- `supportvisit_closing_chk`: `CHECK ((("closed_at" IS NULL AND "closing" IS NULL) OR ("closed_at" >= ("started_at") AND "closed_at" IS NOT NULL AND "closed_at" <= ("ends_at") AND "closing" IS NOT NULL AND (NOT ("closing" = 'expired' AND "closing" IS NOT NULL) OR "closed_at" = ("ends_at")))))`
- `supportvisit_closing_reason_chk`: `CHECK ("closing" IN ('left', 'expired', 'replaced', 'signed_out', 'revoked'))`
- `supportvisit_one_open_uniq`: `UNIQUE INDEX ("user_id") WHERE "closed_at" IS NULL`
- `supportvisit_reason_chk`: `CHECK (NOT ("reason"::text ~  E'^\\s*$'))`
- `supportvisit_window_chk`: `CHECK (("ends_at" > ("started_at") AND "ends_at" <= ("started_at" + '0:30:00'::interval)))`
- column check (name generated by PostgreSQL): `CHECK ("tenant_id" >= 0)`

#### `accounts_tenant`

- `tenant_designation_rev_chk`: `CHECK ("designation_revision" >= 1)`
- `tenant_name_chk`: `CHECK (NOT ("name"::text ~  E'^\\s*$'))`
- column check (name generated by PostgreSQL): `CHECK ("designation_revision" >= 0)`

#### `accounts_userlanguagepreference`

- `userlanguagepreference_language_chk`: `CHECK ("language" IN ('en', 'tr'))`

#### `accounts_workspaceadminchange`

- `workspaceadminchange_administrator_chk`: `CHECK (NOT ("administrator_id" = ("previous_administrator_id") AND "previous_administrator_id" IS NOT NULL))`

#### `accounts_workspaceinvitation`

- `workspaceinvitation_accepted_by_chk`: `CHECK (("accepted_by_id" IS NULL OR "accepted_at" IS NOT NULL))`
- `workspaceinvitation_delivery_status_chk`: `CHECK ("delivery_status" IN ('pending', 'sent', 'failed', 'uncertain'))`
- `workspaceinvitation_revoked_at_chk`: `CHECK ((("revoked_at" IS NULL AND "revoked_reason" = '') OR ("accepted_at" IS NULL AND "revoked_at" IS NOT NULL)))`
- `workspaceinvitation_revoked_reason_chk`: `CHECK ("revoked_reason" IN ('', 'cancelled', 'superseded', 'member_removed', 'administrator_changed'))`
- `workspaceinvitation_role_chk`: `CHECK ("role" IN ('admin', 'viewer'))`
- `workspaceinvitation_tenant_administrator_uniq`: `UNIQUE INDEX ("tenant_id") WHERE ("accepted_at" IS NULL AND "revoked_at" IS NULL AND "role" = 'admin')`
- `workspaceinvitation_tenant_email_uniq`: `UNIQUE INDEX ("tenant_id", "email") WHERE ("accepted_at" IS NULL AND "revoked_at" IS NULL)`

## regions (`pyracast.regions`)

```mermaid
erDiagram
    regions_auditevent {
        bigint id PK
        varchar_40 action
        integer revision
        timestamp_with_time_zone created_at
        integer actor_id FK "references auth_user.id"
        bigint provider_account_id FK "nullable; references connections_provideraccount.id"
        bigint region_id FK "nullable; references regions_region.id"
        jsonb details
    }
    regions_region {
        bigint id PK
        varchar_200 name
        double_precision latitude
        double_precision longitude
        varchar_100 timezone
        integer revision
        varchar_20 status
        timestamp_with_time_zone created_at
        timestamp_with_time_zone deleted_at "nullable"
        bigint approved_binding_id FK "nullable; references connections_sitebinding.id"
        bigint tenant_id FK "references accounts_tenant.id"
        timestamp_with_time_zone purge_started_at "nullable"
        timestamp_with_time_zone purge_warning_sent_at "nullable"
        bigint_array purge_plant_ids "nullable"
        text_array purge_bindings "nullable"
        integer approved_revision "nullable"
        timestamp_with_time_zone approved_at "nullable"
        timestamp_with_time_zone purge_not_before "nullable"
    }
    regions_regionlocationchangerequest {
        bigint id PK
        integer base_revision
        double_precision latitude
        double_precision longitude
        varchar_100 timezone
        varchar_1000 reason
        varchar_20 status
        timestamp_with_time_zone created_at
        timestamp_with_time_zone reviewed_at "nullable"
        bigint region_id FK "references regions_region.id"
        integer requested_by_id FK "references auth_user.id"
        integer reviewed_by_id FK "nullable; references auth_user.id"
        varchar_500 decision_reason
    }
    auth_user ||--o{ regions_auditevent : "actor_id"
    connections_provideraccount |o--o{ regions_auditevent : "provider_account_id"
    regions_region |o--o{ regions_auditevent : "region_id"
    connections_sitebinding |o--o{ regions_region : "approved_binding_id"
    accounts_tenant ||--o{ regions_region : "tenant_id"
    regions_region ||--o{ regions_regionlocationchangerequest : "region_id"
    auth_user ||--o{ regions_regionlocationchangerequest : "requested_by_id"
    auth_user |o--o{ regions_regionlocationchangerequest : "reviewed_by_id"
```

### Constraints and indexes

#### `regions_auditevent`

- `auditevent_action_chk`: `CHECK ("action" IN ('region_created', 'region_renamed', 'location_change_requested', 'location_change_approved', 'location_change_rejected', 'location_change_withdrawn', 'location_change_rebased', 'binding_configured', 'connection_validated', 'connection_validation_failed', 'region_approved', 'region_rejected', 'region_suspended', 'region_resubmitted', 'region_trashed', 'region_restored', 'collection_schedule_updated', 'reminder_schedule_updated', 'historical_reference_imported', 'reference_capacity_normalized', 'provider_account_created', 'provider_secret_rotated', 'provider_cooldown_cleared'))`
- `auditevent_details_chk`: `CHECK (jsonb_typeof("details") = 'object')`
- `auditevent_target_chk`: `CHECK ((("provider_account_id" IS NULL AND "region_id" IS NOT NULL) OR ("provider_account_id" IS NOT NULL AND "region_id" IS NULL)))`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `regions_region`

- `region_approved_binding_fk`: `FOREIGN KEY (approved_binding_id, id) REFERENCES connections_sitebinding (id, region_id) DEFERRABLE INITIALLY DEFERRED`
- `region_latitude_chk`: `CHECK (("latitude" >=  -90.0 AND "latitude" <= 90.0))`
- `region_longitude_chk`: `CHECK (("longitude" >=  -180.0 AND "longitude" <= 180.0))`
- `region_purge_found_chk`: `CHECK ((("purge_bindings" IS NULL AND "purge_plant_ids" IS NULL AND "purge_started_at" IS NULL) OR ("purge_bindings" IS NOT NULL AND "purge_plant_ids" IS NOT NULL AND "purge_started_at" IS NOT NULL)))`
- `region_purge_not_before_chk`: `CHECK (("purge_not_before" IS NULL OR "deleted_at" IS NOT NULL))`
- `region_status_approved_revision_chk`: `CHECK ((NOT ("status" = 'approved') OR ("approved_at" IS NOT NULL AND "approved_revision" IS NOT NULL)))`
- `region_status_chk`: `CHECK ("status" IN ('pending', 'approved', 'suspended', 'rejected'))`
- `region_tenant_location_uniq`: `UNIQUE INDEX ("tenant_id", (ROUND(("latitude")::numeric, 6)), (ROUND(("longitude")::numeric, 6))) WHERE "deleted_at" IS NULL`
- column check (name generated by PostgreSQL): `CHECK ("approved_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `regions_regionlocationchangerequest`

- `regionlocationchangerequest_latitude_chk`: `CHECK (("latitude" >=  -90.0 AND "latitude" <= 90.0))`
- `regionlocationchangerequest_longitude_chk`: `CHECK (("longitude" >=  -180.0 AND "longitude" <= 180.0))`
- `regionlocationchangerequest_region_uniq`: `UNIQUE INDEX ("region_id") WHERE "status" = 'pending'`
- `regionlocationchangerequest_review_chk`: `CHECK ((("decision_reason" = '' AND "reviewed_at" IS NULL AND "reviewed_by_id" IS NULL AND "status" = 'pending') OR ("decision_reason" = '' AND "reviewed_at" IS NOT NULL AND "reviewed_by_id" IS NULL AND "status" = 'withdrawn') OR ("reviewed_at" IS NOT NULL AND "reviewed_by_id" IS NOT NULL AND "status" IN ('approved', 'rejected'))))`
- `regionlocationchangerequest_status_chk`: `CHECK ("status" IN ('pending', 'approved', 'rejected', 'withdrawn'))`
- column check (name generated by PostgreSQL): `CHECK ("base_revision" >= 0)`

## connections (`pyracast.connections`)

```mermaid
erDiagram
    connections_provideraccount {
        bigint id PK
        varchar_30 provider
        varchar_200 external_account_id
        varchar_2048 encrypted_api_key
        integer daily_quota
        boolean enabled
        integer credential_revision
        timestamp_with_time_zone request_blocked_until "nullable"
        integer authentication_failed_revision "nullable"
        varchar_500 authorization_reference
        timestamp_with_time_zone authorized_at "nullable"
        integer authorized_by_id FK "nullable; references auth_user.id"
        varchar_64 api_key_fingerprint "nullable"
        timestamp_with_time_zone revalidation_due_at "nullable"
    }
    connections_sitebinding {
        bigint id PK
        integer region_revision
        varchar_200 site_id
        double_precision capacity_kw
        double_precision dc_capacity_kw "nullable"
        varchar_2 power_basis
        boolean capacity_semantics_verified
        double_precision azimuth_degrees
        double_precision losses_percent
        date installation_date "nullable"
        varchar_500 settings_verification_reference
        double_precision latitude
        double_precision longitude
        varchar_100 timezone
        timestamp_with_time_zone validated_at "nullable"
        integer validated_credential_revision "nullable"
        varchar_20 health
        timestamp_with_time_zone created_at
        bigint provider_account_id FK "references connections_provideraccount.id"
        bigint region_id FK "references regions_region.id"
    }
    auth_user |o--o{ connections_provideraccount : "authorized_by_id"
    connections_provideraccount ||--o{ connections_sitebinding : "provider_account_id"
    regions_region ||--o{ connections_sitebinding : "region_id"
```

### Constraints and indexes

#### `connections_provideraccount`

- `provideraccount_api_key_fingerprint_uniq`: `UNIQUE ("api_key_fingerprint")`
- `provideraccount_authentication_failed_revision_chk`: `CHECK (("authentication_failed_revision" IS NULL OR ("authentication_failed_revision" >= 1 AND "authentication_failed_revision" <= ("credential_revision"))))`
- `provideraccount_credential_revision_chk`: `CHECK ("credential_revision" >= 1)`
- `provideraccount_daily_quota_chk`: `CHECK (("daily_quota" >= 1 AND "daily_quota" <= 10))`
- `provideraccount_encrypted_api_key_chk`: `CHECK ((("encrypted_api_key" = '' AND "provider" = 'fixture') OR "encrypted_api_key"::text LIKE 'encrypted:v1:%'))`
- `provideraccount_provider_chk`: `CHECK ("provider" IN ('fixture', 'solcast'))`
- `provideraccount_provider_external_account_id_uniq`: `UNIQUE INDEX ((CASEFOLD(BTRIM("provider", ' \u0009\u000a\u000d\u000b\u000c\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000') COLLATE "pg_unicode_fast")), (CASEFOLD(BTRIM("external_account_id", ' \u0009\u000a\u000d\u000b\u000c\u001c\u001d\u001e\u001f\u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000') COLLATE "pg_unicode_fast")))`
- column check (name generated by PostgreSQL): `CHECK ("authentication_failed_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("credential_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("daily_quota" >= 0)`

#### `connections_sitebinding`

- `sitebinding_azimuth_degrees_chk`: `CHECK (("azimuth_degrees" >= 0.0 AND "azimuth_degrees" < 360.0))`
- `sitebinding_capacity_kw_finite_chk`: `CHECK ("capacity_kw" < 'Infinity'::float8)`
- `sitebinding_capacity_kw_positive_chk`: `CHECK ("capacity_kw" > 0.0)`
- `sitebinding_dc_capacity_kw_chk`: `CHECK (("dc_capacity_kw" IS NULL OR ("dc_capacity_kw" > 0.0 AND "dc_capacity_kw" < 'Infinity'::float8)))`
- `sitebinding_health_chk`: `CHECK ("health" IN ('unknown', 'healthy', 'error'))`
- `sitebinding_id_provider_account_uniq`: `UNIQUE ("id", "provider_account_id")`
- `sitebinding_id_region_uniq`: `UNIQUE ("id", "region_id")`
- `sitebinding_latitude_chk`: `CHECK (("latitude" >=  -90.0 AND "latitude" <= 90.0))`
- `sitebinding_longitude_chk`: `CHECK (("longitude" >=  -180.0 AND "longitude" <= 180.0))`
- `sitebinding_losses_percent_chk`: `CHECK (("losses_percent" >= 0.0 AND "losses_percent" < 100.0))`
- `sitebinding_power_basis_chk`: `CHECK ("power_basis" IN ('ac', 'dc'))`
- `sitebinding_region_region_revision_uniq`: `UNIQUE ("region_id", "region_revision")`
- `sitebinding_validated_chk`: `CHECK ((("validated_at" IS NULL AND "validated_credential_revision" IS NULL) OR ("validated_at" IS NOT NULL AND "validated_credential_revision" >= 1 AND "validated_credential_revision" IS NOT NULL)))`
- column check (name generated by PostgreSQL): `CHECK ("region_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("validated_credential_revision" >= 0)`

## forecasts (`pyracast.forecasts`)

```mermaid
erDiagram
    forecasts_collectionjob {
        bigint id PK
        varchar_30 endpoint
        date target_date
        varchar_20 status
        timestamp_with_time_zone available_at
        timestamp_with_time_zone retry_until "nullable"
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        integer attempts
        varchar_40 last_error
        timestamp_with_time_zone created_at
        bigint binding_id FK "references connections_sitebinding.id"
        bigint reference_import_id FK "nullable; references forecasts_historicalreferenceimport.id"
        timestamp_with_time_zone scheduled_for
    }
    forecasts_dispatcherstatus {
        varchar_20 phase PK
        timestamp_with_time_zone attempted_at
        timestamp_with_time_zone succeeded_at "nullable"
        varchar_100 last_error
        integer duration_ms "nullable"
        integer published "nullable"
    }
    forecasts_forecastresult {
        bigint id PK
        jsonb payload
        jsonb daily_payloads
        timestamp_with_time_zone published_at
        bigint snapshot_id FK, UK "references forecasts_forecastsnapshot.id"
    }
    forecasts_forecastsnapshot {
        bigint id PK
        jsonb raw_payload
        jsonb normalized_intervals
        timestamp_with_time_zone collected_at
        timestamp_with_time_zone issued_at "nullable"
        varchar_20 source_kind
        timestamp_with_time_zone coverage_start "nullable"
        timestamp_with_time_zone coverage_end "nullable"
        timestamp_with_time_zone available_at "nullable"
        bigint binding_id FK "references connections_sitebinding.id"
        bigint job_id FK, UK "references forecasts_collectionjob.id"
    }
    forecasts_historicalreferenceimport {
        bigint id PK
        varchar_255 source_name
        jsonb source_settings
        integer interval_count
        bigint binding_id FK "references connections_sitebinding.id"
        integer imported_by_id FK "references auth_user.id"
        varchar_64 content_sha256
        timestamp_with_time_zone created_at
    }
    forecasts_referencecapacitynormalization {
        bigint id PK
        double_precision source_capacity_kw
        double_precision target_capacity_kw
        double_precision factor
        varchar_1000 authorization_reference
        timestamp_with_time_zone created_at
        integer authorized_by_id FK "references auth_user.id"
        bigint snapshot_id FK, UK "references forecasts_forecastsnapshot.id"
        bigint source_snapshot_id FK "references forecasts_forecastsnapshot.id"
        bigint target_binding_id FK "references connections_sitebinding.id"
    }
    forecasts_requestattempt {
        bigint id PK
        date utc_day
        timestamp_with_time_zone created_at
        varchar_20 purpose
        varchar_20 outcome
        uuid correlation_id UK
        bigint binding_id FK "nullable; references connections_sitebinding.id"
        bigint job_id FK "nullable; references forecasts_collectionjob.id"
        bigint provider_account_id FK "references connections_provideraccount.id"
        smallint http_status "nullable"
    }
    forecasts_restorehold {
        bigint id PK
        text archive
        uuid recovery UK
        timestamp_with_time_zone held_since
        timestamp_with_time_zone restored_at
        bigint archive_last_mail_id
        timestamp_with_time_zone lifted_at "nullable"
        timestamp_with_time_zone suppress_through "nullable"
        integer lifted_by_id FK "nullable; references auth_user.id"
    }
    connections_sitebinding ||--o{ forecasts_collectionjob : "binding_id"
    forecasts_historicalreferenceimport |o--o{ forecasts_collectionjob : "reference_import_id"
    forecasts_forecastsnapshot ||--o| forecasts_forecastresult : "snapshot_id"
    connections_sitebinding ||--o{ forecasts_forecastsnapshot : "binding_id"
    forecasts_collectionjob ||--o| forecasts_forecastsnapshot : "job_id"
    connections_sitebinding ||--o{ forecasts_historicalreferenceimport : "binding_id"
    auth_user ||--o{ forecasts_historicalreferenceimport : "imported_by_id"
    auth_user ||--o{ forecasts_referencecapacitynormalization : "authorized_by_id"
    forecasts_forecastsnapshot ||--o| forecasts_referencecapacitynormalization : "snapshot_id"
    forecasts_forecastsnapshot ||--o{ forecasts_referencecapacitynormalization : "source_snapshot_id"
    connections_sitebinding ||--o{ forecasts_referencecapacitynormalization : "target_binding_id"
    connections_sitebinding |o--o{ forecasts_requestattempt : "binding_id"
    forecasts_collectionjob |o--o{ forecasts_requestattempt : "job_id"
    connections_provideraccount ||--o{ forecasts_requestattempt : "provider_account_id"
    auth_user |o--o{ forecasts_restorehold : "lifted_by_id"
```

### Constraints and indexes

#### `forecasts_collectionjob`

- `collectionjob_binding_endpoint_scheduled_for_uniq`: `UNIQUE INDEX ("binding_id", "endpoint", "scheduled_for") WHERE "endpoint" IN ('forecasts', 'estimated_actuals')`
- `collectionjob_due_idx`: `INDEX ("available_at", "id") WHERE "status" IN ('pending', 'retry', 'running')`
- `collectionjob_endpoint_chk`: `CHECK ("endpoint" IN ('forecasts', 'estimated_actuals', 'historical_import', 'scaled_forecasts', 'scaled_estimated_actuals'))`
- `collectionjob_id_binding_uniq`: `UNIQUE ("id", "binding_id")`
- `collectionjob_import_status_chk`: `CHECK (("reference_import_id" IS NULL OR "status" = 'succeeded'))`
- `collectionjob_last_error_chk`: `CHECK ("last_error" IN ('', 'history_window_closed', 'attempts_exhausted', 'forecast_superseded', 'binding_not_current', 'schedule_disabled', 'slot_not_configured', 'schedule_changed', 'history_incomplete', 'history_already_archived', 'provider_authentication_failed', 'provider_allowance_exhausted', 'provider_access_denied', 'provider_site_not_found', 'provider_throttled', 'provider_server_error', 'provider_unreachable', 'provider_invalid_response', 'provider_configuration_invalid', 'account_unavailable', 'history_budget_reserved', 'quota_exhausted', 'provider_failure', 'provider_unexpected_failure', 'invalid_source_kind', 'calculation_failure', 'lock_contention', 'publication_failure'))`
- `collectionjob_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `collectionjob_reference_import_binding_fk`: `FOREIGN KEY (reference_import_id, binding_id) REFERENCES forecasts_historicalreferenceimport (id, binding_id) DEFERRABLE INITIALLY DEFERRED`
- `collectionjob_reference_import_chk`: `CHECK ((("endpoint" = 'historical_import' AND "reference_import_id" IS NOT NULL) OR (NOT ("endpoint" = 'historical_import') AND "reference_import_id" IS NULL)))`
- `collectionjob_reference_import_target_date_uniq`: `UNIQUE ("reference_import_id", "target_date")`
- `collectionjob_status_chk`: `CHECK ("status" IN ('pending', 'running', 'retry', 'succeeded', 'failed', 'stale'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`

#### `forecasts_dispatcherstatus`

- `dispatcherstatus_phase_chk`: `CHECK ("phase" IN ('method', 'reconcile', 'background', 'outage_detection', 'notifications', 'retention', 'metering'))`
- column check (name generated by PostgreSQL): `CHECK ("duration_ms" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("published" >= 0)`

#### `forecasts_forecastsnapshot`

- `forecastsnapshot_coverage_chk`: `CHECK ((("coverage_end" IS NULL AND "coverage_start" IS NULL) OR ("coverage_end" > ("coverage_start") AND "coverage_end" IS NOT NULL AND "coverage_start" IS NOT NULL)))`
- `forecastsnapshot_id_binding_uniq`: `UNIQUE ("id", "binding_id")`
- `forecastsnapshot_job_binding_fk`: `FOREIGN KEY (job_id, binding_id) REFERENCES forecasts_collectionjob (id, binding_id) DEFERRABLE INITIALLY DEFERRED`
- `forecastsnapshot_latest_idx`: `INDEX ("binding_id", "source_kind", "collected_at" DESC, "available_at" DESC, "id" DESC)`
- `forecastsnapshot_publication_guard`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION guard_forecastsnapshot_publication()`
- `forecastsnapshot_source_kind_chk`: `CHECK ("source_kind" IN ('forecast', 'estimated_actuals'))`

#### `forecasts_historicalreferenceimport`

- `historicalreferenceimport_binding_content_sha256_uniq`: `UNIQUE ("binding_id", "content_sha256")`
- `historicalreferenceimport_id_binding_uniq`: `UNIQUE ("id", "binding_id")`
- `historicalreferenceimport_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_historicalreferenceimport_update()`
- column check (name generated by PostgreSQL): `CHECK ("interval_count" >= 0)`

#### `forecasts_referencecapacitynormalization`

- `referencecapacitynormalization_factor_finite_chk`: `CHECK (("factor" > 0.0 AND "factor" < 'Infinity'::float8))`
- `referencecapacitynormalization_snapshot_target_binding_fk`: `FOREIGN KEY (snapshot_id, target_binding_id) REFERENCES forecasts_forecastsnapshot (id, binding_id) DEFERRABLE INITIALLY DEFERRED`
- `referencecapacitynormalization_source_capacity_kw_chk`: `CHECK (("source_capacity_kw" > 0.0 AND "source_capacity_kw" < 'Infinity'::float8))`
- `referencecapacitynormalization_source_snapshot_chk`: `CHECK (NOT ("snapshot_id" = ("source_snapshot_id")))`
- `referencecapacitynormalization_source_target_uniq`: `UNIQUE ("source_snapshot_id", "target_binding_id")`
- `referencecapacitynormalization_target_capacity_kw_chk`: `CHECK (("target_capacity_kw" > 0.0 AND "target_capacity_kw" < 'Infinity'::float8))`
- `referencecapacitynormalization_target_over_source_chk`: `CHECK ("factor" = ("target_capacity_kw" / "source_capacity_kw"))`

#### `forecasts_requestattempt`

- `requestattempt_account_day_idx`: `INDEX ("provider_account_id", "utc_day")`
- `requestattempt_binding_provider_account_fk`: `FOREIGN KEY (binding_id, provider_account_id) REFERENCES connections_sitebinding (id, provider_account_id) DEFERRABLE INITIALLY DEFERRED`
- `requestattempt_http_status_chk`: `CHECK (("http_status" IS NULL OR ("http_status" >= 100 AND "http_status" <= 599)))`
- `requestattempt_job_binding_chk`: `CHECK (("job_id" IS NULL OR "binding_id" IS NOT NULL))`
- `requestattempt_job_binding_fk`: `FOREIGN KEY (job_id, binding_id) REFERENCES forecasts_collectionjob (id, binding_id) DEFERRABLE INITIALLY DEFERRED`
- `requestattempt_outcome_chk`: `CHECK ("outcome" IN ('uncertain', 'succeeded', 'failed'))`
- `requestattempt_purpose_chk`: `CHECK ("purpose" IN ('forecast', 'estimated_actuals', 'validation', 'inspect_settings', 'inspect_forecast'))`
- column check (name generated by PostgreSQL): `CHECK ("http_status" >= 0)`

#### `forecasts_restorehold`

- `restorehold_archive_chk`: `CHECK (NOT ("archive"::text ~  E'^\\s*$'))`
- `restorehold_lift_chk`: `CHECK ((("lifted_at" IS NULL AND "lifted_by_id" IS NULL AND "suppress_through" IS NULL) OR ("lifted_at" IS NOT NULL AND "lifted_by_id" IS NOT NULL AND "suppress_through" IS NOT NULL)))`
- `restorehold_one_standing_uniq`: `UNIQUE INDEX ("lifted_at") NULLS NOT DISTINCT WHERE "lifted_at" IS NULL`
- `restorehold_times_chk`: `CHECK (("held_since" <= ("restored_at") AND ("suppress_through" IS NULL OR "suppress_through" <= ("restored_at"))))`
- column check (name generated by PostgreSQL): `CHECK ("archive_last_mail_id" >= 0)`

## plants (`pyracast.plants`)

```mermaid
erDiagram
    plants_balancegroupmembership {
        bigint id PK
        date starts_on
        date ends_before "nullable"
        varchar_200 group_name "nullable"
        varchar_64 group_code "nullable"
        numeric_7_4 damping_pct "nullable"
        jsonb field_sources
        timestamp_with_time_zone recorded_at
        timestamp_with_time_zone revoked_at "nullable"
        integer recorded_by_id FK "references auth_user.id"
        integer revoked_by_id FK "nullable; references auth_user.id"
        bigint tenant_id FK "references accounts_tenant.id"
        bigint participant_id FK "references plants_marketparticipant.id"
    }
    plants_calibrationactivation {
        bigint id PK
        timestamp_with_time_zone created_at
        integer actor_id FK "nullable; references auth_user.id"
        bigint calibration_id FK "nullable; references plants_calibrationrun.id"
        bigint plant_id FK "references plants_plant.id"
        bigint configuration_id FK "references plants_plantconfiguration.id"
    }
    plants_calibrationrun {
        bigint id PK
        date window_start
        date window_end
        timestamp_with_time_zone cutoff_at
        bigint observation_id_cutoff "nullable"
        jsonb production_snapshot_ids
        varchar_80 measurement_selection_policy
        jsonb reference_snapshot_ids "nullable"
        jsonb incident_revision_ids
        timestamp_with_time_zone created_at
        timestamp_with_time_zone completed_at "nullable"
        varchar_20 status
        varchar_200 assessment
        double_precision factor "nullable"
        jsonb result
        jsonb dataset_manifest
        varchar_64 dataset_sha256
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        integer attempts
        varchar_200 last_error
        bigint binding_id FK "references connections_sitebinding.id"
        bigint comparison_activation_id FK "nullable; references plants_calibrationactivation.id"
        integer requested_by_id FK "nullable; references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
        bigint configuration_id FK "references plants_plantconfiguration.id"
        varchar_64 input_sha256
        timestamp_with_time_zone available_at "nullable"
        bigint capacity_id FK "nullable; references plants_plantcapacity.id"
        integer code_run "nullable"
    }
    plants_forecastissuance {
        bigint id PK
        date target_date
        timestamp_with_time_zone published_at
        timestamp_with_time_zone cutoff_at
        varchar_100 model_version
        double_precision factor
        jsonb payloads
        jsonb outage_scenarios
        bigint calibration_id FK "nullable; references plants_calibrationrun.id"
        bigint snapshot_id FK "references forecasts_forecastsnapshot.id"
        bigint plant_id FK "references plants_plant.id"
        bigint configuration_id FK "references plants_plantconfiguration.id"
    }
    plants_forecastupdatestate {
        bigint id PK
        timestamp_with_time_zone reference_at
        timestamp_with_time_zone slot_at
        varchar_10 call_scope
        varchar_16 lane
        smallint priority_band
        date focus_date
        boolean directly_covered
        boolean automatic_candidate
        varchar_64 target_call_fingerprint
        jsonb target_issues
        timestamp_with_time_zone due_since
        varchar_16 status
        timestamp_with_time_zone available_at
        timestamp_with_time_zone dispatched_at "nullable"
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        smallint attempts
        varchar_200 last_error
        timestamp_with_time_zone settled_at "nullable"
        bigint plant_id FK "references plants_plant.id"
    }
    plants_marketparticipant {
        bigint id PK
        bigint organization_id "nullable"
        varchar_200 name "nullable"
        integer revision
        jsonb field_sources
        timestamp_with_time_zone updated_at
        bigint tenant_id FK, UK "references accounts_tenant.id"
        integer updated_by_id FK "references auth_user.id"
    }
    plants_methodissue {
        bigint id PK
        varchar_30 version
        timestamp_with_time_zone slot_at
        date target_date
        timestamp_with_time_zone cutoff_at
        timestamp_with_time_zone issued_at
        varchar_4 mode
        varchar_30 status
        jsonb payloads "nullable"
        jsonb outage_scenarios "nullable"
        jsonb steps "nullable"
        jsonb inputs
        jsonb diagnostics
        bigint configuration_id FK "nullable; references plants_plantconfiguration.id"
        bigint plant_id FK "references plants_plant.id"
        bigint facts_id FK "references plants_plantmethodfacts.id"
        varchar_13 origin
        timestamp_with_time_zone reference_at
        bigint capacity_id FK "references plants_plantcapacity.id"
        jsonb stages "nullable"
    }
    plants_methodissuerefusal {
        bigint id PK
        varchar_64 call_fingerprint
        varchar_64 day_fingerprint
        varchar_32 reason
        varchar_200 detail
        timestamp_with_time_zone recorded_at
        bigint issue_id FK "references plants_methodissue.id"
        bigint plant_id FK "references plants_plant.id"
    }
    plants_methodissueversion {
        bigint id PK
        integer version_number
        varchar_64 call_fingerprint
        varchar_64 day_fingerprint
        jsonb incident_revision_ids
        varchar_20 reason
        timestamp_with_time_zone calculated_at
        timestamp_with_time_zone committed_at
        jsonb inputs
        jsonb diagnostics
        jsonb payloads
        jsonb steps
        jsonb stages "nullable"
        bigint capacity_id FK "references plants_plantcapacity.id"
        bigint issue_id FK "references plants_methodissue.id"
        bigint plant_id FK "references plants_plant.id"
    }
    plants_plant {
        bigint id PK
        varchar_200 name
        timestamp_with_time_zone created_at
        boolean automatic_calibration_enabled
        timestamp_with_time_zone next_calibration_check_at "nullable"
        integer automatic_calibration_enabled_by_id FK "nullable; references auth_user.id"
        bigint region_id FK "references regions_region.id"
        bigint current_configuration_id FK "nullable; references plants_plantconfiguration.id"
        timestamp_with_time_zone calibration_preparation_due_at "nullable"
        integer parameters_revision
        timestamp_with_time_zone last_background_served_at "nullable"
        smallint forecast_interval_minutes
        timestamp_with_time_zone forecast_updates_dirty_since "nullable"
        jsonb forecast_update_progress "nullable"
        bigint forecast_incident_revision_id "nullable"
        timestamp_with_time_zone next_stop_check_at "nullable"
        timestamp_with_time_zone stop_judgement_due_at "nullable"
        timestamp_with_time_zone stop_evidence_changed_since "nullable"
        timestamp_with_time_zone stops_unjudged_since "nullable"
    }
    plants_plantcapacity {
        bigint id PK
        integer revision
        timestamp_with_time_zone recorded_at
        varchar_9 origin
        integer actor_id FK "references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
    }
    plants_plantcapacityarray {
        bigint id PK
        smallint position
        numeric_7_6 dc_share
        varchar_10 placement
        varchar_20 mount
        double_precision tilt "nullable"
        double_precision azimuth "nullable"
        double_precision axis_azimuth "nullable"
        double_precision gcr "nullable"
        double_precision max_angle "nullable"
        boolean backtrack "nullable"
        varchar_300 other_description
        boolean bifacial "nullable"
        double_precision bifaciality "nullable"
        double_precision gamma_pdc "nullable"
        varchar_20 thermal_class "nullable"
        jsonb provenance
        bigint row_id FK "references plants_plantcapacityrow.id"
    }
    plants_plantcapacityrow {
        bigint id PK
        integer entry
        date first_day
        double_precision export_limit_mw "nullable"
        double_precision dc_capacity_mw
        bigint capacity_id FK "references plants_plantcapacity.id"
        smallint inverter_station_count "nullable"
        double_precision inverter_capacity_mw "nullable"
        boolean storage_present "nullable"
        double_precision storage_power_mw "nullable"
        double_precision storage_energy_mwh "nullable"
        varchar_10 storage_coupling "nullable"
        boolean storage_charges_from_grid "nullable"
        boolean storage_in_licence "nullable"
        boolean storage_in_market_unit "nullable"
        boolean other_generation_present "nullable"
        varchar_120 other_generation_kind
        double_precision other_generation_power_mw "nullable"
        boolean other_generation_in_licence "nullable"
        boolean other_generation_in_market_unit "nullable"
        jsonb provenance
    }
    plants_plantcapacitystation {
        bigint id PK
        smallint number
        varchar_120 name
        double_precision ac_capacity_mw "nullable"
        varchar_120 inverter_make
        jsonb provenance
        bigint row_id FK "references plants_plantcapacityrow.id"
    }
    plants_plantconfiguration {
        bigint id PK
        integer revision
        varchar_20 measurement_basis
        timestamp_with_time_zone created_at
        bigint binding_id FK "nullable; references connections_sitebinding.id"
        integer created_by_id FK "references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
        bigint region_id FK "references regions_region.id"
        integer region_revision
        double_precision latitude
        double_precision longitude
        varchar_100 timezone
        date production_start
        varchar_16 eic
        integer code_run
    }
    plants_plantconsumptionsite {
        bigint id PK
        smallint position
        varchar_120 name
        double_precision contract_power_kw "nullable"
        boolean same_metering_point "nullable"
        varchar_32 subscriber_group "nullable"
        varchar_120 subscriber_group_other "nullable"
        varchar_16 voltage_level "nullable"
        varchar_16 tariff_time_structure "nullable"
        varchar_64 meter_code "nullable"
        jsonb field_sources
        bigint plant_id FK "references plants_plant.id"
        bigint regime_row_id FK "references plants_plantregimerow.id"
    }
    plants_plantevent {
        bigint id PK
        varchar_50 action
        jsonb details
        timestamp_with_time_zone created_at
        integer actor_id FK "nullable; references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
    }
    plants_plantfactsvalidity {
        bigint id PK
        timestamp_with_time_zone confirmed_at
        bigint facts_id FK "references plants_plantmethodfacts.id"
        bigint plant_id FK "references plants_plant.id"
        bigint source_run_id FK "references hosted_weather_hostedrun.id"
        bigint withdrawal_id FK "references hosted_weather_hostedrunwithdrawal.run_id"
    }
    plants_plantmethodfacts {
        bigint id PK
        integer revision
        double_precision altitude_m
        date history_from
        timestamp_with_time_zone recorded_at
        text reason
        integer actor_id FK "nullable; references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
        double_precision latitude
        double_precision longitude
        varchar_6 origin
        bigint source_run_id FK "nullable; references hosted_weather_hostedrun.id"
        timestamp_with_time_zone effective_from "nullable"
        bigint reassessed_for_withdrawal_id FK "nullable; references hosted_weather_hostedrunwithdrawal.run_id"
        bigint site_location_change_id FK "nullable; references regions_regionlocationchangerequest.id"
    }
    plants_plantproductionplan {
        bigint id PK
        date target_date
        timestamp_with_time_zone decision_at
        varchar_16 measurement_basis
        varchar_16 source
        varchar_120 source_version
        timestamp_with_time_zone recorded_at
        bigint plant_id FK "references plants_plant.id"
        integer recorded_by_id FK "nullable; references auth_user.id"
    }
    plants_plantproductionplanhour {
        bigint id PK
        timestamp_with_time_zone starts_at
        numeric_15_6 energy_mwh
        numeric_15_6 shortfall_cost_per_mwh "nullable"
        numeric_15_6 surplus_cost_per_mwh "nullable"
        varchar_3 currency "nullable"
        timestamp_with_time_zone cost_recorded_at "nullable"
        integer cost_recorded_by_id FK "nullable; references auth_user.id"
        bigint plan_id FK "references plants_plantproductionplan.id"
    }
    plants_plantregime {
        bigint id PK
        integer revision
        timestamp_with_time_zone recorded_at
        varchar_9 origin
        integer actor_id FK "references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
    }
    plants_plantregimeevidence {
        bigint id PK
        varchar_32 kind
        varchar_120 reference
        varchar_500 note
        timestamp_with_time_zone checked_at
        integer checked_by_id FK "references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
    }
    plants_plantregimerow {
        bigint id PK
        integer entry
        date first_day
        varchar_12 licence_kind
        double_precision licence_power_mwe "nullable"
        double_precision licence_power_mwm "nullable"
        double_precision connection_power_mw "nullable"
        varchar_20 seller
        varchar_200 aggregator_name "nullable"
        varchar_64 aggregator_code "nullable"
        varchar_200 seller_other "nullable"
        numeric_7_4 imbalance_cost_share_pct "nullable"
        numeric_14_6 seller_fee_per_mwh "nullable"
        varchar_3 seller_fee_currency "nullable"
        varchar_24 scheme "nullable"
        varchar_200 scheme_other "nullable"
        varchar_64 scheme_version "nullable"
        boolean has_scheme_addition "nullable"
        varchar_200 scheme_addition "nullable"
        date scheme_ends_on "nullable"
        varchar_120 call_letter_reference "nullable"
        date call_letter_date "nullable"
        date connection_agreement_date "nullable"
        date acceptance_date "nullable"
        date purchase_start "nullable"
        varchar_16 grid_level "nullable"
        boolean feeds_consumer_at_connection_point "nullable"
        jsonb field_sources
        bigint plant_id FK "references plants_plant.id"
        bigint regime_id FK "references plants_plantregime.id"
    }
    plants_plantsensorreading {
        bigint id PK
        bigint plant_id FK "references plants_plant.id"
        bigint production_import_id FK "references plants_productionimport.id"
        varchar_20 quantity
        varchar_10 plane
        timestamp_with_time_zone starts_at
        smallint interval_minutes
        double_precision value
        varchar_12 mark
    }
    plants_plantsubmission {
        bigint id PK
        varchar_20 measurement_basis
        timestamp_with_time_zone created_at
        bigint plant_id FK, UK "references plants_plant.id"
        integer submitted_by_id FK "references auth_user.id"
        timestamp_with_time_zone updated_at
        bigint base_configuration_id FK "nullable; references plants_plantconfiguration.id"
        date production_start
    }
    plants_productionimport {
        bigint id PK
        uuid import_key
        varchar_64 file_sha256
        varchar_255 file_name
        varchar_8 unit
        smallint interval_minutes "nullable"
        varchar_20 measurement_basis
        timestamp_with_time_zone created_at
        integer imported_by_id FK "references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
    }
    plants_productionimportjob {
        bigint id PK
        uuid import_key
        varchar_20 measurement_basis
        integer code_run
        integer capacity_revision
        varchar_16 status
        varchar_255 file_name
        varchar_64 file_sha256
        integer file_size
        varchar_4 file_format
        bytea file_bytes "nullable"
        varchar_8 file_unit
        smallint interval_minutes "nullable"
        jsonb answers
        integer review_version
        jsonb review
        bytea refused_csv_gz "nullable"
        jsonb progress
        date day_cursor "nullable"
        timestamp_with_time_zone cutoff_at
        timestamp_with_time_zone reviewed_at "nullable"
        bigint reviewed_observation_id "nullable"
        varchar_32 stop_reason
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        uuid fenced_token "nullable"
        timestamp_with_time_zone fenced_until "nullable"
        timestamp_with_time_zone dispatched_at "nullable"
        timestamp_with_time_zone available_at
        smallint attempts
        smallint failures
        timestamp_with_time_zone created_at
        timestamp_with_time_zone expires_at
        timestamp_with_time_zone confirmed_at "nullable"
        timestamp_with_time_zone finished_at "nullable"
        integer actor_id FK "references auth_user.id"
        bigint configuration_id FK "nullable; references plants_plantconfiguration.id"
        bigint plant_id FK "references plants_plant.id"
        bigint production_import_id FK "nullable; references plants_productionimport.id"
        boolean sensors_only
    }
    plants_productionobservation {
        bigint id PK
        timestamp_with_time_zone starts_at
        timestamp_with_time_zone ends_at
        numeric_15_6 energy_mwh
        varchar_20 quality
        varchar_200 source
        boolean is_current
        boolean is_reverted
        bigint configuration_id FK "references plants_plantconfiguration.id"
        bigint plant_id FK "references plants_plant.id"
        integer recorded_by_id FK "references auth_user.id"
        bigint supersedes_id FK, UK "nullable; references plants_productionobservation.id"
        timestamp_with_time_zone created_at
        integer code_run
        varchar_20 measurement_basis
        bigint production_import_id FK "nullable; references plants_productionimport.id"
    }
    plants_publishedseries {
        bigint id PK
        varchar_30 series
        date first_day
        timestamp_with_time_zone recorded_at
        text reason
        integer actor_id FK "references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
    }
    plants_withdrawalissueimpact {
        bigint id PK
        bigint recorded_issue_id
        varchar_13 issue_origin
        date target_date
        timestamp_with_time_zone slot_at
        varchar_8 mail_status
        varchar_16 usage_kind
        bigint plant_id FK "references plants_plant.id"
        bigint withdrawal_id FK "references hosted_weather_hostedrunwithdrawal.run_id"
    }
    auth_user ||--o{ plants_balancegroupmembership : "recorded_by_id"
    auth_user |o--o{ plants_balancegroupmembership : "revoked_by_id"
    accounts_tenant ||--o{ plants_balancegroupmembership : "tenant_id"
    plants_marketparticipant ||--o{ plants_balancegroupmembership : "participant_id"
    auth_user |o--o{ plants_calibrationactivation : "actor_id"
    plants_calibrationrun |o--o{ plants_calibrationactivation : "calibration_id"
    plants_plant ||--o{ plants_calibrationactivation : "plant_id"
    plants_plantconfiguration ||--o{ plants_calibrationactivation : "configuration_id"
    connections_sitebinding ||--o{ plants_calibrationrun : "binding_id"
    plants_calibrationactivation |o--o{ plants_calibrationrun : "comparison_activation_id"
    auth_user |o--o{ plants_calibrationrun : "requested_by_id"
    plants_plant ||--o{ plants_calibrationrun : "plant_id"
    plants_plantconfiguration ||--o{ plants_calibrationrun : "configuration_id"
    plants_plantcapacity |o--o{ plants_calibrationrun : "capacity_id"
    plants_calibrationrun |o--o{ plants_forecastissuance : "calibration_id"
    forecasts_forecastsnapshot ||--o{ plants_forecastissuance : "snapshot_id"
    plants_plant ||--o{ plants_forecastissuance : "plant_id"
    plants_plantconfiguration ||--o{ plants_forecastissuance : "configuration_id"
    plants_plant ||--o{ plants_forecastupdatestate : "plant_id"
    accounts_tenant ||--o| plants_marketparticipant : "tenant_id"
    auth_user ||--o{ plants_marketparticipant : "updated_by_id"
    plants_plantconfiguration |o--o{ plants_methodissue : "configuration_id"
    plants_plant ||--o{ plants_methodissue : "plant_id"
    plants_plantmethodfacts ||--o{ plants_methodissue : "facts_id"
    plants_plantcapacity ||--o{ plants_methodissue : "capacity_id"
    plants_methodissue ||--o{ plants_methodissuerefusal : "issue_id"
    plants_plant ||--o{ plants_methodissuerefusal : "plant_id"
    plants_plantcapacity ||--o{ plants_methodissueversion : "capacity_id"
    plants_methodissue ||--o{ plants_methodissueversion : "issue_id"
    plants_plant ||--o{ plants_methodissueversion : "plant_id"
    auth_user |o--o{ plants_plant : "automatic_calibration_enabled_by_id"
    regions_region ||--o{ plants_plant : "region_id"
    plants_plantconfiguration |o--o{ plants_plant : "current_configuration_id"
    auth_user ||--o{ plants_plantcapacity : "actor_id"
    plants_plant ||--o{ plants_plantcapacity : "plant_id"
    plants_plantcapacityrow ||--o{ plants_plantcapacityarray : "row_id"
    plants_plantcapacity ||--o{ plants_plantcapacityrow : "capacity_id"
    plants_plantcapacityrow ||--o{ plants_plantcapacitystation : "row_id"
    connections_sitebinding |o--o{ plants_plantconfiguration : "binding_id"
    auth_user ||--o{ plants_plantconfiguration : "created_by_id"
    plants_plant ||--o{ plants_plantconfiguration : "plant_id"
    regions_region ||--o{ plants_plantconfiguration : "region_id"
    plants_plant ||--o{ plants_plantconsumptionsite : "plant_id"
    plants_plantregimerow ||--o{ plants_plantconsumptionsite : "regime_row_id"
    auth_user |o--o{ plants_plantevent : "actor_id"
    plants_plant ||--o{ plants_plantevent : "plant_id"
    plants_plantmethodfacts ||--o{ plants_plantfactsvalidity : "facts_id"
    plants_plant ||--o{ plants_plantfactsvalidity : "plant_id"
    hosted_weather_hostedrun ||--o{ plants_plantfactsvalidity : "source_run_id"
    hosted_weather_hostedrunwithdrawal ||--o{ plants_plantfactsvalidity : "withdrawal_id"
    auth_user |o--o{ plants_plantmethodfacts : "actor_id"
    plants_plant ||--o{ plants_plantmethodfacts : "plant_id"
    hosted_weather_hostedrun |o--o{ plants_plantmethodfacts : "source_run_id"
    hosted_weather_hostedrunwithdrawal |o--o{ plants_plantmethodfacts : "reassessed_for_withdrawal_id"
    regions_regionlocationchangerequest |o--o{ plants_plantmethodfacts : "site_location_change_id"
    plants_plant ||--o{ plants_plantproductionplan : "plant_id"
    auth_user |o--o{ plants_plantproductionplan : "recorded_by_id"
    auth_user |o--o{ plants_plantproductionplanhour : "cost_recorded_by_id"
    plants_plantproductionplan ||--o{ plants_plantproductionplanhour : "plan_id"
    auth_user ||--o{ plants_plantregime : "actor_id"
    plants_plant ||--o{ plants_plantregime : "plant_id"
    auth_user ||--o{ plants_plantregimeevidence : "checked_by_id"
    plants_plant ||--o{ plants_plantregimeevidence : "plant_id"
    plants_plant ||--o{ plants_plantregimerow : "plant_id"
    plants_plantregime ||--o{ plants_plantregimerow : "regime_id"
    plants_plant ||--o{ plants_plantsensorreading : "plant_id"
    plants_productionimport ||--o{ plants_plantsensorreading : "production_import_id"
    plants_plant ||--o| plants_plantsubmission : "plant_id"
    auth_user ||--o{ plants_plantsubmission : "submitted_by_id"
    plants_plantconfiguration |o--o{ plants_plantsubmission : "base_configuration_id"
    auth_user ||--o{ plants_productionimport : "imported_by_id"
    plants_plant ||--o{ plants_productionimport : "plant_id"
    auth_user ||--o{ plants_productionimportjob : "actor_id"
    plants_plantconfiguration |o--o{ plants_productionimportjob : "configuration_id"
    plants_plant ||--o{ plants_productionimportjob : "plant_id"
    plants_productionimport |o--o{ plants_productionimportjob : "production_import_id"
    plants_plantconfiguration ||--o{ plants_productionobservation : "configuration_id"
    plants_plant ||--o{ plants_productionobservation : "plant_id"
    auth_user ||--o{ plants_productionobservation : "recorded_by_id"
    plants_productionobservation |o--o| plants_productionobservation : "supersedes_id"
    plants_productionimport |o--o{ plants_productionobservation : "production_import_id"
    auth_user ||--o{ plants_publishedseries : "actor_id"
    plants_plant ||--o{ plants_publishedseries : "plant_id"
    plants_plant ||--o{ plants_withdrawalissueimpact : "plant_id"
    hosted_weather_hostedrunwithdrawal ||--o{ plants_withdrawalissueimpact : "withdrawal_id"
```

### Constraints and indexes

#### `plants_balancegroupmembership`

- `balancegroupmembership_damping_pct_chk`: `CHECK (("damping_pct" IS NULL OR ("damping_pct" >= 0 AND "damping_pct" <= 100)))`
- `balancegroupmembership_ends_before_chk`: `CHECK (("ends_before" IS NULL OR "ends_before" > ("starts_on")))`
- `balancegroupmembership_field_sources_chk`: `CHECK ((jsonb_typeof("field_sources") = 'object' AND NOT (jsonb_path_exists("field_sources", 'strict $.keyvalue() ? (!(@.key == "starts_on" || @.key == "ends_before" || @.key == "group_name" || @.key == "group_code" || @.key == "damping_pct") || @.value.type() != "string" || (@.value != "declared" && @.value != "derived" && @.value != "assumed"))'::jsonpath, '{}', true))))`
- `balancegroupmembership_identity_guard`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_balancegroupmembership_identity()`
- `balancegroupmembership_nonblank_text_chk`: `CHECK ((("group_name" IS NULL OR NOT ("group_name"::text ~  E'^\\s*$' AND "group_name" IS NOT NULL)) AND ("group_code" IS NULL OR NOT ("group_code"::text ~  E'^\\s*$' AND "group_code" IS NOT NULL))))`
- `balancegroupmembership_participant_tenant_fk`: `FOREIGN KEY (participant_id, tenant_id) REFERENCES plants_marketparticipant (id, tenant_id) DEFERRABLE INITIALLY DEFERRED`
- `balancegroupmembership_period_excl`: `EXCLUDE USING GIST ("participant_id" WITH =, (DATERANGE("starts_on", "ends_before", '[)')) WITH &&) WHERE ("revoked_at" IS NULL)`
- `balancegroupmembership_revocation_chk`: `CHECK ((("revoked_at" IS NULL AND "revoked_by_id" IS NULL) OR ("revoked_at" IS NOT NULL AND "revoked_by_id" IS NOT NULL)))`

#### `plants_calibrationactivation`

- `calibrationactivation_calibration_configuration_fk`: `FOREIGN KEY (calibration_id, configuration_id) REFERENCES plants_calibrationrun (id, configuration_id) DEFERRABLE INITIALLY DEFERRED`
- `calibrationactivation_configuration_plant_fk`: `FOREIGN KEY (configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `calibrationactivation_id_configuration_uniq`: `UNIQUE ("id", "configuration_id")`

#### `plants_calibrationrun`

- `calibrationrun_assessment_chk`: `CHECK ("assessment" IN ('', 'insufficient', 'provisional', 'evaluated'))`
- `calibrationrun_comparison_activation_configuration_fk`: `FOREIGN KEY (comparison_activation_id, configuration_id) REFERENCES plants_calibrationactivation (id, configuration_id) DEFERRABLE INITIALLY DEFERRED`
- `calibrationrun_completed_at_chk`: `CHECK (("status" IN ('pending', 'running') OR "completed_at" IS NOT NULL))`
- `calibrationrun_configuration_binding_fk`: `FOREIGN KEY (configuration_id, binding_id) REFERENCES plants_plantconfiguration (id, binding_id) DEFERRABLE INITIALLY DEFERRED`
- `calibrationrun_configuration_plant_fk`: `FOREIGN KEY (configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `calibrationrun_factor_chk`: `CHECK (("factor" IS NULL OR ("factor" > 0.0 AND "factor" < 'Infinity'::float8)))`
- `calibrationrun_id_configuration_uniq`: `UNIQUE ("id", "configuration_id")`
- `calibrationrun_last_error_chk`: `CHECK ("last_error" IN ('', 'attempt_limit', 'invalid_cutoff', 'invalid_calibration_data'))`
- `calibrationrun_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `calibrationrun_plant_uniq`: `UNIQUE INDEX ("plant_id") WHERE "status" IN ('pending', 'running')`
- `calibrationrun_status_chk`: `CHECK ("status" IN ('pending', 'running', 'ready', 'insufficient', 'rejected', 'failed', 'superseded'))`
- `calibrationrun_window_chk`: `CHECK ("window_end" >= ("window_start"))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("code_run" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("observation_id_cutoff" >= 0)`

#### `plants_forecastissuance`

- `forecastissuance_calibration_configuration_fk`: `FOREIGN KEY (calibration_id, configuration_id) REFERENCES plants_calibrationrun (id, configuration_id) DEFERRABLE INITIALLY DEFERRED`
- `forecastissuance_calibration_factor_chk`: `CHECK (("calibration_id" IS NOT NULL OR "factor" = 1.0))`
- `forecastissuance_configuration_plant_fk`: `FOREIGN KEY (configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `forecastissuance_factor_chk`: `CHECK (("factor" > 0.0 AND "factor" < 'Infinity'::float8))`
- `forecastissuance_plant_day_idx`: `INDEX ("plant_id", "target_date")`
- `forecastissuance_plant_snapshot_target_date_uniq`: `UNIQUE ("plant_id", "snapshot_id", "target_date")`
- `forecastissuance_published_at_chk`: `CHECK ("published_at" < ("cutoff_at"))`
- `immutable_forecast_issuance`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_forecast_issuance()`

#### `plants_forecastupdatestate`

- `forecastupdatestate_call_fp_chk`: `CHECK ("target_call_fingerprint"::text ~ '^[0-9a-f]{64}$')`
- `forecastupdatestate_call_scope_chk`: `CHECK ("call_scope" IN ('today', 'ahead'))`
- `forecastupdatestate_call_uniq`: `UNIQUE ("plant_id", "reference_at", "slot_at", "call_scope")`
- `forecastupdatestate_due_idx`: `INDEX ("lane", "status", "priority_band", "directly_covered" DESC, "focus_date" DESC, "due_since", "id")`
- `forecastupdatestate_lane_chk`: `CHECK ("lane" IN ('forward', 'background'))`
- `forecastupdatestate_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `forecastupdatestate_priority_chk`: `CHECK ("priority_band" <= 2)`
- `forecastupdatestate_ps_idx`: `INDEX ("plant_id", "status")`
- `forecastupdatestate_reference_chk`: `CHECK ("reference_at" <= ("slot_at"))`
- `forecastupdatestate_settled_chk`: `CHECK ((("settled_at" IS NOT NULL AND "status" IN ('refused', 'failed')) OR ("settled_at" IS NULL AND "status" IN ('pending', 'running', 'retry'))))`
- `forecastupdatestate_status_chk`: `CHECK ("status" IN ('pending', 'running', 'retry', 'refused', 'failed'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("priority_band" >= 0)`

#### `plants_marketparticipant`

- `marketparticipant_field_sources_chk`: `CHECK ((jsonb_typeof("field_sources") = 'object' AND NOT (jsonb_path_exists("field_sources", 'strict $.keyvalue() ? (!(@.key == "organization_id" || @.key == "name") || @.value.type() != "string" || (@.value != "declared" && @.value != "derived" && @.value != "assumed"))'::jsonpath, '{}', true))))`
- `marketparticipant_id_tenant_uniq`: `UNIQUE ("id", "tenant_id")`
- `marketparticipant_name_chk`: `CHECK (("name" IS NULL OR NOT ("name"::text ~  E'^\\s*$' AND "name" IS NOT NULL)))`
- `marketparticipant_org_id_chk`: `CHECK (("organization_id" IS NULL OR ("organization_id" >= 1 AND "organization_id" <= 9223372036854775807)))`
- `marketparticipant_revision_chk`: `CHECK ("revision" > 0)`
- column check (name generated by PostgreSQL): `CHECK ("organization_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `plants_methodissue`

- `methodissue_capacity_plant_fk`: `FOREIGN KEY (capacity_id, plant_id) REFERENCES plants_plantcapacity (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `methodissue_configuration_plant_fk`: `FOREIGN KEY (configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `methodissue_facts_plant_fk`: `FOREIGN KEY (facts_id, plant_id) REFERENCES plants_plantmethodfacts (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `methodissue_id_plant_uniq`: `UNIQUE ("id", "plant_id")`
- `methodissue_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_methodissue_update()`
- `methodissue_issued_at_chk`: `CHECK ("issued_at" >= ("slot_at"))`
- `methodissue_mode_chk`: `CHECK ("mode" IN ('paid', 'free'))`
- `methodissue_observed_idx`: `INDEX ("plant_id", "id" DESC)`
- `methodissue_origin_chk`: `CHECK ("origin" IN ('live', 'retrospective', 'shadow'))`
- `methodissue_payload_chk`: `CHECK ((("configuration_id" IS NOT NULL AND "outage_scenarios" IS NOT NULL AND "payloads" IS NOT NULL AND "status" = 'issued' AND "steps" IS NOT NULL) OR (NOT ("status" = 'issued') AND "outage_scenarios" IS NULL AND "payloads" IS NULL AND "steps" IS NULL)))`
- `methodissue_reference_chk`: `CHECK ("reference_at" <= ("slot_at"))`
- `methodissue_reference_idx`: `INDEX ("plant_id", "reference_at")`
- `methodissue_retrospective_chk`: `CHECK (("origin" IN ('live', 'shadow') OR ("issued_at" >= ("cutoff_at") AND "status" = 'issued')))`
- `methodissue_shadow_slot_day_uniq`: `UNIQUE INDEX ("plant_id", "slot_at", "target_date") WHERE "origin" = 'shadow'`
- `methodissue_slot_day_uniq`: `UNIQUE INDEX ("plant_id", "slot_at", "target_date") WHERE "origin" IN ('live', 'retrospective')`
- `methodissue_stages_chk`: `CHECK (("stages" IS NULL OR ("status" = 'issued' AND jsonb_typeof("stages") = 'object')))`
- `methodissue_status_chk`: `CHECK ("status" IN ('issued', 'too_few_members', 'short_meter_history', 'short_analog_history', 'missing_hours', 'no_configuration', 'unsupported_mounting', 'undeclared_array_direction', 'unsupported_export_limit', 'missing_inverter_capacity', 'unsupported_site_equipment', 'facts_incomplete', 'method_error', 'attempts_exhausted'))`
- `methodissue_version_chk`: `CHECK ("version" IN ('open-blend-v2', 'open-blend-v3', 'open-blend-v4', 'open-blend-v5', 'open-blend-v5-shared', 'open-blend-v6'))`

#### `plants_methodissuerefusal`

- `methodissuerefusal_call_fp_chk`: `CHECK ("call_fingerprint"::text ~ '^[0-9a-f]{64}$')`
- `methodissuerefusal_day_fp_chk`: `CHECK ("day_fingerprint"::text ~ '^[0-9a-f]{64}$')`
- `methodissuerefusal_guard`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_methodissuerefusal()`
- `methodissuerefusal_issue_call_day_fp_uniq`: `UNIQUE ("issue_id", "call_fingerprint", "day_fingerprint")`
- `methodissuerefusal_issue_plant_fk`: `FOREIGN KEY (issue_id, plant_id) REFERENCES plants_methodissue (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `methodissuerefusal_latest_idx`: `INDEX ("plant_id", "issue_id", "recorded_at" DESC)`
- `methodissuerefusal_obs_idx`: `INDEX ("plant_id", "id" DESC)`
- `methodissuerefusal_reason_chk`: `CHECK ("reason" IN ('history_start_changed', 'layout_incompatible', 'weather_withdrawn', 'weather_missing', 'inputs_mismatched', 'insufficient_history', 'method_error'))`

#### `plants_methodissueversion`

- `methodissueversion_call_fp_chk`: `CHECK ("call_fingerprint"::text ~ '^[0-9a-f]{64}$')`
- `methodissueversion_capacity_plant_fk`: `FOREIGN KEY (capacity_id, plant_id) REFERENCES plants_plantcapacity (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `methodissueversion_committed_at_chk`: `CHECK ("committed_at" >= ("calculated_at"))`
- `methodissueversion_day_fp_chk`: `CHECK ("day_fingerprint"::text ~ '^[0-9a-f]{64}$')`
- `methodissueversion_guard`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_methodissueversion()`
- `methodissueversion_incidents_chk`: `CHECK (jsonb_typeof("incident_revision_ids") = 'array')`
- `methodissueversion_issue_plant_fk`: `FOREIGN KEY (issue_id, plant_id) REFERENCES plants_methodissue (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `methodissueversion_issue_version_uniq`: `UNIQUE ("issue_id", "version_number")`
- `methodissueversion_latest_idx`: `INDEX ("plant_id", "issue_id", "version_number" DESC)`
- `methodissueversion_obs_idx`: `INDEX ("plant_id", "id" DESC)`
- `methodissueversion_payloads_chk`: `CHECK (jsonb_typeof("payloads") = 'object')`
- `methodissueversion_reason_chk`: `CHECK ("reason" IN ('outage_record', 'capacity_record'))`
- `methodissueversion_stages_chk`: `CHECK (("stages" IS NULL OR jsonb_typeof("stages") = 'object'))`
- `methodissueversion_steps_chk`: `CHECK (jsonb_typeof("steps") = 'array')`
- `methodissueversion_version_chk`: `CHECK ("version_number" >= 1)`
- column check (name generated by PostgreSQL): `CHECK ("version_number" >= 0)`

#### `plants_plant`

- `plant_automation_chk`: `CHECK ((("automatic_calibration_enabled" AND "automatic_calibration_enabled_by_id" IS NOT NULL AND "next_calibration_check_at" IS NOT NULL) OR (NOT "automatic_calibration_enabled" AND "automatic_calibration_enabled_by_id" IS NULL AND "next_calibration_check_at" IS NULL)))`
- `plant_current_configuration_fk`: `FOREIGN KEY (current_configuration_id, id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `plant_forecast_interval_chk`: `CHECK ("forecast_interval_minutes" IN (15, 60))`
- `plant_id_region_uniq`: `UNIQUE ("id", "region_id")`
- `plant_region_uniq`: `UNIQUE ("region_id")`
- `plant_stop_judgement_chk`: `CHECK ((("stop_judgement_due_at" IS NULL AND "stops_unjudged_since" IS NULL) OR ("stop_judgement_due_at" IS NOT NULL AND "stops_unjudged_since" IS NOT NULL)))`
- `plant_stop_judgement_idx`: `INDEX ("stop_judgement_due_at") WHERE "stop_judgement_due_at" IS NOT NULL`
- `plant_update_dirty_idx`: `INDEX ("forecast_updates_dirty_since") WHERE "forecast_updates_dirty_since" IS NOT NULL`
- column check (name generated by PostgreSQL): `CHECK ("forecast_incident_revision_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("parameters_revision" >= 0)`

#### `plants_plantcapacity`

- `plantcapacity_id_plant_uniq`: `UNIQUE ("id", "plant_id")`
- `plantcapacity_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantcapacity_update()`
- `plantcapacity_origin_chk`: `CHECK ("origin" IN ('workspace', 'platform', 'system'))`
- `plantcapacity_revision_chk`: `CHECK ("revision" > 0)`
- `plantcapacity_revision_uniq`: `UNIQUE ("plant_id", "revision")`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `plants_plantcapacityarray`

- `plantcapacityarray_bifaciality_chk`: `CHECK (("bifaciality" IS NULL OR ("bifacial" AND "bifacial" IS NOT NULL AND "bifaciality" > 0.0 AND "bifaciality" <= 1.0)))`
- `plantcapacityarray_dc_share_chk`: `CHECK (("dc_share" > 0 AND "dc_share" <= 1))`
- `plantcapacityarray_gamma_pdc_chk`: `CHECK (("gamma_pdc" IS NULL OR ("gamma_pdc" >=  -0.01 AND "gamma_pdc" < 0.0)))`
- `plantcapacityarray_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantcapacityarray_update()`
- `plantcapacityarray_mount_chk`: `CHECK ("mount" IN ('fixed', 'single_axis', 'dual_axis', 'other'))`
- `plantcapacityarray_mount_fields_chk`: `CHECK ((("axis_azimuth" IS NULL AND "azimuth" >= 0.0 AND "azimuth" IS NOT NULL AND "azimuth" < 360.0 AND "backtrack" IS NULL AND "gcr" IS NULL AND "max_angle" IS NULL AND "mount" = 'fixed' AND "other_description" = '' AND "tilt" >= 0.0 AND "tilt" IS NOT NULL AND "tilt" <= 90.0) OR ("axis_azimuth" >= 0.0 AND "axis_azimuth" IS NOT NULL AND "axis_azimuth" < 360.0 AND "azimuth" IS NULL AND "backtrack" IS NOT NULL AND "gcr" > 0.0 AND "gcr" IS NOT NULL AND "gcr" <= 1.0 AND "max_angle" > 0.0 AND "max_angle" IS NOT NULL AND "max_angle" <= 90.0 AND "mount" = 'single_axis' AND "other_description" = '' AND "tilt" IS NULL) OR ("axis_azimuth" IS NULL AND "azimuth" IS NULL AND "backtrack" IS NULL AND "gcr" IS NULL AND "max_angle" IS NULL AND "mount" = 'dual_axis' AND "other_description" = '' AND "tilt" IS NULL) OR ("axis_azimuth" IS NULL AND "azimuth" IS NULL AND "backtrack" IS NULL AND "gcr" IS NULL AND "max_angle" IS NULL AND "mount" = 'other' AND "tilt" IS NULL AND NOT ("other_description"::text ~  E'^\\s*$'))))`
- `plantcapacityarray_placement_chk`: `CHECK ("placement" IN ('ground', 'roof'))`
- `plantcapacityarray_position_chk`: `CHECK ("position" >= 1)`
- `plantcapacityarray_position_uniq`: `UNIQUE ("row_id", "position")`
- `plantcapacityarray_provenance_chk`: `CHECK ((jsonb_typeof("provenance") = 'object' AND NOT (jsonb_path_exists("provenance", 'strict $.keyvalue() ? (!(@.key == "dc_share" || @.key == "placement" || @.key == "mount" || @.key == "tilt" || @.key == "azimuth" || @.key == "axis_azimuth" || @.key == "gcr" || @.key == "max_angle" || @.key == "backtrack" || @.key == "other_description" || @.key == "bifacial" || @.key == "bifaciality" || @.key == "gamma_pdc" || @.key == "thermal_class") || @.value.type() != "string" || (@.value != "assumed" && @.value != "derived"))'::jsonpath, '{}', true))))`
- `plantcapacityarray_shares_chk`: `CONSTRAINT TRIGGER AFTER INSERT DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_plantcapacityarray_shares()`
- `plantcapacityarray_thermal_class_chk`: `CHECK ("thermal_class" IN ('freestanding', 'semi_integrated', 'insulated'))`
- column check (name generated by PostgreSQL): `CHECK ("position" >= 0)`

#### `plants_plantcapacityrow`

- `plantcapacityrow_arrays_chk`: `CONSTRAINT TRIGGER AFTER INSERT DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_plantcapacityrow_arrays()`
- `plantcapacityrow_day_uniq`: `UNIQUE ("capacity_id", "first_day")`
- `plantcapacityrow_dc_capacity_mw_chk`: `CHECK (("dc_capacity_mw" > 0.0 AND "dc_capacity_mw" < 'Infinity'::float8))`
- `plantcapacityrow_entry_chk`: `CHECK ("entry" > 0)`
- `plantcapacityrow_entry_uniq`: `UNIQUE ("capacity_id", "entry")`
- `plantcapacityrow_export_limit_mw_chk`: `CHECK (("export_limit_mw" IS NULL OR ("export_limit_mw" >= 0.0 AND "export_limit_mw" < 'Infinity'::float8)))`
- `plantcapacityrow_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantcapacityrow_update()`
- `plantcapacityrow_inverter_capacity_mw_chk`: `CHECK (("inverter_capacity_mw" IS NULL OR ("inverter_capacity_mw" > 0.0 AND "inverter_capacity_mw" < 'Infinity'::float8)))`
- `plantcapacityrow_inverter_station_count_chk`: `CHECK (("inverter_station_count" IS NULL OR ("inverter_station_count" >= 1 AND "inverter_station_count" <= 100)))`
- `plantcapacityrow_other_generation_details_chk`: `CHECK ((("other_generation_present" AND "other_generation_present" IS NOT NULL) OR ("other_generation_in_licence" IS NULL AND "other_generation_in_market_unit" IS NULL AND "other_generation_kind" = '' AND "other_generation_power_mw" IS NULL)))`
- `plantcapacityrow_other_generation_power_mw_chk`: `CHECK (("other_generation_power_mw" IS NULL OR ("other_generation_power_mw" > 0.0 AND "other_generation_power_mw" < 'Infinity'::float8)))`
- `plantcapacityrow_provenance_chk`: `CHECK ((jsonb_typeof("provenance") = 'object' AND NOT (jsonb_path_exists("provenance", 'strict $.keyvalue() ? (!(@.key == "dc_capacity_mw" || @.key == "export_limit_mw" || @.key == "inverter_capacity_mw" || @.key == "inverter_station_count" || @.key == "storage_present" || @.key == "storage_power_mw" || @.key == "storage_energy_mwh" || @.key == "storage_coupling" || @.key == "storage_charges_from_grid" || @.key == "storage_in_licence" || @.key == "storage_in_market_unit" || @.key == "other_generation_present" || @.key == "other_generation_kind" || @.key == "other_generation_power_mw" || @.key == "other_generation_in_licence" || @.key == "other_generation_in_market_unit") || @.value.type() != "string" || (@.value != "assumed" && @.value != "derived"))'::jsonpath, '{}', true))))`
- `plantcapacityrow_stations_chk`: `CONSTRAINT TRIGGER AFTER INSERT DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_plantcapacityrow_stations()`
- `plantcapacityrow_storage_coupling_chk`: `CHECK ("storage_coupling" IN ('ac', 'dc'))`
- `plantcapacityrow_storage_details_chk`: `CHECK ((("storage_present" AND "storage_present" IS NOT NULL) OR ("storage_charges_from_grid" IS NULL AND "storage_coupling" IS NULL AND "storage_energy_mwh" IS NULL AND "storage_in_licence" IS NULL AND "storage_in_market_unit" IS NULL AND "storage_power_mw" IS NULL)))`
- `plantcapacityrow_storage_energy_mwh_chk`: `CHECK (("storage_energy_mwh" IS NULL OR ("storage_energy_mwh" > 0.0 AND "storage_energy_mwh" < 'Infinity'::float8)))`
- `plantcapacityrow_storage_power_mw_chk`: `CHECK (("storage_power_mw" IS NULL OR ("storage_power_mw" > 0.0 AND "storage_power_mw" < 'Infinity'::float8)))`
- column check (name generated by PostgreSQL): `CHECK ("entry" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("inverter_station_count" >= 0)`

#### `plants_plantcapacitystation`

- `plantcapacitystation_ac_capacity_mw_chk`: `CHECK (("ac_capacity_mw" IS NULL OR ("ac_capacity_mw" > 0.0 AND "ac_capacity_mw" < 'Infinity'::float8)))`
- `plantcapacitystation_count_chk`: `CONSTRAINT TRIGGER AFTER INSERT DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_plantcapacitystation_count()`
- `plantcapacitystation_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantcapacitystation_update()`
- `plantcapacitystation_number_chk`: `CHECK (("number" >= 1 AND "number" <= 100))`
- `plantcapacitystation_number_uniq`: `UNIQUE ("row_id", "number")`
- `plantcapacitystation_provenance_chk`: `CHECK ((jsonb_typeof("provenance") = 'object' AND NOT (jsonb_path_exists("provenance", 'strict $.keyvalue() ? (!(@.key == "name" || @.key == "ac_capacity_mw" || @.key == "inverter_make") || @.value.type() != "string" || (@.value != "assumed" && @.value != "derived"))'::jsonpath, '{}', true))))`
- column check (name generated by PostgreSQL): `CHECK ("number" >= 0)`

#### `plants_plantconfiguration`

- `plantconfiguration_binding_region_fk`: `FOREIGN KEY (binding_id, region_id) REFERENCES connections_sitebinding (id, region_id) DEFERRABLE INITIALLY DEFERRED`
- `plantconfiguration_code_run_chk`: `CHECK (("code_run" = 0 OR NOT ("eic" = '')))`
- `plantconfiguration_id_binding_uniq`: `UNIQUE ("id", "binding_id")`
- `plantconfiguration_id_plant_uniq`: `UNIQUE ("id", "plant_id")`
- `plantconfiguration_latitude_chk`: `CHECK (("latitude" >=  -90.0 AND "latitude" <= 90.0))`
- `plantconfiguration_longitude_chk`: `CHECK (("longitude" >=  -180.0 AND "longitude" <= 180.0))`
- `plantconfiguration_measurement_basis_chk`: `CHECK ("measurement_basis" IN ('net_export', 'ac_generation'))`
- `plantconfiguration_plant_region_fk`: `FOREIGN KEY (plant_id, region_id) REFERENCES plants_plant (id, region_id) DEFERRABLE INITIALLY DEFERRED`
- `plantconfiguration_plant_revision_uniq`: `UNIQUE ("plant_id", "revision")`
- `plantconfiguration_revision_chk`: `CHECK ("revision" >= 1)`
- column check (name generated by PostgreSQL): `CHECK ("code_run" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("region_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `plants_plantconsumptionsite`

- `plantconsumptionsite_contract_kw_chk`: `CHECK (("contract_power_kw" IS NULL OR ("contract_power_kw" > 0.0 AND "contract_power_kw" < 'Infinity'::float8)))`
- `plantconsumptionsite_field_sources_chk`: `CHECK ((jsonb_typeof("field_sources") = 'object' AND NOT (jsonb_path_exists("field_sources", 'strict $.keyvalue() ? (!(@.key == "name" || @.key == "contract_power_kw" || @.key == "same_metering_point" || @.key == "subscriber_group" || @.key == "subscriber_group_other" || @.key == "voltage_level" || @.key == "tariff_time_structure" || @.key == "meter_code") || @.value.type() != "string" || (@.value != "declared" && @.value != "derived" && @.value != "assumed"))'::jsonpath, '{}', true))))`
- `plantconsumptionsite_group_other_chk`: `CHECK ((("subscriber_group" = 'other' AND "subscriber_group" IS NOT NULL) OR "subscriber_group_other" IS NULL))`
- `plantconsumptionsite_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantconsumptionsite_update()`
- `plantconsumptionsite_name_chk`: `CHECK (NOT ("name"::text ~  E'^\\s*$'))`
- `plantconsumptionsite_nonblank_text_chk`: `CHECK ((("subscriber_group_other" IS NULL OR NOT ("subscriber_group_other"::text ~  E'^\\s*$' AND "subscriber_group_other" IS NOT NULL)) AND ("meter_code" IS NULL OR NOT ("meter_code"::text ~  E'^\\s*$' AND "meter_code" IS NOT NULL))))`
- `plantconsumptionsite_position_chk`: `CHECK ("position" >= 1)`
- `plantconsumptionsite_position_uniq`: `UNIQUE ("regime_row_id", "position")`
- `plantconsumptionsite_row_plant_fk`: `FOREIGN KEY (regime_row_id, plant_id) REFERENCES plants_plantregimerow (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `plantconsumptionsite_subscriber_group_chk`: `CHECK ("subscriber_group" IN ('residential', 'public_private_services', 'industrial', 'agricultural', 'lighting', 'other'))`
- `plantconsumptionsite_tariff_time_structure_chk`: `CHECK ("tariff_time_structure" IN ('single_rate', 'time_of_use'))`
- `plantconsumptionsite_unlicensed_guard`: `TRIGGER BEFORE INSERT FOR EACH ROW EXECUTE FUNCTION guard_plantconsumptionsite_unlicensed()`
- `plantconsumptionsite_voltage_level_chk`: `CHECK ("voltage_level" IN ('low', 'medium', 'high'))`
- column check (name generated by PostgreSQL): `CHECK ("position" >= 0)`

#### `plants_plantevent`

- `plantevent_action_chk`: `CHECK ("action" IN ('capacity_changed', 'submission_saved', 'configuration_created', 'plant_renamed', 'observations_imported', 'production_imported', 'production_changed', 'epias_connected', 'epias_disconnected', 'calibration_requested', 'calibration_scheduled', 'calibration_completed', 'calibration_activated', 'calibration_automatically_activated', 'calibration_reset', 'calibration_automation_enabled', 'calibration_automation_disabled', 'calibration_automatic_skipped', 'outage_history_rechecked', 'plan_link_started', 'plan_link_reverified', 'plan_link_ended', 'plan_link_revoked', 'plan_basis_confirmed', 'plant_code_proposed', 'plant_code_proposal_withdrawn', 'plant_code_changed', 'plant_code_removed', 'regime_changed', 'regime_evidence_recorded', 'forecast_interval_changed'))`

#### `plants_plantfactsvalidity`

- `plantfactsvalidity_distinct_run_chk`: `CHECK (NOT ("source_run_id" = ("withdrawal_id")))`
- `plantfactsvalidity_facts_withdrawal_uniq`: `UNIQUE ("facts_id", "withdrawal_id")`
- `plantfactsvalidity_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantfactsvalidity_update()`
- `plantfactsvalidity_scope_guard`: `TRIGGER BEFORE INSERT FOR EACH ROW EXECUTE FUNCTION guard_facts_validity()`

#### `plants_plantmethodfacts`

- `plantmethodfacts_id_plant_uniq`: `UNIQUE ("id", "plant_id")`
- `plantmethodfacts_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantmethodfacts_update()`
- `plantmethodfacts_origin_chk`: `CHECK ("origin" IN ('person', 'system'))`
- `plantmethodfacts_revision_uniq`: `UNIQUE ("plant_id", "revision")`
- `plantmethodfacts_site_scope_guard`: `TRIGGER BEFORE INSERT FOR EACH ROW EXECUTE FUNCTION guard_method_facts_site()`
- `plantmethodfacts_source_chk`: `CHECK ((("actor_id" IS NULL AND "origin" = 'system' AND "reason" = '' AND "source_run_id" IS NOT NULL) OR ("actor_id" IS NOT NULL AND "origin" = 'person' AND "source_run_id" IS NULL AND NOT ("reason"::text ~  E'^\\s*$'))))`
- `plantmethodfacts_withdrawal_scope_chk`: `CHECK ((("effective_from" IS NULL AND "reassessed_for_withdrawal_id" IS NULL) OR ("effective_from" IS NOT NULL AND "origin" = 'system' AND "reassessed_for_withdrawal_id" IS NOT NULL AND NOT ("source_run_id" = ("reassessed_for_withdrawal_id") AND "source_run_id" IS NOT NULL AND "reassessed_for_withdrawal_id" IS NOT NULL))))`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `plants_plantproductionplan`

- `plantproductionplan_decision_uniq`: `UNIQUE ("plant_id", "target_date", "decision_at")`
- `plantproductionplan_measurement_basis_chk`: `CHECK ("measurement_basis" IN ('net_export', 'ac_generation'))`
- `plantproductionplan_source_chk`: `CHECK ("source" IN ('company'))`

#### `plants_plantproductionplanhour`

- `plantproductionplanhour_costs_chk`: `CHECK ((("cost_recorded_at" IS NULL AND "cost_recorded_by_id" IS NULL AND "currency" IS NULL AND "shortfall_cost_per_mwh" IS NULL AND "surplus_cost_per_mwh" IS NULL) OR ("cost_recorded_at" IS NOT NULL AND "currency" IS NOT NULL AND "currency"::text ~ '^[A-Z]{3}$' AND "shortfall_cost_per_mwh" IS NOT NULL AND "shortfall_cost_per_mwh" < 1E+9 AND "surplus_cost_per_mwh" IS NOT NULL AND "surplus_cost_per_mwh" < 1E+9)))`
- `plantproductionplanhour_energy_chk`: `CHECK (("energy_mwh" >= 0 AND "energy_mwh" < 1E+9))`
- `plantproductionplanhour_plan_start_uniq`: `UNIQUE ("plan_id", "starts_at")`

#### `plants_plantregime`

- `plantregime_id_plant_uniq`: `UNIQUE ("id", "plant_id")`
- `plantregime_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantregime_update()`
- `plantregime_origin_chk`: `CHECK ("origin" IN ('workspace', 'platform'))`
- `plantregime_revision_chk`: `CHECK ("revision" > 0)`
- `plantregime_revision_uniq`: `UNIQUE ("plant_id", "revision")`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `plants_plantregimeevidence`

- `plantregimeevidence_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantregimeevidence_update()`
- `plantregimeevidence_kind_chk`: `CHECK ("kind" IN ('epdk_licence', 'call_letter_or_connection', 'system_usage_agreement', 'epias_record', 'other'))`
- `plantregimeevidence_plant_idx`: `INDEX ("plant_id", "checked_at")`
- `plantregimeevidence_reference_chk`: `CHECK (NOT ("reference"::text ~  E'^\\s*$'))`

#### `plants_plantregimerow`

- `plantregimerow_aggregator_fields_chk`: `CHECK (("seller" = 'aggregator' OR ("aggregator_code" IS NULL AND "aggregator_name" IS NULL)))`
- `plantregimerow_commercial_terms_chk`: `CHECK (("seller" IN ('aggregator', 'other') OR ("imbalance_cost_share_pct" IS NULL AND "seller_fee_currency" IS NULL AND "seller_fee_per_mwh" IS NULL)))`
- `plantregimerow_connection_mw_chk`: `CHECK (("connection_power_mw" IS NULL OR ("connection_power_mw" >= 0.0 AND "connection_power_mw" < 'Infinity'::float8)))`
- `plantregimerow_day_uniq`: `UNIQUE ("regime_id", "first_day")`
- `plantregimerow_entry_chk`: `CHECK ("entry" > 0)`
- `plantregimerow_entry_uniq`: `UNIQUE ("regime_id", "entry")`
- `plantregimerow_fee_currency_chk`: `CHECK ((("seller_fee_per_mwh" IS NULL AND "seller_fee_currency" IS NULL) OR ("seller_fee_per_mwh" IS NOT NULL AND "seller_fee_currency" IS NOT NULL AND "seller_fee_currency"::text ~ '^[A-Z]{3}$')))`
- `plantregimerow_feeds_consumer_chk`: `CHECK (("licence_kind" = 'unlicensed' OR "feeds_consumer_at_connection_point" IS NULL))`
- `plantregimerow_field_sources_chk`: `CHECK ((jsonb_typeof("field_sources") = 'object' AND NOT (jsonb_path_exists("field_sources", 'strict $.keyvalue() ? (!(@.key == "licence_kind" || @.key == "licence_power_mwe" || @.key == "licence_power_mwm" || @.key == "connection_power_mw" || @.key == "seller" || @.key == "aggregator_name" || @.key == "aggregator_code" || @.key == "seller_other" || @.key == "imbalance_cost_share_pct" || @.key == "seller_fee_per_mwh" || @.key == "seller_fee_currency" || @.key == "scheme" || @.key == "scheme_other" || @.key == "scheme_version" || @.key == "has_scheme_addition" || @.key == "scheme_addition" || @.key == "scheme_ends_on" || @.key == "call_letter_reference" || @.key == "call_letter_date" || @.key == "connection_agreement_date" || @.key == "acceptance_date" || @.key == "purchase_start" || @.key == "grid_level" || @.key == "feeds_consumer_at_connection_point") || @.value.type() != "string" || (@.value != "declared" && @.value != "derived" && @.value != "assumed"))'::jsonpath, '{}', true))))`
- `plantregimerow_grid_level_chk`: `CHECK ("grid_level" IN ('transmission', 'distribution'))`
- `plantregimerow_id_plant_uniq`: `UNIQUE ("id", "plant_id")`
- `plantregimerow_imbalance_share_chk`: `CHECK (("imbalance_cost_share_pct" IS NULL OR ("imbalance_cost_share_pct" >= 0 AND "imbalance_cost_share_pct" <= 100)))`
- `plantregimerow_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_plantregimerow_update()`
- `plantregimerow_licence_kind_chk`: `CHECK ("licence_kind" IN ('licensed', 'unlicensed'))`
- `plantregimerow_licence_mwe_chk`: `CHECK (("licence_power_mwe" IS NULL OR ("licence_power_mwe" > 0.0 AND "licence_power_mwe" < 'Infinity'::float8)))`
- `plantregimerow_licence_mwm_chk`: `CHECK (("licence_power_mwm" IS NULL OR ("licence_power_mwm" > 0.0 AND "licence_power_mwm" < 'Infinity'::float8)))`
- `plantregimerow_licensed_dates_chk`: `CHECK (("licence_kind" = 'unlicensed' OR ("acceptance_date" IS NULL AND "call_letter_date" IS NULL AND "call_letter_reference" IS NULL AND "connection_agreement_date" IS NULL AND "purchase_start" IS NULL)))`
- `plantregimerow_nonblank_text_chk`: `CHECK ((("aggregator_name" IS NULL OR NOT ("aggregator_name"::text ~  E'^\\s*$' AND "aggregator_name" IS NOT NULL)) AND ("aggregator_code" IS NULL OR NOT ("aggregator_code"::text ~  E'^\\s*$' AND "aggregator_code" IS NOT NULL)) AND ("seller_other" IS NULL OR NOT ("seller_other"::text ~  E'^\\s*$' AND "seller_other" IS NOT NULL)) AND ("scheme_other" IS NULL OR NOT ("scheme_other"::text ~  E'^\\s*$' AND "scheme_other" IS NOT NULL)) AND ("scheme_version" IS NULL OR NOT ("scheme_version"::text ~  E'^\\s*$' AND "scheme_version" IS NOT NULL)) AND ("scheme_addition" IS NULL OR NOT ("scheme_addition"::text ~  E'^\\s*$' AND "scheme_addition" IS NOT NULL)) AND ("call_letter_reference" IS NULL OR NOT ("call_letter_reference"::text ~  E'^\\s*$' AND "call_letter_reference" IS NOT NULL))))`
- `plantregimerow_regime_plant_fk`: `FOREIGN KEY (regime_id, plant_id) REFERENCES plants_plantregime (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `plantregimerow_scheme_addition_chk`: `CHECK ((("has_scheme_addition" AND "has_scheme_addition" IS NOT NULL) OR "scheme_addition" IS NULL))`
- `plantregimerow_scheme_chk`: `CHECK ("scheme" IN ('market', 'yekdem', 'yeka', 'unlicensed_purchase', 'other'))`
- `plantregimerow_scheme_details_chk`: `CHECK (((("scheme" IN ('yekdem', 'yeka', 'other') AND "scheme" IS NOT NULL) OR ("scheme_ends_on" IS NULL AND "scheme_version" IS NULL)) AND (("scheme" IN ('yekdem', 'yeka', 'unlicensed_purchase', 'other') AND "scheme" IS NOT NULL) OR "has_scheme_addition" IS NULL)))`
- `plantregimerow_scheme_licence_chk`: `CHECK (("scheme" IS NULL OR ("licence_kind" = 'licensed' AND "scheme" IN ('market', 'yekdem', 'yeka', 'other')) OR ("licence_kind" = 'unlicensed' AND "scheme" IN ('unlicensed_purchase', 'other'))))`
- `plantregimerow_scheme_other_chk`: `CHECK ((("scheme" = 'other' AND "scheme" IS NOT NULL) OR "scheme_other" IS NULL))`
- `plantregimerow_seller_chk`: `CHECK ("seller" IN ('self', 'incumbent_supplier', 'aggregator', 'none', 'other'))`
- `plantregimerow_seller_fee_chk`: `CHECK (("seller_fee_per_mwh" IS NULL OR ("seller_fee_per_mwh" >= 0 AND "seller_fee_per_mwh" < 100000000)))`
- `plantregimerow_seller_licence_chk`: `CHECK ((("licence_kind" = 'licensed' AND "seller" IN ('self', 'aggregator', 'other')) OR ("licence_kind" = 'unlicensed' AND "seller" IN ('incumbent_supplier', 'aggregator', 'none', 'other'))))`
- `plantregimerow_seller_other_chk`: `CHECK (("seller" = 'other' OR "seller_other" IS NULL))`
- `plantregimerow_unlicensed_power_chk`: `CHECK (("licence_kind" = 'licensed' OR ("licence_power_mwe" IS NULL AND "licence_power_mwm" IS NULL)))`
- column check (name generated by PostgreSQL): `CHECK ("entry" >= 0)`

#### `plants_plantsensorreading`

- `plantsensorreading_import_plant_fk`: `FOREIGN KEY (production_import_id, plant_id) REFERENCES plants_productionimport (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `plantsensorreading_interval_chk`: `CHECK ("interval_minutes" IN (15, 30, 60))`
- `plantsensorreading_light_plane_chk`: `CHECK ((("quantity" = 'light' AND NOT ("plane" = '')) OR ("quantity" = 'panel_temperature' AND "plane" = '')))`
- `plantsensorreading_mark_chk`: `CHECK ("mark" IN ('', 'impossible', 'frozen', 'night_offset', 'jump'))`
- `plantsensorreading_plane_chk`: `CHECK ("plane" IN ('', 'panel', 'horizontal', 'unknown'))`
- `plantsensorreading_plant_quantity_start_uniq`: `UNIQUE ("plant_id", "quantity", "starts_at")`
- `plantsensorreading_quantity_chk`: `CHECK ("quantity" IN ('light', 'panel_temperature'))`
- column check (name generated by PostgreSQL): `CHECK ("interval_minutes" >= 0)`

#### `plants_plantsubmission`

- `plantsubmission_base_configuration_plant_fk`: `FOREIGN KEY (base_configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `plantsubmission_measurement_basis_chk`: `CHECK ("measurement_basis" IN ('net_export', 'ac_generation'))`

#### `plants_productionimport`

- `productionimport_file_name_chk`: `CHECK (NOT ("file_name"::text ~  E'^\\s*$'))`
- `productionimport_file_sha256_chk`: `CHECK ("file_sha256"::text ~ '^[0-9a-f]{64}$')`
- `productionimport_id_plant_basis_uniq`: `UNIQUE ("id", "plant_id", "measurement_basis")`
- `productionimport_id_plant_uniq`: `UNIQUE ("id", "plant_id")`
- `productionimport_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_productionimport_update()`
- `productionimport_interval_minutes_chk`: `CHECK (("interval_minutes" IS NULL OR "interval_minutes" IN (15, 30, 60)))`
- `productionimport_measurement_basis_chk`: `CHECK ("measurement_basis" IN ('net_export', 'ac_generation'))`
- `productionimport_plant_key_uniq`: `UNIQUE ("plant_id", "import_key")`
- `productionimport_unit_chk`: `CHECK ("unit" IN ('MWh', 'kWh', 'kW', 'MW'))`
- column check (name generated by PostgreSQL): `CHECK ("interval_minutes" >= 0)`

#### `plants_productionimportjob`

- `productionimportjob_avail_idx`: `INDEX ("status", "available_at")`
- `productionimportjob_bytes_chk`: `CHECK ((NOT ("status" IN ('succeeded', 'stopped', 'refused', 'cancelled', 'expired')) OR "file_bytes" IS NULL))`
- `productionimportjob_conf_chk`: `CHECK (("configuration_id" IS NOT NULL OR NOT ("status" IN ('writing', 'succeeded'))))`
- `productionimportjob_config_plant_fk`: `FOREIGN KEY (configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `productionimportjob_done_chk`: `CHECK ((("finished_at" IS NOT NULL AND "status" IN ('succeeded', 'stopped', 'refused', 'cancelled', 'expired')) OR ("finished_at" IS NULL AND "status" IN ('uploaded', 'analysing', 'review', 'queued', 'writing'))))`
- `productionimportjob_fence_chk`: `CHECK ((("fenced_token" IS NULL AND "fenced_until" IS NULL) OR ("fenced_token" IS NOT NULL AND "fenced_until" IS NOT NULL)))`
- `productionimportjob_file_format_chk`: `CHECK ("file_format" IN ('csv', 'xlsx'))`
- `productionimportjob_file_unit_chk`: `CHECK ("file_unit" IN ('', 'MWh', 'kWh', 'kW', 'MW'))`
- `productionimportjob_import_plant_basis_fk`: `FOREIGN KEY (production_import_id, plant_id, measurement_basis) REFERENCES plants_productionimport (id, plant_id, measurement_basis) DEFERRABLE INITIALLY DEFERRED`
- `productionimportjob_intv_chk`: `CHECK (("interval_minutes" IS NULL OR "interval_minutes" IN (15, 30, 60)))`
- `productionimportjob_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('analysing', 'writing')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('analysing', 'writing')))))`
- `productionimportjob_measurement_basis_chk`: `CHECK ("measurement_basis" IN ('net_export', 'ac_generation'))`
- `productionimportjob_open_uniq`: `UNIQUE INDEX ("plant_id") WHERE "status" IN ('uploaded', 'analysing', 'review', 'queued', 'writing')`
- `productionimportjob_plant_idx`: `INDEX ("plant_id", "created_at" DESC)`
- `productionimportjob_plant_key_uniq`: `UNIQUE ("plant_id", "import_key")`
- `productionimportjob_rsnap_chk`: `CHECK ((("reviewed_at" IS NULL AND "reviewed_observation_id" IS NULL) OR ("reviewed_at" IS NOT NULL AND "reviewed_observation_id" IS NOT NULL)))`
- `productionimportjob_rver_chk`: `CHECK ("review_version" >= 1)`
- `productionimportjob_sha_chk`: `CHECK ("file_sha256"::text ~ '^[0-9a-f]{64}$')`
- `productionimportjob_size_chk`: `CHECK ("file_size" BETWEEN 1 AND 7340032)`
- `productionimportjob_status_chk`: `CHECK ("status" IN ('uploaded', 'analysing', 'review', 'queued', 'writing', 'succeeded', 'stopped', 'refused', 'cancelled', 'expired'))`
- `productionimportjob_stop_reason_chk`: `CHECK ("stop_reason" IN ('', 'basis_changed', 'code_run_changed', 'configuration_changed', 'capacity_changed', 'revisions_changed', 'file_refused', 'no_valid_rows', 'attempts_exhausted', 'cancelled', 'trashed', 'expired'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("capacity_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("code_run" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("failures" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("file_size" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("interval_minutes" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("review_version" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("reviewed_observation_id" >= 0)`

#### `plants_productionobservation`

- `productionobservation_configuration_plant_fk`: `FOREIGN KEY (configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `productionobservation_ends_at_chk`: `CHECK (("ends_at" = ("starts_at" + '0:15:00'::interval) OR "ends_at" = ("starts_at" + '0:30:00'::interval) OR "ends_at" = ("starts_at" + '1:00:00'::interval)))`
- `productionobservation_energy_mwh_chk`: `CHECK (("energy_mwh" >= 0 AND "energy_mwh" < 1000000000))`
- `productionobservation_import_plant_basis_fk`: `FOREIGN KEY (production_import_id, plant_id, measurement_basis) REFERENCES plants_productionimport (id, plant_id, measurement_basis) DEFERRABLE INITIALLY DEFERRED`
- `productionobservation_is_reverted_chk`: `CHECK ((NOT "is_reverted" OR "supersedes_id" IS NOT NULL))`
- `productionobservation_measurement_basis_chk`: `CHECK ("measurement_basis" IN ('net_export', 'ac_generation'))`
- `productionobservation_plant_interval_excl`: `EXCLUDE USING GIST ("plant_id" WITH =, "code_run" WITH =, "measurement_basis" WITH =, (TSTZRANGE("starts_at", "ends_at", '[)')) WITH &&) WHERE (("is_current" AND NOT "is_reverted"))`
- `productionobservation_plant_run_basis_interval_uniq`: `UNIQUE INDEX ("plant_id", "code_run", "measurement_basis", "starts_at", "ends_at") WHERE "is_current"`
- `productionobservation_quality_chk`: `CHECK ("quality" IN ('valid', 'outage', 'curtailed', 'invalid'))`
- `productionobservation_revision_guard`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_productionobservation_revision()`
- column check (name generated by PostgreSQL): `CHECK ("code_run" >= 0)`

#### `plants_publishedseries`

- `publishedseries_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_publishedseries_update()`
- `publishedseries_series_chk`: `CHECK ("series" IN ('solcast', 'open-blend-v2', 'open-blend-v3', 'open-blend-v4', 'open-blend-v5', 'open-blend-v5-shared', 'open-blend-v6'))`

#### `plants_withdrawalissueimpact`

- `withdrawalissueimpact_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_withdrawalissueimpact_update()`
- `withdrawalissueimpact_issue_chk`: `CHECK ("recorded_issue_id" > 0)`
- `withdrawalissueimpact_issue_origin_chk`: `CHECK ("issue_origin" IN ('live', 'retrospective', 'shadow'))`
- `withdrawalissueimpact_mail_status_chk`: `CHECK ("mail_status" IN ('sent', 'pending', 'none'))`
- `withdrawalissueimpact_usage_kind_chk`: `CHECK ("usage_kind" IN ('target_weather', 'history_weather', 'facts_source', 'multiple'))`
- `withdrawalissueimpact_withdrawal_issue_uniq`: `UNIQUE ("withdrawal_id", "recorded_issue_id")`

## incidents (`pyracast.incidents`)

```mermaid
erDiagram
    incidents_incidentrevision {
        bigint id PK
        integer revision
        jsonb snapshot
        integer actor_id FK "nullable; references auth_user.id"
        bigint incident_id FK "references incidents_plantincident.id"
        timestamp_with_time_zone created_at
    }
    incidents_openlossanswer {
        bigint id PK
        timestamp_with_time_zone answered_at
        date answered_on
        integer actor_id FK "nullable; references auth_user.id"
        bigint revision_id FK "references incidents_incidentrevision.id"
    }
    incidents_outagecandidate {
        bigint id PK
        varchar_24 kind
        varchar_12 status
        varchar_6 priority
        timestamp_with_time_zone starts_at
        timestamp_with_time_zone ends_at "nullable"
        timestamp_with_time_zone observed_through
        double_precision actual_mwh
        double_precision expected_mwh
        double_precision severity
        jsonb evidence
        timestamp_with_time_zone evidence_start
        timestamp_with_time_zone evidence_end
        timestamp_with_time_zone evaluated_at
        varchar_80 algorithm_version
        timestamp_with_time_zone tracked_from
        timestamp_with_time_zone tracked_through
        jsonb tracked_support
        integer revision
        varchar_12 review_status
        varchar_2000 decision_reason
        timestamp_with_time_zone reviewed_at "nullable"
        bigint incident_id FK "nullable; references incidents_plantincident.id"
        bigint plant_id FK "references plants_plant.id"
        integer reviewed_by_id FK "nullable; references auth_user.id"
        timestamp_with_time_zone retired_at "nullable"
    }
    incidents_outagecandidateevidence {
        bigint id PK
        integer revision
        timestamp_with_time_zone recorded_at
        jsonb support
        bigint candidate_id FK "references incidents_outagecandidate.id"
    }
    incidents_outagedetectionscan {
        bigint id PK
        timestamp_with_time_zone next_scan_at
        timestamp_with_time_zone claimed_until "nullable"
        date processed_through "nullable"
        timestamp_with_time_zone evaluated_at "nullable"
        timestamp_with_time_zone last_usable_at "nullable"
        varchar_30 data_status
        jsonb checkpoint
        bigint configuration_id FK "references plants_plantconfiguration.id"
        bigint plant_id FK, UK "references plants_plant.id"
        date scanned_from "nullable"
        date restart_owed_from "nullable"
        bigint restart_owed_configuration_id FK "nullable; references plants_plantconfiguration.id"
        bigint restart_owed_meter_id FK "nullable; references metering_epiasconnectionrevision.id"
        timestamp_with_time_zone reference_unresolved_at "nullable"
        bigint reference_unresolved_configuration_id FK "nullable; references plants_plantconfiguration.id"
        bigint reference_unresolved_meter_id FK "nullable; references metering_epiasconnectionrevision.id"
        jsonb reference_unresolved_models
        varchar_40 reference_unresolved_reason
        jsonb reference_work
        date satellite_attempt_day "nullable"
        smallint satellite_attempts
    }
    incidents_outagereferencedecision {
        bigint id PK
        varchar_30 source
        timestamp_with_time_zone decided_at
        jsonb evidence
        bigint configuration_id FK "references plants_plantconfiguration.id"
        bigint meter_identity_id FK "nullable; references metering_epiasconnectionrevision.id"
    }
    incidents_plantincident {
        bigint id PK
        varchar_20 kind
        varchar_200 title
        varchar_2000 notes
        timestamp_with_time_zone starts_at
        timestamp_with_time_zone ends_at "nullable"
        double_precision available_dc_mw "nullable"
        timestamp_with_time_zone cancelled_at "nullable"
        integer revision
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
        integer created_by_id FK "references auth_user.id"
        bigint declared_configuration_id FK "references plants_plantconfiguration.id"
        bigint plant_id FK "references plants_plant.id"
        integer updated_by_id FK "nullable; references auth_user.id"
        uuid idempotency_key "nullable"
        varchar_20 effect
        smallint_array stations_out
        date expected_return_on "nullable"
        boolean ended_from_production
        boolean planned
    }
    incidents_stopdecision {
        bigint id PK
        timestamp_with_time_zone starts_at
        timestamp_with_time_zone ends_at
        boolean still_standing
        varchar_16 verdict
        jsonb evidence
        varchar_20 engine_version
        timestamp_with_time_zone decided_at
        timestamp_with_time_zone withdrawn_at "nullable"
        bigint candidate_id FK, UK "nullable; references incidents_outagecandidate.id"
        bigint plant_id FK "references plants_plant.id"
    }
    auth_user |o--o{ incidents_incidentrevision : "actor_id"
    incidents_plantincident ||--o{ incidents_incidentrevision : "incident_id"
    auth_user |o--o{ incidents_openlossanswer : "actor_id"
    incidents_incidentrevision ||--o{ incidents_openlossanswer : "revision_id"
    incidents_plantincident |o--o{ incidents_outagecandidate : "incident_id"
    plants_plant ||--o{ incidents_outagecandidate : "plant_id"
    auth_user |o--o{ incidents_outagecandidate : "reviewed_by_id"
    incidents_outagecandidate ||--o{ incidents_outagecandidateevidence : "candidate_id"
    plants_plantconfiguration ||--o{ incidents_outagedetectionscan : "configuration_id"
    plants_plant ||--o| incidents_outagedetectionscan : "plant_id"
    plants_plantconfiguration |o--o{ incidents_outagedetectionscan : "restart_owed_configuration_id"
    metering_epiasconnectionrevision |o--o{ incidents_outagedetectionscan : "restart_owed_meter_id"
    plants_plantconfiguration |o--o{ incidents_outagedetectionscan : "reference_unresolved_configuration_id"
    metering_epiasconnectionrevision |o--o{ incidents_outagedetectionscan : "reference_unresolved_meter_id"
    plants_plantconfiguration ||--o{ incidents_outagereferencedecision : "configuration_id"
    metering_epiasconnectionrevision |o--o{ incidents_outagereferencedecision : "meter_identity_id"
    auth_user ||--o{ incidents_plantincident : "created_by_id"
    plants_plantconfiguration ||--o{ incidents_plantincident : "declared_configuration_id"
    plants_plant ||--o{ incidents_plantincident : "plant_id"
    auth_user |o--o{ incidents_plantincident : "updated_by_id"
    incidents_outagecandidate |o--o| incidents_stopdecision : "candidate_id"
    plants_plant ||--o{ incidents_stopdecision : "plant_id"
```

### Constraints and indexes

#### `incidents_incidentrevision`

- `incidentrevision_incident_revision_uniq`: `UNIQUE ("incident_id", "revision")`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `incidents_openlossanswer`

- `openlossanswer_revision_answered_on_uniq`: `UNIQUE ("revision_id", "answered_on")`

#### `incidents_outagecandidate`

- `outagecandidate_decision_chk`: `CHECK ((("decision_reason" = '' AND "incident_id" IS NULL AND "review_status" = 'pending' AND "reviewed_at" IS NULL AND "reviewed_by_id" IS NULL) OR ("reviewed_at" IS NOT NULL AND "reviewed_by_id" IS NOT NULL AND (("incident_id" IS NULL AND "review_status" = 'rejected') OR ("decision_reason" = '' AND "incident_id" IS NOT NULL AND "review_status" IN ('confirmed', 'linked'))))))`
- `outagecandidate_ends_at_chk`: `CHECK ((("ends_at" >= ("observed_through") AND "ends_at" IS NOT NULL AND "status" = 'recovered') OR ("ends_at" IS NULL AND "status" IN ('ongoing', 'stale'))))`
- `outagecandidate_energy_chk`: `CHECK (("actual_mwh" >= 0.0 AND "actual_mwh" < 'Infinity'::float8 AND "expected_mwh" > 0.0 AND "expected_mwh" < 'Infinity'::float8 AND "severity" >= 0.0 AND "severity" <= 1.0))`
- `outagecandidate_evidence_interval_chk`: `CHECK (("evidence_end" <= ("evaluated_at") AND "evidence_start" < ("evidence_end") AND "observed_through" <= ("tracked_through") AND "starts_at" < ("observed_through") AND "tracked_from" <= ("starts_at")))`
- `outagecandidate_identity_idx`: `INDEX ("plant_id", "kind", "tracked_from")`
- `outagecandidate_incident_plant_fk`: `FOREIGN KEY (incident_id, plant_id) REFERENCES incidents_plantincident (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `outagecandidate_kind_chk`: `CHECK ("kind" IN ('short_stop', 'persistent_derating', 'full_stop'))`
- `outagecandidate_priority_chk`: `CHECK ("priority" IN ('yellow', 'red'))`
- `outagecandidate_retired_chk`: `CHECK (("retired_at" IS NULL OR "review_status" = 'pending'))`
- `outagecandidate_review_status_chk`: `CHECK ("review_status" IN ('pending', 'confirmed', 'linked', 'rejected'))`
- `outagecandidate_status_chk`: `CHECK ("status" IN ('ongoing', 'recovered', 'stale'))`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `incidents_outagecandidateevidence`

- `outagecandidateevidence_candidate_revision_uniq`: `UNIQUE ("candidate_id", "revision")`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `incidents_outagedetectionscan`

- `outagedetectionscan_configuration_plant_fk`: `FOREIGN KEY (configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `outagedetectionscan_data_status_chk`: `CHECK ("data_status" IN ('pending', 'available', 'reference_unverified', 'missing_reference', 'missing_production', 'recorded_outage', 'missing_weather', 'insufficient_support', 'unsupported_configuration'))`
- `outagedetectionscan_reference_unresolved_chk`: `CHECK ((("reference_unresolved_at" IS NULL AND "reference_unresolved_configuration_id" IS NULL AND "reference_unresolved_meter_id" IS NULL AND "reference_unresolved_models" = '{}'::jsonb AND "reference_unresolved_reason" = '') OR (NOT ("reference_unresolved_reason" = '') AND "reference_unresolved_at" IS NOT NULL AND "reference_unresolved_configuration_id" IS NOT NULL AND NOT ("reference_unresolved_models" = '{}'::jsonb))))`
- `outagedetectionscan_reference_unresolved_reason_chk`: `CHECK ("reference_unresolved_reason" IN ('', 'fit_not_established', 'paired_inconsistent_weeks', 'single_source_accuracy_refused', 'satellite_area_unsupported', 'paired_reference_unavailable', 'satellite_access_unavailable'))`
- `outagedetectionscan_restart_owed_chk`: `CHECK ((("restart_owed_configuration_id" IS NULL AND "restart_owed_from" IS NULL AND "restart_owed_meter_id" IS NULL) OR ("restart_owed_configuration_id" IS NOT NULL AND "restart_owed_from" IS NOT NULL)))`
- `outagedetectionscan_satellite_attempts_chk`: `CHECK ((("satellite_attempt_day" IS NULL AND "satellite_attempts" = 0) OR ("satellite_attempt_day" IS NOT NULL AND "satellite_attempts" >= 1)))`
- column check (name generated by PostgreSQL): `CHECK ("satellite_attempts" >= 0)`

#### `incidents_outagereferencedecision`

- `outagereferencedecision_source_chk`: `CHECK ("source" IN ('solcast_estimated_actuals', 'dwd_mtg_open_meteo'))`

#### `incidents_plantincident`

- `plantincident_declared_configuration_plant_fk`: `FOREIGN KEY (declared_configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `plantincident_effect_chk`: `CHECK ("effect" IN ('plant_stopped', 'stations_out', 'reduced_capacity', 'unknown'))`
- `plantincident_effect_shape_chk`: `CHECK ((("effect" = 'stations_out' AND NOT ("stations_out" = '{}'::smallint[]) AND "available_dc_mw" IS NULL) OR ("stations_out" = '{}'::smallint[] AND "available_dc_mw" > 0.0 AND "available_dc_mw" IS NOT NULL AND "available_dc_mw" < 'Infinity'::float8 AND "effect" = 'reduced_capacity') OR ("stations_out" = '{}'::smallint[] AND "available_dc_mw" IS NULL AND "effect" IN ('plant_stopped', 'unknown'))))`
- `plantincident_ended_from_production_chk`: `CHECK ((NOT "ended_from_production" OR ("effect" = 'plant_stopped' AND "ends_at" IS NOT NULL)))`
- `plantincident_ends_at_chk`: `CHECK (("ends_at" IS NULL OR "ends_at" > ("starts_at")))`
- `plantincident_expected_return_chk`: `CHECK (("expected_return_on" IS NULL OR ("cancelled_at" IS NULL AND "effect" IN ('stations_out', 'reduced_capacity') AND "ends_at" IS NULL)))`
- `plantincident_id_plant_uniq`: `UNIQUE ("id", "plant_id")`
- `plantincident_idempotency_key_uniq`: `UNIQUE ("plant_id", "created_by_id", "idempotency_key")`
- `plantincident_kind_chk`: `CHECK ("kind" IN ('inverter', 'panels', 'maintenance', 'grid', 'price', 'other', 'multiple'))`
- `plantincident_planned_chk`: `CHECK ((NOT "planned" OR ("effect" = 'plant_stopped' AND "ends_at" IS NOT NULL)))`
- `plantincident_plant_interval_excl`: `EXCLUDE USING GIST ("plant_id" WITH =, "planned" WITH =, (TSTZRANGE("starts_at", "ends_at", '[)')) WITH &&) WHERE (("cancelled_at" IS NULL AND "effect" IN ('plant_stopped', 'unknown')))`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `incidents_stopdecision`

- `stopdecision_candidate_chk`: `CHECK ((("candidate_id" IS NOT NULL AND "verdict" = 'asked') OR (NOT ("verdict" = 'asked') AND "candidate_id" IS NULL)))`
- `stopdecision_interval_chk`: `CHECK ("starts_at" < ("ends_at"))`
- `stopdecision_plant_idx`: `INDEX ("plant_id", "ends_at")`
- `stopdecision_verdict_chk`: `CHECK ("verdict" IN ('asked', 'recorded', 'answered', 'open_question', 'price', 'shared_meter', 'older', 'light_missing', 'light_disputed', 'clock_doubted'))`

## notifications (`pyracast.notifications`)

```mermaid
erDiagram
    notifications_deliveryrecipient {
        bigint id PK
        text address
        text key
        boolean revoked
        bigint delivery_id FK "references notifications_notificationdelivery.id"
        varchar_3 role
    }
    notifications_notificationdelivery {
        bigint id PK
        timestamp_with_time_zone scheduled_for
        varchar_20 status
        timestamp_with_time_zone available_at
        integer attempts
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        varchar_2 language
        timestamp_with_time_zone preparation_deadline
        jsonb prepared_message "nullable"
        timestamp_with_time_zone transmit_started_at "nullable"
        timestamp_with_time_zone sent_at "nullable"
        varchar_40 last_error
        uuid message_token UK
        bigint snapshot_id FK "nullable; references forecasts_forecastsnapshot.id"
        bigint schedule_id FK "references notifications_reminderschedule.id"
        boolean forecast_complete "nullable"
        varchar_14 forecast_kind
        timestamp_with_time_zone prepared_at "nullable"
        bigint method_issue_id FK "nullable; references plants_methodissue.id"
        integer region_revision
        bigint today_issue_id FK "nullable; references plants_methodissue.id"
        bigint method_issue_version_id FK "nullable; references plants_methodissueversion.id"
        bigint today_issue_version_id FK "nullable; references plants_methodissueversion.id"
        jsonb today_overlay_revision_ids "nullable"
        jsonb tomorrow_overlay_revision_ids "nullable"
        smallint today_served_minutes "nullable"
        smallint tomorrow_served_minutes "nullable"
        varchar_16 today_update_status
        varchar_16 tomorrow_update_status
        timestamp_with_time_zone forecast_update_waited_at "nullable"
        timestamp_with_time_zone cutoff_at "nullable"
        varchar_8 gate
        bigint predecessor_id FK "nullable; references notifications_notificationdelivery.id"
        timestamp_with_time_zone source_changed_at "nullable"
        date target_date "nullable"
        varchar_32 update_decision_reason
        smallint interrupted_attempts
    }
    notifications_notificationsettings {
        smallint id PK
        smallint max_recipients
    }
    notifications_outboundmail {
        bigint id PK
        varchar_48 kind
        varchar_320 recipient
        varchar_2 language
        boolean owner_language
        jsonb context
        text sealed_code
        varchar_9 status
        timestamp_with_time_zone created_at
        timestamp_with_time_zone available_at
        timestamp_with_time_zone expires_at
        timestamp_with_time_zone published_at "nullable"
        smallint attempts
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        timestamp_with_time_zone transmit_started_at "nullable"
        timestamp_with_time_zone finished_at "nullable"
        varchar_30 last_error
        bigint invitation_id FK "nullable; references accounts_workspaceinvitation.id"
        bigint audit_event_id FK "nullable; references regions_auditevent.id"
        bigint plant_id FK "nullable; references plants_plant.id"
        integer recipient_user_id FK "nullable; references auth_user.id"
        bigint tenant_id "nullable"
    }
    notifications_remindermemberrole {
        bigint id PK
        varchar_3 role
        bigint membership_id FK "references accounts_membership.id"
        bigint schedule_id FK "references notifications_reminderschedule.id"
    }
    notifications_reminderrecipient {
        bigint id PK
        text address
        text key
        bigint schedule_id FK "references notifications_reminderschedule.id"
        varchar_3 role
        bigint_array role_members
        boolean address_only_bcc
    }
    notifications_reminderrecipienttie {
        bigint id PK
        bigint membership_id
        bigint recipient_id FK "references notifications_reminderrecipient.id"
    }
    notifications_reminderschedule {
        bigint id PK
        boolean enabled
        boolean include_workspace_members
        timestamp_with_time_zone effective_from
        varchar_2 language
        integer configured_by_id FK "nullable; references auth_user.id"
        bigint region_id FK "references regions_region.id"
        integer revision
        boolean hide_recipients
        time send_time
        varchar_4 updates
    }
    notifications_notificationdelivery ||--o{ notifications_deliveryrecipient : "delivery_id"
    forecasts_forecastsnapshot |o--o{ notifications_notificationdelivery : "snapshot_id"
    notifications_reminderschedule ||--o{ notifications_notificationdelivery : "schedule_id"
    plants_methodissue |o--o{ notifications_notificationdelivery : "method_issue_id"
    plants_methodissue |o--o{ notifications_notificationdelivery : "today_issue_id"
    plants_methodissueversion |o--o{ notifications_notificationdelivery : "method_issue_version_id"
    plants_methodissueversion |o--o{ notifications_notificationdelivery : "today_issue_version_id"
    notifications_notificationdelivery |o--o{ notifications_notificationdelivery : "predecessor_id"
    accounts_workspaceinvitation |o--o{ notifications_outboundmail : "invitation_id"
    regions_auditevent |o--o{ notifications_outboundmail : "audit_event_id"
    plants_plant |o--o{ notifications_outboundmail : "plant_id"
    auth_user |o--o{ notifications_outboundmail : "recipient_user_id"
    accounts_membership ||--o{ notifications_remindermemberrole : "membership_id"
    notifications_reminderschedule ||--o{ notifications_remindermemberrole : "schedule_id"
    notifications_reminderschedule ||--o{ notifications_reminderrecipient : "schedule_id"
    notifications_reminderrecipient ||--o{ notifications_reminderrecipienttie : "recipient_id"
    auth_user |o--o{ notifications_reminderschedule : "configured_by_id"
    regions_region ||--o{ notifications_reminderschedule : "region_id"
```

### Constraints and indexes

#### `notifications_deliveryrecipient`

- `deliveryrecipient_delivery_key_uniq`: `UNIQUE ("delivery_id", "key")`
- `deliveryrecipient_role_chk`: `CHECK ("role" IN ('to', 'cc', 'bcc'))`

#### `notifications_notificationdelivery`

- `notificationdelivery_due_idx`: `INDEX ("available_at", "id") WHERE "status" IN ('pending', 'retry', 'sending')`
- `notificationdelivery_figure_identity_guard`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_notificationdelivery_figure_identity()`
- `notificationdelivery_forecast_kind_chk`: `CHECK ("forecast_kind" IN ('', 'current', 'saved_complete', 'saved_partial', 'unavailable'))`
- `notificationdelivery_gate_chk`: `CHECK ("gate" IN ('', 'sale', 'plan', 'day'))`
- `notificationdelivery_language_chk`: `CHECK ("language" IN ('en', 'tr'))`
- `notificationdelivery_last_error_chk`: `CHECK ("last_error" IN ('', 'missed_schedule', 'delivery_deadline_exceeded', 'cancelled_by_settings_change', 'schedule_or_authority_changed', 'no_recipients', 'invalid_recipient', 'recipient_limit_exceeded', 'definition_trashed', 'interrupted_send', 'interrupted_connection', 'mail_not_sent', 'mail_configuration_invalid', 'mail_credentials_rejected', 'mail_authorization_revoked', 'mail_rate_limited', 'mail_rejected', 'mail_sender_forbidden', 'mail_preparation_failed', 'mail_outcome_uncertain', 'restored', 'provisional_forecast'))`
- `notificationdelivery_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('sending', 'uncertain')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('sending')))))`
- `notificationdelivery_method_issue_version_chk`: `CHECK (("method_issue_version_id" IS NULL OR "method_issue_id" IS NOT NULL))`
- `notificationdelivery_no_shadow_issue_guard`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_shadow_delivery_issue()`
- `notificationdelivery_one_forecast_source_chk`: `CHECK (("snapshot_id" IS NULL OR "method_issue_id" IS NULL))`
- `notificationdelivery_prepared_at_chk`: `CHECK ((("forecast_complete" IS NULL AND "forecast_kind" = '' AND "prepared_at" IS NULL) OR (NOT ("forecast_kind" = '') AND "prepared_at" IS NOT NULL)))`
- `notificationdelivery_prepared_format_chk`: `CHECK (("prepared_message" -> 'format') IN ('"xlsx"'::jsonb, '"plain"'::jsonb))`
- `notificationdelivery_prepared_message_chk`: `CHECK ((NOT ("status" = 'sending') OR "transmit_started_at" IS NULL OR "prepared_message" IS NOT NULL))`
- `notificationdelivery_schedule_scheduled_for_uniq`: `UNIQUE INDEX ("schedule_id", "scheduled_for") WHERE "gate" = ''`
- `notificationdelivery_status_chk`: `CHECK ("status" IN ('pending', 'retry', 'sending', 'sent', 'failed', 'uncertain', 'skipped', 'cancelled'))`
- `notificationdelivery_today_issue_version_chk`: `CHECK (("today_issue_version_id" IS NULL OR "today_issue_id" IS NOT NULL))`
- `notificationdelivery_today_overlay_revs_chk`: `CHECK (("today_overlay_revision_ids" IS NULL OR ("today_issue_id" IS NOT NULL AND jsonb_typeof("today_overlay_revision_ids") = 'array')))`
- `notificationdelivery_today_served_minutes_chk`: `CHECK (("today_served_minutes" IS NULL OR ("today_issue_id" IS NOT NULL AND "today_served_minutes" IN (15, 60))))`
- `notificationdelivery_today_update_status_chk`: `CHECK ("today_update_status" IN ('', 'updating', 'failed'))`
- `notificationdelivery_tomorrow_overlay_revs_chk`: `CHECK (("tomorrow_overlay_revision_ids" IS NULL OR ("method_issue_id" IS NOT NULL AND jsonb_typeof("tomorrow_overlay_revision_ids") = 'array')))`
- `notificationdelivery_tomorrow_served_minutes_chk`: `CHECK (("tomorrow_served_minutes" IS NULL OR ("method_issue_id" IS NOT NULL AND "tomorrow_served_minutes" IN (15, 60))))`
- `notificationdelivery_tomorrow_update_status_chk`: `CHECK ("tomorrow_update_status" IN ('', 'updating', 'failed'))`
- `notificationdelivery_update_decision_reason_chk`: `CHECK ("update_decision_reason" IN ('', 'deferred_for_handoff', 'covered_by_regular_slot', 'no_longer_material', 'after_last_safe_dispatch', 'cutoff_passed', 'ambiguous_predecessor', 'uncomparable_predecessor', 'restored'))`
- `notificationdelivery_update_gate_shape_chk`: `CHECK ((("cutoff_at" IS NULL AND "gate" = '' AND "predecessor_id" IS NULL AND "source_changed_at" IS NULL AND "target_date" IS NULL AND "update_decision_reason" = '') OR (NOT ("gate" = '') AND "cutoff_at" IS NOT NULL AND "predecessor_id" IS NOT NULL AND "preparation_deadline" <= ("cutoff_at") AND "scheduled_for" <= ("cutoff_at") AND "snapshot_id" IS NULL AND "source_changed_at" IS NOT NULL AND "target_date" IS NOT NULL)))`
- `notificationdelivery_update_gate_uniq`: `UNIQUE INDEX ("schedule_id", "region_revision", "target_date", "gate") WHERE (NOT ("gate" = '') AND "status" IN ('pending', 'retry', 'sending'))`
- `notificationdelivery_update_mail_guard`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_notificationdelivery_update_mail()`
- `notificationdelivery_update_status_requires_issue_chk`: `CHECK ((("today_update_status" = '' OR "today_issue_id" IS NOT NULL) AND ("tomorrow_update_status" = '' OR "method_issue_id" IS NOT NULL)))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("interrupted_attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("region_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("today_served_minutes" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("tomorrow_served_minutes" >= 0)`

#### `notifications_notificationsettings`

- `notificationsettings_id_chk`: `CHECK ("id" = 1)`
- `notificationsettings_max_recipients_chk`: `CHECK (("max_recipients" >= 1 AND "max_recipients" <= 100))`
- column check (name generated by PostgreSQL): `CHECK ("id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("max_recipients" >= 0)`

#### `notifications_outboundmail`

- `outboundmail_context_chk`: `CHECK ((jsonb_typeof("context") = 'object' AND NOT (jsonb_path_exists("context", 'strict $.keyvalue() ? (@.value.type() != "string" || !(@.key like_regex "^(from_email|to_email|deleted_email|provider|timestamp|ip|user_agent|subject_id|told)$"))'::jsonpath, '{}', true))))`
- `outboundmail_due_idx`: `INDEX ("available_at", "id") WHERE "status" IN ('pending', 'retry', 'sending')`
- `outboundmail_invitation_chk`: `CHECK ((("invitation_id" IS NOT NULL AND "kind" = 'workspace_invitation') OR (NOT ("kind" = 'workspace_invitation') AND "invitation_id" IS NULL)))`
- `outboundmail_kind_chk`: `CHECK ("kind" IN ('workspace_invitation', 'account/email/email_confirmation_signup', 'account/email/email_confirmation', 'account/email/password_reset_code', 'account/email/login_code', 'account/email/password_changed', 'account/email/password_set', 'account/email/password_reset', 'account/email/email_changed', 'account/email/email_confirm', 'account/email/email_deleted', 'mfa/email/totp_activated', 'mfa/email/totp_deactivated', 'mfa/email/webauthn_added', 'mfa/email/webauthn_removed', 'account/email/second_factor_reset', 'mfa/email/recovery_codes_generated', 'socialaccount/email/account_connected', 'socialaccount/email/account_disconnected', 'account/email/unknown_account', 'account/email/account_already_exists', 'account/email/login_locked', 'plant_approved', 'plant_rejected', 'plant_suspended', 'workspace_admin_assigned', 'workspace_admin_released', 'plant_purge_warning', 'zero_price_hours', 'waiting_tasks'))`
- `outboundmail_language_chk`: `CHECK ("language" IN ('en', 'tr'))`
- `outboundmail_last_error_chk`: `CHECK ("last_error" IN ('', 'expired', 'budget_exhausted', 'invitation_unavailable', 'no_account', 'subject_unavailable', 'recipient_unavailable', 'interrupted_send', 'interrupted_connection', 'mail_not_sent', 'mail_configuration_invalid', 'mail_credentials_rejected', 'mail_authorization_revoked', 'mail_rate_limited', 'mail_rejected', 'mail_sender_forbidden', 'mail_preparation_failed', 'mail_outcome_uncertain', 'restored'))`
- `outboundmail_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('sending', 'uncertain')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('sending')))))`
- `outboundmail_plant_notice_chk`: `CHECK (((NOT ("kind" IN ('plant_approved', 'plant_rejected', 'plant_suspended', 'plant_purge_warning')) AND "audit_event_id" IS NULL AND "plant_id" IS NULL AND "recipient_user_id" IS NULL AND "tenant_id" IS NULL AND NOT ("recipient" = '')) OR ("kind" IN ('plant_approved', 'plant_rejected', 'plant_suspended', 'plant_purge_warning') AND "context" = '{}'::jsonb AND (("audit_event_id" IS NOT NULL AND "recipient_user_id" IS NOT NULL AND "tenant_id" IS NOT NULL AND NOT ("recipient" = '')) OR ("audit_event_id" IS NULL AND "plant_id" IS NULL AND "recipient_user_id" IS NULL AND "tenant_id" IS NULL AND "finished_at" IS NOT NULL AND "recipient" = '' AND NOT ("status" IN ('pending', 'retry', 'sending')))))))`
- `outboundmail_sealed_code_chk`: `CHECK (("sealed_code" = '' OR ("kind" IN ('account/email/email_confirmation_signup', 'account/email/email_confirmation', 'account/email/password_reset_code', 'account/email/login_code') AND "status" IN ('pending', 'retry', 'sending'))))`
- `outboundmail_status_chk`: `CHECK ("status" IN ('pending', 'retry', 'sending', 'sent', 'failed', 'uncertain', 'skipped'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("tenant_id" >= 0)`

#### `notifications_remindermemberrole`

- `remindermemberrole_role_chk`: `CHECK ("role" IN ('to', 'cc', 'bcc'))`
- `remindermemberrole_schedule_membership_uniq`: `UNIQUE ("schedule_id", "membership_id")`
- `remindermemberrole_workspace_guard`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_remindermemberrole_workspace()`

#### `notifications_reminderrecipient`

- `reminderrecipient_address_only_bcc_chk`: `CHECK ((NOT "address_only_bcc" OR "role" = 'bcc'))`
- `reminderrecipient_role_chk`: `CHECK ("role" IN ('', 'to', 'cc', 'bcc'))`
- `reminderrecipient_role_members_chk`: `CHECK ((cardinality("role_members") = 0 OR (array_ndims("role_members") = 1 AND (1 <= ALL("role_members")) IS TRUE AND "role" IN ('to', 'cc'))))`
- `reminderrecipient_schedule_key_uniq`: `UNIQUE ("schedule_id", "key")`

#### `notifications_reminderrecipienttie`

- `reminderrecipienttie_recipient_membership_uniq`: `UNIQUE ("recipient_id", "membership_id")`
- column check (name generated by PostgreSQL): `CHECK ("membership_id" >= 0)`

#### `notifications_reminderschedule`

- `reminderschedule_language_chk`: `CHECK ("language" IN ('en', 'tr'))`
- `reminderschedule_region_uniq`: `UNIQUE ("region_id")`
- `reminderschedule_send_time_chk`: `CHECK ("send_time" IN ('09:00:00'::time, '09:30:00'::time, '10:00:00'::time, '10:30:00'::time, '11:00:00'::time, '11:30:00'::time, '12:00:00'::time, '12:30:00'::time, '13:00:00'::time, '13:30:00'::time, '14:00:00'::time, '14:30:00'::time, '15:00:00'::time, '15:30:00'::time, '16:00:00'::time, '16:30:00'::time, '17:00:00'::time, '17:30:00'::time, '18:00:00'::time, '18:30:00'::time, '19:00:00'::time, '19:30:00'::time, '20:00:00'::time))`
- `reminderschedule_updates_chk`: `CHECK ("updates" IN ('none', 'plan', 'day'))`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

## outreach (`pyracast.outreach`)

```mermaid
erDiagram
    outreach_comparison {
        bigint id PK
        varchar_200 plant_name
        date first_month
        date last_month
        boolean public
        jsonb statement
        bytea table
        varchar_80 table_name
        timestamp_with_time_zone created_at
        bigint plant_id FK "nullable; references plants_plant.id"
    }
    outreach_contact {
        bigint id PK
        varchar_120 firm_name
        varchar_120 name
        varchar_254 address
        varchar_15 reason
        varchar_200 request
        timestamp_with_time_zone iys_checked_at "nullable"
        timestamp_with_time_zone created_at
        integer created_by_id FK "references auth_user.id"
        bigint tenant_id FK "nullable; references accounts_tenant.id"
        varchar_120 source
    }
    outreach_invoice {
        bigint id PK
        varchar_30 number
        date issued_on
        date due_on
        varchar_60 order_number
        text note
        date promised_on "nullable"
        date paid_on "nullable"
        date cancelled_on "nullable"
        bigint offer_id FK "references outreach_offer.id"
    }
    outreach_mailrefusal {
        bigint id PK
        varchar_64 address_digest UK
        varchar_4 source
        timestamp_with_time_zone refused_at
        integer recorded_by_id FK "nullable; references auth_user.id"
        bigint mail_id FK "references outreach_outreachmail.id"
    }
    outreach_offer {
        bigint id PK
        smallint year
        integer counter
        text typed_firm_key
        varchar_200 plant_name
        text plant_key
        varchar_200 legal_name
        numeric_9_2 net_price
        numeric_4_2 vat_rate
        numeric_10_2 total_price
        date starts_on
        date ends_on
        date valid_until
        varchar_10 terms_version
        date issued_on "nullable"
        varchar_80 seller_name
        varchar_30 seller_phone
        varchar_30 seller_registration
        varchar_254 seller_mailbox
        varchar_11 state
        varchar_120 accepted_by
        varchar_120 accepted_role
        date accepted_on "nullable"
        varchar_500 acceptance
        bigint mail_id FK, UK "references outreach_outreachmail.id"
        bigint plant_id FK "nullable; references plants_plant.id"
        bigint reminder_id FK, UK "nullable; references outreach_outreachmail.id"
        date confirmed_on "nullable"
        date extended_until "nullable"
        bigint replaces_id FK "nullable; references outreach_offer.id"
    }
    outreach_offercounter {
        smallint year PK
        integer last
    }
    outreach_outreachfile {
        bigint id PK
        varchar_120 name
        bytea content
        bigint mail_id FK "references outreach_outreachmail.id"
    }
    outreach_outreachmail {
        bigint id PK
        varchar_10 kind
        uuid submission
        boolean of_workspace
        varchar_200 firm_name
        varchar_301 recipient_name
        varchar_254 address
        varchar_120 subject
        text message
        varchar_80 sender_name
        text text
        text html
        varchar_9 status
        varchar_18 held_back
        integer revision
        timestamp_with_time_zone planned_at "nullable"
        timestamp_with_time_zone published_at "nullable"
        smallint attempts
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        timestamp_with_time_zone transmit_started_at "nullable"
        timestamp_with_time_zone finished_at "nullable"
        varchar_64 refusal_token_hash UK "nullable"
        varchar_13 outcome
        text note
        timestamp_with_time_zone created_at
        integer author_id FK "references auth_user.id"
        bigint contact_id FK "nullable; references outreach_contact.id"
        bigint copy_of_id FK "nullable; references outreach_outreachmail.id"
        integer member_id FK "nullable; references auth_user.id"
        bigint tenant_id FK "nullable; references accounts_tenant.id"
        varchar_300 closing
        bigint comparison_id FK "nullable; references outreach_comparison.id"
        varchar_320 message_id
        varchar_64 opened_digest
    }
    outreach_senderdetails {
        smallint id PK
        varchar_80 name
        varchar_30 phone
        varchar_200 address
        varchar_30 registration_number
        date iys_registered_on "nullable"
        timestamp_with_time_zone mailbox_refused_at "nullable"
        timestamp_with_time_zone daily_limit_at "nullable"
        timestamp_with_time_zone updated_at
        integer updated_by_id FK "references auth_user.id"
    }
    plants_plant |o--o{ outreach_comparison : "plant_id"
    auth_user ||--o{ outreach_contact : "created_by_id"
    accounts_tenant |o--o{ outreach_contact : "tenant_id"
    outreach_offer ||--o{ outreach_invoice : "offer_id"
    auth_user |o--o{ outreach_mailrefusal : "recorded_by_id"
    outreach_outreachmail ||--o{ outreach_mailrefusal : "mail_id"
    outreach_outreachmail ||--o| outreach_offer : "mail_id"
    plants_plant |o--o{ outreach_offer : "plant_id"
    outreach_outreachmail |o--o| outreach_offer : "reminder_id"
    outreach_offer |o--o{ outreach_offer : "replaces_id"
    outreach_outreachmail ||--o{ outreach_outreachfile : "mail_id"
    auth_user ||--o{ outreach_outreachmail : "author_id"
    outreach_contact |o--o{ outreach_outreachmail : "contact_id"
    outreach_outreachmail |o--o{ outreach_outreachmail : "copy_of_id"
    auth_user |o--o{ outreach_outreachmail : "member_id"
    accounts_tenant |o--o{ outreach_outreachmail : "tenant_id"
    outreach_comparison |o--o{ outreach_outreachmail : "comparison_id"
    auth_user ||--o{ outreach_senderdetails : "updated_by_id"
```

### Constraints and indexes

#### `outreach_comparison`

- `comparison_period_chk`: `CHECK ("first_month" <= ("last_month"))`

#### `outreach_contact`

- `contact_firm_chk`: `CHECK ((("firm_name" = '' AND "tenant_id" IS NOT NULL) OR ("tenant_id" IS NULL AND NOT ("firm_name" = ''))))`
- `contact_firm_name_address_uniq`: `UNIQUE INDEX ("firm_name", "address") WHERE "tenant_id" IS NULL`
- `contact_reason_chk`: `CHECK ("reason" IN ('asked', 'general_address'))`
- `contact_request_chk`: `CHECK ((NOT ("reason" = 'asked') OR NOT ("request" = '')))`
- `contact_tenant_address_uniq`: `UNIQUE INDEX ("tenant_id", "address") WHERE "tenant_id" IS NOT NULL`

#### `outreach_invoice`

- `invoice_one_valid_uniq`: `UNIQUE INDEX ("offer_id") WHERE "cancelled_on" IS NULL`
- `invoice_typed_chk`: `CHECK ((NOT ("number" = '') AND "due_on" >= ("issued_on")))`

#### `outreach_mailrefusal`

- `mailrefusal_source_chk`: `CHECK ("source" IN ('link', 'told'))`

#### `outreach_offer`

- `offer_accepted_chk`: `CHECK ((("accepted_on" IS NOT NULL AND "state" = 'accepted' AND "accepted_on" >= ("issued_on") AND "accepted_on" <= ("ends_on") AND NOT ("accepted_by" = '') AND NOT ("accepted_role" = '') AND NOT ("acceptance" = '')) OR (NOT ("state" = 'accepted') AND "acceptance" = '' AND "accepted_on" IS NULL)))`
- `offer_confirmed_chk`: `CHECK (("confirmed_on" IS NULL OR ("confirmed_on" >= ("accepted_on") AND "state" = 'accepted')))`
- `offer_dates_chk`: `CHECK (("ends_on" > ("starts_on") AND "valid_until" <= ("ends_on")))`
- `offer_extended_chk`: `CHECK (("extended_until" IS NULL OR ("extended_until" > ("valid_until") AND "extended_until" <= ("ends_on"))))`
- `offer_firm_chk`: `CHECK (("typed_firm_key" = '' OR "plant_id" IS NULL))`
- `offer_issued_chk`: `CHECK ((("issued_on" IS NULL AND "state" = 'draft') OR (NOT ("state" = 'draft') AND "issued_on" IS NOT NULL AND "issued_on" <= ("valid_until") AND NOT ("seller_name" = '') AND NOT ("seller_mailbox" = ''))))`
- `offer_number_uniq`: `UNIQUE ("year", "counter")`
- `offer_plant_excl`: `EXCLUDE USING GIST ("plant_id" WITH =, (DATERANGE("starts_on", "ends_on", '[]')) WITH &&, (DATERANGE("issued_on", CASE WHEN "state" = 'accepted' THEN NULL ELSE COALESCE("extended_until", "valid_until") END, '[]')) WITH &&) WHERE (("state" IN ('open', 'talking', 'accepted') AND "plant_id" IS NOT NULL))`
- `offer_price_chk`: `CHECK (("net_price" > 0 AND "total_price" >= ("net_price") AND "vat_rate" >= 0))`
- `offer_state_chk`: `CHECK ("state" IN ('draft', 'open', 'talking', 'accepted', 'declined', 'new_terms', 'undelivered'))`
- `offer_typed_plant_excl`: `EXCLUDE USING GIST ("typed_firm_key" WITH =, "plant_key" WITH =, (DATERANGE("starts_on", "ends_on", '[]')) WITH &&, (DATERANGE("issued_on", CASE WHEN "state" = 'accepted' THEN NULL ELSE COALESCE("extended_until", "valid_until") END, '[]')) WITH &&) WHERE (("state" IN ('open', 'talking', 'accepted') AND NOT ("typed_firm_key" = '')))`
- column check (name generated by PostgreSQL): `CHECK ("counter" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("year" >= 0)`

#### `outreach_offercounter`

- column check (name generated by PostgreSQL): `CHECK ("last" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("year" >= 0)`

#### `outreach_outreachfile`

- `outreachfile_name_uniq`: `UNIQUE ("mail_id", "name")`

#### `outreach_outreachmail`

- `outreachmail_comparison_chk`: `CHECK ((NOT ("kind" IN ('comparison', 'table')) OR "comparison_id" IS NOT NULL))`
- `outreachmail_due_idx`: `INDEX ("planned_at", "id") WHERE "status" IN ('planned', 'sending')`
- `outreachmail_frozen_chk`: `CHECK ((("planned_at" IS NULL AND "status" = 'draft') OR ("planned_at" IS NOT NULL AND "status" IN ('planned', 'sending', 'sent', 'uncertain') AND NOT ("text" = '') AND NOT ("html" = ''))))`
- `outreachmail_held_back_chk`: `CHECK ("held_back" IN ('', 'stopped', 'refused', 'not_of_the_firm', 'plant_gone', 'sender_incomplete', 'not_connected', 'credential_refused', 'address_rejected', 'daily_limit', 'not_sent', 'day_over', 'restored', 'offer_expired', 'offer_answered'))`
- `outreachmail_kind_chk`: `CHECK ("kind" IN ('own_text', 'comparison', 'table', 'offer', 'reminder'))`
- `outreachmail_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('sending', 'uncertain')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('sending')))))`
- `outreachmail_outcome_chk`: `CHECK ("outcome" IN ('', 'answered', 'not_delivered', 'no_more_mail'))`
- `outreachmail_recipient_chk`: `CHECK (("contact_id" IS NULL OR "member_id" IS NULL))`
- `outreachmail_status_chk`: `CHECK ("status" IN ('draft', 'planned', 'sending', 'sent', 'uncertain'))`
- `outreachmail_submission_address_uniq`: `UNIQUE INDEX ("submission", "address") WHERE "copy_of_id" IS NULL`
- `outreachmail_transmit_chk`: `CHECK (("transmit_started_at" IS NULL OR "status" IN ('sending', 'sent', 'uncertain')))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `outreach_senderdetails`

- `senderdetails_complete_chk`: `CHECK ((NOT ("name" = '') AND NOT ("phone" = '') AND NOT ("address" = '')))`
- `senderdetails_id_chk`: `CHECK ("id" = 1)`
- column check (name generated by PostgreSQL): `CHECK ("id" >= 0)`

## metering (`pyracast.metering`)

```mermaid
erDiagram
    metering_directorycontent {
        bigint id PK
        varchar_10 scope
        varchar_64 content_sha256
        integer entry_count
        integer keyed_entry_count
        timestamp_with_time_zone created_at
    }
    metering_directoryedition {
        bigint id PK
        varchar_10 scope
        timestamp_with_time_zone acquired_at
        timestamp_with_time_zone published_at
        boolean content_changed
        bigint content_id FK "references metering_directorycontent.id"
        bigint previous_edition_id FK "nullable; references metering_directoryedition.id"
    }
    metering_directoryentry {
        bigint id PK
        varchar_10 scope
        bigint provider_plant_id
        varchar_100 eic
        varchar_100 match_eic
        varchar_300 name
        varchar_300 short_name
        bigint content_id FK "references metering_directorycontent.id"
    }
    metering_directoryhead {
        bigint id PK
        varchar_10 scope
        timestamp_with_time_zone updated_at
        bigint current_edition_id FK "nullable; references metering_directoryedition.id"
    }
    metering_directorynamenotice {
        bigint id PK
        varchar_10 scope
        bigint provider_plant_id
        varchar_100 eic
        varchar_300 previous_name
        varchar_300 new_name
        timestamp_with_time_zone recorded_at
        bigint edition_id FK "references metering_directoryedition.id"
        bigint previous_edition_id FK "references metering_directoryedition.id"
    }
    metering_directoryrefresh {
        bigint id PK
        varchar_10 scope
        varchar_10 status
        timestamp_with_time_zone requested_at
        timestamp_with_time_zone available_at
        smallint attempts
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        timestamp_with_time_zone finished_at "nullable"
        varchar_32 last_error
        varchar_20 last_call
        varchar_12 last_call_status
        bigint published_edition_id FK "nullable; references metering_directoryedition.id"
    }
    metering_eicverification {
        bigint id PK
        varchar_24 action
        integer connection_revision "nullable"
        varchar_16 expected_eic
        bigint provider_plant_id
        bigint settlement_plant_id "nullable"
        bigint lookup_id FK, UK "references metering_plantcodeproposal.id"
        integer operator_id FK "references auth_user.id"
        bigint contradiction_id FK "nullable; references metering_epiasmeterevidence.id"
        timestamp_with_time_zone requested_at
    }
    metering_epiascollectionjob {
        bigint id PK
        integer connection_revision
        jsonb provider_plant
        date period_end_day "nullable"
        varchar_30 source_kind
        timestamp_with_time_zone scheduled_for
        varchar_20 status
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        smallint attempts
        timestamp_with_time_zone retry_until "nullable"
        varchar_40 last_error
        timestamp_with_time_zone created_at
        bigint configuration_id FK "references plants_plantconfiguration.id"
        bigint plant_id FK "references plants_plant.id"
        bigint connection_id FK "references metering_epiasconnection.id"
        date target_date
        timestamp_with_time_zone available_at
        varchar_20 last_call
        varchar_12 last_call_status
        timestamp_with_time_zone dispatched_at "nullable"
        boolean background
        timestamp_with_time_zone attempt_ended_at "nullable"
        bigint active_meter_request_id FK "nullable; references metering_meterrequest.id"
        bigint requirement_id FK "nullable; references metering_meterrequirement.id"
        bigint receipt_id FK "nullable; references metering_meterreceipt.id"
        bigint subscription_id FK "nullable; references metering_metersubscription.id"
    }
    metering_epiasconnection {
        bigint id PK
        bigint provider_plant_id
        bigint settlement_plant_id "nullable"
        timestamp_with_time_zone settlement_checked_at "nullable"
        varchar_100 eic
        varchar_300 name
        boolean enabled
        integer revision
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
        integer connected_by_id FK "nullable; references auth_user.id"
        bigint plant_id FK, UK "references plants_plant.id"
        integer disconnected_by_id FK "nullable; references auth_user.id"
        boolean reconnect_required
        jsonb settlement_candidates
        varchar_24 disconnect_cause
        bigint realtime_edition_id FK "nullable; references metering_directoryedition.id"
        bigint settlement_edition_id FK "nullable; references metering_directoryedition.id"
    }
    metering_epiasconnectionrevision {
        bigint id PK
        integer revision
        bigint provider_plant_id
        varchar_100 eic
        timestamp_with_time_zone connected_at
        bigint connection_id FK "references metering_epiasconnection.id"
        integer meter_period_start
        integer code_run_start
    }
    metering_epiasmeterevidence {
        bigint id PK
        varchar_16 entry_kind
        varchar_32 source
        varchar_16 outcome
        bigint settlement_plant_id "nullable"
        jsonb settlement_candidates
        varchar_24 local_replacement_reason
        timestamp_with_time_zone observed_at
        timestamp_with_time_zone effective_at
        timestamp_with_time_zone known_at
        bigint connection_id FK "references metering_epiasconnection.id"
        bigint connection_revision_id FK "references metering_epiasconnectionrevision.id"
        integer operator_id FK "nullable; references auth_user.id"
        bigint resolves_id FK "nullable; references metering_epiasmeterevidence.id"
    }
    metering_epiassnapshot {
        bigint id PK
        smallint attempt
        varchar_30 source_kind
        jsonb provider_plant
        varchar_200 endpoint
        varchar_40 normalization_policy
        timestamp_with_time_zone collected_at
        timestamp_with_time_zone available_at
        jsonb raw_payload
        jsonb readings
        varchar_64 content_sha256
        boolean complete
        bigint configuration_id FK "references plants_plantconfiguration.id"
        bigint connection_id FK "references metering_epiasconnection.id"
        bigint job_id FK "references metering_epiascollectionjob.id"
        date target_date
        bigint meter_publication_id FK "nullable; references metering_meterpublication.id"
    }
    metering_marketaccount {
        bigint id PK
        varchar_32 kind
        bigint work_id "nullable"
        timestamp_with_time_zone reserved_until "nullable"
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        timestamp_with_time_zone provider_pause_until "nullable"
        varchar_20 last_call
        varchar_12 last_call_status
    }
    metering_marketdispatchcleanup {
        bigint id PK
        varchar_32 kind
        bigint work_id
        timestamp_with_time_zone dispatched_at
    }
    metering_marketprice {
        bigint id PK
        varchar_16 series
        timestamp_with_time_zone starts_at
        smallint publication
        numeric_12_6 price
        timestamp_with_time_zone first_seen_at
    }
    metering_marketpricefeed {
        bigint id PK
        varchar_16 series
        timestamp_with_time_zone available_at
        timestamp_with_time_zone created_at
        timestamp_with_time_zone answered_at "nullable"
    }
    metering_metercollection {
        bigint id PK
        varchar_32 provider
        varchar_30 source_kind
        varchar_64 timezone_name
        varchar_100 eic
        bigint provider_plant_id
        varchar_64 public_scope_key
        varchar_40 contract_version
        varchar_24 status
        varchar_32 block_reason
        integer state_version
        timestamp_with_time_zone opened_at
        timestamp_with_time_zone stopped_at "nullable"
        varchar_500 stopped_reason
        timestamp_with_time_zone last_served_at "nullable"
    }
    metering_meteredition {
        bigint id PK
        varchar_16 provider
        varchar_30 product
        varchar_64 market_zone
        bigint provider_identifier
        date wire_start_day
        date wire_end_day
        timestamp_with_time_zone period_start
        timestamp_with_time_zone period_end
        varchar_40 normalization_contract
        varchar_160 edition_key
        varchar_150 supplied_revision
        varchar_64 content_sha256
        varchar_8 energy_unit
        jsonb readings
        jsonb raw_items
        integer expected_hours
        integer reported_hours
        boolean period_complete
        jsonb day_completeness
        timestamp_with_time_zone first_acquired_at
    }
    metering_meterincident {
        bigint id PK
        varchar_64 required_edition
        varchar_32 fault_kind
        timestamp_with_time_zone opened_at
        timestamp_with_time_zone resolved_at "nullable"
        bigint collection_id FK "references metering_metercollection.id"
        bigint period_id FK "nullable; references metering_meterperiod.id"
        bigint causal_transmission_id FK "nullable; references metering_metertransmission.id"
        bigint resolved_by_transmission_id FK "nullable; references metering_metertransmission.id"
    }
    metering_meterperiod {
        bigint id PK
        date period_start
        date period_end
        varchar_24 coverage_state
        smallint missing_hours
        timestamp_with_time_zone latest_complete_at "nullable"
        timestamp_with_time_zone latest_checked_at "nullable"
        smallint repair_nights_used
        date last_repair_night "nullable"
        timestamp_with_time_zone repair_exhausted_at "nullable"
        integer next_generation
        bigint collection_id FK "references metering_metercollection.id"
        bigint latest_receipt_id FK "nullable; references metering_meterreceipt.id"
    }
    metering_meterpublication {
        bigint id PK
        timestamp_with_time_zone available_at
        bigint edition_id FK, UK "references metering_meteredition.id"
        bigint receipt_id FK "references metering_meterreceipt.id"
    }
    metering_meterreceipt {
        bigint id PK
        varchar_32 outcome
        timestamp_with_time_zone acquired_at
        timestamp_with_time_zone recorded_at
        smallint http_status "nullable"
        varchar_20 call_name
        varchar_12 call_status
        boolean retryable
        varchar_64 error_code
        bigint retry_after_seconds "nullable"
        jsonb pages
        integer page_count
        bigint total_bytes
        integer received_item_count
        varchar_64 pages_sha256
        varchar_150 supplied_revision
        varchar_64 candidate_content_sha256
        jsonb candidate_readings "nullable"
        jsonb candidate_raw_items "nullable"
        varchar_64 quarantine_reason
        bigint conflicting_edition_id FK "nullable; references metering_meteredition.id"
        bigint edition_id FK "nullable; references metering_meteredition.id"
        bigint request_id FK, UK "references metering_meterrequest.id"
    }
    metering_meterrequest {
        bigint id PK
        varchar_16 provider
        varchar_30 product
        varchar_64 market_zone
        bigint provider_identifier
        date wire_start_day
        date wire_end_day
        timestamp_with_time_zone period_start
        timestamp_with_time_zone period_end
        varchar_40 normalization_contract
        uuid request_uuid UK
        varchar_200 endpoint
        varchar_100 eic
        timestamp_with_time_zone directory_matched_at "nullable"
        varchar_160 directory_edition_ref
        timestamp_with_time_zone requested_at
    }
    metering_meterrequirement {
        bigint id PK
        varchar_64 check_key
        varchar_24 reason
        boolean background
        varchar_24 status
        timestamp_with_time_zone scheduled_for
        timestamp_with_time_zone available_at
        timestamp_with_time_zone retry_until "nullable"
        timestamp_with_time_zone dispatched_at "nullable"
        timestamp_with_time_zone provider_pause_until "nullable"
        smallint attempts
        smallint publication_checks
        integer generation
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        varchar_40 last_error
        varchar_20 last_call
        varchar_12 last_call_status
        timestamp_with_time_zone attempt_ended_at "nullable"
        timestamp_with_time_zone created_at
        bigint active_meter_request_id FK "nullable; references metering_meterrequest.id"
        bigint period_id FK "references metering_meterperiod.id"
        bigint receipt_id FK "nullable; references metering_meterreceipt.id"
    }
    metering_metersend {
        bigint id PK
        integer sequence
        varchar_30 call_kind
        integer page_number "nullable"
        integer page_size "nullable"
        timestamp_with_time_zone started_at
        bigint request_id FK "references metering_meterrequest.id"
    }
    metering_metersubscription {
        bigint id PK
        integer meter_period_start
        varchar_30 source_kind
        date entry_market_day
        date entry_floor_day
        timestamp_with_time_zone entered_at
        timestamp_with_time_zone settlement_enriched_at "nullable"
        boolean active
        bigint collection_id FK "references metering_metercollection.id"
        bigint connection_id FK "references metering_epiasconnection.id"
        bigint plant_id FK "references plants_plant.id"
    }
    metering_metertransmission {
        bigint id PK
        uuid token
        integer generation
        smallint page_number
        varchar_12 call_kind
        varchar_24 status
        timestamp_with_time_zone reserved_at
        timestamp_with_time_zone armed_at "nullable"
        timestamp_with_time_zone claim_expires_at "nullable"
        timestamp_with_time_zone settled_at "nullable"
        timestamp_with_time_zone expired_at "nullable"
        smallint http_status "nullable"
        varchar_32 outcome_code
        bigint stored_receipt_id FK "nullable; references metering_meterreceipt.id"
        bigint requirement_id FK "references metering_meterrequirement.id"
    }
    metering_meterwithdrawal {
        bigint id PK
        timestamp_with_time_zone starts_at
        timestamp_with_time_zone ends_at
        varchar_256 notice_reference
        varchar_64 notice_sha256
        varchar_512 reason
        timestamp_with_time_zone effective_at
        bigint edition_id FK "references metering_meteredition.id"
        integer recorded_by_id FK "references auth_user.id"
    }
    metering_officialattempt {
        bigint id PK
        uuid permit_token "nullable"
        varchar_20 status
        timestamp_with_time_zone started_at
        timestamp_with_time_zone finished_at "nullable"
        varchar_20 last_call
        varchar_12 last_call_status
        varchar_100 error_code
        bigint organization_id "nullable"
        bigint uevcb_id "nullable"
        integer page_count "nullable"
        jsonb page_digests
        varchar_128 provider_revision_token
        jsonb quarantine_payload "nullable"
        bigint request_id FK "references metering_officialrequest.id"
    }
    metering_officialedition {
        bigint id PK
        varchar_24 product
        date target_date
        varchar_128 scope_key
        varchar_32 provider
        varchar_16 market_zone
        varchar_32 contract_version
        integer edition_number
        varchar_64 content_sha256
        integer page_count
        jsonb page_digests
        varchar_128 provider_revision_token
        varchar_24 coherence_proof
        bigint organization_id "nullable"
        bigint uevcb_id "nullable"
        varchar_16 uevcb_eic
        jsonb payload
        timestamp_with_time_zone retrieved_at
        timestamp_with_time_zone created_at
        bigint attempt_id FK "references metering_officialattempt.id"
        bigint resource_id FK "nullable; references metering_officialresource.id"
    }
    metering_officialincident {
        bigint id PK
        varchar_24 product
        date target_date
        varchar_128 scope_key
        varchar_24 kind
        varchar_16 status
        timestamp_with_time_zone opened_at
        timestamp_with_time_zone last_seen_at
        timestamp_with_time_zone last_recheck_requested_at "nullable"
        integer occurrence_count
        varchar_100 last_error
        varchar_20 last_call
        varchar_12 last_call_status
        jsonb details
        timestamp_with_time_zone resolved_at "nullable"
        bigint first_attempt_id FK "references metering_officialattempt.id"
        bigint last_attempt_id FK "references metering_officialattempt.id"
        bigint resolved_by_attempt_id FK "nullable; references metering_officialattempt.id"
        bigint resolved_by_edition_id FK "nullable; references metering_officialedition.id"
        bigint resource_id FK "nullable; references metering_officialresource.id"
    }
    metering_officialinput {
        bigint id PK
        varchar_16 uevcb_eic
        bigint organization_id
        bigint uevcb_id
        timestamp_with_time_zone created_at
        bigint edition_id FK "references metering_officialedition.id"
        bigint receipt_id FK "references metering_schedulereceipt.id"
    }
    metering_officialreceipt {
        bigint id PK
        timestamp_with_time_zone observed_at
        timestamp_with_time_zone created_at
        bigint attempt_id FK, UK "references metering_officialattempt.id"
        bigint edition_id FK "references metering_officialedition.id"
    }
    metering_officialrequest {
        bigint id PK
        varchar_24 product
        date target_date
        varchar_128 scope_key
        varchar_32 provider
        varchar_16 market_zone
        varchar_32 contract_version
        jsonb scope_params
        varchar_16 purpose
        varchar_20 status
        timestamp_with_time_zone available_at
        timestamp_with_time_zone retry_until "nullable"
        timestamp_with_time_zone provider_pause_until "nullable"
        timestamp_with_time_zone dispatched_at "nullable"
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        integer attempts
        smallint automatic_returns
        varchar_100 last_error
        varchar_20 last_call
        varchar_12 last_call_status
        timestamp_with_time_zone finished_at "nullable"
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
        bigint result_edition_id FK "nullable; references metering_officialedition.id"
        bigint resource_id FK "nullable; references metering_officialresource.id"
    }
    metering_officialresource {
        bigint id PK
        varchar_32 provider
        varchar_16 market_zone
        varchar_32 contract_version
        varchar_16 uevcb_eic
        varchar_16 state
        integer revision
        timestamp_with_time_zone opened_at
        timestamp_with_time_zone stopped_at "nullable"
        varchar_500 stop_reason
        timestamp_with_time_zone reopened_at "nullable"
        varchar_500 reopen_reason
        varchar_20 reopen_origin
        bigint last_org_id "nullable"
        bigint last_uevcb_id "nullable"
        date last_identity_date "nullable"
        timestamp_with_time_zone created_at
        timestamp_with_time_zone updated_at
        integer reopened_by_id FK "nullable; references auth_user.id"
        integer stopped_by_id FK "nullable; references auth_user.id"
    }
    metering_officialschedulebasis {
        bigint id PK
        date starts_on
        varchar_16 measurement_basis
        timestamp_with_time_zone confirmed_at
        bigint mapping_id FK "references metering_officialschedulemapping.id"
        integer confirmed_by_id FK "references auth_user.id"
    }
    metering_officialschedulehour {
        bigint id PK
        timestamp_with_time_zone interval_start
        numeric_15_6 planned_mwh
        bigint snapshot_id FK "references metering_officialschedulesnapshot.id"
    }
    metering_officialschedulejob {
        bigint id PK
        date target_date
        timestamp_with_time_zone available_at
        timestamp_with_time_zone retry_until "nullable"
        timestamp_with_time_zone dispatched_at "nullable"
        timestamp_with_time_zone provider_pause_until "nullable"
        timestamp_with_time_zone recheck_requested_at "nullable"
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        varchar_20 status
        varchar_40 last_error
        smallint attempts
        timestamp_with_time_zone created_at
        bigint mapping_id FK "references metering_officialschedulemapping.id"
        smallint automatic_returns
        varchar_20 last_call
        varchar_12 last_call_status
        timestamp_with_time_zone response_changed_at "nullable"
        boolean repair_requested
        timestamp_with_time_zone capacity_refused_at "nullable"
        bigint capacity_refused_capacity_id FK "nullable; references plants_plantcapacity.id"
        bigint capacity_refused_configuration_id FK "nullable; references plants_plantconfiguration.id"
    }
    metering_officialschedulemapping {
        bigint id PK
        date starts_on
        date ends_before "nullable"
        varchar_16 measurement_basis "nullable"
        timestamp_with_time_zone created_at
        timestamp_with_time_zone revoked_at "nullable"
        varchar_12 source
        varchar_16 plant_eic "nullable"
        bigint pms_plant_id "nullable"
        bigint connection_revision_id FK "nullable; references metering_epiasconnectionrevision.id"
        integer configured_by_id FK "nullable; references auth_user.id"
        bigint plant_id FK "references plants_plant.id"
        bigint verified_revision_id FK "nullable; references metering_epiasconnectionrevision.id"
        integer revoked_by_id FK "nullable; references auth_user.id"
        date catalogue_contradicted_on "nullable"
    }
    metering_officialschedulesnapshot {
        bigint id PK
        date target_date
        timestamp_with_time_zone retrieved_at
        varchar_64 content_sha256
        jsonb unit_series
        bigint mapping_id FK "references metering_officialschedulemapping.id"
    }
    metering_officialscheduleunit {
        bigint id PK
        bigint organization_id
        bigint uevcb_id
        varchar_16 uevcb_eic
        varchar_300 name
        bigint mapping_id FK "references metering_officialschedulemapping.id"
    }
    metering_officialsubscription {
        bigint id PK
        boolean active
        timestamp_with_time_zone created_at
        timestamp_with_time_zone deactivated_at "nullable"
        bigint mapping_id FK "references metering_officialschedulemapping.id"
        bigint resource_id FK "references metering_officialresource.id"
    }
    metering_plantcodeproposal {
        bigint id PK
        varchar_16 eic
        varchar_12 outcome
        bigint provider_plant_id "nullable"
        bigint settlement_plant_id "nullable"
        varchar_300 epias_name
        jsonb candidates
        timestamp_with_time_zone available_at
        timestamp_with_time_zone looked_up_at "nullable"
        timestamp_with_time_zone retired_at "nullable"
        boolean manual_only
        varchar_60 manual_error
        jsonb manual_candidates
        bigint plant_id FK "references plants_plant.id"
        integer proposed_by_id FK "nullable; references auth_user.id"
        timestamp_with_time_zone proposed_at "nullable"
        varchar_20 origin
        integer accepted_by_id FK "nullable; references auth_user.id"
        timestamp_with_time_zone accepted_at "nullable"
        varchar_20 accepted_origin
        varchar_64 accepted_version
        bigint restored_from_id FK "nullable; references metering_plantcodeproposal.id"
        boolean operator_verified
        varchar_16 resolution
        integer connected_revision "nullable"
        varchar_16 accepted_eic
        bigint accepted_realtime_id "nullable"
        varchar_300 accepted_registered_name
        bigint accepted_settlement_id "nullable"
        bigint offer_realtime_id "nullable"
        varchar_300 offer_registered_name
        bigint offer_settlement_id "nullable"
        timestamp_with_time_zone requested_at
        bigint realtime_edition_id FK "nullable; references metering_directoryedition.id"
        bigint settlement_edition_id FK "nullable; references metering_directoryedition.id"
        bytea accepted_receipt_digest "nullable"
    }
    metering_schedulediscoveryjob {
        bigint id PK
        timestamp_with_time_zone available_at
        timestamp_with_time_zone dispatched_at "nullable"
        timestamp_with_time_zone provider_pause_until "nullable"
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        varchar_20 status
        varchar_24 last_error
        smallint attempts
        bigint connection_revision_id FK, UK "references metering_epiasconnectionrevision.id"
        varchar_20 last_call
        varchar_12 last_call_status
    }
    metering_scheduleknowledge {
        bigint id PK
        bigint sequence
        timestamp_with_time_zone recorded_at
        timestamp_with_time_zone available_at "nullable"
        varchar_16 comparison_eic "nullable"
        timestamp_with_time_zone history_uncertain_before "nullable"
        bigint basis_id FK, UK "nullable; references metering_officialschedulebasis.id"
        bigint configuration_id FK "nullable; references plants_plantconfiguration.id"
        bigint enabled_connection_revision_id FK "nullable; references metering_epiasconnectionrevision.id"
        bigint plant_id FK "references plants_plant.id"
    }
    metering_schedulereceipt {
        bigint id PK
        date target_date
        varchar_12 completeness
        varchar_12 outcome
        varchar_20 proof_kind
        varchar_128 proof_edition
        timestamp_with_time_zone retrieved_at
        varchar_64 content_sha256
        boolean unchanged
        timestamp_with_time_zone recheck_requested_at "nullable"
        jsonb unit_evidence
        bigint knowledge_id FK "references metering_scheduleknowledge.id"
        bigint mapping_id FK "references metering_officialschedulemapping.id"
        bigint snapshot_id FK "nullable; references metering_officialschedulesnapshot.id"
    }
    metering_schedulestate {
        bigint id PK
        date ends_before "nullable"
        timestamp_with_time_zone revoked_at "nullable"
        boolean vetoed
        date catalogue_contradicted_on "nullable"
        bigint pms_plant_id "nullable"
        jsonb verified_units
        timestamp_with_time_zone uncertain_before "nullable"
        bigint knowledge_id FK "references metering_scheduleknowledge.id"
        bigint mapping_id FK "references metering_officialschedulemapping.id"
        bigint verified_revision_id FK "nullable; references metering_epiasconnectionrevision.id"
    }
    metering_directorycontent ||--o{ metering_directoryedition : "content_id"
    metering_directoryedition |o--o{ metering_directoryedition : "previous_edition_id"
    metering_directorycontent ||--o{ metering_directoryentry : "content_id"
    metering_directoryedition |o--o{ metering_directoryhead : "current_edition_id"
    metering_directoryedition ||--o{ metering_directorynamenotice : "edition_id"
    metering_directoryedition ||--o{ metering_directorynamenotice : "previous_edition_id"
    metering_directoryedition |o--o{ metering_directoryrefresh : "published_edition_id"
    metering_plantcodeproposal ||--o| metering_eicverification : "lookup_id"
    auth_user ||--o{ metering_eicverification : "operator_id"
    metering_epiasmeterevidence |o--o{ metering_eicverification : "contradiction_id"
    plants_plantconfiguration ||--o{ metering_epiascollectionjob : "configuration_id"
    plants_plant ||--o{ metering_epiascollectionjob : "plant_id"
    metering_epiasconnection ||--o{ metering_epiascollectionjob : "connection_id"
    metering_meterrequest |o--o{ metering_epiascollectionjob : "active_meter_request_id"
    metering_meterrequirement |o--o{ metering_epiascollectionjob : "requirement_id"
    metering_meterreceipt |o--o{ metering_epiascollectionjob : "receipt_id"
    metering_metersubscription |o--o{ metering_epiascollectionjob : "subscription_id"
    auth_user |o--o{ metering_epiasconnection : "connected_by_id"
    plants_plant ||--o| metering_epiasconnection : "plant_id"
    auth_user |o--o{ metering_epiasconnection : "disconnected_by_id"
    metering_directoryedition |o--o{ metering_epiasconnection : "realtime_edition_id"
    metering_directoryedition |o--o{ metering_epiasconnection : "settlement_edition_id"
    metering_epiasconnection ||--o{ metering_epiasconnectionrevision : "connection_id"
    metering_epiasconnection ||--o{ metering_epiasmeterevidence : "connection_id"
    metering_epiasconnectionrevision ||--o{ metering_epiasmeterevidence : "connection_revision_id"
    auth_user |o--o{ metering_epiasmeterevidence : "operator_id"
    metering_epiasmeterevidence |o--o{ metering_epiasmeterevidence : "resolves_id"
    plants_plantconfiguration ||--o{ metering_epiassnapshot : "configuration_id"
    metering_epiasconnection ||--o{ metering_epiassnapshot : "connection_id"
    metering_epiascollectionjob ||--o{ metering_epiassnapshot : "job_id"
    metering_meterpublication |o--o{ metering_epiassnapshot : "meter_publication_id"
    metering_metercollection ||--o{ metering_meterincident : "collection_id"
    metering_meterperiod |o--o{ metering_meterincident : "period_id"
    metering_metertransmission |o--o{ metering_meterincident : "causal_transmission_id"
    metering_metertransmission |o--o{ metering_meterincident : "resolved_by_transmission_id"
    metering_metercollection ||--o{ metering_meterperiod : "collection_id"
    metering_meterreceipt |o--o{ metering_meterperiod : "latest_receipt_id"
    metering_meteredition ||--o| metering_meterpublication : "edition_id"
    metering_meterreceipt ||--o{ metering_meterpublication : "receipt_id"
    metering_meteredition |o--o{ metering_meterreceipt : "conflicting_edition_id"
    metering_meteredition |o--o{ metering_meterreceipt : "edition_id"
    metering_meterrequest ||--o| metering_meterreceipt : "request_id"
    metering_meterrequest |o--o{ metering_meterrequirement : "active_meter_request_id"
    metering_meterperiod ||--o{ metering_meterrequirement : "period_id"
    metering_meterreceipt |o--o{ metering_meterrequirement : "receipt_id"
    metering_meterrequest ||--o{ metering_metersend : "request_id"
    metering_metercollection ||--o{ metering_metersubscription : "collection_id"
    metering_epiasconnection ||--o{ metering_metersubscription : "connection_id"
    plants_plant ||--o{ metering_metersubscription : "plant_id"
    metering_meterreceipt |o--o{ metering_metertransmission : "stored_receipt_id"
    metering_meterrequirement ||--o{ metering_metertransmission : "requirement_id"
    metering_meteredition ||--o{ metering_meterwithdrawal : "edition_id"
    auth_user ||--o{ metering_meterwithdrawal : "recorded_by_id"
    metering_officialrequest ||--o{ metering_officialattempt : "request_id"
    metering_officialattempt ||--o{ metering_officialedition : "attempt_id"
    metering_officialresource |o--o{ metering_officialedition : "resource_id"
    metering_officialattempt ||--o{ metering_officialincident : "first_attempt_id"
    metering_officialattempt ||--o{ metering_officialincident : "last_attempt_id"
    metering_officialattempt |o--o{ metering_officialincident : "resolved_by_attempt_id"
    metering_officialedition |o--o{ metering_officialincident : "resolved_by_edition_id"
    metering_officialresource |o--o{ metering_officialincident : "resource_id"
    metering_officialedition ||--o{ metering_officialinput : "edition_id"
    metering_schedulereceipt ||--o{ metering_officialinput : "receipt_id"
    metering_officialattempt ||--o| metering_officialreceipt : "attempt_id"
    metering_officialedition ||--o{ metering_officialreceipt : "edition_id"
    metering_officialedition |o--o{ metering_officialrequest : "result_edition_id"
    metering_officialresource |o--o{ metering_officialrequest : "resource_id"
    auth_user |o--o{ metering_officialresource : "reopened_by_id"
    auth_user |o--o{ metering_officialresource : "stopped_by_id"
    metering_officialschedulemapping ||--o{ metering_officialschedulebasis : "mapping_id"
    auth_user ||--o{ metering_officialschedulebasis : "confirmed_by_id"
    metering_officialschedulesnapshot ||--o{ metering_officialschedulehour : "snapshot_id"
    metering_officialschedulemapping ||--o{ metering_officialschedulejob : "mapping_id"
    plants_plantcapacity |o--o{ metering_officialschedulejob : "capacity_refused_capacity_id"
    plants_plantconfiguration |o--o{ metering_officialschedulejob : "capacity_refused_configuration_id"
    metering_epiasconnectionrevision |o--o{ metering_officialschedulemapping : "connection_revision_id"
    auth_user |o--o{ metering_officialschedulemapping : "configured_by_id"
    plants_plant ||--o{ metering_officialschedulemapping : "plant_id"
    metering_epiasconnectionrevision |o--o{ metering_officialschedulemapping : "verified_revision_id"
    auth_user |o--o{ metering_officialschedulemapping : "revoked_by_id"
    metering_officialschedulemapping ||--o{ metering_officialschedulesnapshot : "mapping_id"
    metering_officialschedulemapping ||--o{ metering_officialscheduleunit : "mapping_id"
    metering_officialschedulemapping ||--o{ metering_officialsubscription : "mapping_id"
    metering_officialresource ||--o{ metering_officialsubscription : "resource_id"
    plants_plant ||--o{ metering_plantcodeproposal : "plant_id"
    auth_user |o--o{ metering_plantcodeproposal : "proposed_by_id"
    auth_user |o--o{ metering_plantcodeproposal : "accepted_by_id"
    metering_plantcodeproposal |o--o{ metering_plantcodeproposal : "restored_from_id"
    metering_directoryedition |o--o{ metering_plantcodeproposal : "realtime_edition_id"
    metering_directoryedition |o--o{ metering_plantcodeproposal : "settlement_edition_id"
    metering_epiasconnectionrevision ||--o| metering_schedulediscoveryjob : "connection_revision_id"
    metering_officialschedulebasis |o--o| metering_scheduleknowledge : "basis_id"
    plants_plantconfiguration |o--o{ metering_scheduleknowledge : "configuration_id"
    metering_epiasconnectionrevision |o--o{ metering_scheduleknowledge : "enabled_connection_revision_id"
    plants_plant ||--o{ metering_scheduleknowledge : "plant_id"
    metering_scheduleknowledge ||--o{ metering_schedulereceipt : "knowledge_id"
    metering_officialschedulemapping ||--o{ metering_schedulereceipt : "mapping_id"
    metering_officialschedulesnapshot |o--o{ metering_schedulereceipt : "snapshot_id"
    metering_scheduleknowledge ||--o{ metering_schedulestate : "knowledge_id"
    metering_officialschedulemapping ||--o{ metering_schedulestate : "mapping_id"
    metering_epiasconnectionrevision |o--o{ metering_schedulestate : "verified_revision_id"
```

### Constraints and indexes

#### `metering_directorycontent`

- `directorycontent_counts_chk`: `CHECK (("entry_count" >= 1 AND "keyed_entry_count" >= 1 AND "keyed_entry_count" <= ("entry_count")))`
- `directorycontent_id_scope_uniq`: `UNIQUE ("id", "scope")`
- `directorycontent_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_directorycontent_update()`
- `directorycontent_scope_chk`: `CHECK ("scope" IN ('realtime', 'settlement'))`
- `directorycontent_scope_sha_uniq`: `UNIQUE ("scope", "content_sha256")`
- `directorycontent_sha_chk`: `CHECK ("content_sha256"::text ~ '^[0-9a-f]{64}$')`
- column check (name generated by PostgreSQL): `CHECK ("entry_count" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("keyed_entry_count" >= 0)`

#### `metering_directoryedition`

- `directoryedition_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_directoryedition_update()`
- `directoryedition_prev_diff_chk`: `CHECK (NOT ("previous_edition_id" = ("id") AND "previous_edition_id" IS NOT NULL))`
- `directoryedition_scope_chk`: `CHECK ("scope" IN ('realtime', 'settlement'))`
- `directoryedition_scope_idx`: `INDEX ("scope", "acquired_at" DESC, "id" DESC)`
- `directoryedition_times_chk`: `CHECK ("acquired_at" <= ("published_at"))`

#### `metering_directoryentry`

- `directoryentry_content_plant_uniq`: `UNIQUE ("content_id", "provider_plant_id")`
- `directoryentry_content_scope_fk`: `FOREIGN KEY (content_id, scope) REFERENCES metering_directorycontent (id, scope) DEFERRABLE INITIALLY DEFERRED`
- `directoryentry_eic_idx`: `INDEX ("content_id", "match_eic") WHERE NOT ("match_eic" = '')`
- `directoryentry_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_directoryentry_update()`
- `directoryentry_names_chk`: `CHECK (("short_name"::text ~  E'\\S' AND ("scope" = 'realtime' OR "name"::text ~  E'\\S')))`
- `directoryentry_plant_id_chk`: `CHECK ("provider_plant_id" >= 1)`
- `directoryentry_scope_chk`: `CHECK ("scope" IN ('realtime', 'settlement'))`
- column check (name generated by PostgreSQL): `CHECK ("provider_plant_id" >= 0)`

#### `metering_directoryhead`

- `directoryhead_scope_chk`: `CHECK ("scope" IN ('realtime', 'settlement'))`
- `directoryhead_scope_uniq`: `UNIQUE ("scope")`

#### `metering_directorynamenotice`

- `directorynamenotice_diff_chk`: `CHECK ((NOT ("previous_name" = ("new_name")) AND "new_name"::text ~  E'\\S' AND "previous_name"::text ~  E'\\S'))`
- `directorynamenotice_ed_diff_chk`: `CHECK (NOT ("edition_id" = ("previous_edition_id")))`
- `directorynamenotice_ed_plant_uniq`: `UNIQUE ("edition_id", "provider_plant_id")`
- `directorynamenotice_id_idx`: `INDEX ("scope", "provider_plant_id", "recorded_at" DESC)`
- `directorynamenotice_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_directorynamenotice_update()`
- `directorynamenotice_plant_id_chk`: `CHECK ("provider_plant_id" >= 1)`
- `directorynamenotice_scope_chk`: `CHECK ("scope" IN ('realtime', 'settlement'))`
- column check (name generated by PostgreSQL): `CHECK ("provider_plant_id" >= 0)`

#### `metering_directoryrefresh`

- `directoryrefresh_due_idx`: `INDEX ("available_at", "id") WHERE "status" IN ('pending', 'running')`
- `directoryrefresh_last_call_chk`: `CHECK ("last_call" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan', 'realtime_directory', 'settlement_directory', 'realtime_generation', 'settlement_injection', 'day_ahead_price'))`
- `directoryrefresh_last_call_pair_chk`: `CHECK ((("last_call" = '' AND "last_call_status" = '') OR (NOT ("last_call" = '') AND NOT ("last_call_status" = ''))))`
- `directoryrefresh_last_call_status_chk`: `CHECK ("last_call_status"::text ~ '^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$')`
- `directoryrefresh_last_error_chk`: `CHECK ("last_error" IN ('', 'capacity_refused', 'retry_window_expired', 'attempts_exhausted', 'epias_provider_failure', 'epias_credentials_missing', 'epias_credentials_rejected', 'unpublished_data', 'partial_data', 'epias_response_changed'))`
- `directoryrefresh_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `directoryrefresh_open_scope_uniq`: `UNIQUE INDEX ("scope") WHERE "status" IN ('pending', 'running')`
- `directoryrefresh_scope_chk`: `CHECK ("scope" IN ('realtime', 'settlement'))`
- `directoryrefresh_status_chk`: `CHECK ("status" IN ('pending', 'running', 'succeeded', 'failed'))`
- `directoryrefresh_terminal_chk`: `CHECK ((("finished_at" IS NOT NULL AND "last_error" = '' AND "published_edition_id" IS NOT NULL AND "status" = 'succeeded') OR ("finished_at" IS NOT NULL AND "published_edition_id" IS NULL AND "status" = 'failed' AND NOT ("last_error" = '')) OR ("finished_at" IS NULL AND "published_edition_id" IS NULL AND "status" IN ('pending', 'running'))))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`

#### `metering_eicverification`

- `eicverification_action_chk`: `CHECK ("action" IN ('connect', 'reconnect', 'resolve_contradiction'))`
- `eicverification_due_idx`: `INDEX ("requested_at", "id")`
- `eicverification_identity_chk`: `CHECK (("expected_eic"::text ~ '^[A-Z0-9-]{16}$' AND "provider_plant_id" >= 1 AND ("settlement_plant_id" IS NULL OR "settlement_plant_id" >= 1) AND (("action" = 'connect' AND "connection_revision" IS NULL) OR ("connection_revision" >= 1 AND "connection_revision" IS NOT NULL)) AND (("action" = 'resolve_contradiction' AND "contradiction_id" IS NOT NULL) OR (NOT ("action" = 'resolve_contradiction') AND "contradiction_id" IS NULL))))`
- column check (name generated by PostgreSQL): `CHECK ("connection_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("provider_plant_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("settlement_plant_id" >= 0)`

#### `metering_epiascollectionjob`

- `epiascollectionjob_active_req_chk`: `CHECK (("status" = 'running' OR "active_meter_request_id" IS NULL))`
- `epiascollectionjob_configuration_plant_fk`: `FOREIGN KEY (configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `epiascollectionjob_connection_plant_fk`: `FOREIGN KEY (connection_id, plant_id) REFERENCES metering_epiasconnection (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `epiascollectionjob_connection_revision_chk`: `CHECK ("connection_revision" >= 1)`
- `epiascollectionjob_due_idx`: `INDEX ("status", "available_at")`
- `epiascollectionjob_id_connection_configuration_uniq`: `UNIQUE ("id", "connection_id", "configuration_id")`
- `epiascollectionjob_last_call_chk`: `CHECK ("last_call" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan', 'realtime_directory', 'settlement_directory', 'realtime_generation', 'settlement_injection', 'day_ahead_price'))`
- `epiascollectionjob_last_call_pair_chk`: `CHECK ((("last_call" = '' AND "last_call_status" = '') OR (NOT ("last_call" = '') AND NOT ("last_call_status" = ''))))`
- `epiascollectionjob_last_call_status_chk`: `CHECK ("last_call_status"::text ~ '^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$')`
- `epiascollectionjob_last_error_chk`: `CHECK ("last_error" IN ('', 'capacity_refused', 'retry_window_expired', 'attempts_exhausted', 'epias_provider_failure', 'epias_credentials_missing', 'epias_credentials_rejected', 'unpublished_data', 'partial_data', 'epias_response_changed'))`
- `epiascollectionjob_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `epiascollectionjob_period_end_day_chk`: `CHECK (("period_end_day" IS NULL OR "period_end_day" >= ("target_date")))`
- `epiascollectionjob_projection_uniq`: `UNIQUE INDEX ("subscription_id", "connection_revision", "configuration_id", "requirement_id") WHERE ("requirement_id" IS NOT NULL AND "subscription_id" IS NOT NULL)`
- `epiascollectionjob_receipt_uniq`: `UNIQUE INDEX ("subscription_id", "connection_revision", "configuration_id", "receipt_id") WHERE ("receipt_id" IS NOT NULL AND "requirement_id" IS NULL AND "subscription_id" IS NOT NULL)`
- `epiascollectionjob_req_idx`: `INDEX ("active_meter_request_id") WHERE "active_meter_request_id" IS NOT NULL`
- `epiascollectionjob_slot_uniq`: `UNIQUE INDEX ("connection_id", "connection_revision", "configuration_id", "source_kind", "target_date", "scheduled_for") WHERE ("subscription_id" IS NULL AND NOT ("status" = 'superseded'))`
- `epiascollectionjob_source_kind_chk`: `CHECK ("source_kind" IN ('realtime_generation', 'settlement_injection'))`
- `epiascollectionjob_status_chk`: `CHECK ("status" IN ('pending', 'running', 'succeeded', 'failed', 'superseded', 'awaiting_publication'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("connection_revision" >= 0)`

#### `metering_epiasconnection`

- `epiasconnection_disconnect_cause_chk`: `CHECK ("disconnect_cause" IN ('', 'plant_code_changed', 'code_removed', 'operator', 'bin'))`
- `epiasconnection_eic_chk`: `CHECK ("eic"::text ~ '^[A-Z0-9-]{16}$')`
- `epiasconnection_enabled_disconnect_cause_chk`: `CHECK ((NOT "enabled" OR "disconnect_cause" = ''))`
- `epiasconnection_id_plant_uniq`: `UNIQUE ("id", "plant_id")`
- `epiasconnection_revision_chk`: `CHECK ("revision" >= 1)`
- column check (name generated by PostgreSQL): `CHECK ("provider_plant_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("settlement_plant_id" >= 0)`

#### `metering_epiasconnectionrevision`

- `epiasconnectionrevision_code_run_start_chk`: `CHECK (("code_run_start" >= 1 AND "code_run_start" <= ("meter_period_start")))`
- `epiasconnectionrevision_connection_revision_uniq`: `UNIQUE ("connection_id", "revision")`
- `epiasconnectionrevision_eic_chk`: `CHECK (NOT ("eic" = ''))`
- `epiasconnectionrevision_id_connection_uniq`: `UNIQUE ("id", "connection_id")`
- `epiasconnectionrevision_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_epiasconnectionrevision_update()`
- `epiasconnectionrevision_meter_period_guard`: `TRIGGER BEFORE INSERT FOR EACH ROW EXECUTE FUNCTION guard_epiasconnectionrevision_meter_period()`
- `epiasconnectionrevision_meter_period_start_chk`: `CHECK (("meter_period_start" >= 1 AND "meter_period_start" <= ("revision")))`
- `epiasconnectionrevision_opening_evidence_chk`: `CONSTRAINT TRIGGER AFTER INSERT DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_epiasconnectionrevision_opening_evidence()`
- `epiasconnectionrevision_provider_plant_id_chk`: `CHECK ("provider_plant_id" >= 1)`
- `epiasconnectionrevision_revision_chk`: `CHECK ("revision" >= 1)`
- column check (name generated by PostgreSQL): `CHECK ("code_run_start" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("meter_period_start" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("provider_plant_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `metering_epiasmeterevidence`

- `epiasmeterevidence_con_idx`: `INDEX ("connection_id", "known_at", "id")`
- `epiasmeterevidence_eff_idx`: `INDEX ("connection_id", "effective_at", "known_at", "id")`
- `epiasmeterevidence_entry_kind_chk`: `CHECK ("entry_kind" IN ('opening', 'update'))`
- `epiasmeterevidence_hld_idx`: `INDEX ("connection_id", "connection_revision_id", "id") WHERE "outcome" = 'contradicted'`
- `epiasmeterevidence_id_connection_uniq`: `UNIQUE ("id", "connection_id")`
- `epiasmeterevidence_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_epiasmeterevidence_update()`
- `epiasmeterevidence_insert_guard`: `TRIGGER BEFORE INSERT FOR EACH ROW EXECUTE FUNCTION guard_epiasmeterevidence_insert()`
- `epiasmeterevidence_local_replacement_reason_chk`: `CHECK ("local_replacement_reason" IN ('', 'realtime_changed', 'settlement_changed', 'eic_changed'))`
- `epiasmeterevidence_opening_uniq`: `UNIQUE INDEX ("connection_revision_id") WHERE "entry_kind" = 'opening'`
- `epiasmeterevidence_outcome_chk`: `CHECK ("outcome" IN ('unknown', 'established', 'absent', 'ambiguous', 'contradicted'))`
- `epiasmeterevidence_outcome_shape_chk`: `CHECK ((("outcome" = 'established' AND "settlement_candidates" = '[]'::jsonb AND "settlement_plant_id" IS NOT NULL) OR ("outcome" = 'unknown' AND "settlement_candidates" = '[]'::jsonb AND "settlement_plant_id" IS NULL) OR ("outcome" = 'absent' AND "settlement_candidates" = '[]'::jsonb) OR ("outcome" = 'ambiguous' AND NOT ("settlement_candidates" = '[]'::jsonb)) OR ("entry_kind" = 'update' AND "outcome" = 'contradicted' AND "settlement_plant_id" IS NOT NULL AND NOT ("settlement_candidates" = '[]'::jsonb))))`
- `epiasmeterevidence_replacement_opening_chk`: `CHECK (("local_replacement_reason" = '' OR ("entry_kind" = 'opening' AND NOT ("source" = 'migration_seed'))))`
- `epiasmeterevidence_resolves_connection_fk`: `FOREIGN KEY (resolves_id, connection_id) REFERENCES metering_epiasmeterevidence (id, connection_id) DEFERRABLE INITIALLY DEFERRED`
- `epiasmeterevidence_resolves_source_chk`: `CHECK (("resolves_id" IS NULL OR "source" = 'contradiction_resolution' OR ("entry_kind" = 'opening' AND "source" = 'activation')))`
- `epiasmeterevidence_resolves_uniq`: `UNIQUE INDEX ("resolves_id") WHERE "resolves_id" IS NOT NULL`
- `epiasmeterevidence_rev_idx`: `INDEX ("connection_revision_id", "known_at", "id")`
- `epiasmeterevidence_revision_connection_fk`: `FOREIGN KEY (connection_revision_id, connection_id) REFERENCES metering_epiasconnectionrevision (id, connection_id) DEFERRABLE INITIALLY DEFERRED`
- `epiasmeterevidence_settlement_candidates_chk`: `CHECK ((jsonb_typeof("settlement_candidates") = 'array' AND NOT (jsonb_path_exists("settlement_candidates", 'strict $[*] ? (@.type() != "object" || @.directory != "settlement" || @.id.type() != "number" || @.id < 1 || @.name.type() != "string")'::jsonpath, '{}', true))))`
- `epiasmeterevidence_settlement_id_chk`: `CHECK (("settlement_plant_id" IS NULL OR "settlement_plant_id" >= 1))`
- `epiasmeterevidence_source_chk`: `CHECK ("source" IN ('migration_seed', 'activation', 'reconnect', 'scheduled_settlement', 'contradiction_resolution'))`
- `epiasmeterevidence_times_chk`: `CHECK (("effective_at" <= ("known_at") AND "observed_at" <= ("known_at")))`
- column check (name generated by PostgreSQL): `CHECK ("settlement_plant_id" >= 0)`

#### `metering_epiassnapshot`

- `epiassnapshot_attempt_chk`: `CHECK ("attempt" >= 1)`
- `epiassnapshot_connection_idx`: `INDEX ("connection_id", "target_date", "available_at")`
- `epiassnapshot_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_epiassnapshot_update()`
- `epiassnapshot_job_attempt_target_date_uniq`: `UNIQUE ("job_id", "attempt", "target_date")`
- `epiassnapshot_job_connection_configuration_fk`: `FOREIGN KEY (job_id, connection_id, configuration_id) REFERENCES metering_epiascollectionjob (id, connection_id, configuration_id) DEFERRABLE INITIALLY DEFERRED`
- `epiassnapshot_pub_idx`: `INDEX ("meter_publication_id")`
- `epiassnapshot_source_kind_chk`: `CHECK ("source_kind" IN ('realtime_generation', 'settlement_injection'))`
- column check (name generated by PostgreSQL): `CHECK ("attempt" >= 0)`

#### `metering_marketaccount`

- `marketaccount_last_call_chk`: `CHECK ("last_call" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan', 'realtime_directory', 'settlement_directory', 'realtime_generation', 'settlement_injection', 'day_ahead_price'))`
- `marketaccount_last_call_pair_chk`: `CHECK ((("last_call" = '' AND "last_call_status" = '') OR (NOT ("last_call" = '') AND NOT ("last_call_status" = ''))))`
- `marketaccount_last_call_status_chk`: `CHECK ("last_call_status"::text ~ '^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$')`
- `marketaccount_paired_lease_chk`: `CHECK ((("lease_expires_at" IS NULL AND "lease_token" IS NULL) OR ("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL)))`
- `marketaccount_singleton_chk`: `CHECK ("id" = 1)`
- column check (name generated by PostgreSQL): `CHECK ("work_id" >= 0)`

#### `metering_marketdispatchcleanup`

- `marketdispatchcleanup_key_uniq`: `UNIQUE ("kind", "work_id", "dispatched_at")`
- `marketdispatchcleanup_kind_chk`: `CHECK ("kind" IN ('collect_first_kgup', 'collect_official_publication', 'discover_first_kgup'))`
- column check (name generated by PostgreSQL): `CHECK ("work_id" >= 0)`

#### `metering_marketprice`

- `marketprice_publication_chk`: `CHECK ("publication" >= 1)`
- `marketprice_publication_uniq`: `UNIQUE ("series", "starts_at", "publication")`
- `marketprice_series_chk`: `CHECK ("series" IN ('day_ahead'))`
- column check (name generated by PostgreSQL): `CHECK ("publication" >= 0)`

#### `metering_marketpricefeed`

- `marketpricefeed_series_chk`: `CHECK ("series" IN ('day_ahead'))`
- `marketpricefeed_series_uniq`: `UNIQUE ("series")`

#### `metering_metercollection`

- `metercollection_active_idx`: `INDEX ("status", "last_served_at", "id")`
- `metercollection_blocked_chk`: `CHECK ((("block_reason" IN ('directory_omitted', 'directory_ambiguous', 'directory_contradiction') AND "status" = 'blocked_directory') OR (NOT ("status" = 'blocked_directory') AND "block_reason" = '')))`
- `metercollection_identity_chk`: `CHECK (("eic"::text ~ '^[A-Z0-9-]{16}$' AND "provider" = 'epias' AND "provider_plant_id" >= 1 AND "timezone_name" = 'Europe/Istanbul' AND NOT ("contract_version" = '')))`
- `metercollection_identity_uniq`: `UNIQUE ("provider", "source_kind", "timezone_name", "eic", "provider_plant_id", "public_scope_key", "contract_version")`
- `metercollection_source_kind_chk`: `CHECK ("source_kind" IN ('realtime_generation', 'settlement_injection'))`
- `metercollection_status_chk`: `CHECK ("status" IN ('active', 'stopped', 'blocked_directory'))`
- `metercollection_stopped_chk`: `CHECK ((("status" = 'stopped' AND "stopped_at" IS NOT NULL AND "stopped_reason"::text ~  E'\\S') OR (NOT ("status" = 'stopped') AND "stopped_at" IS NULL AND "stopped_reason" = '')))`
- column check (name generated by PostgreSQL): `CHECK ("provider_plant_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("state_version" >= 0)`

#### `metering_meteredition`

- `meteredition_coverage_chk`: `CHECK (("expected_hours" > 0 AND "reported_hours" <= ("expected_hours") AND (NOT "period_complete" OR "reported_hours" = ("expected_hours"))))`
- `meteredition_energy_unit_chk`: `CHECK ("energy_unit" IN ('MWh'))`
- `meteredition_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_meteredition_change()`
- `meteredition_key_chk`: `CHECK (("content_sha256"::text ~ '^[0-9a-f]{64}$' AND (("edition_key" = (COALESCE('content:', '') || COALESCE("content_sha256", '')) AND "supplied_revision" = '') OR (NOT ("supplied_revision" = '') AND "edition_key" = (COALESCE('supplied:', '') || COALESCE("supplied_revision", ''))))))`
- `meteredition_natural_key_uniq`: `UNIQUE ("provider", "product", "market_zone", "provider_identifier", "period_start", "period_end", "normalization_contract", "edition_key")`
- `meteredition_period_chk`: `CHECK (("period_end" > ("period_start") AND "provider_identifier" > 0 AND "wire_end_day" >= ("wire_start_day") AND NOT ("market_zone" = '') AND NOT ("normalization_contract" = '') AND ("product" = 'settlement_injection' OR "wire_end_day" = ("wire_start_day"))))`
- `meteredition_period_idx`: `INDEX ("provider", "product", "market_zone", "provider_identifier", "period_start", "period_end")`
- `meteredition_product_chk`: `CHECK ("product" IN ('realtime_generation', 'settlement_injection'))`
- `meteredition_provider_chk`: `CHECK ("provider" IN ('epias'))`
- column check (name generated by PostgreSQL): `CHECK ("expected_hours" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("reported_hours" >= 0)`

#### `metering_meterincident`

- `meterincident_fault_kind_chk`: `CHECK ("fault_kind" IN ('response_changed', 'invalid_pagination', 'identity_mismatch', 'response_too_large', 'unsafe_response', 'repair_exhausted', 'directory_omitted', 'directory_ambiguous', 'directory_contradiction', 'withdrawal_conflict'))`
- `meterincident_open_idx`: `INDEX ("resolved_at", "opened_at")`
- `meterincident_open_scope_uniq`: `UNIQUE INDEX ("collection_id", "period_id", "required_edition", "fault_kind") NULLS NOT DISTINCT WHERE "resolved_at" IS NULL`

#### `metering_meterperiod`

- `meterperiod_bounds_chk`: `CHECK ("period_end" >= ("period_start"))`
- `meterperiod_budget_chk`: `CHECK ("repair_nights_used" <= 3)`
- `meterperiod_collection_period_uniq`: `UNIQUE ("collection_id", "period_start", "period_end")`
- `meterperiod_coverage_state_chk`: `CHECK ("coverage_state" IN ('unknown', 'complete', 'partial', 'empty', 'withdrawn', 'unresolved_conflict'))`
- `meterperiod_repair_idx`: `INDEX ("collection_id", "coverage_state", "period_start")`
- column check (name generated by PostgreSQL): `CHECK ("missing_hours" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("next_generation" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("repair_nights_used" >= 0)`

#### `metering_meterpublication`

- `meterpublication_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_meterpublication_change()`
- `meterpublication_receipt_edition_fk`: `FOREIGN KEY (receipt_id, edition_id) REFERENCES metering_meterreceipt (id, edition_id) DEFERRABLE INITIALLY DEFERRED`

#### `metering_meterreceipt`

- `meterreceipt_call_chk`: `CHECK (("call_status"::text ~ '^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$' AND (("call_name" = '' AND "call_status" = '') OR (NOT ("call_status" = '') AND NOT ("call_name" = '')))))`
- `meterreceipt_call_name_chk`: `CHECK ("call_name" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan', 'realtime_directory', 'settlement_directory', 'realtime_generation', 'settlement_injection', 'day_ahead_price'))`
- `meterreceipt_candidate_chk`: `CHECK ((("candidate_content_sha256"::text ~ '^[0-9a-f]{64}$' AND "candidate_raw_items" IS NOT NULL AND "candidate_readings" IS NOT NULL AND "conflicting_edition_id" IS NOT NULL AND "outcome" IN ('quarantined_conflict', 'quarantined_destructive') AND NOT ("quarantine_reason" = '')) OR (NOT ("outcome" IN ('quarantined_conflict', 'quarantined_destructive')) AND "candidate_content_sha256" = '' AND "candidate_raw_items" IS NULL AND "candidate_readings" IS NULL AND "conflicting_edition_id" IS NULL AND "quarantine_reason" = '')))`
- `meterreceipt_edition_chk`: `CHECK ((("edition_id" IS NOT NULL AND "outcome" = 'admitted') OR (NOT ("outcome" = 'admitted') AND "edition_id" IS NULL)))`
- `meterreceipt_id_edition_uniq`: `UNIQUE ("id", "edition_id")`
- `meterreceipt_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_meterreceipt_change()`
- `meterreceipt_outcome_chk`: `CHECK ("outcome" IN ('admitted', 'quarantined_conflict', 'quarantined_destructive', 'invalid_response', 'interrupted', 'rate_limited', 'credentials_failed', 'transport_failed'))`
- column check (name generated by PostgreSQL): `CHECK ("http_status" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("page_count" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("received_item_count" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("retry_after_seconds" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("total_bytes" >= 0)`

#### `metering_meterrequest`

- `meterrequest_identity_chk`: `CHECK ((NOT ("endpoint" = '') AND (("directory_edition_ref" = '' AND "directory_matched_at" IS NULL AND "eic" = '') OR (NOT ("eic" = '') AND "directory_matched_at" IS NOT NULL))))`
- `meterrequest_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_meterrequest_change()`
- `meterrequest_period_chk`: `CHECK (("period_end" > ("period_start") AND "provider_identifier" > 0 AND "wire_end_day" >= ("wire_start_day") AND NOT ("market_zone" = '') AND NOT ("normalization_contract" = '') AND ("product" = 'settlement_injection' OR "wire_end_day" = ("wire_start_day"))))`
- `meterrequest_product_chk`: `CHECK ("product" IN ('realtime_generation', 'settlement_injection'))`
- `meterrequest_provider_chk`: `CHECK ("provider" IN ('epias'))`

#### `metering_meterrequirement`

- `meterrequirement_active_req_chk`: `CHECK (("status" = 'running' OR "active_meter_request_id" IS NULL))`
- `meterrequirement_due_idx`: `INDEX ("available_at", "id") WHERE "status" IN ('pending', 'running')`
- `meterrequirement_key_chk`: `CHECK (NOT ("check_key" = ''))`
- `meterrequirement_last_call_chk`: `CHECK ("last_call" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan', 'realtime_directory', 'settlement_directory', 'realtime_generation', 'settlement_injection', 'day_ahead_price'))`
- `meterrequirement_last_error_chk`: `CHECK ("last_error" IN ('', 'ok_complete', 'ok_partial', 'ok_empty', 'page_received', 'signed_in', 'rate_limited', 'credentials_missing', 'credentials_rejected', 'retry_window_expired', 'timeout', 'network', 'slow_body', 'http_5xx', 'http_4xx', 'invalid_pagination', 'response_changed', 'identity_mismatch', 'response_too_large', 'unsafe_response'))`
- `meterrequirement_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `meterrequirement_one_open_uniq`: `UNIQUE INDEX ("period_id") WHERE "status" IN ('pending', 'running')`
- `meterrequirement_period_key_uniq`: `UNIQUE ("period_id", "check_key")`
- `meterrequirement_reason_chk`: `CHECK ("reason" IN ('initial', 'reopen', 'nightly', 'repair', 'publication_recheck', 'withdrawal_recheck', 'incident_recheck'))`
- `meterrequirement_req_idx`: `INDEX ("active_meter_request_id") WHERE "active_meter_request_id" IS NOT NULL`
- `meterrequirement_status_chk`: `CHECK ("status" IN ('pending', 'running', 'completed', 'completed_partial', 'completed_empty', 'failed', 'superseded'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("generation" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("publication_checks" >= 0)`

#### `metering_metersend`

- `metersend_call_kind_chk`: `CHECK ("call_kind" IN ('sign_in', 'realtime_generation', 'settlement_injection'))`
- `metersend_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_metersend_change()`
- `metersend_page_chk`: `CHECK (("sequence" > 0 AND (("call_kind" = 'sign_in' AND "page_number" IS NULL AND "page_size" IS NULL) OR (NOT ("call_kind" = 'sign_in') AND "page_number" > 0 AND "page_number" IS NOT NULL AND ("page_size" IS NULL OR "page_size" > 0)))))`
- `metersend_request_page_uniq`: `UNIQUE INDEX ("request_id", "call_kind", "page_number") WHERE "page_number" IS NOT NULL`
- `metersend_request_sequence_uniq`: `UNIQUE ("request_id", "sequence")`
- column check (name generated by PostgreSQL): `CHECK ("page_number" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("page_size" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("sequence" >= 0)`

#### `metering_metersubscription`

- `metersubscription_col_idx`: `INDEX ("collection_id", "active")`
- `metersubscription_conn_run_kind_uniq`: `UNIQUE ("connection_id", "meter_period_start", "source_kind")`
- `metersubscription_entry_chk`: `CHECK (("entry_floor_day" <= ("entry_market_day") AND "meter_period_start" >= 1))`
- `metersubscription_source_kind_chk`: `CHECK ("source_kind" IN ('realtime_generation', 'settlement_injection'))`
- column check (name generated by PostgreSQL): `CHECK ("meter_period_start" >= 0)`

#### `metering_metertransmission`

- `metertransmission_arming_chk`: `CHECK ((("armed_at" IS NULL AND "claim_expires_at" IS NULL AND "status" IN ('reserved', 'abandoned_unsent', 'cancelled_unsent')) OR ("armed_at" IS NOT NULL AND "claim_expires_at" > ("armed_at") AND "claim_expires_at" IS NOT NULL AND "status" IN ('armed', 'expired_in_flight', 'settled'))))`
- `metertransmission_call_kind_chk`: `CHECK ("call_kind" IN ('data_page', 'sign_in'))`
- `metertransmission_expiry_chk`: `CHECK ((("expired_at" IS NOT NULL AND "status" = 'expired_in_flight') OR "status" = 'settled' OR (NOT ("status" = 'expired_in_flight') AND "expired_at" IS NULL)))`
- `metertransmission_lifecycle`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_meter_transmission()`
- `metertransmission_outcome_code_chk`: `CHECK ("outcome_code" IN ('', 'ok_complete', 'ok_partial', 'ok_empty', 'page_received', 'signed_in', 'rate_limited', 'credentials_missing', 'credentials_rejected', 'retry_window_expired', 'timeout', 'network', 'slow_body', 'http_5xx', 'http_4xx', 'invalid_pagination', 'response_changed', 'identity_mismatch', 'response_too_large', 'unsafe_response'))`
- `metertransmission_page_uniq`: `UNIQUE ("requirement_id", "generation", "call_kind", "page_number")`
- `metertransmission_result_chk`: `CHECK ((("settled_at" IS NOT NULL AND "status" = 'settled' AND NOT ("outcome_code" = '')) OR (NOT ("status" = 'settled') AND "http_status" IS NULL AND "outcome_code" = '' AND "settled_at" IS NULL AND "stored_receipt_id" IS NULL)))`
- `metertransmission_status_chk`: `CHECK ("status" IN ('reserved', 'armed', 'settled', 'expired_in_flight', 'cancelled_unsent', 'abandoned_unsent'))`
- column check (name generated by PostgreSQL): `CHECK ("generation" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("http_status" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("page_number" >= 0)`

#### `metering_meterwithdrawal`

- `meterwithdrawal_ed_eff_idx`: `INDEX ("edition_id", "effective_at")`
- `meterwithdrawal_idempotent_uniq`: `UNIQUE ("edition_id", "starts_at", "ends_at", "notice_reference", "notice_sha256")`
- `meterwithdrawal_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_meterwithdrawal_change()`
- `meterwithdrawal_notice_chk`: `CHECK (("ends_at" > ("starts_at") AND "notice_sha256"::text ~ '^[0-9a-f]{64}$' AND NOT ("reason" = '') AND NOT ("notice_reference" = '')))`
- `meterwithdrawal_period_guard`: `TRIGGER BEFORE INSERT FOR EACH ROW EXECUTE FUNCTION guard_meterwithdrawal_period()`

#### `metering_officialattempt`

- `officialattempt_last_call_chk`: `CHECK ("last_call" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan'))`
- `officialattempt_last_call_pair_chk`: `CHECK ((("last_call" = '' AND "last_call_status" = '') OR (NOT ("last_call" = '') AND NOT ("last_call_status" = ''))))`
- `officialattempt_last_call_status_chk`: `CHECK ("last_call_status"::text ~ '^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$')`
- `officialattempt_page_digests_chk`: `CHECK (jsonb_typeof("page_digests") = 'array')`
- `officialattempt_req_idx`: `INDEX ("request_id", "id" DESC)`
- `officialattempt_started_uniq`: `UNIQUE INDEX ("request_id") WHERE "status" = 'started'`
- `officialattempt_status_chk`: `CHECK ("status" IN ('started', 'succeeded', 'unpublished', 'partial', 'failed', 'contradiction', 'uncertain'))`
- column check (name generated by PostgreSQL): `CHECK ("organization_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("page_count" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("uevcb_id" >= 0)`

#### `metering_officialedition`

- `officialedition_coherence_proof_chk`: `CHECK ("coherence_proof" IN ('single_page', 'provider_revision', 'unproven_multipage'))`
- `officialedition_content_chk`: `CHECK (("content_sha256"::text ~ '^[0-9a-f]{64}$' AND "edition_number" >= 1 AND "page_count" >= 1))`
- `officialedition_identity_chk`: `CHECK ((NOT ("product" = 'plan') OR ("organization_id" >= 1 AND "organization_id" IS NOT NULL AND "uevcb_eic"::text ~ '^[A-Z0-9-]{16}$' AND "uevcb_id" >= 1 AND "uevcb_id" IS NOT NULL)))`
- `officialedition_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_officialedition_change()`
- `officialedition_number_uniq`: `UNIQUE ("scope_key", "edition_number")`
- `officialedition_page_digests_chk`: `CHECK (jsonb_typeof("page_digests") = 'array')`
- `officialedition_payload_chk`: `CHECK (jsonb_typeof("payload") = 'array')`
- `officialedition_product_chk`: `CHECK ("product" IN ('plant_list', 'units_by_plant', 'organization_list', 'units_by_org', 'unit_check', 'plan'))`
- `officialedition_proof_chk`: `CHECK ((("coherence_proof" = 'single_page' AND "page_count" = 1) OR ("coherence_proof" = 'unproven_multipage' AND "page_count" > 1 AND "provider_revision_token" = '') OR ("coherence_proof" = 'provider_revision' AND "page_count" > 1 AND NOT ("provider_revision_token" = ''))))`
- `officialedition_res_idx`: `INDEX ("resource_id", "target_date" DESC)`
- `officialedition_resource_chk`: `CHECK ((("product" = 'plan' AND "resource_id" IS NOT NULL) OR (NOT ("product" = 'plan') AND "resource_id" IS NULL)))`
- column check (name generated by PostgreSQL): `CHECK ("edition_number" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("organization_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("page_count" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("uevcb_id" >= 0)`

#### `metering_officialincident`

- `officialincident_count_chk`: `CHECK ("occurrence_count" >= 1)`
- `officialincident_details_chk`: `CHECK (jsonb_typeof("details") = 'object')`
- `officialincident_kind_chk`: `CHECK ("kind" IN ('response_changed', 'revision_conflict', 'identity_broken', 'collection_failed'))`
- `officialincident_last_call_chk`: `CHECK ("last_call" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan'))`
- `officialincident_last_call_pair_chk`: `CHECK ((("last_call" = '' AND "last_call_status" = '') OR (NOT ("last_call" = '') AND NOT ("last_call_status" = ''))))`
- `officialincident_last_call_status_chk`: `CHECK ("last_call_status"::text ~ '^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$')`
- `officialincident_lifecycle`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_officialincident_lifecycle()`
- `officialincident_open_idx`: `INDEX ("status", "last_seen_at" DESC)`
- `officialincident_open_uniq`: `UNIQUE INDEX ("scope_key", "kind") WHERE "status" = 'open'`
- `officialincident_product_chk`: `CHECK ("product" IN ('plant_list', 'units_by_plant', 'organization_list', 'units_by_org', 'unit_check', 'plan'))`
- `officialincident_res_idx`: `INDEX ("resource_id", "status")`
- `officialincident_resolution_chk`: `CHECK ((("resolved_at" IS NOT NULL AND "resolved_by_attempt_id" IS NOT NULL AND "resolved_by_edition_id" IS NOT NULL AND "status" = 'resolved') OR ("resolved_at" IS NULL AND "resolved_by_attempt_id" IS NULL AND "resolved_by_edition_id" IS NULL AND "status" = 'open')))`
- `officialincident_resource_chk`: `CHECK ((("product" = 'plan' AND "resource_id" IS NOT NULL) OR (NOT ("product" = 'plan') AND "resource_id" IS NULL)))`
- `officialincident_status_chk`: `CHECK ("status" IN ('open', 'resolved'))`
- column check (name generated by PostgreSQL): `CHECK ("occurrence_count" >= 0)`

#### `metering_officialinput`

- `officialinput_edition_uniq`: `UNIQUE ("receipt_id", "edition_id")`
- `officialinput_identity_chk`: `CHECK (("organization_id" >= 1 AND "uevcb_eic"::text ~ '^[A-Z0-9-]{16}$' AND "uevcb_id" >= 1))`
- `officialinput_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_officialinput_update()`
- `officialinput_unit_uniq`: `UNIQUE ("receipt_id", "uevcb_eic")`
- column check (name generated by PostgreSQL): `CHECK ("organization_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("uevcb_id" >= 0)`

#### `metering_officialreceipt`

- `officialreceipt_ed_idx`: `INDEX ("edition_id", "observed_at" DESC)`
- `officialreceipt_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_officialreceipt_change()`

#### `metering_officialrequest`

- `officialrequest_due_idx`: `INDEX ("status", "available_at", "id")`
- `officialrequest_key_idx`: `INDEX ("scope_key", "id" DESC)`
- `officialrequest_last_call_chk`: `CHECK ("last_call" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan'))`
- `officialrequest_last_call_pair_chk`: `CHECK ((("last_call" = '' AND "last_call_status" = '') OR (NOT ("last_call" = '') AND NOT ("last_call_status" = ''))))`
- `officialrequest_last_call_status_chk`: `CHECK ("last_call_status"::text ~ '^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$')`
- `officialrequest_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `officialrequest_open_scope_uniq`: `UNIQUE INDEX ("scope_key") WHERE "status" IN ('pending', 'running', 'awaiting_publication')`
- `officialrequest_product_chk`: `CHECK ("product" IN ('plant_list', 'units_by_plant', 'organization_list', 'units_by_org', 'unit_check', 'plan'))`
- `officialrequest_purpose_chk`: `CHECK ("purpose" IN ('daily', 'catalogue', 'recheck', 'history', 'repair', 'console'))`
- `officialrequest_res_idx`: `INDEX ("resource_id", "target_date")`
- `officialrequest_resource_chk`: `CHECK ((("product" = 'plan' AND "resource_id" IS NOT NULL) OR (NOT ("product" = 'plan') AND "resource_id" IS NULL)))`
- `officialrequest_scope_params_chk`: `CHECK (jsonb_typeof("scope_params") = 'object')`
- `officialrequest_status_chk`: `CHECK ("status" IN ('pending', 'running', 'succeeded', 'failed', 'superseded', 'awaiting_publication'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("automatic_returns" >= 0)`

#### `metering_officialresource`

- `officialresource_eic_idx`: `INDEX ("uevcb_eic")`
- `officialresource_hint_chk`: `CHECK ((("last_identity_date" IS NULL AND "last_org_id" IS NULL AND "last_uevcb_id" IS NULL) OR ("last_identity_date" IS NOT NULL AND "last_org_id" >= 1 AND "last_org_id" IS NOT NULL AND "last_uevcb_id" >= 1 AND "last_uevcb_id" IS NOT NULL)))`
- `officialresource_identity_chk`: `CHECK (("revision" >= 1 AND "uevcb_eic"::text ~ '^[A-Z0-9-]{16}$'))`
- `officialresource_reopen_chk`: `CHECK ((("reopen_origin" = '' AND "reopen_reason" = '' AND "reopened_at" IS NULL AND "reopened_by_id" IS NULL) OR ("reopen_origin" = 'subscriber' AND "reopen_reason" = '' AND "reopened_at" IS NOT NULL AND "reopened_by_id" IS NULL) OR ("reopen_origin" = 'operator' AND "reopen_reason"::text ~  E'\\S' AND "reopened_at" IS NOT NULL AND "reopened_by_id" IS NOT NULL)))`
- `officialresource_reopen_origin_chk`: `CHECK ("reopen_origin" IN ('', 'operator', 'subscriber'))`
- `officialresource_scope_uniq`: `UNIQUE ("provider", "market_zone", "contract_version", "uevcb_eic")`
- `officialresource_state_chk`: `CHECK ("state" IN ('active', 'stopped'))`
- `officialresource_state_idx`: `INDEX ("state", "id")`
- `officialresource_stop_chk`: `CHECK ((("state" = 'active' AND "stop_reason" = '' AND "stopped_at" IS NULL AND "stopped_by_id" IS NULL) OR ("state" = 'stopped' AND "stop_reason"::text ~  E'\\S' AND "stopped_at" IS NOT NULL AND "stopped_by_id" IS NOT NULL)))`
- column check (name generated by PostgreSQL): `CHECK ("last_org_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("last_uevcb_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `metering_officialschedulebasis`

- `officialschedulebasis_date_idx`: `INDEX ("mapping_id", "starts_on" DESC, "confirmed_at" DESC)`
- `officialschedulebasis_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_officialschedulebasis_update()`
- `officialschedulebasis_measurement_basis_chk`: `CHECK ("measurement_basis" IN ('net_export', 'ac_generation'))`

#### `metering_officialschedulehour`

- `officialschedulehour_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_officialschedulehour_update()`
- `officialschedulehour_interval_start_chk`: `CHECK (MOD(EXTRACT(EPOCH FROM "interval_start" AT TIME ZONE 'UTC'), 3600) = 0.0)`
- `officialschedulehour_planned_mwh_chk`: `CHECK (("planned_mwh" >= 0 AND "planned_mwh" < 1E+9))`
- `officialschedulehour_snapshot_start_uniq`: `UNIQUE ("snapshot_id", "interval_start")`

#### `metering_officialschedulejob`

- `officialschedulejob_capacity_chk`: `CHECK ((("capacity_refused_at" IS NULL AND "capacity_refused_capacity_id" IS NULL AND "capacity_refused_configuration_id" IS NULL) OR ("capacity_refused_at" IS NOT NULL AND "capacity_refused_capacity_id" IS NOT NULL AND "capacity_refused_configuration_id" IS NOT NULL)))`
- `officialschedulejob_due_idx`: `INDEX ("available_at", "id") WHERE "status" IN ('pending', 'running')`
- `officialschedulejob_last_call_chk`: `CHECK ("last_call" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan'))`
- `officialschedulejob_last_call_pair_chk`: `CHECK ((("last_call" = '' AND "last_call_status" = '') OR (NOT ("last_call" = '') AND NOT ("last_call_status" = ''))))`
- `officialschedulejob_last_call_status_chk`: `CHECK ("last_call_status"::text ~ '^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$')`
- `officialschedulejob_last_error_chk`: `CHECK ("last_error" IN ('', 'capacity_refused', 'retry_window_expired', 'attempts_exhausted', 'epias_provider_failure', 'epias_credentials_missing', 'epias_credentials_rejected', 'unpublished_data', 'partial_data', 'epias_response_changed'))`
- `officialschedulejob_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `officialschedulejob_mapping_day_uniq`: `UNIQUE ("mapping_id", "target_date")`
- `officialschedulejob_status_chk`: `CHECK ("status" IN ('pending', 'running', 'succeeded', 'failed', 'superseded', 'awaiting_publication'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("automatic_returns" >= 0)`

#### `metering_officialschedulemapping`

- `officialschedulemapping_ends_before_chk`: `CHECK (("ends_before" IS NULL OR "ends_before" > ("starts_on")))`
- `officialschedulemapping_identity_guard`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_officialschedulemapping_identity()`
- `officialschedulemapping_measurement_basis_chk`: `CHECK ("measurement_basis" IN ('net_export', 'ac_generation'))`
- `officialschedulemapping_plant_period_excl`: `EXCLUDE USING GIST ("plant_id" WITH =, "source" WITH =, (DATERANGE("starts_on", "ends_before", '[)')) WITH &&) WHERE ("revoked_at" IS NULL)`
- `officialschedulemapping_provenance_chk`: `CHECK (((("plant_eic" IS NULL OR "plant_eic" = '' OR "plant_eic"::text ~ '^[A-Z0-9-]{16}$') AND "connection_revision_id" IS NULL AND "pms_plant_id" IS NULL AND "source" = 'manual' AND "verified_revision_id" IS NULL) OR ("catalogue_contradicted_on" IS NULL AND "configured_by_id" IS NULL AND "connection_revision_id" IS NOT NULL AND "measurement_basis" IS NULL AND "plant_eic" IS NOT NULL AND "plant_eic"::text ~ '^[A-Z0-9-]{16}$' AND "pms_plant_id" >= 1 AND "pms_plant_id" IS NOT NULL AND "source" = 'epias_pms' AND "verified_revision_id" IS NOT NULL)))`
- `officialschedulemapping_revoked_by_chk`: `CHECK (("revoked_by_id" IS NULL OR "revoked_at" IS NOT NULL))`
- `officialschedulemapping_source_chk`: `CHECK ("source" IN ('manual', 'epias_pms'))`
- column check (name generated by PostgreSQL): `CHECK ("pms_plant_id" >= 0)`

#### `metering_officialschedulesnapshot`

- `officialschedulesnapshot_content_sha256_chk`: `CHECK ("content_sha256"::text ~ '^[0-9a-f]{64}$')`
- `officialschedulesnapshot_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_officialschedulesnapshot_update()`

#### `metering_officialscheduleunit`

- `officialscheduleunit_identity_chk`: `CHECK (("organization_id" >= 1 AND "uevcb_eic"::text ~ '^[A-Z0-9-]{16}$' AND "uevcb_id" >= 1))`
- `officialscheduleunit_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_officialscheduleunit_update()`
- `officialscheduleunit_mapping_eic_uniq`: `UNIQUE ("mapping_id", "uevcb_eic")`
- `officialscheduleunit_mapping_id_uniq`: `UNIQUE ("mapping_id", "uevcb_id")`
- column check (name generated by PostgreSQL): `CHECK ("organization_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("uevcb_id" >= 0)`

#### `metering_officialsubscription`

- `officialsubscription_active_chk`: `CHECK ((("active" AND "deactivated_at" IS NULL) OR (NOT "active" AND "deactivated_at" IS NOT NULL)))`
- `officialsubscription_pair_uniq`: `UNIQUE ("mapping_id", "resource_id")`
- `officialsubscription_res_idx`: `INDEX ("resource_id", "active")`

#### `metering_plantcodeproposal`

- `plantcodeproposal_accepted_chk`: `CHECK ((("accepted_at" IS NULL AND "accepted_by_id" IS NULL AND "accepted_origin" = '' AND "accepted_realtime_id" IS NULL AND "accepted_version" = '') OR ("accepted_at" IS NOT NULL AND "accepted_by_id" IS NOT NULL AND NOT ("accepted_origin" = '') AND ("accepted_version"::text ~ '^[0-9a-f]{64}$' OR ("accepted_version" = '' AND "restored_from_id" IS NOT NULL)) AND ("retired_at" IS NOT NULL OR ("accepted_realtime_id" IS NOT NULL AND "offer_realtime_id" IS NOT NULL)))))`
- `plantcodeproposal_accepted_origin_chk`: `CHECK ("accepted_origin" IN ('', 'workspace', 'support_visit', 'platform', 'system'))`
- `plantcodeproposal_accepted_proof_chk`: `CHECK ((("accepted_eic" = '' AND "accepted_realtime_id" IS NULL AND "accepted_registered_name" = '' AND "accepted_settlement_id" IS NULL) OR ("accepted_eic" = ("eic") AND "accepted_realtime_id" >= 1 AND "accepted_realtime_id" IS NOT NULL AND "accepted_registered_name"::text ~  E'\\S' AND ("accepted_settlement_id" IS NULL OR "accepted_settlement_id" >= 1))))`
- `plantcodeproposal_connected_revision_chk`: `CHECK ((("connected_revision" >= 1 AND "connected_revision" IS NOT NULL AND "resolution" = 'connected') OR (NOT ("resolution" = 'connected') AND "connected_revision" IS NULL)))`
- `plantcodeproposal_due_idx`: `INDEX ("available_at", "id") WHERE (NOT "manual_only" AND "outcome" = 'pending' AND "retired_at" IS NULL)`
- `plantcodeproposal_eic_chk`: `CHECK ("eic"::text ~ '^[A-Z0-9-]{16}$')`
- `plantcodeproposal_matched_plant_chk`: `CHECK ((NOT ("outcome" = 'matched') OR ("provider_plant_id" >= 1 AND "provider_plant_id" IS NOT NULL)))`
- `plantcodeproposal_offer_chk`: `CHECK ((("offer_realtime_id" IS NULL AND "offer_registered_name" = '' AND "offer_settlement_id" IS NULL) OR ("offer_realtime_id" >= 1 AND "offer_realtime_id" IS NOT NULL AND "offer_registered_name"::text ~  E'\\S' AND ("offer_settlement_id" IS NULL OR "offer_settlement_id" >= 1))))`
- `plantcodeproposal_open_plant_uniq`: `UNIQUE INDEX ("plant_id") WHERE "retired_at" IS NULL`
- `plantcodeproposal_operator_verified_chk`: `CHECK ((NOT "operator_verified" OR ("manual_error" = '' AND "provider_plant_id" IS NOT NULL)))`
- `plantcodeproposal_origin_chk`: `CHECK ("origin" IN ('', 'workspace', 'support_visit', 'platform', 'system'))`
- `plantcodeproposal_outcome_chk`: `CHECK ("outcome" IN ('pending', 'matched', 'not_found', 'ambiguous'))`
- `plantcodeproposal_proposed_chk`: `CHECK ((("origin" = '' AND "proposed_at" IS NULL AND "proposed_by_id" IS NULL) OR ("proposed_at" IS NOT NULL AND "proposed_by_id" IS NOT NULL AND NOT ("origin" = ''))))`
- `plantcodeproposal_resolution_chk`: `CHECK ("resolution" IN ('', 'connected', 'withdrawn', 'replaced', 'superseded'))`
- `plantcodeproposal_retired_resolution_chk`: `CHECK ((("resolution" = '' AND "retired_at" IS NULL) OR ("retired_at" IS NOT NULL AND NOT ("resolution" = ''))))`
- column check (name generated by PostgreSQL): `CHECK ("accepted_realtime_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("accepted_settlement_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("connected_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("offer_realtime_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("offer_settlement_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("provider_plant_id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("settlement_plant_id" >= 0)`

#### `metering_schedulediscoveryjob`

- `schedulediscoveryjob_due_idx`: `INDEX ("available_at", "id") WHERE "status" IN ('pending', 'running')`
- `schedulediscoveryjob_last_call_chk`: `CHECK ("last_call" IN ('', 'sign_in', 'plant_list', 'units_by_plant', 'units_by_org', 'organization_list', 'unit_check', 'plan', 'realtime_directory', 'settlement_directory', 'realtime_generation', 'settlement_injection', 'day_ahead_price'))`
- `schedulediscoveryjob_last_call_pair_chk`: `CHECK ((("last_call" = '' AND "last_call_status" = '') OR (NOT ("last_call" = '') AND NOT ("last_call_status" = ''))))`
- `schedulediscoveryjob_last_call_status_chk`: `CHECK ("last_call_status"::text ~ '^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$')`
- `schedulediscoveryjob_last_error_chk`: `CHECK ("last_error" IN ('', 'unmatched', 'ambiguous', 'mapping_changed', 'provider_failure', 'credentials_unavailable', 'revoked'))`
- `schedulediscoveryjob_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `schedulediscoveryjob_status_chk`: `CHECK ("status" IN ('pending', 'running', 'succeeded', 'failed', 'superseded', 'awaiting_publication'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`

#### `metering_scheduleknowledge`

- `scheduleknowledge_avail_idx`: `INDEX ("plant_id", "available_at", "sequence")`
- `scheduleknowledge_available_at_chk`: `CHECK (("available_at" IS NULL OR "available_at" >= ("recorded_at")))`
- `scheduleknowledge_eic_chk`: `CHECK (("comparison_eic" IS NULL OR "comparison_eic" = '' OR "comparison_eic"::text ~ '^[A-Z0-9-]{16}$'))`
- `scheduleknowledge_immutable`: `TRIGGER BEFORE INSERT OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_scheduleknowledge_immutable()`
- `scheduleknowledge_pend_idx`: `INDEX ("plant_id", "sequence") WHERE "available_at" IS NULL`
- `scheduleknowledge_plant_seq_uniq`: `UNIQUE ("plant_id", "sequence")`
- `scheduleknowledge_sequence_chk`: `CHECK ("sequence" >= 1)`
- column check (name generated by PostgreSQL): `CHECK ("sequence" >= 0)`

#### `metering_schedulereceipt`

- `schedulereceipt_completeness_chk`: `CHECK ("completeness" IN ('complete', 'incomplete'))`
- `schedulereceipt_day_idx`: `INDEX ("mapping_id", "target_date", "completeness", "retrieved_at")`
- `schedulereceipt_edition_chk`: `CHECK ((("proof_kind" = 'attested_edition' AND "proof_edition"::text ~  E'\\S') OR (NOT ("proof_kind" = 'attested_edition') AND "proof_edition" = '')))`
- `schedulereceipt_evidence_chk`: `CHECK ((("completeness" = 'complete' AND "content_sha256"::text ~ '^[0-9a-f]{64}$' AND (("outcome" = 'coherent' AND "proof_kind" IN ('single_response', 'attested_edition') AND "snapshot_id" IS NOT NULL) OR ("outcome" = 'withheld' AND "proof_kind" = 'unproven'))) OR ("completeness" = 'incomplete' AND "outcome" = 'partial' AND "proof_kind" = 'unproven' AND "snapshot_id" IS NULL AND NOT "unchanged")))`
- `schedulereceipt_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_schedulereceipt_update()`
- `schedulereceipt_knowledge_day_uniq`: `UNIQUE ("knowledge_id", "mapping_id", "target_date")`
- `schedulereceipt_outcome_chk`: `CHECK ("outcome" IN ('coherent', 'withheld', 'partial'))`
- `schedulereceipt_proof_kind_chk`: `CHECK ("proof_kind" IN ('single_response', 'attested_edition', 'unproven'))`

#### `metering_schedulestate`

- `schedulestate_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_schedulestate_update()`
- `schedulestate_knowledge_map_uniq`: `UNIQUE ("knowledge_id", "mapping_id")`
- `schedulestate_mapping_idx`: `INDEX ("mapping_id", "knowledge_id")`
- `schedulestate_vetoed_chk`: `CHECK ((NOT "vetoed" OR "revoked_at" IS NOT NULL))`
- column check (name generated by PostgreSQL): `CHECK ("pms_plant_id" >= 0)`

## hosted_weather (`pyracast.hosted_weather`)

```mermaid
erDiagram
    hosted_weather_hostedrun {
        bigint id PK
        varchar_30 model
        varchar_10 kind
        timestamp_with_time_zone run_time "nullable"
        timestamp_with_time_zone first_hour
        smallint hour_count
        numeric_5_2 latitude
        numeric_5_2 longitude
        varchar_4 mode
        double_precision cell_latitude
        double_precision cell_longitude
        double_precision elevation_m
        double_precision_array ghi
        double_precision_array dni
        double_precision_array dhi
        double_precision_array temperature_2m
        double_precision_array wind_speed_10m
        jsonb request
        timestamp_with_time_zone fetched_at
        varchar_64 sha256
        smallint version
    }
    hosted_weather_hostedrunavailability {
        bigint run_id PK, FK "references hosted_weather_hostedrun.id"
        timestamp_with_time_zone available_at
    }
    hosted_weather_hostedrunevidence {
        bigint run_id PK, FK "references hosted_weather_hostedrun.id"
        smallint contract_version
        varchar_64 contract_sha256
        jsonb contract
        jsonb domain_evidence
        varchar_64 provenance_sha256
        timestamp_with_time_zone received_at "nullable"
        boolean legacy
        varchar_18 ghi_mask
        varchar_18 dni_mask
        varchar_18 dhi_mask
        varchar_18 temperature_2m_mask
        varchar_18 wind_speed_10m_mask
    }
    hosted_weather_hostedrunrecheck {
        bigint id PK
        numeric_5_2 latitude
        numeric_5_2 longitude
        varchar_4 mode
        varchar_30 model
        varchar_10 kind
        timestamp_with_time_zone first_hour
        timestamp_with_time_zone recorded_at "nullable"
        varchar_64 contract_sha256
        timestamp_with_time_zone active_claim_expires_at "nullable"
        uuid active_claim_token "nullable"
        varchar_28 cause
        timestamp_with_time_zone due_at "nullable"
        smallint last_attempted_version "nullable"
        timestamp_with_time_zone last_confirmed_fetched_at "nullable"
        integer last_validated_generation
        varchar_28 last_validated_outcome
        integer next_generation
        timestamp_with_time_zone recovery_observed_at "nullable"
        timestamp_with_time_zone retry_after_until "nullable"
    }
    hosted_weather_hostedrunwithdrawal {
        bigint run_id PK, FK "references hosted_weather_hostedrun.id"
        timestamp_with_time_zone withdrawn_at
        varchar_500 reason
        varchar_32 replacement_state
        integer actor_id FK "references auth_user.id"
    }
    hosted_weather_morningopportunity {
        bigint id PK
        numeric_5_2 latitude
        numeric_5_2 longitude
        varchar_4 mode
        varchar_64 feed_contract_sha256
        varchar_64 timezone
        timestamp_with_time_zone reference_at
        timestamp_with_time_zone check_at
        timestamp_with_time_zone available_at
        timestamp_with_time_zone created_at
        varchar_10 status
        integer attempts
        boolean paid_budget_spent
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        timestamp_with_time_zone started_at "nullable"
        timestamp_with_time_zone snapshot_at "nullable"
        timestamp_with_time_zone sealed_at "nullable"
        jsonb weather_ids "nullable"
        jsonb runs "nullable"
        jsonb outcomes "nullable"
        boolean key_refused
        timestamp_with_time_zone blocked_until "nullable"
        boolean all_gates_settled "nullable"
    }
    hosted_weather_satellitelightday {
        bigint id PK
        numeric_5_2 latitude
        numeric_5_2 longitude
        date utc_date
        jsonb ghi_wm2
        double_precision cell_latitude
        double_precision cell_longitude
        jsonb request
        timestamp_with_time_zone fetched_at
    }
    hosted_weather_weatheracquisitionconflict {
        bigint attempt_id PK, FK "references hosted_weather_weatherpurchaseattempt.id"
        varchar_24 conflict_kind
        smallint hour_count
        double_precision cell_latitude
        double_precision cell_longitude
        double_precision elevation_m
        double_precision_array ghi
        double_precision_array dni
        double_precision_array dhi
        double_precision_array temperature_2m
        double_precision_array wind_speed_10m
        jsonb request
        varchar_64 contract_sha256
        jsonb domain_evidence
        varchar_64 sha256
        varchar_64 provenance_sha256
        timestamp_with_time_zone fetched_at
        timestamp_with_time_zone received_at
    }
    hosted_weather_weatherarchivefloor {
        bigint id PK
        varchar_4 mode
        varchar_30 model
        varchar_10 kind
        varchar_10 status
        date floor_utc "nullable"
        varchar_24 evidence_kind
        varchar_240 evidence_reference
        timestamp_with_time_zone verified_at "nullable"
        bigint revision
    }
    hosted_weather_weatherdiscoverycursor {
        smallint id PK
        bigint last_key
    }
    hosted_weather_weatherextensionday {
        bigint id PK
        numeric_5_2 latitude
        numeric_5_2 longitude
        varchar_4 mode
        varchar_30 model
        varchar_10 kind
        timestamp_with_time_zone first_hour
        date day
        varchar_20 status
        varchar_64 resolved_contract_sha256
        timestamp_with_time_zone recorded_at
        timestamp_with_time_zone resolved_at "nullable"
        bigint last_attempt_id FK "nullable; references hosted_weather_weatherpurchaseattempt.id"
        bigint resolved_run_id FK "nullable; references hosted_weather_hostedrun.id"
    }
    hosted_weather_weatherextensionspan {
        bigint id PK
        numeric_5_2 latitude
        numeric_5_2 longitude
        varchar_4 mode
        date first_day
        date until_day
        timestamp_with_time_zone admitted_at
    }
    hosted_weather_weatherfeed {
        bigint id PK
        numeric_5_2 latitude
        numeric_5_2 longitude
        varchar_4 mode
        varchar_64 contract_sha256
        varchar_64 timezone
        timestamp_with_time_zone opened_at
        date entry_first_day
        date entry_until_day
        timestamp_with_time_zone recent_entry_complete_at "nullable"
        timestamp_with_time_zone entry_complete_at "nullable"
        timestamp_with_time_zone forward_cursor
        timestamp_with_time_zone next_work_at "nullable"
        smallint next_work_tier "nullable"
        boolean entry_limit_reached
        date repair_limit_month "nullable"
        bigint stop_generation
        timestamp_with_time_zone stopped_at "nullable"
        timestamp_with_time_zone last_served_at "nullable"
        varchar_7 pending_attempt_bucket
        uuid pending_attempt_token "nullable"
        boolean pending_attempt_trial
        boolean pending_attempt_recheck
        timestamp_with_time_zone pending_attempt_prev_trial_at "nullable"
        varchar_10 status
        varchar_24 stop_reason
        smallint failures
        smallint no_data_count
        timestamp_with_time_zone next_trial_at "nullable"
        timestamp_with_time_zone next_attempt_at "nullable"
        timestamp_with_time_zone dispatched_at "nullable"
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        integer attempts
        integer entry_remaining_items "nullable"
        boolean pending_attempt_is_extension
    }
    hosted_weather_weathergridchange {
        bigint id PK
        timestamp_with_time_zone detected_at
        bigint after_id FK "references hosted_weather_hostedrunevidence.run_id"
        bigint before_id FK "references hosted_weather_hostedrunevidence.run_id"
    }
    hosted_weather_weathergriddisposition {
        bigint change_id PK, FK "references hosted_weather_weathergridchange.id"
        varchar_32 reason
        timestamp_with_time_zone reviewed_at
        integer actor_id FK "references auth_user.id"
    }
    hosted_weather_weatherhistorysettings {
        smallint key PK
        integer calls_per_month
        integer calls_per_point_entry
        integer calls_per_point_repair_month
        varchar_20 monthly_guard_review
    }
    hosted_weather_weatherincident {
        bigint id PK
        varchar_32 kind
        varchar_32 scope
        varchar_160 scope_key
        integer credential_generation "nullable"
        varchar_16 endpoint
        varchar_16 exchange_kind
        varchar_64 contract_sha256
        numeric_5_2 point_latitude "nullable"
        numeric_5_2 point_longitude "nullable"
        varchar_48 model
        numeric_16_4 observed_weight "nullable"
        boolean site_scoped_origin
        bigint generation
        varchar_12 status
        timestamp_with_time_zone opened_at
        timestamp_with_time_zone last_observed_at
        timestamp_with_time_zone resolved_at "nullable"
        varchar_40 resolution_evidence_kind
        varchar_200 resolution_reference
        timestamp_with_time_zone resolution_evidence_at "nullable"
        varchar_300 remedy_note
        bigint trigger_receipt_id FK "nullable; references hosted_weather_weatherreceipt.id"
        bigint service_id FK "references hosted_weather_weatherservice.id"
    }
    hosted_weather_weatherperiod {
        bigint id PK
        timestamp_with_time_zone starts_at
        timestamp_with_time_zone ends_at
        integer opening_calls
        numeric_16_4 opening_weight
        numeric_16_4 opening_lag_buffer
        boolean opening_verified
        timestamp_with_time_zone opening_evidence_at "nullable"
        varchar_200 opening_reference
        integer ops_calls
        numeric_16_4 ops_weight
        numeric_16_4 ops_reported_weight
        integer non_ops_calls
        numeric_16_4 non_ops_weight
        numeric_16_4 non_ops_reported_weight
        integer ambiguous_calls
        numeric_16_4 ambiguous_weight
        bigint service_id FK "references hosted_weather_weatherservice.id"
    }
    hosted_weather_weatherpointrepairallowance {
        bigint id PK
        numeric_5_2 latitude
        numeric_5_2 longitude
        varchar_4 mode
        date month
        integer calls
    }
    hosted_weather_weatherpointspend {
        bigint id PK
        numeric_5_2 latitude
        numeric_5_2 longitude
        varchar_4 mode
        integer entry_calls
        timestamp_with_time_zone extension_complete_at "nullable"
        smallint extension_failures
        timestamp_with_time_zone extension_last_served_at "nullable"
        boolean extension_limit_reached
        date extension_monthly_blocked_month "nullable"
        timestamp_with_time_zone extension_next_attempt_at "nullable"
        timestamp_with_time_zone extension_next_trial_at "nullable"
        timestamp_with_time_zone extension_next_work_at "nullable"
        smallint extension_no_data_count
        date extension_repair_limit_month "nullable"
        bigint extension_revision
        varchar_10 extension_status
        bigint extension_stop_generation
        varchar_24 extension_stop_reason
        timestamp_with_time_zone extension_stopped_at "nullable"
    }
    hosted_weather_weatherpurchaseattempt {
        bigint id PK
        uuid token UK
        integer generation
        smallint target_version
        varchar_10 buyer
        varchar_10 purpose
        timestamp_with_time_zone opportunity_at
        timestamp_with_time_zone slot_at "nullable"
        varchar_20 status
        timestamp_with_time_zone reserved_at
        timestamp_with_time_zone claim_expires_at
        timestamp_with_time_zone armed_at "nullable"
        timestamp_with_time_zone expired_at "nullable"
        timestamp_with_time_zone received_at "nullable"
        timestamp_with_time_zone settled_at "nullable"
        date debit_month "nullable"
        timestamp_with_time_zone charge_refunded_at "nullable"
        varchar_28 outcome
        varchar_24 refusal_reason_class
        timestamp_with_time_zone retry_after_until "nullable"
        varchar_24 quality_decision
        bigint item_id FK "references hosted_weather_hostedrunrecheck.id"
        bigint stored_run_id FK "nullable; references hosted_weather_hostedrun.id"
    }
    hosted_weather_weatherreceipt {
        bigint id PK
        uuid token UK
        integer credential_generation
        date utc_date
        varchar_20 usage_class
        varchar_24 purpose
        varchar_16 endpoint
        varchar_16 exchange_kind
        boolean site_scoped
        numeric_5_2 point_latitude "nullable"
        numeric_5_2 point_longitude "nullable"
        varchar_4 point_mode
        varchar_12 charge_bucket
        date debit_month "nullable"
        numeric_16_4 estimated_weight
        numeric_16_4 reported_weight "nullable"
        numeric_16_4 billed_weight
        varchar_20 reported_cost_status
        varchar_20 status
        boolean possible_transmission
        varchar_64 outcome
        smallint http_status "nullable"
        boolean processing_released
        boolean charge_refunded
        boolean weight_reconciled
        timestamp_with_time_zone reserved_at "nullable"
        timestamp_with_time_zone expires_at "nullable"
        timestamp_with_time_zone armed_at "nullable"
        timestamp_with_time_zone processing_released_at "nullable"
        timestamp_with_time_zone settled_at "nullable"
        timestamp_with_time_zone refunded_at "nullable"
        timestamp_with_time_zone weight_reconciled_at "nullable"
        bigint attempt_id FK, UK "nullable; references hosted_weather_weatherpurchaseattempt.id"
        bigint period_id FK "nullable; references hosted_weather_weatherperiod.id"
        bigint service_id FK "references hosted_weather_weatherservice.id"
        bigint terms_id FK "references hosted_weather_weatherterms.id"
    }
    hosted_weather_weatherservice {
        bigint id PK
        varchar_5 mode UK
        integer credential_generation
        varchar_64 credential_fingerprint
        varchar_120 credential_deployment_ref
        timestamp_with_time_zone credential_attested_at "nullable"
        boolean admission_paused
        timestamp_with_time_zone rate_limited_until "nullable"
        numeric_16_4 unverified_opening_weight "nullable"
        bigint incident_sequence
        bigint revision
        bigint active_terms_id FK "nullable; references hosted_weather_weatherterms.id"
    }
    hosted_weather_weatherterms {
        bigint id PK
        integer version
        numeric_16_4 monthly_allowance "nullable"
        numeric_5_4 operations_reserve_fraction
        varchar_20 reset_kind
        smallint reset_day "nullable"
        smallint reset_hour_utc "nullable"
        varchar_64 reset_timezone
        smallint max_processing_slots
        integer max_pending_queue
        integer free_per_minute "nullable"
        integer free_per_hour "nullable"
        integer free_per_day "nullable"
        jsonb weight_rules
        boolean verified
        varchar_200 evidence_reference
        timestamp_with_time_zone effective_from
        timestamp_with_time_zone recorded_at
        bigint service_id FK "references hosted_weather_weatherservice.id"
    }
    hosted_weather_weatherusage {
        bigint id PK
        date utc_date
        varchar_20 usage_class
        integer calls
        numeric_16_4 billed_weight
        numeric_16_4 reported_weight
        integer ambiguous_calls
        numeric_16_4 ambiguous_weight
        bigint service_id FK "references hosted_weather_weatherservice.id"
    }
    hosted_weather_hostedrun ||--o| hosted_weather_hostedrunavailability : "run_id"
    hosted_weather_hostedrun ||--o| hosted_weather_hostedrunevidence : "run_id"
    hosted_weather_hostedrun ||--o| hosted_weather_hostedrunwithdrawal : "run_id"
    auth_user ||--o{ hosted_weather_hostedrunwithdrawal : "actor_id"
    hosted_weather_weatherpurchaseattempt ||--o| hosted_weather_weatheracquisitionconflict : "attempt_id"
    hosted_weather_weatherpurchaseattempt |o--o{ hosted_weather_weatherextensionday : "last_attempt_id"
    hosted_weather_hostedrun |o--o{ hosted_weather_weatherextensionday : "resolved_run_id"
    hosted_weather_hostedrunevidence ||--o{ hosted_weather_weathergridchange : "after_id"
    hosted_weather_hostedrunevidence ||--o{ hosted_weather_weathergridchange : "before_id"
    hosted_weather_weathergridchange ||--o| hosted_weather_weathergriddisposition : "change_id"
    auth_user ||--o{ hosted_weather_weathergriddisposition : "actor_id"
    hosted_weather_weatherreceipt |o--o{ hosted_weather_weatherincident : "trigger_receipt_id"
    hosted_weather_weatherservice ||--o{ hosted_weather_weatherincident : "service_id"
    hosted_weather_weatherservice ||--o{ hosted_weather_weatherperiod : "service_id"
    hosted_weather_hostedrunrecheck ||--o{ hosted_weather_weatherpurchaseattempt : "item_id"
    hosted_weather_hostedrun |o--o{ hosted_weather_weatherpurchaseattempt : "stored_run_id"
    hosted_weather_weatherpurchaseattempt |o--o| hosted_weather_weatherreceipt : "attempt_id"
    hosted_weather_weatherperiod |o--o{ hosted_weather_weatherreceipt : "period_id"
    hosted_weather_weatherservice ||--o{ hosted_weather_weatherreceipt : "service_id"
    hosted_weather_weatherterms ||--o{ hosted_weather_weatherreceipt : "terms_id"
    hosted_weather_weatherterms |o--o{ hosted_weather_weatherservice : "active_terms_id"
    hosted_weather_weatherservice ||--o{ hosted_weather_weatherterms : "service_id"
    hosted_weather_weatherservice ||--o{ hosted_weather_weatherusage : "service_id"
```

### Constraints and indexes

#### `hosted_weather_hostedrun`

- `hostedrun_cycle_chk`: `CHECK ((("kind" = 'single_run' AND MOD(EXTRACT(EPOCH FROM "first_hour"), 21600) = 0) OR (NOT ("kind" = 'single_run') AND MOD(EXTRACT(EPOCH FROM "first_hour"), 86400) = 0)))`
- `hostedrun_dhi_chk`: `CHECK ((cardinality("dhi") = ("hour_count") AND array_ndims("dhi") = 1 AND array_lower("dhi", 1) = 1))`
- `hostedrun_dni_chk`: `CHECK ((cardinality("dni") = ("hour_count") AND array_ndims("dni") = 1 AND array_lower("dni", 1) = 1))`
- `hostedrun_ghi_chk`: `CHECK ((cardinality("ghi") = ("hour_count") AND array_ndims("ghi") = 1 AND array_lower("ghi", 1) = 1))`
- `hostedrun_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_hostedrun_change()`
- `hostedrun_kind_chk`: `CHECK ("kind" IN ('single_run', 'fixed_24h', 'fixed_48h'))`
- `hostedrun_latitude_chk`: `CHECK ("latitude" BETWEEN  -90 AND 90)`
- `hostedrun_longitude_chk`: `CHECK ("longitude" BETWEEN  -180 AND 180)`
- `hostedrun_mode_chk`: `CHECK ("mode" IN ('paid', 'free'))`
- `hostedrun_model_chk`: `CHECK ("model" IN ('icon_global', 'ecmwf_ifs025', 'ecmwf_aifs025_single', 'gfs_global'))`
- `hostedrun_point_mode_hour_idx`: `INDEX ("latitude", "longitude", "mode", "first_hour")`
- `hostedrun_point_model_kind_hour_mode_version_uniq`: `UNIQUE ("latitude", "longitude", "model", "kind", "first_hour", "mode", "version")`
- `hostedrun_request_chk`: `CHECK (NOT (UPPER(("request")::text::text) LIKE UPPER('%apikey%')))`
- `hostedrun_sha256_chk`: `CHECK ("sha256"::text ~ '^[0-9a-f]{64}$')`
- `hostedrun_shape_chk`: `CHECK ((("first_hour" = ("run_time") AND "hour_count" = 72 AND "kind" = 'single_run' AND "run_time" IS NOT NULL) OR ("hour_count" = 24 AND "kind" IN ('fixed_24h', 'fixed_48h') AND "run_time" IS NULL)))`
- `hostedrun_temperature_2m_chk`: `CHECK ((cardinality("temperature_2m") = ("hour_count") AND array_ndims("temperature_2m") = 1 AND array_lower("temperature_2m", 1) = 1))`
- `hostedrun_version_chk`: `CHECK (("version" >= 1 AND ("kind" = 'single_run' OR "version" = 1)))`
- `hostedrun_wind_speed_10m_chk`: `CHECK ((cardinality("wind_speed_10m") = ("hour_count") AND array_ndims("wind_speed_10m") = 1 AND array_lower("wind_speed_10m", 1) = 1))`
- column check (name generated by PostgreSQL): `CHECK ("hour_count" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("version" >= 0)`

#### `hosted_weather_hostedrunavailability`

- `hostedrunavailability_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_hostedrunavailability_change()`

#### `hosted_weather_hostedrunevidence`

- `hostedrunevidence_contract_chk`: `CHECK (NOT (UPPER(("contract")::text::text) LIKE UPPER('%apikey%')))`
- `hostedrunevidence_contract_sha256_chk`: `CHECK ("contract_sha256"::text ~ '^[0-9a-f]{64}$')`
- `hostedrunevidence_dhi_mask_chk`: `CHECK ("dhi_mask"::text ~ '^([0-9a-f]{6}|[0-9a-f]{18})$')`
- `hostedrunevidence_dni_mask_chk`: `CHECK ("dni_mask"::text ~ '^([0-9a-f]{6}|[0-9a-f]{18})$')`
- `hostedrunevidence_domain_evidence_chk`: `CHECK (NOT (UPPER(("domain_evidence")::text::text) LIKE UPPER('%apikey%')))`
- `hostedrunevidence_ghi_mask_chk`: `CHECK ("ghi_mask"::text ~ '^([0-9a-f]{6}|[0-9a-f]{18})$')`
- `hostedrunevidence_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_hostedrunevidence_change()`
- `hostedrunevidence_provenance_sha256_chk`: `CHECK ("provenance_sha256"::text ~ '^[0-9a-f]{64}$')`
- `hostedrunevidence_receipt_chk`: `CHECK ((("legacy" AND "received_at" IS NULL) OR (NOT "legacy" AND "received_at" IS NOT NULL)))`
- `hostedrunevidence_temperature_2m_mask_chk`: `CHECK ("temperature_2m_mask"::text ~ '^([0-9a-f]{6}|[0-9a-f]{18})$')`
- `hostedrunevidence_version_chk`: `CHECK ("contract_version" >= 1)`
- `hostedrunevidence_wind_speed_10m_mask_chk`: `CHECK ("wind_speed_10m_mask"::text ~ '^([0-9a-f]{6}|[0-9a-f]{18})$')`
- column check (name generated by PostgreSQL): `CHECK ("contract_version" >= 0)`

#### `hosted_weather_hostedrunrecheck`

- `hostedrunrecheck_cause_chk`: `CHECK ("cause" IN ('', 'withdrawn_repair', 'mature_confirmed_absence', 'mature_unusable_stored', 'young_deferral', 'legacy_ambiguous_recheck'))`
- `hostedrunrecheck_claim_chk`: `CHECK ((("active_claim_expires_at" IS NULL AND "active_claim_token" IS NULL) OR ("active_claim_expires_at" IS NOT NULL AND "active_claim_token" IS NOT NULL)))`
- `hostedrunrecheck_contract_sha256_chk`: `CHECK ("contract_sha256"::text ~ '^[0-9a-f]{64}$')`
- `hostedrunrecheck_cycle_chk`: `CHECK ((("kind" = 'single_run' AND MOD(EXTRACT(EPOCH FROM "first_hour"), 21600) = 0) OR (NOT ("kind" = 'single_run') AND MOD(EXTRACT(EPOCH FROM "first_hour"), 86400) = 0)))`
- `hostedrunrecheck_due_chk`: `CHECK ((("cause" = '' AND "due_at" IS NULL) OR (NOT ("cause" = '') AND "due_at" IS NOT NULL)))`
- `hostedrunrecheck_generation_chk`: `CHECK (("last_attempted_version" >= 1 AND "next_generation" >= 1))`
- `hostedrunrecheck_key_uniq`: `UNIQUE ("latitude", "longitude", "mode", "model", "kind", "first_hour", "contract_sha256")`
- `hostedrunrecheck_kind_chk`: `CHECK ("kind" IN ('single_run', 'fixed_24h', 'fixed_48h'))`
- `hostedrunrecheck_last_validated_outcome_chk`: `CHECK ("last_validated_outcome" IN ('', 'withdrawn_repeat', 'stored_usable', 'stored_unusable', 'reused_equal', 'slot_blocked', 'withheld_conflict', 'fixed_conflict_retained', 'explicit_empty', 'verified_absence', 'unsupported_request', 'malformed_response', 'access_refused', 'authentication_failed', 'quota_exceeded', 'unknown_denial', 'rate_limited', 'transient_failure'))`
- `hostedrunrecheck_mode_chk`: `CHECK ("mode" IN ('paid', 'free'))`
- `hostedrunrecheck_model_chk`: `CHECK ("model" IN ('icon_global', 'ecmwf_ifs025', 'ecmwf_aifs025_single', 'gfs_global'))`
- `hostedrunrecheck_point_chk`: `CHECK (("latitude" BETWEEN  -90 AND 90 AND "longitude" BETWEEN  -180 AND 180))`
- `hostedrunrecheck_point_due_idx`: `INDEX ("latitude", "longitude", "mode", "due_at")`
- column check (name generated by PostgreSQL): `CHECK ("last_attempted_version" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("last_validated_generation" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("next_generation" >= 0)`

#### `hosted_weather_hostedrunwithdrawal`

- `hostedrunwithdrawal_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_hostedrunwithdrawal_change()`
- `hostedrunwithdrawal_reason_chk`: `CHECK (NOT ("reason"::text ~  E'^\\s*$'))`
- `hostedrunwithdrawal_replacement_state_chk`: `CHECK ("replacement_state" IN ('repair_queued', 'covered_by_other_version', 'explicit_gap_fixed_lead', 'explicit_gap_archive_boundary', 'explicit_gap_no_feed'))`
- `hostedrunwithdrawal_time_guard`: `TRIGGER BEFORE INSERT FOR EACH ROW EXECUTE FUNCTION guard_withdrawal_time()`

#### `hosted_weather_morningopportunity`

- `morningopportunity_due_idx`: `INDEX ("status", "available_at")`
- `morningopportunity_feed_contract_sha256_chk`: `CHECK ("feed_contract_sha256"::text ~ '^[0-9a-f]{64}$')`
- `morningopportunity_json_chk`: `CHECK ((NOT ("status" = 'sealed') OR (jsonb_typeof("weather_ids") = 'array' AND NOT (jsonb_path_exists("weather_ids", '$[*] ? (@.type() != "number")'::jsonpath, '{}', true)) AND jsonb_typeof("runs") = 'array' AND NOT (jsonb_path_exists("runs", '$[*] ? (@.type() != "object")'::jsonpath, '{}', true)) AND jsonb_typeof("outcomes") = 'object')))`
- `morningopportunity_key_uniq`: `UNIQUE ("latitude", "longitude", "mode", "feed_contract_sha256", "reference_at", "check_at")`
- `morningopportunity_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `morningopportunity_lifecycle`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_morningopportunity_lifecycle()`
- `morningopportunity_mode_chk`: `CHECK ("mode" IN ('paid', 'free'))`
- `morningopportunity_point_chk`: `CHECK (("latitude" BETWEEN  -90 AND 90 AND "longitude" BETWEEN  -180 AND 180))`
- `morningopportunity_ref_idx`: `INDEX ("latitude", "longitude", "mode", "feed_contract_sha256", "reference_at")`
- `morningopportunity_state_chk`: `CHECK ((("all_gates_settled" IS NOT NULL AND "outcomes" IS NOT NULL AND "runs" IS NOT NULL AND "sealed_at" IS NOT NULL AND "snapshot_at" IS NOT NULL AND "started_at" IS NOT NULL AND "status" = 'sealed' AND "weather_ids" IS NOT NULL AND (("attempts" >= 1 AND "paid_budget_spent") OR ("attempts" = 0 AND NOT "paid_budget_spent"))) OR ("all_gates_settled" IS NULL AND "blocked_until" IS NULL AND NOT "key_refused" AND "outcomes" IS NULL AND "runs" IS NULL AND "sealed_at" IS NULL AND "snapshot_at" IS NULL AND "weather_ids" IS NULL AND (("attempts" >= 1 AND "paid_budget_spent" AND "started_at" IS NOT NULL AND "status" = 'running') OR ("attempts" = 0 AND NOT "paid_budget_spent" AND "started_at" IS NULL AND "status" IN ('pending', 'superseded'))))))`
- `morningopportunity_status_chk`: `CHECK ("status" IN ('pending', 'running', 'sealed', 'superseded'))`
- `morningopportunity_times_chk`: `CHECK (("available_at" = ("check_at") AND "check_at" <= ("started_at") AND "reference_at" <= ("check_at") AND "snapshot_at" <= ("sealed_at") AND "started_at" <= ("snapshot_at")))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`

#### `hosted_weather_satellitelightday`

- `satellitelightday_date_idx`: `INDEX ("utc_date")`
- `satellitelightday_point_chk`: `CHECK (("latitude" BETWEEN  -90 AND 90 AND "longitude" BETWEEN  -180 AND 180))`
- `satellitelightday_point_day_uniq`: `UNIQUE ("latitude", "longitude", "utc_date")`

#### `hosted_weather_weatheracquisitionconflict`

- `weatheracquisitionconflict_conflict_kind_chk`: `CHECK ("conflict_kind" IN ('unordered_named_conflict', 'fixed_slot_conflict'))`
- `weatheracquisitionconflict_contract_sha256_chk`: `CHECK ("contract_sha256"::text ~ '^[0-9a-f]{64}$')`
- `weatheracquisitionconflict_dhi_chk`: `CHECK ((cardinality("dhi") = ("hour_count") AND array_ndims("dhi") = 1 AND array_lower("dhi", 1) = 1))`
- `weatheracquisitionconflict_dni_chk`: `CHECK ((cardinality("dni") = ("hour_count") AND array_ndims("dni") = 1 AND array_lower("dni", 1) = 1))`
- `weatheracquisitionconflict_domain_evidence_chk`: `CHECK (NOT (UPPER(("domain_evidence")::text::text) LIKE UPPER('%apikey%')))`
- `weatheracquisitionconflict_ghi_chk`: `CHECK ((cardinality("ghi") = ("hour_count") AND array_ndims("ghi") = 1 AND array_lower("ghi", 1) = 1))`
- `weatheracquisitionconflict_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_weather_conflict_change()`
- `weatheracquisitionconflict_provenance_sha256_chk`: `CHECK ("provenance_sha256"::text ~ '^[0-9a-f]{64}$')`
- `weatheracquisitionconflict_request_chk`: `CHECK (NOT (UPPER(("request")::text::text) LIKE UPPER('%apikey%')))`
- `weatheracquisitionconflict_sha256_chk`: `CHECK ("sha256"::text ~ '^[0-9a-f]{64}$')`
- `weatheracquisitionconflict_shape_chk`: `CHECK ((("conflict_kind" = 'fixed_slot_conflict' AND "hour_count" = 24) OR ("conflict_kind" = 'unordered_named_conflict' AND "hour_count" = 72)))`
- `weatheracquisitionconflict_temperature_2m_chk`: `CHECK ((cardinality("temperature_2m") = ("hour_count") AND array_ndims("temperature_2m") = 1 AND array_lower("temperature_2m", 1) = 1))`
- `weatheracquisitionconflict_wind_speed_10m_chk`: `CHECK ((cardinality("wind_speed_10m") = ("hour_count") AND array_ndims("wind_speed_10m") = 1 AND array_lower("wind_speed_10m", 1) = 1))`
- column check (name generated by PostgreSQL): `CHECK ("hour_count" >= 0)`

#### `hosted_weather_weatherarchivefloor`

- `weatherarchivefloor_evidence_kind_chk`: `CHECK ("evidence_kind" IN ('', 'provider_specification', 'archive_audit'))`
- `weatherarchivefloor_key_uniq`: `UNIQUE ("mode", "model", "kind")`
- `weatherarchivefloor_product_chk`: `CHECK (("kind" IN ('fixed_24h', 'single_run') AND "mode" IN ('paid', 'free') AND "model" IN ('icon_global', 'ecmwf_ifs025', 'ecmwf_aifs025_single', 'gfs_global')))`
- `weatherarchivefloor_rev_chk`: `CHECK ("revision" >= 1)`
- `weatherarchivefloor_state_chk`: `CHECK ((("evidence_kind" = '' AND "evidence_reference" = '' AND "floor_utc" IS NULL AND "status" = 'unverified' AND "verified_at" IS NULL) OR ("evidence_reference"::text ~  E'\\S' AND "floor_utc" IS NOT NULL AND "status" = 'verified' AND "verified_at" IS NOT NULL AND NOT ("evidence_kind" = '') AND (("floor_utc" >= '2026-04-02'::date AND "kind" = 'single_run') OR ("floor_utc" <= '2026-04-04'::date AND "kind" = 'fixed_24h')))))`
- `weatherarchivefloor_status_chk`: `CHECK ("status" IN ('unverified', 'verified'))`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `hosted_weather_weatherdiscoverycursor`

- `weatherdiscoverycursor_one_chk`: `CHECK ("id" = 1)`
- column check (name generated by PostgreSQL): `CHECK ("id" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("last_key" >= 0)`

#### `hosted_weather_weatherextensionday`

- `weatherextensionday_key_uniq`: `UNIQUE ("latitude", "longitude", "mode", "model", "kind", "first_hour", "day")`
- `weatherextensionday_mode_chk`: `CHECK ("mode" IN ('paid', 'free'))`
- `weatherextensionday_point_chk`: `CHECK (("latitude" BETWEEN  -90 AND 90 AND "longitude" BETWEEN  -180 AND 180))`
- `weatherextensionday_product_chk`: `CHECK (("kind" IN ('fixed_24h', 'single_run') AND "model" IN ('icon_global', 'ecmwf_ifs025', 'ecmwf_aifs025_single', 'gfs_global')))`
- `weatherextensionday_pt_idx`: `INDEX ("latitude", "longitude", "mode", "status")`
- `weatherextensionday_res_chk`: `CHECK ((("resolved_at" IS NOT NULL AND "resolved_contract_sha256"::text ~ '^[0-9a-f]{64}$' AND "resolved_run_id" IS NOT NULL AND "status" = 'resolved') OR (NOT ("status" = 'resolved') AND "resolved_at" IS NULL AND "resolved_contract_sha256" = '' AND "resolved_run_id" IS NULL)))`
- `weatherextensionday_status_chk`: `CHECK ("status" IN ('awaiting_publication', 'transient_failure', 'confirmed_absence', 'unusable_stored', 'conflict_blocked', 'request_refused', 'withdrawn', 'permanent_gap', 'resolved'))`

#### `hosted_weather_weatherextensionspan`

- `weatherextensionspan_key_idx`: `INDEX ("latitude", "longitude", "mode")`
- `weatherextensionspan_mode_chk`: `CHECK ("mode" IN ('paid', 'free'))`
- `weatherextensionspan_point_chk`: `CHECK (("latitude" BETWEEN  -90 AND 90 AND "longitude" BETWEEN  -180 AND 180))`
- `weatherextensionspan_span_chk`: `CHECK ("until_day" > ("first_day"))`
- `weatherextensionspan_span_excl`: `EXCLUDE USING GIST ("latitude" WITH =, "longitude" WITH =, "mode" WITH =, (DATERANGE("first_day", "until_day", '[)')) WITH &&)`

#### `hosted_weather_weatherfeed`

- `weatherfeed_contract_sha256_chk`: `CHECK ("contract_sha256"::text ~ '^[0-9a-f]{64}$')`
- `weatherfeed_entry_rem_chk`: `CHECK (("entry_complete_at" IS NULL OR "entry_remaining_items" = 0))`
- `weatherfeed_entry_span_chk`: `CHECK ("entry_until_day" > ("entry_first_day"))`
- `weatherfeed_ext_bucket_chk`: `CHECK ((NOT "pending_attempt_is_extension" OR "pending_attempt_bucket" IN ('entry', 'repair')))`
- `weatherfeed_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('collecting')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('collecting')))))`
- `weatherfeed_mode_chk`: `CHECK ("mode" IN ('paid', 'free'))`
- `weatherfeed_next_work_chk`: `CHECK ((("next_work_at" IS NULL AND "next_work_tier" IS NULL) OR ("next_work_at" IS NOT NULL AND "next_work_tier" IN (0, 1) AND "next_work_tier" IS NOT NULL)))`
- `weatherfeed_pending_attempt_bucket_chk`: `CHECK ("pending_attempt_bucket" IN ('', 'entry', 'forward', 'repair'))`
- `weatherfeed_pending_attempt_chk`: `CHECK ((("pending_attempt_bucket" = '' AND NOT "pending_attempt_is_extension" AND "pending_attempt_prev_trial_at" IS NULL AND NOT "pending_attempt_recheck" AND "pending_attempt_token" IS NULL AND NOT "pending_attempt_trial") OR ("pending_attempt_token" IS NOT NULL AND NOT ("pending_attempt_bucket" = ''))))`
- `weatherfeed_point_chk`: `CHECK (("latitude" BETWEEN  -90 AND 90 AND "longitude" BETWEEN  -180 AND 180))`
- `weatherfeed_point_contract_uniq`: `UNIQUE ("latitude", "longitude", "mode", "contract_sha256")`
- `weatherfeed_recent_entry_chk`: `CHECK (("entry_complete_at" IS NULL OR "recent_entry_complete_at" IS NOT NULL))`
- `weatherfeed_repair_month_chk`: `CHECK (("repair_limit_month" IS NULL OR EXTRACT(DAY FROM "repair_limit_month") = 1))`
- `weatherfeed_sched_idx`: `INDEX ("mode", "contract_sha256", "status", "next_work_at")`
- `weatherfeed_status_chk`: `CHECK ("status" IN ('active', 'collecting', 'stopped'))`
- `weatherfeed_stop_reason_chk`: `CHECK ("stop_reason" IN ('', 'provider_unavailable', 'request_refused', 'unreadable_response', 'provider_run_empty', 'processing_failed'))`
- `weatherfeed_stop_state_chk`: `CHECK ((("next_work_at" IS NULL AND "status" = 'stopped' AND "stop_generation" >= 1 AND "stopped_at" IS NOT NULL AND NOT ("stop_reason" = '')) OR (NOT ("status" = 'stopped') AND "stop_reason" = '' AND "stopped_at" IS NULL)))`
- `weatherfeed_trial_chk`: `CHECK ((("next_trial_at" IS NULL AND "no_data_count" BETWEEN 0 AND 19) OR ("next_trial_at" IS NOT NULL AND "no_data_count" = 20)))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("entry_remaining_items" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("failures" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("next_work_tier" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("no_data_count" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("stop_generation" >= 0)`

#### `hosted_weather_weathergridchange`

- `weathergridchange_det_idx`: `INDEX ("detected_at" DESC, "id" DESC)`
- `weathergridchange_distinct_chk`: `CHECK (NOT ("before_id" = ("after_id")))`
- `weathergridchange_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_weathergridchange_change()`
- `weathergridchange_insert_guard`: `TRIGGER BEFORE INSERT FOR EACH ROW EXECUTE FUNCTION guard_weathergridchange_insert()`
- `weathergridchange_pair_uniq`: `UNIQUE ("before_id", "after_id")`

#### `hosted_weather_weathergriddisposition`

- `weathergriddisposition_at_idx`: `INDEX ("reviewed_at")`
- `weathergriddisposition_immutable`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_weathergriddisposition_change()`
- `weathergriddisposition_reason_chk`: `CHECK ("reason" IN ('provider_grid_update', 'history_checked', 'cause_unknown'))`

#### `hosted_weather_weatherhistorysettings`

- `weatherhistorysettings_entry_calls_chk`: `CHECK (("calls_per_point_entry" >= 1 AND "calls_per_point_entry" <= ("calls_per_month")))`
- `weatherhistorysettings_key_chk`: `CHECK ("key" = 1)`
- `weatherhistorysettings_month_calls_chk`: `CHECK ("calls_per_month" BETWEEN 1 AND 1000000)`
- `weatherhistorysettings_repair_calls_chk`: `CHECK (("calls_per_point_repair_month" >= 1 AND "calls_per_point_repair_month" <= ("calls_per_month")))`
- column check (name generated by PostgreSQL): `CHECK ("calls_per_month" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("calls_per_point_entry" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("calls_per_point_repair_month" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("key" >= 0)`

#### `hosted_weather_weatherincident`

- `weatherincident_kind_chk`: `CHECK ("kind" IN ('quota_exceeded', 'authentication_failed', 'unknown_denial', 'pricing_underestimated', 'endpoint_refused', 'contract_refused', 'point_model_refused'))`
- `weatherincident_lifecycle`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_weatherincident()`
- `weatherincident_one_open_uniq`: `UNIQUE INDEX ("service_id", "kind", "scope_key") WHERE "status" = 'open'`
- `weatherincident_resolution_chk`: `CHECK ((("resolved_at" IS NULL AND "status" = 'open') OR ("resolution_evidence_at" IS NOT NULL AND "resolved_at" IS NOT NULL AND "status" = 'resolved' AND NOT ("resolution_reference" = ''))))`
- `weatherincident_service_gen_uniq`: `UNIQUE ("service_id", "generation")`
- `weatherincident_site_scoped_chk`: `CHECK (((NOT "site_scoped_origin" AND NOT ("endpoint" = 'satellite')) OR ("contract_sha256" = '' AND "model" = '' AND "point_latitude" IS NULL AND "point_longitude" IS NULL AND "trigger_receipt_id" IS NULL AND MOD(EXTRACT(EPOCH FROM "opened_at"), 86400) = 0 AND MOD(EXTRACT(EPOCH FROM "last_observed_at"), 86400) = 0)))`
- column check (name generated by PostgreSQL): `CHECK ("credential_generation" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("generation" >= 0)`

#### `hosted_weather_weatherperiod`

- `weatherperiod_dates_chk`: `CHECK ("ends_at" > ("starts_at"))`
- `weatherperiod_span_excl`: `EXCLUDE USING GIST ("service_id" WITH =, (tstzrange("starts_at", "ends_at")) WITH &&)`
- `weatherperiod_weights_chk`: `CHECK (("ambiguous_weight" >= 0 AND "non_ops_reported_weight" >= 0 AND "non_ops_weight" >= 0 AND "opening_lag_buffer" >= 0 AND "opening_weight" >= 0 AND "ops_reported_weight" >= 0 AND "ops_weight" >= 0))`
- column check (name generated by PostgreSQL): `CHECK ("ambiguous_calls" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("non_ops_calls" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("opening_calls" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("ops_calls" >= 0)`

#### `hosted_weather_weatherpointrepairallowance`

- `weatherpointrepairallowance_key_uniq`: `UNIQUE ("latitude", "longitude", "mode", "month")`
- `weatherpointrepairallowance_mode_chk`: `CHECK ("mode" IN ('paid', 'free'))`
- `weatherpointrepairallowance_month_chk`: `CHECK (EXTRACT(DAY FROM "month") = 1)`
- `weatherpointrepairallowance_point_chk`: `CHECK (("latitude" BETWEEN  -90 AND 90 AND "longitude" BETWEEN  -180 AND 180))`
- column check (name generated by PostgreSQL): `CHECK ("calls" >= 0)`

#### `hosted_weather_weatherpointspend`

- `weatherpointspend_ext_done_chk`: `CHECK (("extension_complete_at" IS NULL OR "extension_revision" >= 1))`
- `weatherpointspend_ext_idx`: `INDEX ("mode", "extension_status", "extension_next_work_at")`
- `weatherpointspend_ext_mon_chk`: `CHECK (EXTRACT(DAY FROM "extension_monthly_blocked_month") = 1)`
- `weatherpointspend_ext_rep_mon_chk`: `CHECK (EXTRACT(DAY FROM "extension_repair_limit_month") = 1)`
- `weatherpointspend_ext_stop_chk`: `CHECK ((("extension_status" = 'active' AND "extension_stop_reason" = '' AND "extension_stopped_at" IS NULL) OR ("extension_next_work_at" IS NULL AND "extension_status" = 'stopped' AND "extension_stop_generation" >= 1 AND "extension_stopped_at" IS NOT NULL AND NOT ("extension_stop_reason" = ''))))`
- `weatherpointspend_ext_trial_chk`: `CHECK ((("extension_next_trial_at" IS NULL AND "extension_no_data_count" < 20) OR ("extension_next_trial_at" IS NOT NULL AND "extension_no_data_count" = 20)))`
- `weatherpointspend_extension_status_chk`: `CHECK ("extension_status" IN ('active', 'stopped'))`
- `weatherpointspend_extension_stop_reason_chk`: `CHECK ("extension_stop_reason" IN ('', 'provider_unavailable', 'request_refused', 'unreadable_response', 'provider_run_empty', 'processing_failed'))`
- `weatherpointspend_key_uniq`: `UNIQUE ("latitude", "longitude", "mode")`
- `weatherpointspend_mode_chk`: `CHECK ("mode" IN ('paid', 'free'))`
- `weatherpointspend_point_chk`: `CHECK (("latitude" BETWEEN  -90 AND 90 AND "longitude" BETWEEN  -180 AND 180))`
- column check (name generated by PostgreSQL): `CHECK ("entry_calls" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("extension_failures" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("extension_no_data_count" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("extension_revision" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("extension_stop_generation" >= 0)`

#### `hosted_weather_weatherpurchaseattempt`

- `weatherpurchaseattempt_armed_chk`: `CHECK ((("armed_at" IS NULL AND "status" IN ('reserved', 'cancelled_unsent', 'abandoned_unsent')) OR ("armed_at" IS NOT NULL AND "status" IN ('armed', 'expired_in_flight', 'settled'))))`
- `weatherpurchaseattempt_buyer_chk`: `CHECK ("buyer" IN ('history', 'morning'))`
- `weatherpurchaseattempt_due_idx`: `INDEX ("claim_expires_at", "id") WHERE "status" IN ('reserved', 'armed')`
- `weatherpurchaseattempt_generation_chk`: `CHECK (("generation" >= 1 AND "target_version" >= 1))`
- `weatherpurchaseattempt_item_gen_uniq`: `UNIQUE ("item_id", "generation")`
- `weatherpurchaseattempt_lifecycle`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_weather_acquisition()`
- `weatherpurchaseattempt_one_active_uniq`: `UNIQUE INDEX ("item_id") WHERE "status" IN ('reserved', 'armed')`
- `weatherpurchaseattempt_outcome_chk`: `CHECK ("outcome" IN ('', 'withdrawn_repeat', 'stored_usable', 'stored_unusable', 'reused_equal', 'slot_blocked', 'withheld_conflict', 'fixed_conflict_retained', 'explicit_empty', 'verified_absence', 'unsupported_request', 'malformed_response', 'access_refused', 'authentication_failed', 'quota_exceeded', 'unknown_denial', 'rate_limited', 'transient_failure'))`
- `weatherpurchaseattempt_purpose_chk`: `CHECK ("purpose" IN ('initial', 'repair', 'recheck', 'fallback'))`
- `weatherpurchaseattempt_quality_decision_chk`: `CHECK ("quality_decision" IN ('', 'withdrawn_repeat', 'admitted', 'reused_equal', 'strict_coverage_gain', 'withheld_conflict', 'fixed_conflict_retained', 'slot_blocked'))`
- `weatherpurchaseattempt_refund_chk`: `CHECK ((("charge_refunded_at" IS NOT NULL AND "debit_month" IS NOT NULL AND "status" IN ('cancelled_unsent', 'abandoned_unsent')) OR (NOT ("debit_month" IS NOT NULL AND "status" IN ('cancelled_unsent', 'abandoned_unsent')) AND "charge_refunded_at" IS NULL)))`
- `weatherpurchaseattempt_refusal_chk`: `CHECK ((("outcome" = 'unsupported_request' AND NOT ("refusal_reason_class" = '')) OR (NOT ("outcome" = 'unsupported_request') AND "refusal_reason_class" = '')))`
- `weatherpurchaseattempt_refusal_reason_class_chk`: `CHECK ("refusal_reason_class" IN ('', 'non_400_refusal', 'missing_error_payload', 'endpoint_unverified', 'literal_mismatch', 'domain_mismatch', 'run_mismatch'))`
- `weatherpurchaseattempt_scope_chk`: `CHECK ((("buyer" = 'morning' AND "debit_month" IS NULL AND "slot_at" IS NOT NULL) OR ("buyer" = 'history' AND EXTRACT(DAY FROM "debit_month") = 1 AND "debit_month" IS NOT NULL AND "slot_at" IS NULL)))`
- `weatherpurchaseattempt_settlement_chk`: `CHECK ((("outcome" = '' AND "settled_at" IS NULL AND "status" IN ('reserved', 'armed', 'expired_in_flight')) OR ("outcome" = '' AND "settled_at" IS NOT NULL AND "status" IN ('cancelled_unsent', 'abandoned_unsent')) OR ("settled_at" IS NOT NULL AND "status" = 'settled' AND NOT ("outcome" = ''))))`
- `weatherpurchaseattempt_status_chk`: `CHECK ("status" IN ('reserved', 'armed', 'expired_in_flight', 'settled', 'cancelled_unsent', 'abandoned_unsent'))`
- column check (name generated by PostgreSQL): `CHECK ("generation" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("target_version" >= 0)`

#### `hosted_weather_weatherreceipt`

- `weatherreceipt_charge_bucket_chk`: `CHECK ("charge_bucket" IN ('', 'entry', 'forward', 'repair'))`
- `weatherreceipt_due_idx`: `INDEX ("expires_at", "id") WHERE "status" IN ('reserved', 'armed')`
- `weatherreceipt_free_idx`: `INDEX ("service_id", "armed_at") WHERE "billed_weight" > 0`
- `weatherreceipt_lifecycle`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_weatherreceipt()`
- `weatherreceipt_processing_chk`: `CHECK ((("expires_at" IS NOT NULL AND NOT "processing_released" AND "reserved_at" IS NOT NULL AND "status" IN ('reserved', 'armed') AND (("armed_at" IS NULL AND NOT "possible_transmission" AND "status" = 'reserved') OR ("armed_at" IS NOT NULL AND "possible_transmission" AND "status" = 'armed'))) OR (NOT ("status" IN ('reserved', 'armed')) AND "processing_released")))`
- `weatherreceipt_refund_chk`: `CHECK ((("billed_weight" = 0 AND "charge_refunded" AND NOT "possible_transmission" AND "status" IN ('cancelled_unsent', 'abandoned_unsent')) OR (NOT ("status" IN ('cancelled_unsent', 'abandoned_unsent')) AND "billed_weight" >= ("estimated_weight") AND NOT "charge_refunded")))`
- `weatherreceipt_site_scoped_chk`: `CHECK (((NOT "site_scoped" AND NOT ("usage_class" IN ('satellite', 'satellite_backfill')) AND NOT ("endpoint" = 'satellite')) OR ("attempt_id" IS NULL AND "charge_bucket" = '' AND "debit_month" IS NULL AND "endpoint" = 'satellite' AND "exchange_kind" = 'satellite' AND "point_latitude" IS NULL AND "point_longitude" IS NULL AND "point_mode" = '' AND "site_scoped" AND (("purpose" = 'outage_scan' AND "usage_class" = 'satellite') OR ("purpose" = 'outage_backfill' AND "usage_class" = 'satellite_backfill')) AND ("status" IN ('reserved', 'armed') OR ("armed_at" IS NULL AND "expires_at" IS NULL AND "processing_released_at" IS NULL AND "refunded_at" IS NULL AND "reserved_at" IS NULL AND "settled_at" IS NULL AND "weight_reconciled_at" IS NULL)))))`
- `weatherreceipt_status_chk`: `CHECK ("status" IN ('reserved', 'armed', 'expired_in_flight', 'settled', 'cancelled_unsent', 'abandoned_unsent'))`
- `weatherreceipt_usage_class_chk`: `CHECK ("usage_class" IN ('history_entry', 'history_repair', 'history_forward', 'morning', 'satellite', 'satellite_backfill', 'diagnostic'))`
- `weatherreceipt_weights_chk`: `CHECK (("billed_weight" >= 0 AND "estimated_weight" >= 0 AND "reported_weight" >= 0))`
- column check (name generated by PostgreSQL): `CHECK ("credential_generation" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("http_status" >= 0)`

#### `hosted_weather_weatherservice`

- `weatherservice_mode_chk`: `CHECK (("credential_generation" >= 1 AND "mode" IN ('paid', 'store', 'free')))`
- `weatherservice_weights_chk`: `CHECK ("unverified_opening_weight" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("credential_generation" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("incident_sequence" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("revision" >= 0)`

#### `hosted_weather_weatherterms`

- `weatherterms_lifecycle`: `TRIGGER BEFORE DELETE OR UPDATE FOR EACH ROW EXECUTE FUNCTION guard_weatherterms()`
- `weatherterms_limits_chk`: `CHECK (("max_pending_queue" >= 1 AND "max_processing_slots" >= 1 AND "operations_reserve_fraction" = 0.2 AND "reset_day" BETWEEN 1 AND 31 AND "reset_hour_utc" <= 23))`
- `weatherterms_reset_kind_chk`: `CHECK ("reset_kind" IN ('unverified', 'subscription_day', 'utc_month', 'rolling_free'))`
- `weatherterms_version_uniq`: `UNIQUE ("service_id", "version")`
- `weatherterms_weights_chk`: `CHECK ("monthly_allowance" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("free_per_day" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("free_per_hour" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("free_per_minute" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("max_pending_queue" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("max_processing_slots" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("reset_day" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("reset_hour_utc" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("version" >= 0)`

#### `hosted_weather_weatherusage`

- `weatherusage_day_class_uniq`: `UNIQUE ("service_id", "utc_date", "usage_class")`
- `weatherusage_usage_class_chk`: `CHECK ("usage_class" IN ('history_entry', 'history_repair', 'history_forward', 'morning', 'satellite', 'satellite_backfill', 'diagnostic'))`
- `weatherusage_weights_chk`: `CHECK (("ambiguous_weight" >= 0 AND "billed_weight" >= 0 AND "reported_weight" >= 0))`
- column check (name generated by PostgreSQL): `CHECK ("ambiguous_calls" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("calls" >= 0)`

## weather_centres (`pyracast.weather_centres`)

```mermaid
erDiagram
    weather_centres_centrerun {
        bigint id PK
        smallint source
        timestamp_with_time_zone starts_at
        date day
        varchar_10 gap
        varchar_6 road
        timestamp_with_time_zone published_at "nullable"
        timestamp_with_time_zone first_seen_at "nullable"
        timestamp_with_time_zone read_at
        double_precision seconds
        bigint downloaded_bytes
        jsonb layout
        varchar_64 sha256
        bytea content "nullable"
    }
```

### Constraints and indexes

#### `weather_centres_centrerun`

- `centrerun_gap_chk`: `CHECK ("gap" IN ('', 'late', 'missing', 'unreadable'))`
- `centrerun_road_chk`: `CHECK ("road" IN ('', 'google', 'aws', 'azure'))`
- `centrerun_run_uniq`: `UNIQUE ("source", "starts_at")`
- `centrerun_source_chk`: `CHECK ("source" IN (1, 2, 3))`
- `centrerun_source_day_idx`: `INDEX ("source", "day")`
- `centrerun_values_chk`: `CHECK ((("content" IS NOT NULL AND "first_seen_at" IS NOT NULL AND "gap" = '' AND "published_at" IS NOT NULL AND "sha256"::text ~ '^[0-9a-f]{64}$' AND NOT ("road" = '')) OR (NOT ("gap" = '') AND "content" IS NULL AND "road" = '' AND "sha256" = '')))`
- column check (name generated by PostgreSQL): `CHECK ("downloaded_bytes" >= 0)`
- column check (name generated by PostgreSQL): `CHECK ("source" >= 0)`

## method_forecasts (`pyracast.method_forecasts`)

```mermaid
erDiagram
    method_forecasts_methodcheck {
        bigint id PK
        timestamp_with_time_zone check_at
        timestamp_with_time_zone started_at
        timestamp_with_time_zone finished_at
        jsonb runs
        jsonb issued
        jsonb late_days
        boolean meter_day_complete
        bigint job_id FK "references method_forecasts_methodslotjob.id"
    }
    method_forecasts_methodslotjob {
        bigint id PK
        timestamp_with_time_zone slot_at
        varchar_10 status
        smallint attempts
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        timestamp_with_time_zone available_at
        varchar_100 last_error
        timestamp_with_time_zone created_at
        timestamp_with_time_zone finished_at "nullable"
        bigint plant_id FK "references plants_plant.id"
        boolean key_refused
        varchar_8 phase
        timestamp_with_time_zone requests_blocked_until "nullable"
        jsonb check_retry "nullable"
        timestamp_with_time_zone started_check_at "nullable"
    }
    method_forecasts_retrospectiverequest {
        bigint id PK
        date first_day
        date last_day
        jsonb times
        timestamp_with_time_zone created_at
        varchar_8 status
        timestamp_with_time_zone finished_at "nullable"
        integer actor_id FK "nullable; references auth_user.id"
        bigint facts_id FK "references plants_plantmethodfacts.id"
        bigint plant_id FK "references plants_plant.id"
        bigint capacity_id FK "references plants_plantcapacity.id"
        varchar_9 origin
        bigint withdrawal_id FK "nullable; references hosted_weather_hostedrunwithdrawal.run_id"
    }
    method_forecasts_retrospectiveunit {
        bigint id PK
        date target_date
        timestamp_with_time_zone slot_at
        varchar_7 status
        varchar_13 outcome
        varchar_30 reason
        smallint attempts
        uuid lease_token "nullable"
        timestamp_with_time_zone lease_expires_at "nullable"
        timestamp_with_time_zone available_at
        timestamp_with_time_zone finished_at "nullable"
        bigint request_id FK "references method_forecasts_retrospectiverequest.id"
        timestamp_with_time_zone dispatched_at "nullable"
        varchar_64 replacement_key
        bigint replaces_issue_id "nullable"
    }
    method_forecasts_methodslotjob ||--o{ method_forecasts_methodcheck : "job_id"
    plants_plant ||--o{ method_forecasts_methodslotjob : "plant_id"
    auth_user |o--o{ method_forecasts_retrospectiverequest : "actor_id"
    plants_plantmethodfacts ||--o{ method_forecasts_retrospectiverequest : "facts_id"
    plants_plant ||--o{ method_forecasts_retrospectiverequest : "plant_id"
    plants_plantcapacity ||--o{ method_forecasts_retrospectiverequest : "capacity_id"
    hosted_weather_hostedrunwithdrawal |o--o{ method_forecasts_retrospectiverequest : "withdrawal_id"
    method_forecasts_retrospectiverequest ||--o{ method_forecasts_retrospectiveunit : "request_id"
```

### Constraints and indexes

#### `method_forecasts_methodcheck`

- `forecasts_methodcheck_immutable`: `TRIGGER BEFORE UPDATE FOR EACH ROW EXECUTE FUNCTION refuse_forecasts_methodcheck_update()`
- `methodcheck_issued_chk`: `CHECK ((jsonb_typeof("issued") = 'array' AND NOT (jsonb_path_exists("issued", '$[*] ? (@.type() != "object")'::jsonpath, '{}', true))))`
- `methodcheck_job_check_uniq`: `UNIQUE ("job_id", "check_at")`
- `methodcheck_late_days_chk`: `CHECK ((jsonb_typeof("late_days") = 'array' AND NOT (jsonb_path_exists("late_days", '$[*] ? (@.type() != "string")'::jsonpath, '{}', true))))`
- `methodcheck_runs_chk`: `CHECK ((jsonb_typeof("runs") = 'array' AND NOT (jsonb_path_exists("runs", '$[*] ? (@.type() != "object")'::jsonpath, '{}', true))))`
- `methodcheck_times_chk`: `CHECK (("check_at" <= ("started_at") AND "started_at" <= ("finished_at")))`

#### `method_forecasts_methodslotjob`

- `methodslotjob_check_retry_chk`: `CHECK ((jsonb_typeof("check_retry") = 'object' AND "check_retry" ?& '{check_at,started_at,snapshot_at,weather_ids,runs,outcomes}' AND jsonb_typeof(("check_retry" -> 'check_at')) = 'string' AND jsonb_typeof(("check_retry" -> 'started_at')) = 'string' AND jsonb_typeof(("check_retry" -> 'snapshot_at')) = 'string' AND jsonb_typeof(("check_retry" -> 'weather_ids')) = 'array' AND NOT (jsonb_path_exists(("check_retry" -> 'weather_ids'), '$[*] ? (@.type() != "number")'::jsonpath, '{}', true)) AND jsonb_typeof(("check_retry" -> 'runs')) = 'array' AND NOT (jsonb_path_exists(("check_retry" -> 'runs'), '$[*] ? (@.type() != "object")'::jsonpath, '{}', true)) AND jsonb_typeof(("check_retry" -> 'outcomes')) = 'object'))`
- `methodslotjob_due_idx`: `INDEX ("status", "available_at")`
- `methodslotjob_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `methodslotjob_phase_chk`: `CHECK ("phase" IN ('window', 'catch_up', 'shadow'))`
- `methodslotjob_plant_slot_uniq`: `UNIQUE ("plant_id", "slot_at")`
- `methodslotjob_status_chk`: `CHECK ("status" IN ('pending', 'running', 'retry', 'succeeded', 'no_new_run', 'failed', 'stale'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`

#### `method_forecasts_retrospectiverequest`

- `retrospectiverequest_capacity_plant_fk`: `FOREIGN KEY (capacity_id, plant_id) REFERENCES plants_plantcapacity (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `retrospectiverequest_days_chk`: `CHECK ("first_day" <= ("last_day"))`
- `retrospectiverequest_facts_plant_fk`: `FOREIGN KEY (facts_id, plant_id) REFERENCES plants_plantmethodfacts (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `retrospectiverequest_finished_chk`: `CHECK ((("finished_at" IS NULL AND "status" = 'open') OR ("finished_at" IS NOT NULL AND "status" = 'finished')))`
- `retrospectiverequest_open_plant_uniq`: `UNIQUE INDEX ("plant_id") WHERE "status" = 'open'`
- `retrospectiverequest_origin_actor_chk`: `CHECK ((NOT ("actor_id" IS NULL AND "origin" = 'manual') AND NOT ("actor_id" IS NOT NULL AND "origin" = 'automatic')))`
- `retrospectiverequest_origin_chk`: `CHECK ("origin" IN ('manual', 'automatic'))`
- `retrospectiverequest_status_chk`: `CHECK ("status" IN ('open', 'finished'))`
- `retrospectiverequest_times_chk`: `CHECK ((jsonb_typeof("times") = 'array' AND NOT (jsonb_path_exists("times", 'strict $[*] ? (@.type() != "string" || !(@ like_regex "^([01][0-9]|2[0-3]):[0-5][0-9]$"))'::jsonpath, '{}', true))))`
- `retrospectiverequest_withdrawal_origin_chk`: `CHECK (("withdrawal_id" IS NULL OR "origin" = 'manual'))`

#### `method_forecasts_retrospectiveunit`

- `retrospectiveunit_dispatch_chk`: `CHECK (("dispatched_at" IS NULL OR NOT ("status" = 'done')))`
- `retrospectiveunit_due_idx`: `INDEX ("status", "available_at")`
- `retrospectiveunit_finished_chk`: `CHECK ((("finished_at" IS NOT NULL AND "status" = 'done' AND NOT ("outcome" = '')) OR (NOT ("status" = 'done') AND "finished_at" IS NULL AND "outcome" = '')))`
- `retrospectiveunit_lease_chk`: `CHECK ((("lease_expires_at" IS NOT NULL AND "lease_token" IS NOT NULL AND "status" IN ('running')) OR ("lease_expires_at" IS NULL AND "lease_token" IS NULL AND NOT ("status" IN ('running')))))`
- `retrospectiveunit_outcome_chk`: `CHECK ("outcome" IN ('', 'computed', 'replaced', 'already_there', 'not_computed'))`
- `retrospectiveunit_outcome_kind_chk`: `CHECK ((NOT ("outcome" = 'replaced' AND "replaces_issue_id" IS NULL) AND NOT ("outcome" = 'computed' AND "replaces_issue_id" IS NOT NULL)))`
- `retrospectiveunit_reason_chk`: `CHECK ("reason" IN ('', 'too_few_members', 'short_meter_history', 'short_analog_history', 'missing_hours', 'no_configuration', 'unsupported_mounting', 'undeclared_array_direction', 'unsupported_export_limit', 'missing_inverter_capacity', 'unsupported_site_equipment', 'facts_incomplete', 'method_error', 'attempts_exhausted', 'delivery_protected', 'superseded_inputs', 'invalid_evidence'))`
- `retrospectiveunit_refusal_chk`: `CHECK ((("outcome" = 'not_computed' AND NOT ("reason" = '')) OR (NOT ("outcome" = 'not_computed') AND "reason" = '')))`
- `retrospectiveunit_refused_idx`: `INDEX ("replacement_key") WHERE ("outcome" = 'not_computed' AND NOT ("replacement_key" = ''))`
- `retrospectiveunit_replacement_chk`: `CHECK ((("replacement_key" = '' AND "replaces_issue_id" IS NULL) OR ("replacement_key"::text ~ '^[0-9a-f]{64}$' AND "replaces_issue_id" > 0 AND "replaces_issue_id" IS NOT NULL)))`
- `retrospectiveunit_request_slot_uniq`: `UNIQUE ("request_id", "slot_at")`
- `retrospectiveunit_status_chk`: `CHECK ("status" IN ('pending', 'running', 'retry', 'done'))`
- column check (name generated by PostgreSQL): `CHECK ("attempts" >= 0)`

## change_requests (`pyracast.change_requests`)

```mermaid
erDiagram
    change_requests_changerequest {
        bigint id PK
        varchar_20 kind
        varchar_20 status
        bigint proposer_membership_id
        uuid idempotency_key
        varchar_500 reason
        varchar_64 payload_sha256
        timestamp_with_time_zone closed_at "nullable"
        varchar_500 decision_reason
        timestamp_with_time_zone outcome_seen_at "nullable"
        jsonb reviewed_context
        bigint configuration_id FK "references plants_plantconfiguration.id"
        bigint plant_id FK "references plants_plant.id"
        integer proposed_by_id FK "references auth_user.id"
        integer reviewed_by_id FK "nullable; references auth_user.id"
        timestamp_with_time_zone created_at
    }
    change_requests_incidentchange {
        bigint id PK
        varchar_10 action
        integer expected_revision "nullable"
        varchar_20 kind
        varchar_200 title
        varchar_2000 notes
        timestamp_with_time_zone starts_at "nullable"
        timestamp_with_time_zone ends_at "nullable"
        double_precision available_dc_mw "nullable"
        bigint applied_revision_id FK "nullable; references incidents_incidentrevision.id"
        bigint incident_id FK "nullable; references incidents_plantincident.id"
        bigint request_id FK, UK "references change_requests_changerequest.id"
        varchar_20 effect
        smallint_array stations_out
        date expected_return_on "nullable"
    }
    change_requests_productionchangeitem {
        bigint id PK
        timestamp_with_time_zone starts_at
        timestamp_with_time_zone ends_at
        varchar_10 action
        numeric_15_6 energy_mwh
        varchar_20 quality
        varchar_200 source
        numeric_15_6 baseline_energy_mwh "nullable"
        varchar_40 baseline_source_kind
        bigint applied_observation_id FK "nullable; references plants_productionobservation.id"
        bigint expected_head_id FK "nullable; references plants_productionobservation.id"
        bigint request_id FK "references change_requests_changerequest.id"
    }
    plants_plantconfiguration ||--o{ change_requests_changerequest : "configuration_id"
    plants_plant ||--o{ change_requests_changerequest : "plant_id"
    auth_user ||--o{ change_requests_changerequest : "proposed_by_id"
    auth_user |o--o{ change_requests_changerequest : "reviewed_by_id"
    incidents_incidentrevision |o--o{ change_requests_incidentchange : "applied_revision_id"
    incidents_plantincident |o--o{ change_requests_incidentchange : "incident_id"
    change_requests_changerequest ||--o| change_requests_incidentchange : "request_id"
    plants_productionobservation |o--o{ change_requests_productionchangeitem : "applied_observation_id"
    plants_productionobservation |o--o{ change_requests_productionchangeitem : "expected_head_id"
    change_requests_changerequest ||--o{ change_requests_productionchangeitem : "request_id"
```

### Constraints and indexes

#### `change_requests_changerequest`

- `changerequest_configuration_plant_fk`: `FOREIGN KEY (configuration_id, plant_id) REFERENCES plants_plantconfiguration (id, plant_id) DEFERRABLE INITIALLY DEFERRED`
- `changerequest_decision_reason_chk`: `CHECK ((NOT ("status" = 'rejected') OR NOT ("decision_reason" = '')))`
- `changerequest_idempotency_key_uniq`: `UNIQUE ("proposer_membership_id", "idempotency_key")`
- `changerequest_kind_chk`: `CHECK ("kind" IN ('production', 'incident'))`
- `changerequest_plant_status_idx`: `INDEX ("plant_id", "status", "created_at")`
- `changerequest_review_chk`: `CHECK ((("closed_at" IS NULL AND "decision_reason" = '' AND "outcome_seen_at" IS NULL AND "reviewed_by_id" IS NULL AND "status" = 'pending') OR ("closed_at" IS NOT NULL AND "outcome_seen_at" IS NULL AND "reviewed_by_id" IS NULL AND "status" = 'withdrawn') OR ("closed_at" IS NOT NULL AND "reviewed_by_id" IS NOT NULL AND "status" IN ('approved', 'rejected'))))`
- `changerequest_status_chk`: `CHECK ("status" IN ('pending', 'approved', 'rejected', 'withdrawn'))`
- column check (name generated by PostgreSQL): `CHECK ("proposer_membership_id" >= 0)`

#### `change_requests_incidentchange`

- `incidentchange_action_chk`: `CHECK ("action" IN ('create', 'update', 'resolve', 'cancel'))`
- `incidentchange_effect_chk`: `CHECK ("effect" IN ('', 'plant_stopped', 'stations_out', 'reduced_capacity', 'unknown'))`
- `incidentchange_effect_shape_chk`: `CHECK ((("action" IN ('resolve', 'cancel') AND "available_dc_mw" IS NULL AND "effect" = '' AND "stations_out" = '{}'::smallint[]) OR ("action" IN ('create', 'update') AND (("effect" = 'stations_out' AND NOT ("stations_out" = '{}'::smallint[]) AND "available_dc_mw" IS NULL) OR ("stations_out" = '{}'::smallint[] AND "available_dc_mw" > 0.0 AND "available_dc_mw" IS NOT NULL AND "available_dc_mw" < 'Infinity'::float8 AND "effect" = 'reduced_capacity') OR ("stations_out" = '{}'::smallint[] AND "available_dc_mw" IS NULL AND "effect" IN ('plant_stopped', 'unknown'))))))`
- `incidentchange_ends_at_chk`: `CHECK (("starts_at" IS NULL OR "ends_at" IS NULL OR "ends_at" > ("starts_at")))`
- `incidentchange_expected_return_chk`: `CHECK (("expected_return_on" IS NULL OR ("action" IN ('create', 'update') AND "effect" IN ('stations_out', 'reduced_capacity') AND "ends_at" IS NULL)))`
- `incidentchange_kind_chk`: `CHECK ("kind" IN ('', 'inverter', 'panels', 'maintenance', 'grid', 'price', 'other', 'multiple'))`
- `incidentchange_resolution_chk`: `CHECK ((NOT ("action" = 'resolve') OR "ends_at" IS NOT NULL))`
- `incidentchange_target_chk`: `CHECK ((("action" = 'create' AND "expected_revision" IS NULL AND "incident_id" IS NULL) OR ("action" IN ('update', 'resolve', 'cancel') AND "expected_revision" >= 1 AND "expected_revision" IS NOT NULL AND "incident_id" IS NOT NULL)))`
- `incidentchange_values_chk`: `CHECK (("action" IN ('resolve', 'cancel') OR ("action" IN ('create', 'update') AND "kind" IN ('inverter', 'panels', 'maintenance', 'grid', 'price', 'other', 'multiple') AND "starts_at" IS NOT NULL)))`
- column check (name generated by PostgreSQL): `CHECK ("expected_revision" >= 0)`

#### `change_requests_productionchangeitem`

- `productionchangeitem_action_chk`: `CHECK ("action" IN ('set', 'revert'))`
- `productionchangeitem_baseline_energy_mwh_chk`: `CHECK (("baseline_energy_mwh" IS NULL OR ("baseline_energy_mwh" >= 0 AND "baseline_energy_mwh" < 1000000000)))`
- `productionchangeitem_baseline_source_kind_chk`: `CHECK ("baseline_source_kind" IN ('', 'manual', 'realtime_generation', 'settlement_injection'))`
- `productionchangeitem_ends_at_chk`: `CHECK ("ends_at" > ("starts_at"))`
- `productionchangeitem_energy_mwh_chk`: `CHECK (("energy_mwh" >= 0 AND "energy_mwh" < 1000000000))`
- `productionchangeitem_quality_chk`: `CHECK ("quality" IN ('valid', 'outage', 'curtailed', 'invalid'))`
- `productionchangeitem_request_starts_at_ends_at_uniq`: `UNIQUE ("request_id", "starts_at", "ends_at")`

## auth (`django.contrib.auth`)

```mermaid
erDiagram
    auth_group {
        integer id PK
        varchar_150 name UK
    }
    auth_group_permissions {
        bigint id PK
        integer group_id FK "references auth_group.id"
        integer permission_id FK "references auth_permission.id"
    }
    auth_permission {
        integer id PK
        varchar_255 name
        integer content_type_id FK "references django_content_type.id"
        varchar_100 codename
    }
    auth_user {
        integer id PK
        varchar_128 password
        timestamp_with_time_zone last_login "nullable"
        boolean is_superuser
        varchar_150 username UK
        varchar_150 first_name
        varchar_150 last_name
        varchar_254 email
        boolean is_staff
        boolean is_active
        timestamp_with_time_zone date_joined
    }
    auth_user_groups {
        bigint id PK
        integer user_id FK "references auth_user.id"
        integer group_id FK "references auth_group.id"
    }
    auth_user_user_permissions {
        bigint id PK
        integer user_id FK "references auth_user.id"
        integer permission_id FK "references auth_permission.id"
    }
    auth_group ||--o{ auth_group_permissions : "group_id"
    auth_permission ||--o{ auth_group_permissions : "permission_id"
    django_content_type ||--o{ auth_permission : "content_type_id"
    auth_user ||--o{ auth_user_groups : "user_id"
    auth_group ||--o{ auth_user_groups : "group_id"
    auth_user ||--o{ auth_user_user_permissions : "user_id"
    auth_permission ||--o{ auth_user_user_permissions : "permission_id"
```

### Constraints and indexes

#### `auth_group_permissions`

- `unique_together` (name generated by Django): `UNIQUE ("group_id", "permission_id")`

#### `auth_permission`

- `unique_together` (name generated by Django): `UNIQUE ("content_type_id", "codename")`

#### `auth_user`

- `user_platform_flags_guard`: `TRIGGER BEFORE INSERT OR UPDATE OF id, is_staff, is_superuser FOR EACH ROW EXECUTE FUNCTION guard_user_platform_flags()`

#### `auth_user_groups`

- `unique_together` (name generated by Django): `UNIQUE ("user_id", "group_id")`

#### `auth_user_user_permissions`

- `unique_together` (name generated by Django): `UNIQUE ("user_id", "permission_id")`

## contenttypes (`django.contrib.contenttypes`)

```mermaid
erDiagram
    django_content_type {
        integer id PK
        varchar_100 app_label
        varchar_100 model
    }
```

### Constraints and indexes

#### `django_content_type`

- `unique_together` (name generated by Django): `UNIQUE ("app_label", "model")`

## sessions (`django.contrib.sessions`)

```mermaid
erDiagram
    django_session {
        varchar_40 session_key PK
        text session_data
        timestamp_with_time_zone expire_date
    }
```

### Constraints and indexes

None beyond primary keys, foreign keys and unique columns.

## admin (`django.contrib.admin`)

```mermaid
erDiagram
    django_admin_log {
        integer id PK
        timestamp_with_time_zone action_time
        text object_id "nullable"
        varchar_200 object_repr
        smallint action_flag
        text change_message
        integer content_type_id FK "nullable; references django_content_type.id"
        integer user_id FK "references auth_user.id"
    }
    django_content_type |o--o{ django_admin_log : "content_type_id"
    auth_user ||--o{ django_admin_log : "user_id"
```

### Constraints and indexes

#### `django_admin_log`

- column check (name generated by PostgreSQL): `CHECK ("action_flag" >= 0)`

## account (`allauth.account`)

```mermaid
erDiagram
    account_emailaddress {
        integer id PK
        varchar_254 email
        boolean verified
        boolean primary
        integer user_id FK "references auth_user.id"
    }
    account_emailconfirmation {
        integer id PK
        timestamp_with_time_zone created
        timestamp_with_time_zone sent "nullable"
        varchar_64 key UK
        integer email_address_id FK "references account_emailaddress.id"
    }
    auth_user ||--o{ account_emailaddress : "user_id"
    account_emailaddress ||--o{ account_emailconfirmation : "email_address_id"
```

### Constraints and indexes

#### `account_emailaddress`

- `unique_primary_email`: `UNIQUE INDEX ("user_id", "primary") WHERE "primary"`
- `unique_verified_email`: `UNIQUE INDEX ("email") WHERE "verified"`
- `unique_together` (name generated by Django): `UNIQUE ("user_id", "email")`

## socialaccount (`allauth.socialaccount`)

```mermaid
erDiagram
    socialaccount_socialaccount {
        integer id PK
        varchar_200 provider
        varchar_191 uid
        timestamp_with_time_zone last_login
        timestamp_with_time_zone date_joined
        jsonb extra_data
        integer user_id FK "references auth_user.id"
    }
    socialaccount_socialapp {
        integer id PK
        varchar_30 provider
        varchar_40 name
        varchar_191 client_id
        varchar_191 secret
        varchar_191 key
        varchar_200 provider_id
        jsonb settings
    }
    socialaccount_socialtoken {
        integer id PK
        text token
        text token_secret
        timestamp_with_time_zone expires_at "nullable"
        integer account_id FK "references socialaccount_socialaccount.id"
        integer app_id FK "nullable; references socialaccount_socialapp.id"
    }
    auth_user ||--o{ socialaccount_socialaccount : "user_id"
    socialaccount_socialaccount ||--o{ socialaccount_socialtoken : "account_id"
    socialaccount_socialapp |o--o{ socialaccount_socialtoken : "app_id"
```

### Constraints and indexes

#### `socialaccount_socialaccount`

- `unique_together` (name generated by Django): `UNIQUE ("provider", "uid")`

#### `socialaccount_socialtoken`

- `unique_together` (name generated by Django): `UNIQUE ("app_id", "account_id")`

## mfa (`allauth.mfa`)

```mermaid
erDiagram
    mfa_authenticator {
        bigint id PK
        varchar_20 type
        jsonb data
        integer user_id FK "references auth_user.id"
        timestamp_with_time_zone created_at
        timestamp_with_time_zone last_used_at "nullable"
    }
    auth_user ||--o{ mfa_authenticator : "user_id"
```

### Constraints and indexes

#### `mfa_authenticator`

- `unique_authenticator_type`: `UNIQUE INDEX ("user_id", "type") WHERE "type" IN ('totp', 'recovery_codes')`

## usersessions (`allauth.usersessions`)

```mermaid
erDiagram
    usersessions_usersession {
        bigint id PK
        timestamp_with_time_zone created_at
        inet ip
        timestamp_with_time_zone last_seen_at
        varchar_40 session_key UK
        varchar_200 user_agent
        jsonb data
        integer user_id FK "references auth_user.id"
    }
    auth_user ||--o{ usersessions_usersession : "user_id"
```

### Constraints and indexes

None beyond primary keys, foreign keys and unique columns.
