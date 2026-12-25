import datetime
from typing import ClassVar

import django.db.models.deletion
import django.db.models.expressions
from django.conf import settings
from django.contrib.postgres.operations import CreateExtension
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        CreateExtension("btree_gist"),
        migrations.CreateModel(
            name="AuthenticationCacheEntry",
            fields=[
                ("cache_key", models.CharField(max_length=255, primary_key=True, serialize=False)),
                ("value", models.JSONField()),
                ("expires", models.DateTimeField(db_index=True, null=True)),
            ],
            options={
                "db_table": "pyracast_authentication_cache",
            },
        ),
        migrations.CreateModel(
            name="ServiceCursor",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("scope", models.CharField(max_length=64)),
                ("workspace_id", models.PositiveBigIntegerField(default=0)),
                ("last_workspace_id", models.PositiveBigIntegerField(default=0)),
                ("last_item_id", models.PositiveBigIntegerField(default=0)),
                ("ordinary_claims", models.PositiveBigIntegerField(default=0)),
                ("internal_claims", models.PositiveBigIntegerField(default=0)),
                ("updated_at", models.DateTimeField()),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("scope", "workspace_id"), name="servicecursor_scope_ws_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("scope", ""), _negated=True),
                        name="servicecursor_scope_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="SupportVisit",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("tenant_id", models.PositiveBigIntegerField(db_index=True)),
                ("workspace", models.CharField(max_length=200)),
                ("reason", models.CharField(max_length=200)),
                ("session_digest", models.CharField(max_length=64)),
                ("started_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("closed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "closing",
                    models.CharField(
                        choices=[
                            ("left", "Left"),
                            ("expired", "Expired"),
                            ("replaced", "Replaced"),
                            ("signed_out", "Signed out"),
                            ("revoked", "Rights lost"),
                        ],
                        max_length=10,
                        null=True,
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
            options={
                "verbose_name": "Support visit",
                "verbose_name_plural": "Support visits",
            },
        ),
        migrations.CreateModel(
            name="SupportRead",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("resource", models.CharField(max_length=100)),
                ("site_id", models.PositiveBigIntegerField(null=True)),
                ("read_at", models.DateTimeField()),
                (
                    "visit",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="reads",
                        to="accounts.supportvisit",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="SupportEditing",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("at", models.DateTimeField()),
                ("editing", models.BooleanField()),
                (
                    "visit",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="editings",
                        to="accounts.supportvisit",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="SupportChange",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("at", models.DateTimeField()),
                ("method", models.CharField(max_length=6)),
                ("resource", models.CharField(max_length=100)),
                ("site_id", models.PositiveBigIntegerField(null=True)),
                ("mark", models.UUIDField()),
                (
                    "visit",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="changes",
                        to="accounts.supportvisit",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="Tenant",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("is_internal", models.BooleanField(db_default=False, default=False)),
                ("designation_revision", models.PositiveIntegerField(db_default=1, default=1)),
                ("name", models.CharField(max_length=200)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("designation_revision__gte", 1)),
                        name="tenant_designation_rev_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("name__regex", "^\\s*$"), _negated=True),
                        name="tenant_name_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="Membership",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "role",
                    models.CharField(
                        choices=[("admin", "Administrator"), ("viewer", "Viewer")],
                        default="viewer",
                        max_length=6,
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="accounts.tenant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="UserLanguagePreference",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "language",
                    models.CharField(choices=[("en", "English"), ("tr", "Türkçe")], max_length=2),
                ),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="WorkspaceAdminChange",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="workspace_admin_changes",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "administrator",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="workspace_admin_assignments",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="Workspace administrator",
                    ),
                ),
                (
                    "previous_administrator",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="previous_workspace_admin_assignments",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="Previous workspace administrator",
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="accounts.tenant"
                    ),
                ),
            ],
            options={
                "verbose_name": "workspace administrator change",
                "verbose_name_plural": "workspace administrator changes",
            },
        ),
        migrations.CreateModel(
            name="WorkspaceInvitation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("email", models.EmailField(max_length=254)),
                ("token_hash", models.CharField(max_length=64, null=True, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField()),
                ("accepted_at", models.DateTimeField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                (
                    "revoked_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("cancelled", "Cancelled"),
                            ("superseded", "Superseded"),
                            ("member_removed", "Member removed"),
                            ("administrator_changed", "Administrator changed"),
                        ],
                        default="",
                        max_length=21,
                    ),
                ),
                (
                    "delivery_status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("sent", "Sent"),
                            ("failed", "Failed"),
                            ("uncertain", "Uncertain"),
                        ],
                        default="pending",
                        max_length=9,
                    ),
                ),
                (
                    "role",
                    models.CharField(
                        choices=[("admin", "Administrator"), ("viewer", "Viewer")],
                        default="viewer",
                        max_length=6,
                    ),
                ),
                (
                    "accepted_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="accounts.tenant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="WorkspaceMemberRemoval",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="workspace_member_removals",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="accounts.tenant"
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="workspace_removals",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.UniqueConstraint(
                condition=models.Q(("closed_at__isnull", True)),
                fields=("user",),
                name="supportvisit_one_open_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ends_at__gt", models.F("started_at")),
                    (
                        "ends_at__lte",
                        django.db.models.expressions.CombinedExpression(
                            models.F("started_at"),
                            "+",
                            models.Value(datetime.timedelta(seconds=1800)),
                        ),
                    ),
                ),
                name="supportvisit_window_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("closed_at__isnull", True), ("closing__isnull", True)),
                    models.Q(
                        ("closed_at__gte", models.F("started_at")),
                        ("closed_at__isnull", False),
                        ("closed_at__lte", models.F("ends_at")),
                        ("closing__isnull", False),
                        models.Q(
                            models.Q(("closing", "expired"), _negated=True),
                            ("closed_at", models.F("ends_at")),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="supportvisit_closing_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("closing__in", ["left", "expired", "replaced", "signed_out", "revoked"])
                ),
                name="supportvisit_closing_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason__regex", "^\\s*$"), _negated=True),
                name="supportvisit_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportread",
            constraint=models.UniqueConstraint(
                fields=("visit", "resource", "site_id"),
                name="supportread_once_uniq",
                nulls_distinct=False,
            ),
        ),
        migrations.AddConstraint(
            model_name="supportchange",
            constraint=models.UniqueConstraint(
                fields=("visit", "mark"), name="supportchange_once_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="membership",
            constraint=models.UniqueConstraint(
                fields=("tenant", "user"), name="membership_tenant_user_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="membership",
            constraint=models.UniqueConstraint(
                condition=models.Q(("role", "admin")),
                fields=("tenant",),
                name="membership_tenant_administrator_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="membership",
            constraint=models.CheckConstraint(
                condition=models.Q(("role__in", ["admin", "viewer"])), name="membership_role_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="userlanguagepreference",
            constraint=models.CheckConstraint(
                condition=models.Q(("language__in", ["en", "tr"])),
                name="userlanguagepreference_language_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceadminchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("administrator", models.F("previous_administrator")), _negated=True
                ),
                name="workspaceadminchange_administrator_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("delivery_status__in", ["pending", "sent", "failed", "uncertain"])
                ),
                name="workspaceinvitation_delivery_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.CheckConstraint(
                condition=models.Q(("role__in", ["admin", "viewer"])),
                name="workspaceinvitation_role_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "revoked_reason__in",
                        ["", "cancelled", "superseded", "member_removed", "administrator_changed"],
                    )
                ),
                name="workspaceinvitation_revoked_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("revoked_at__isnull", True), ("revoked_reason", "")),
                    models.Q(("accepted_at__isnull", True), ("revoked_at__isnull", False)),
                    _connector="OR",
                ),
                name="workspaceinvitation_revoked_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("accepted_by__isnull", True), ("accepted_at__isnull", False), _connector="OR"
                ),
                name="workspaceinvitation_accepted_by_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.UniqueConstraint(
                condition=models.Q(("accepted_at__isnull", True), ("revoked_at__isnull", True)),
                fields=("tenant", "email"),
                name="workspaceinvitation_tenant_email_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("accepted_at__isnull", True), ("revoked_at__isnull", True), ("role", "admin")
                ),
                fields=("tenant",),
                name="workspaceinvitation_tenant_administrator_uniq",
            ),
        ),
        migrations.RunSQL(
            [
                """
CREATE FUNCTION guard_supportvisit_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    IF OLD.started_at <= statement_timestamp() - INTERVAL '365 days' THEN
                        RETURN OLD;
                    END IF;
                ELSIF OLD.closed_at IS NULL AND NEW.closed_at IS NOT NULL
                    AND to_jsonb(NEW) - 'closed_at' - 'closing' =
                        to_jsonb(OLD) - 'closed_at' - 'closing' THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Support visits can only close once and are retained for 365 days'
                    USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER supportvisit_close_once
    BEFORE DELETE OR UPDATE ON accounts_supportvisit
    FOR EACH ROW EXECUTE FUNCTION guard_supportvisit_change()
""",
                """
CREATE FUNCTION guard_supportread_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE'
                    AND OLD.read_at <= statement_timestamp() - INTERVAL '365 days' THEN
                    RETURN OLD;
                END IF;
                RAISE EXCEPTION 'Support reads are immutable and retained for 365 days'
                    USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER supportread_insert_only
    BEFORE DELETE OR UPDATE ON accounts_supportread
    FOR EACH ROW EXECUTE FUNCTION guard_supportread_change()
""",
                """
CREATE FUNCTION guard_supportediting_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' AND OLD.at <= statement_timestamp() - INTERVAL '365 days' THEN
                    RETURN OLD;
                END IF;
                RAISE EXCEPTION 'Support editing switches are immutable and retained for 365 days'
                    USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER supportediting_insert_only
    BEFORE DELETE OR UPDATE ON accounts_supportediting
    FOR EACH ROW EXECUTE FUNCTION guard_supportediting_change()
""",
                """
CREATE FUNCTION guard_supportchange_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' AND OLD.at <= statement_timestamp() - INTERVAL '365 days' THEN
                    RETURN OLD;
                END IF;
                RAISE EXCEPTION 'Support changes are immutable and retained for 365 days'
                    USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER supportchange_insert_only
    BEFORE DELETE OR UPDATE ON accounts_supportchange
    FOR EACH ROW EXECUTE FUNCTION guard_supportchange_change()
""",
                """
CREATE FUNCTION guard_membership_platform_account() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE
                platform_account boolean;
            BEGIN
                SELECT is_staff OR is_superuser INTO platform_account
                FROM auth_user WHERE id = NEW.user_id FOR SHARE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Workspace memberships require an existing account'
                        USING ERRCODE = '23503';
                END IF;
                IF platform_account THEN
                    RAISE EXCEPTION
                        'Platform administrator accounts cannot hold a workspace membership'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER membership_platform_account_guard
    BEFORE INSERT OR UPDATE OF user_id ON accounts_membership
    FOR EACH ROW EXECUTE FUNCTION guard_membership_platform_account()
""",
                """
CREATE FUNCTION guard_user_platform_flags() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF (NEW.is_staff OR NEW.is_superuser)
                    AND EXISTS (SELECT 1 FROM accounts_membership WHERE user_id = NEW.id) THEN
                    RAISE EXCEPTION
                        'Platform administrator accounts cannot hold a workspace membership'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER user_platform_flags_guard
    BEFORE INSERT OR UPDATE OF id, is_staff, is_superuser ON auth_user
    FOR EACH ROW EXECUTE FUNCTION guard_user_platform_flags()
""",
            ]
        ),
    ]
