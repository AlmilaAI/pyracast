"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import {
    ApiError,
    DisplayError,
    UnconfirmedError,
    liftedInPlace,
} from "@/lib/api/errors";
import { useApiQuery } from "@/lib/api/query";
import {
    ambiguousThousandsDot,
    scaleDecimal,
    unscaleDecimal,
    type ThousandsDotIssue,
    type UnitScale,
} from "@/lib/format/number";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import {
    submission,
    useLeaveGuard,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { decimalValue } from "@/features/portfolio/decimal";
import { ConfirmAction } from "@/ui/action";
import { AppLink } from "@/ui/app-link";
import { ChangedFields, type FieldChange } from "@/ui/changed-fields";
import {
    Field,
    FieldErrors,
    FormAlert,
    Select,
    WriteFailure,
    fieldEntries,
    useErrorTitle,
    useFieldError,
    useWriteErrorMessage,
    type FieldEntry,
} from "@/ui/form";
import { Resource } from "@/ui/resource";
import {
    sameDisplayUnits,
    usePlantUnits,
    type DisplayUnits,
} from "@/ui/plant-units";
import {
    ThousandsDotWarning,
    thousandsDotText,
    useEquivalentHint,
} from "@/ui/thousands-dot-warning";
import { Notice, Tag } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { balanceGroupPeriodLabel } from "@/features/workspace/balance-group-period";

type Schemas = components["schemas"];
type RegimeRow = Schemas["RegimeRowOutput"];
type ConsumptionSiteOutput = Schemas["RegimeConsumptionSiteOutput"];
type LicenceKind = Schemas["LicenceKindEnum"];
type SellerKind = Schemas["SellerKindEnum"];
type SchemeKind = Schemas["SchemeKindEnum"];
type GridLevel = Schemas["GridLevelEnum"];
type SubscriberGroup = Schemas["SubscriberGroupEnum"];
type VoltageLevel = Schemas["VoltageLevelEnum"];
type TariffTimeStructure = Schemas["TariffTimeStructureEnum"];
type MarketParticipant = Schemas["MarketParticipantOutput"];

const regimePath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/regime/";

const licenceKinds: readonly LicenceKind[] = ["licensed", "unlicensed"];
const sellersByLicence: Record<LicenceKind, readonly SellerKind[]> = {
    licensed: ["self", "aggregator", "other"],
    unlicensed: ["incumbent_supplier", "aggregator", "none", "other"],
};
const schemesByLicence: Record<LicenceKind, readonly SchemeKind[]> = {
    licensed: ["market", "yekdem", "yeka", "other"],
    unlicensed: ["unlicensed_purchase", "other"],
};
const schemeDetailSchemes = new Set<SchemeKind>(["yekdem", "yeka", "other"]);
const unlicensedDateFields = [
    ["call_letter_date", "callLetterDate"],
    ["connection_agreement_date", "connectionAgreementDate"],
    ["acceptance_date", "acceptanceDate"],
    ["purchase_start", "purchaseStart"],
] as const;

const gridLevels: readonly GridLevel[] = ["transmission", "distribution"];
const currencies = ["TRY", "EUR", "USD"] as const;
const subscriberGroups: readonly SubscriberGroup[] = [
    "industrial",
    "public_private_services",
    "agricultural",
    "residential",
    "lighting",
    "other",
];
const voltageLevels: readonly VoltageLevel[] = ["low", "medium", "high"];
const tariffStructures: readonly TariffTimeStructure[] = [
    "single_rate",
    "time_of_use",
];

type TriState = "" | "yes" | "no";

type SiteDraft = {
    key: number;
    auto?: boolean;
    name: string;
    contract_power_kw: string;
    same_metering_point: TriState;
    subscriber_group: SubscriberGroup | "";
    subscriber_group_other: string;
    voltage_level: VoltageLevel | "";
    tariff_time_structure: TariffTimeStructure | "";
    meter_code: string;
};

type RegimeTextKey =
    | "first_day"
    | "licence_power_mwe"
    | "licence_power_mwm"
    | "connection_power_mw"
    | "aggregator_name"
    | "aggregator_code"
    | "seller_other"
    | "imbalance_cost_share_pct"
    | "seller_fee_per_mwh"
    | "seller_fee_currency"
    | "scheme_other"
    | "scheme_version"
    | "scheme_addition"
    | "scheme_ends_on"
    | "call_letter_reference"
    | "call_letter_date"
    | "connection_agreement_date"
    | "acceptance_date"
    | "purchase_start";

type RegimeDraft = Record<RegimeTextKey, string> & {
    mode: "add" | "correct";
    entry?: number;
    licence_kind: LicenceKind | "";
    seller: SellerKind | "";
    scheme: SchemeKind | "";
    has_scheme_addition: TriState;
    grid_level: GridLevel | "";
    feeds_consumer_at_connection_point: TriState;
    consumption_sites: SiteDraft[];
};

type EditorAlert = {
    error: unknown;
    fields: Record<string, string>;
    entries: FieldEntry[];
    changes: FieldChange[];
    seq: number;
};

type DecimalFmt = (value: number | null | undefined) => string;

function tenYearsAfter(day: string): string {
    const [year = 0, month = 1, date = 1] = day.split("-").map(Number);
    const y = year + 10;
    const leap = (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0;
    const d = month === 2 && date === 29 && !leap ? 28 : date;
    return `${String(y).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
}

function purchasePhase(
    row: RegimeRow,
    today: string,
): {
    key: "beforeTenYears" | "withinTenYears" | "afterTenYears";
    date: string;
} | null {
    if (
        row.licence_kind !== "unlicensed" ||
        row.scheme !== "unlicensed_purchase" ||
        !row.purchase_start
    )
        return null;
    if (today < row.purchase_start) {
        return { key: "beforeTenYears", date: row.purchase_start };
    }
    const endsOn = tenYearsAfter(row.purchase_start);
    return {
        key: today < endsOn ? "withinTenYears" : "afterTenYears",
        date: endsOn,
    };
}

function inheritUnlicensedGridLevel(
    rows: readonly RegimeRow[],
    firstDay: string,
    currentRow: RegimeRow | null,
): { gridLevel: GridLevel; assumed: boolean } {
    if (
        currentRow &&
        currentRow.licence_kind === "unlicensed" &&
        currentRow.grid_level
    ) {
        return {
            gridLevel: currentRow.grid_level,
            assumed:
                (currentRow.field_sources.grid_level ?? "assumed") ===
                "assumed",
        };
    }
    const unlicensed = rows
        .filter((row) => row.licence_kind === "unlicensed")
        .sort((a, b) => a.first_day.localeCompare(b.first_day));
    if (unlicensed.length === 0) {
        return { gridLevel: "distribution", assumed: true };
    }
    let source: RegimeRow | undefined;
    if (/^\d{4}-\d{2}-\d{2}$/.test(firstDay)) {
        for (const row of unlicensed) {
            if (row.first_day <= firstDay) source = row;
        }
    }
    source ??= unlicensed[0]!;
    return {
        gridLevel: source.grid_level ?? "distribution",
        assumed: (source.field_sources.grid_level ?? "assumed") === "assumed",
    };
}

function canDeleteRegimeRow(
    rows: readonly RegimeRow[],
    row: RegimeRow,
    today: string,
): boolean {
    return (
        rows.length > 1 &&
        rows.some(
            (candidate) =>
                candidate.entry !== row.entry && candidate.first_day <= today,
        )
    );
}

const toTri = (value: boolean | null | undefined): TriState =>
    value === true ? "yes" : value === false ? "no" : "";

const fromTri = (value: TriState): boolean | null =>
    value === "yes" ? true : value === "no" ? false : null;

const optionalText = (value: string): string | null => value.trim() || null;

const fmtInput = (
    fmt: DecimalFmt,
    value: string | number | null | undefined,
): string =>
    value == null ? "" : fmt(typeof value === "number" ? value : Number(value));

function emptySiteDraft(key: number, auto = false): SiteDraft {
    return {
        key,
        auto,
        name: "",
        contract_power_kw: "",
        same_metering_point: "",
        subscriber_group: "",
        subscriber_group_other: "",
        voltage_level: "",
        tariff_time_structure: "",
        meter_code: "",
    };
}

const isBlankSite = (site: SiteDraft): boolean =>
    !(
        site.name.trim() ||
        site.contract_power_kw.trim() ||
        site.same_metering_point ||
        site.subscriber_group ||
        site.subscriber_group_other.trim() ||
        site.voltage_level ||
        site.tariff_time_structure ||
        site.meter_code.trim()
    );

function draftFromSite(
    site: ConsumptionSiteOutput,
    key: number,
    fmt: DecimalFmt,
): SiteDraft {
    return {
        key,
        name: site.name,
        contract_power_kw: fmtInput(fmt, site.contract_power_kw),
        same_metering_point: toTri(site.same_metering_point),
        subscriber_group: site.subscriber_group ?? "",
        subscriber_group_other: site.subscriber_group_other ?? "",
        voltage_level: site.voltage_level ?? "",
        tariff_time_structure: site.tariff_time_structure ?? "",
        meter_code: site.meter_code ?? "",
    };
}

const blankTexts: Record<RegimeTextKey, string> = {
    first_day: "",
    licence_power_mwe: "",
    licence_power_mwm: "",
    connection_power_mw: "",
    aggregator_name: "",
    aggregator_code: "",
    seller_other: "",
    imbalance_cost_share_pct: "",
    seller_fee_per_mwh: "",
    seller_fee_currency: "TRY",
    scheme_other: "",
    scheme_version: "",
    scheme_addition: "",
    scheme_ends_on: "",
    call_letter_reference: "",
    call_letter_date: "",
    connection_agreement_date: "",
    acceptance_date: "",
    purchase_start: "",
};

function newDraft(plant: Plant, timezone: string): RegimeDraft {
    return {
        ...blankTexts,
        mode: "add",
        first_day:
            plant.regime === null
                ? (plant.parameters?.production_start ?? plantDay(timezone))
                : plantDay(timezone),
        licence_kind: "",
        seller: "",
        scheme: "",
        has_scheme_addition: "",
        grid_level: "",
        feeds_consumer_at_connection_point: "",
        consumption_sites: [],
    };
}

function draftFromRow(
    row: RegimeRow,
    fmt: DecimalFmt,
    scale: UnitScale,
): RegimeDraft {
    const unlicensed = row.licence_kind === "unlicensed";
    return {
        mode: "correct",
        entry: row.entry,
        first_day: row.first_day,
        licence_kind: row.licence_kind,
        licence_power_mwe: fmtInput(fmt, row.licence_power_mwe),
        licence_power_mwm: fmtInput(fmt, row.licence_power_mwm),
        connection_power_mw: fmtInput(
            fmt,
            row.connection_power_mw === null
                ? null
                : scaleDecimal(row.connection_power_mw, scale),
        ),
        seller: row.seller,
        aggregator_name: row.aggregator_name ?? "",
        aggregator_code: row.aggregator_code ?? "",
        seller_other: row.seller_other ?? "",
        imbalance_cost_share_pct: fmtInput(fmt, row.imbalance_cost_share_pct),
        seller_fee_per_mwh: fmtInput(fmt, row.seller_fee_per_mwh),
        seller_fee_currency: row.seller_fee_currency ?? "TRY",
        scheme: row.scheme ?? "",
        scheme_other: row.scheme_other ?? "",
        scheme_version: row.scheme_version ?? "",
        has_scheme_addition: toTri(row.has_scheme_addition),
        scheme_addition: row.scheme_addition ?? "",
        scheme_ends_on: row.scheme_ends_on ?? "",
        call_letter_reference: row.call_letter_reference ?? "",
        call_letter_date: row.call_letter_date ?? "",
        connection_agreement_date: row.connection_agreement_date ?? "",
        acceptance_date: row.acceptance_date ?? "",
        purchase_start: row.purchase_start ?? "",
        grid_level: unlicensed ? "" : (row.grid_level ?? ""),
        feeds_consumer_at_connection_point: toTri(
            row.feeds_consumer_at_connection_point,
        ),
        consumption_sites: row.consumption_sites.map((site, i) =>
            draftFromSite(site, i + 1, fmt),
        ),
    };
}

function conflictPlant(error: unknown, id: number): Plant | null {
    if (!(error instanceof ApiError) || error.code !== "regime_entry_changed")
        return null;
    const current = (error.body as { current?: Partial<Plant> } | null)
        ?.current;
    return current?.id === id ? (current as Plant) : null;
}

function focusControl(form: HTMLFormElement | null, name: string) {
    const field = form?.elements.namedItem(name);
    const control = field instanceof RadioNodeList ? field[0] : field;
    if (control instanceof HTMLElement) control.focus();
}

export function RegimeSection({
    plant,
    scope,
    region,
    timezone,
    editable,
    onSaved,
    onChanged,
}: {
    plant: Plant;
    scope: PlantScope;
    region: Site;
    timezone: string;
    editable: boolean;
    onSaved: (plant: Plant) => void;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantRegime");
    const common = useTranslations("Common");
    const format = useFormat();
    const label = useLabel();
    const canManage = useCanManageWorkspace();
    const blocked = canManage ? region.edit_blocked_reason : null;
    const today = plantDay(timezone);
    const panel = useRef<HTMLElement>(null);
    const [editing, setEditing] = useState<{
        draft: RegimeDraft;
        row: RegimeRow | null;
    } | null>(null);
    const [focusTarget, setFocusTarget] = useState<{
        id: string;
        seq: number;
    } | null>(null);
    const [receipt, setReceipt] = useState<
        "saved" | "savedWithWarnings" | "deleted"
    >();
    const [deleting, setDeleting] = useState<{
        entry: number;
        revision: number;
    } | null>(null);
    const [deleteSub, setDeleteSub] = useState<Submission | null>(null);
    const [deleteError, setDeleteError] = useState<unknown>(null);

    const rows = plant.regime?.rows ?? [];
    const activeEdit = editable ? editing : null;
    const activeDelete =
        editable &&
        deleting !== null &&
        rows.some((row) => row.entry === deleting.entry)
            ? deleting
            : null;
    if (!deleteSub && deleting !== null && !activeDelete) setDeleting(null);
    useSubmissionGuard(deleteSub);
    useLeaveGuard(
        !deleteSub &&
            (activeDelete !== null || deleteError instanceof UnconfirmedError),
    );

    useEffect(() => {
        if (activeEdit || !focusTarget) return;
        (
            panel.current?.querySelector<HTMLElement>(
                `[data-regime-focus="${focusTarget.id}"]`,
            ) ??
            panel.current?.querySelector<HTMLElement>(
                '[data-regime-focus="add"]',
            )
        )?.focus();
    }, [activeEdit, focusTarget]);

    const closeEditor = (target: string) => {
        setEditing(null);
        setFocusTarget((c) => ({ id: target, seq: (c?.seq ?? 0) + 1 }));
    };

    async function confirmDelete() {
        if (!activeDelete || deleteSub) return;
        const own = submission();
        setDeleteSub(own);
        setDeleteError(null);
        try {
            const saved = await api.post(regimePath, {
                path: scope,
                body: {
                    operation: "delete",
                    revision: activeDelete.revision,
                    entry: activeDelete.entry,
                },
            });
            own.confirm();
            onSaved(saved);
            setDeleting(null);
            setReceipt("deleted");
            setFocusTarget((c) => ({ id: "add", seq: (c?.seq ?? 0) + 1 }));
            void onChanged();
        } catch (error) {
            if (liftedInPlace(error)) return;
            const current = conflictPlant(error, plant.id);
            if (current) {
                onSaved(current);
                setDeleting(null);
                void onChanged();
            }
            setDeleteError(error);
        } finally {
            setDeleteSub(null);
        }
    }

    const hasLicensedRow = rows.some((row) => row.licence_kind === "licensed");

    return (
        <>
            <section className="panel" ref={panel}>
                <div className="section-heading">
                    <h2>{t("title")}</h2>
                    {editable && !activeEdit && rows.length > 0 && (
                        <button
                            type="button"
                            className="button secondary"
                            data-regime-focus="add"
                            onClick={() => {
                                setReceipt(undefined);
                                setDeleteError(null);
                                setEditing({
                                    draft: newDraft(plant, timezone),
                                    row: null,
                                });
                            }}
                        >
                            {t("addChange")}
                        </button>
                    )}
                </div>
                {blocked && <Notice>{label("PlantEditBlock", blocked)}</Notice>}
                <div className="capacity-receipt" role="status">
                    {receipt === "saved"
                        ? common("saved")
                        : receipt
                          ? t(receipt)
                          : ""}
                </div>
                {deleteError !== null && <WriteFailure error={deleteError} />}
                {activeEdit ? (
                    <RegimeEditor
                        initial={activeEdit.draft}
                        initialRow={activeEdit.row}
                        initialRevision={plant.regime?.revision ?? null}
                        rows={rows}
                        plantId={plant.id}
                        scope={scope}
                        onCancel={() =>
                            closeEditor(
                                activeEdit.draft.mode === "correct" &&
                                    activeEdit.draft.entry !== undefined
                                    ? `edit-${activeEdit.draft.entry}`
                                    : "add",
                            )
                        }
                        onSaved={(saved) => {
                            onSaved(saved);
                            const warned =
                                saved.regime?.rows.some(
                                    (r) => r.warnings.length > 0,
                                ) ?? false;
                            setReceipt(warned ? "savedWithWarnings" : "saved");
                            closeEditor("add");
                            void onChanged();
                        }}
                        onConflict={(current) => {
                            onSaved(current);
                            void onChanged();
                        }}
                    />
                ) : plant.regime === null ? (
                    <div>
                        <p>{t("notDeclared")}</p>
                        <p className="fine">
                            {t(
                                canManage
                                    ? "notDeclaredHelp"
                                    : "notDeclaredViewer",
                            )}
                        </p>
                        {editable && (
                            <button
                                type="button"
                                className="button"
                                data-regime-focus="add"
                                onClick={() => {
                                    setReceipt(undefined);
                                    setEditing({
                                        draft: newDraft(plant, timezone),
                                        row: null,
                                    });
                                }}
                            >
                                {t("addFirst")}
                            </button>
                        )}
                    </div>
                ) : (
                    <div className="capacity-rows">
                        {rows.map((row) => (
                            <RegimeRowCard
                                key={row.entry}
                                row={row}
                                today={today}
                                editable={editable}
                                canDelete={canDeleteRegimeRow(rows, row, today)}
                                confirmingDelete={
                                    activeDelete?.entry === row.entry
                                }
                                deleteBusy={deleteSub !== null}
                                onEdit={() => {
                                    setReceipt(undefined);
                                    setDeleteError(null);
                                    setEditing({
                                        draft: draftFromRow(
                                            row,
                                            format.editableDecimal,
                                            plant.display_units.scale,
                                        ),
                                        row,
                                    });
                                }}
                                onAskDelete={() => {
                                    if (!plant.regime) return;
                                    setDeleteError(null);
                                    setDeleting({
                                        entry: row.entry,
                                        revision: plant.regime.revision,
                                    });
                                }}
                                onCancelDelete={() => setDeleting(null)}
                                onConfirmDelete={() => void confirmDelete()}
                            />
                        ))}
                    </div>
                )}
            </section>
            {hasLicensedRow && (
                <ParticipantSummaryPanel
                    tenantId={scope.tenant_id}
                    today={today}
                />
            )}
        </>
    );
}

function Fact({
    label,
    children,
    className,
}: {
    label: string;
    children: ReactNode;
    className?: string;
}) {
    return (
        <div>
            <dt>{label}</dt>
            <dd className={className}>{children}</dd>
        </div>
    );
}

function ChoiceSelect<T extends string>({
    label,
    name,
    value,
    empty,
    options,
    onChange,
}: {
    label: string;
    name: string;
    value: T | "";
    empty?: string;
    options: readonly (readonly [T, string])[];
    onChange: (next: T | "") => void;
}) {
    return (
        <Select
            label={label}
            name={name}
            value={value}
            onChange={(e) => onChange(e.currentTarget.value as T | "")}
        >
            {empty !== undefined && <option value="">{empty}</option>}
            {options.map(([val, text]) => (
                <option key={val} value={val}>
                    {text}
                </option>
            ))}
        </Select>
    );
}

function RadioGroup<T extends string>({
    name,
    legend,
    value,
    options,
    required = false,
    onChange,
}: {
    name: string;
    legend: string;
    value: T | "";
    options: readonly (readonly [T, string])[];
    required?: boolean;
    onChange: (next: T) => void;
}) {
    const id = useId();
    const error = useFieldError(name);
    const errorId = error ? `${id}-error` : undefined;
    return (
        <fieldset className="mounting-field" aria-describedby={errorId}>
            <legend>{legend}</legend>
            <div className="mounting-options">
                {options.map(([val, text]) => (
                    <label key={val || "unset"} className="check-field">
                        <input
                            type="radio"
                            name={name}
                            value={val}
                            checked={value === val}
                            required={required}
                            aria-describedby={errorId}
                            onChange={() => onChange(val)}
                        />
                        {text}
                    </label>
                ))}
            </div>
            {error && (
                <span className="field-error" id={errorId}>
                    {error}
                </span>
            )}
        </fieldset>
    );
}

function RegimeRowCard({
    row,
    today,
    editable,
    canDelete,
    confirmingDelete,
    deleteBusy,
    onEdit,
    onAskDelete,
    onCancelDelete,
    onConfirmDelete,
}: {
    row: RegimeRow;
    today: string;
    editable: boolean;
    canDelete: boolean;
    confirmingDelete: boolean;
    deleteBusy: boolean;
    onEdit: () => void;
    onAskDelete: () => void;
    onCancelDelete: () => void;
    onConfirmDelete: () => void;
}) {
    const t = useTranslations("PlantRegime");
    const format = useFormat();
    const units = usePlantUnits();
    const label = useLabel();
    const canManage = useCanManageWorkspace();
    const phase = purchasePhase(row, today);

    return (
        <article className="capacity-layout">
            <div className="section-heading">
                <div className="capacity-period">
                    <strong>
                        {t(row.state === "planned" ? "from" : "since", {
                            date: format.longDay(row.first_day),
                        })}
                    </strong>
                    <Tag tone={row.state === "current" ? "success" : "neutral"}>
                        {t(row.state)}
                    </Tag>
                </div>
                {editable && !confirmingDelete && (
                    <div className="button-group">
                        <button
                            type="button"
                            className="button secondary"
                            data-regime-focus={`edit-${row.entry}`}
                            onClick={onEdit}
                        >
                            {t("correct")}
                        </button>
                        {canDelete && (
                            <button
                                type="button"
                                className="button secondary"
                                onClick={onAskDelete}
                            >
                                {t("delete")}
                            </button>
                        )}
                    </div>
                )}
            </div>
            {confirmingDelete && (
                <ConfirmAction
                    label={t("confirmDelete")}
                    cancel={t("cancel")}
                    confirm={t("delete")}
                    confirming={t("deleting")}
                    pending={deleteBusy}
                    onCancel={onCancelDelete}
                    onConfirm={onConfirmDelete}
                >
                    <p>{t("confirmDelete")}</p>
                </ConfirmAction>
            )}
            {canManage &&
                row.warnings.map((warning) => (
                    <div key={warning} className="notice warning">
                        {label("RegimeWarning", warning)}
                    </div>
                ))}
            <dl className="capacity-layout-facts">
                <Fact label={t("licenceLabel")}>
                    {label("LicenceKind", row.licence_kind)}
                </Fact>
                <Fact label={t("sellerLabel")}>
                    {label("SellerKind", row.seller)}
                    {row.aggregator_name ? ` — ${row.aggregator_name}` : ""}
                    {row.aggregator_code ? ` (${row.aggregator_code})` : ""}
                    {row.seller_other ? ` — ${row.seller_other}` : ""}
                </Fact>
                {row.licence_kind === "licensed" &&
                    row.licence_power_mwe !== null && (
                        <Fact label={t("licencePowerMwe")}>
                            {t("mwe", {
                                value: format.recorded(row.licence_power_mwe),
                            })}
                        </Fact>
                    )}
                {row.licence_kind === "licensed" &&
                    row.licence_power_mwm !== null && (
                        <Fact label={t("licencePowerMwm")}>
                            {t("mwm", {
                                value: format.recorded(row.licence_power_mwm),
                            })}
                        </Fact>
                    )}
                <Fact label={t("connectionPowerMw", { unit: units.power })}>
                    {row.connection_power_mw !== null
                        ? format.recordedQuantityScaled(
                              row.connection_power_mw,
                              units.power,
                              units.scale,
                          )
                        : t("notSet")}
                </Fact>
                {canManage && row.imbalance_cost_share_pct !== null && (
                    <Fact label={t("imbalanceShare")}>
                        {t("percent", {
                            value: format.recorded(
                                Number(row.imbalance_cost_share_pct),
                            ),
                        })}
                    </Fact>
                )}
                {canManage &&
                    row.seller_fee_per_mwh !== null &&
                    row.seller_fee_currency && (
                        <Fact label={t("feePerMwh")}>
                            {t("feeWithCurrency", {
                                value: format.recorded(
                                    Number(row.seller_fee_per_mwh),
                                ),
                                currency: row.seller_fee_currency,
                            })}
                        </Fact>
                    )}
                {row.scheme && (
                    <Fact label={t("scheme")}>
                        {label("SchemeKind", row.scheme)}
                        {row.scheme_other ? ` — ${row.scheme_other}` : ""}
                        {row.scheme_version ? ` (${row.scheme_version})` : ""}
                    </Fact>
                )}
                {row.has_scheme_addition !== null && (
                    <Fact label={t("additionLabel")}>
                        {t(row.has_scheme_addition ? "yes" : "no")}
                        {row.scheme_addition ? ` — ${row.scheme_addition}` : ""}
                    </Fact>
                )}
                {row.scheme_ends_on && (
                    <Fact label={t("schemeEndsOn")}>
                        {format.longDay(row.scheme_ends_on)}
                    </Fact>
                )}
                <Fact label={t("gridLevel")} className="capacity-period">
                    <span>
                        {row.grid_level
                            ? label("GridLevel", row.grid_level)
                            : t("notSet")}
                    </span>
                    {row.field_sources.grid_level === "assumed" && (
                        <Tag tone="neutral">
                            {label("ValueSource", "assumed")}
                        </Tag>
                    )}
                </Fact>
                {row.licence_kind === "unlicensed" && (
                    <>
                        {row.call_letter_reference && (
                            <Fact label={t("callLetterReference")}>
                                {row.call_letter_reference}
                            </Fact>
                        )}
                        {unlicensedDateFields.map(([key, msg]) =>
                            row[key] ? (
                                <Fact key={key} label={t(msg)}>
                                    {format.longDay(row[key])}
                                </Fact>
                            ) : null,
                        )}
                        {phase && (
                            <Fact
                                label={t("purchasePeriod")}
                                className="capacity-period"
                            >
                                <span>
                                    {t(phase.key, {
                                        date: format.longDay(phase.date),
                                    })}
                                </span>
                                <Tag tone="neutral">
                                    {label("ValueSource", "derived")}
                                </Tag>
                            </Fact>
                        )}
                        <Fact label={t("feedsConsumerLabel")}>
                            {t(
                                row.feeds_consumer_at_connection_point === true
                                    ? "yes"
                                    : row.feeds_consumer_at_connection_point ===
                                        false
                                      ? "no"
                                      : "notKnown",
                            )}
                        </Fact>
                    </>
                )}
            </dl>
            {row.licence_kind === "unlicensed" &&
                row.consumption_sites.length > 0 && (
                    <div className="capacity-layout-group">
                        <p className="capacity-layout-sub">
                            {t("consumersHeading")}
                        </p>
                        <ul className="capacity-layout-list">
                            {row.consumption_sites.map((site) => {
                                const parts = [
                                    `${t("contractPowerLabel")}: ${
                                        site.contract_power_kw !== null
                                            ? t("kw", {
                                                  value: format.recorded(
                                                      site.contract_power_kw,
                                                  ),
                                              })
                                            : t("notSet")
                                    }`,
                                    site.same_metering_point !== null &&
                                        `${t("sameMeteringLabel")}: ${t(site.same_metering_point ? "yes" : "no")}`,
                                    site.subscriber_group &&
                                        `${label("SubscriberGroup", site.subscriber_group)}${site.subscriber_group_other ? ` (${site.subscriber_group_other})` : ""}`,
                                    site.voltage_level &&
                                        label(
                                            "VoltageLevel",
                                            site.voltage_level,
                                        ),
                                    site.tariff_time_structure &&
                                        label(
                                            "TariffTimeStructure",
                                            site.tariff_time_structure,
                                        ),
                                    site.meter_code,
                                ].filter(Boolean);
                                return (
                                    <li key={site.position}>
                                        <strong>{site.name}</strong>
                                        {` · ${parts.join(" · ")}`}
                                    </li>
                                );
                            })}
                        </ul>
                    </div>
                )}
        </article>
    );
}

function RegimeEditor({
    initial,
    initialRow,
    initialRevision,
    rows,
    plantId,
    scope,
    onCancel,
    onSaved,
    onConflict,
}: {
    initial: RegimeDraft;
    initialRow: RegimeRow | null;
    initialRevision: number | null;
    rows: readonly RegimeRow[];
    plantId: number;
    scope: PlantScope;
    onCancel: () => void;
    onSaved: (plant: Plant) => void;
    onConflict: (plant: Plant) => void;
}) {
    const t = useTranslations("PlantRegime");
    const common = useTranslations("Common");
    const configText = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const liveUnits = usePlantUnits();
    const label = useLabel();
    const writeErrorMessage = useWriteErrorMessage();
    const errorTitle = useErrorTitle();

    const [form, setForm] = useState<RegimeDraft>(initial);
    const [inputUnits, setInputUnits] = useState<DisplayUnits>(liveUnits);
    const [confirmedConnDecimal, setConfirmedConnDecimal] = useState<
        string | null
    >(null);
    const [connDotIssue, setConnDotIssue] = useState<ThousandsDotIssue | null>(
        null,
    );
    const [shownRevision, setShownRevision] = useState<number | null>(
        initialRevision,
    );
    const [baseRow, setBaseRow] = useState<RegimeRow | null>(initialRow);
    const [dirty, setDirty] = useState(false);
    const [deletedConflict, setDeletedConflict] = useState(false);
    const [savingSub, setSavingSub] = useState<Submission | null>(null);
    const [alert, setAlert] = useState<EditorAlert | null>(null);

    const saving = savingSub !== null;
    if (
        !dirty &&
        !saving &&
        !deletedConflict &&
        !(alert?.error instanceof UnconfirmedError) &&
        !sameDisplayUnits(inputUnits, liveUnits)
    ) {
        setInputUnits(liveUnits);
        if (baseRow) {
            setForm((c) => ({
                ...c,
                connection_power_mw: fmtInput(
                    format.editableDecimal,
                    baseRow.connection_power_mw === null
                        ? null
                        : scaleDecimal(
                              baseRow.connection_power_mw,
                              liveUnits.scale,
                          ),
                ),
            }));
        }
    }
    const initialConnText = baseRow
        ? fmtInput(
              format.editableDecimal,
              baseRow.connection_power_mw === null
                  ? null
                  : scaleDecimal(baseRow.connection_power_mw, inputUnits.scale),
          )
        : "";
    const connDotPending = ambiguousThousandsDot(
        form.connection_power_mw,
        inputUnits.scale,
        initialConnText,
        confirmedConnDecimal,
        locale,
    );
    const connEquivalent = useEquivalentHint(
        decimalValue(form.connection_power_mw),
        inputUnits.power,
        connDotPending !== null,
    );

    const nextSiteKey = useRef(initial.consumption_sites.length + 1);
    const alertSeq = useRef(0);
    const editorRef = useRef<HTMLDivElement>(null);
    const formRef = useRef<HTMLFormElement>(null);
    const alertRef = useRef<HTMLDivElement>(null);

    useSubmissionGuard(savingSub);
    useLeaveGuard(
        !saving && (dirty || alert?.error instanceof UnconfirmedError),
    );

    useEffect(() => {
        if (alert) alertRef.current?.focus();
    }, [alert]);

    useEffect(() => {
        const node = editorRef.current;
        if (!node) return;
        const onKeyDown = (event: KeyboardEvent) => {
            if (event.key === "Escape" && !saving) {
                event.preventDefault();
                onCancel();
            }
        };
        node.addEventListener("keydown", onKeyDown);
        return () => node.removeEventListener("keydown", onKeyDown);
    }, [saving, onCancel]);

    function update<K extends keyof RegimeDraft>(
        key: K,
        value: RegimeDraft[K],
    ) {
        setDirty(true);
        setForm((c) => ({ ...c, [key]: value }));
    }

    function selectLicence(next: LicenceKind) {
        setDirty(true);
        setForm((c) => {
            const seller =
                c.seller && sellersByLicence[next].includes(c.seller)
                    ? c.seller
                    : "";
            const scheme: SchemeKind | "" =
                c.scheme && schemesByLicence[next].includes(c.scheme)
                    ? c.scheme
                    : next === "unlicensed"
                      ? "unlicensed_purchase"
                      : "";
            const details = scheme !== "" && schemeDetailSchemes.has(scheme);
            const addition = scheme !== "" && scheme !== "market";
            return {
                ...c,
                licence_kind: next,
                seller,
                scheme,
                ...(scheme !== "other" ? { scheme_other: "" } : {}),
                ...(!details ? { scheme_version: "", scheme_ends_on: "" } : {}),
                ...(!addition
                    ? { has_scheme_addition: "", scheme_addition: "" }
                    : {}),
                ...(next === "unlicensed"
                    ? {
                          licence_power_mwe: "",
                          licence_power_mwm: "",
                          grid_level: "",
                      }
                    : {
                          call_letter_reference: "",
                          call_letter_date: "",
                          connection_agreement_date: "",
                          acceptance_date: "",
                          purchase_start: "",
                          feeds_consumer_at_connection_point: "",
                          consumption_sites: [],
                      }),
            };
        });
    }

    function selectSeller(next: SellerKind) {
        setDirty(true);
        setForm((c) => {
            const autoFeed =
                c.licence_kind === "unlicensed" &&
                next === "none" &&
                c.feeds_consumer_at_connection_point === "";
            return {
                ...c,
                seller: next,
                ...(autoFeed
                    ? {
                          feeds_consumer_at_connection_point: "yes" as const,
                          consumption_sites:
                              c.consumption_sites.length === 0
                                  ? [
                                        emptySiteDraft(
                                            nextSiteKey.current++,
                                            true,
                                        ),
                                    ]
                                  : c.consumption_sites,
                      }
                    : {}),
            };
        });
    }

    function selectScheme(next: SchemeKind | "") {
        setDirty(true);
        setForm((c) => ({
            ...c,
            scheme: next,
            ...(next !== "other" ? { scheme_other: "" } : {}),
            ...(!next || !schemeDetailSchemes.has(next)
                ? { scheme_version: "", scheme_ends_on: "" }
                : {}),
            ...(!next || next === "market"
                ? { has_scheme_addition: "", scheme_addition: "" }
                : {}),
        }));
    }

    function selectFeedsConsumer(next: TriState) {
        setDirty(true);
        setForm((c) => ({
            ...c,
            feeds_consumer_at_connection_point: next,
            consumption_sites:
                next === "yes" && c.consumption_sites.length === 0
                    ? [emptySiteDraft(nextSiteKey.current++, true)]
                    : c.consumption_sites,
        }));
    }

    function updateSite(index: number, patch: Partial<Omit<SiteDraft, "key">>) {
        setDirty(true);
        setForm((c) => ({
            ...c,
            consumption_sites: c.consumption_sites.map((site, i) =>
                i === index ? { ...site, ...patch, auto: false } : site,
            ),
        }));
    }

    function diffRows(
        prev: RegimeRow,
        next: RegimeRow,
        diffUnits: DisplayUnits,
    ): FieldChange[] {
        const unset = t("notSet");
        const day = (v: string | null) => (v ? format.longDay(v) : unset);
        const num = (v: number | null) =>
            v === null ? unset : format.recorded(v);
        const scaledNum = (v: number | null) =>
            v === null ? unset : format.recordedScaled(v, diffUnits.scale);
        const dec = (v: string | null) =>
            v === null ? unset : format.recorded(Number(v));
        const tri = (v: boolean | null) =>
            t(v === true ? "yes" : v === false ? "no" : "notKnown");
        const entries: [string, string, (r: RegimeRow) => string][] = [
            ["first_day", t("appliesFrom"), (r) => format.longDay(r.first_day)],
            [
                "licence_kind",
                t("licenceLabel"),
                (r) => label("LicenceKind", r.licence_kind),
            ],
            ["seller", t("sellerLabel"), (r) => label("SellerKind", r.seller)],
            [
                "aggregator_name",
                t("aggregatorName"),
                (r) => r.aggregator_name ?? unset,
            ],
            [
                "aggregator_code",
                t("aggregatorCode"),
                (r) => r.aggregator_code ?? unset,
            ],
            ["seller_other", t("sellerOther"), (r) => r.seller_other ?? unset],
            [
                "imbalance_cost_share_pct",
                t("imbalanceShare"),
                (r) => dec(r.imbalance_cost_share_pct),
            ],
            [
                "seller_fee_per_mwh",
                t("feePerMwh"),
                (r) => dec(r.seller_fee_per_mwh),
            ],
            [
                "seller_fee_currency",
                t("currency"),
                (r) => r.seller_fee_currency ?? unset,
            ],
            [
                "licence_power_mwe",
                t("licencePowerMwe"),
                (r) => num(r.licence_power_mwe),
            ],
            [
                "licence_power_mwm",
                t("licencePowerMwm"),
                (r) => num(r.licence_power_mwm),
            ],
            [
                "connection_power_mw",
                t("connectionPowerMw", { unit: diffUnits.power }),
                (r) => scaledNum(r.connection_power_mw),
            ],
            [
                "scheme",
                t("scheme"),
                (r) => (r.scheme ? label("SchemeKind", r.scheme) : unset),
            ],
            [
                "scheme_version",
                t("schemeVersion"),
                (r) => r.scheme_version ?? unset,
            ],
            ["scheme_ends_on", t("schemeEndsOn"), (r) => day(r.scheme_ends_on)],
            [
                "grid_level",
                t("gridLevel"),
                (r) =>
                    r.grid_level ? label("GridLevel", r.grid_level) : unset,
            ],
            [
                "feeds_consumer_at_connection_point",
                t("feedsConsumerLabel"),
                (r) => tri(r.feeds_consumer_at_connection_point),
            ],
            [
                "consumption_sites",
                t("consumersHeading"),
                (r) => String(r.consumption_sites.length),
            ],
        ];
        return entries.flatMap(([field, fieldLabel, read]) => {
            const before = read(prev);
            const after = read(next);
            return before === after
                ? []
                : [{ field, label: fieldLabel, before, after }];
        });
    }

    async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (saving || deletedConflict) return;
        setAlert(null);

        const fieldIssues: [string, string][] = [];
        const parseNum = (value: string, field: string): number | null => {
            const parsed = decimalValue(value);
            if (Number.isNaN(parsed)) {
                fieldIssues.push([field, t("invalidNumber")]);
                return null;
            }
            return parsed ?? null;
        };
        const parseDec = (value: string, field: string): string | null => {
            const trimmed = value.trim().replace(",", ".");
            if (trimmed === "") return null;
            if (!/^-?\d+(?:\.\d+)?$/.test(trimmed)) {
                fieldIssues.push([field, t("invalidNumber")]);
                return null;
            }
            return trimmed;
        };

        if (form.seller === "other" && !optionalText(form.seller_other)) {
            fieldIssues.push(["seller_other", t("sellerOtherRequired")]);
        }
        const unlicensed = form.licence_kind === "unlicensed";
        const licensed = form.licence_kind === "licensed";
        const hasCommercial =
            form.seller === "aggregator" || form.seller === "other";
        const fee = hasCommercial
            ? parseDec(form.seller_fee_per_mwh, "seller_fee_per_mwh")
            : null;
        const share = hasCommercial
            ? parseDec(
                  form.imbalance_cost_share_pct,
                  "imbalance_cost_share_pct",
              )
            : null;
        const mwe = licensed
            ? parseNum(form.licence_power_mwe, "licence_power_mwe")
            : null;
        const mwm = licensed
            ? parseNum(form.licence_power_mwm, "licence_power_mwm")
            : null;
        const connDot = ambiguousThousandsDot(
            form.connection_power_mw,
            inputUnits.scale,
            initialConnText,
            confirmedConnDecimal,
            locale,
        );
        setConnDotIssue(connDot);
        if (connDot) {
            fieldIssues.push([
                "connection_power_mw",
                thousandsDotText(connDot, inputUnits.power, format, configText),
            ]);
        }
        const connParsed = connDot
            ? null
            : parseNum(form.connection_power_mw, "connection_power_mw");
        const connMw =
            connParsed === null
                ? null
                : unscaleDecimal(connParsed, inputUnits.scale);
        const feedsConsumer = unlicensed
            ? fromTri(form.feeds_consumer_at_connection_point)
            : null;
        const sites =
            unlicensed && feedsConsumer === true
                ? form.consumption_sites
                      .filter((site) => !(site.auto && isBlankSite(site)))
                      .map((site, i) => ({
                          name: site.name.trim(),
                          contract_power_kw: parseNum(
                              site.contract_power_kw,
                              `consumption_sites.${i}.contract_power_kw`,
                          ),
                          same_metering_point: fromTri(
                              site.same_metering_point,
                          ),
                          subscriber_group: site.subscriber_group || null,
                          subscriber_group_other:
                              site.subscriber_group === "other"
                                  ? optionalText(site.subscriber_group_other)
                                  : null,
                          voltage_level: site.voltage_level || null,
                          tariff_time_structure:
                              site.tariff_time_structure || null,
                          meter_code: optionalText(site.meter_code),
                      }))
                : [];

        if (fieldIssues.length > 0) {
            const fields = Object.fromEntries(fieldIssues);
            setAlert({
                error: new DisplayError(""),
                fields,
                entries: fieldEntries(formRef.current, fields),
                changes: [],
                seq: ++alertSeq.current,
            });
            return;
        }

        const allowDetails =
            form.scheme !== "" && schemeDetailSchemes.has(form.scheme);
        const allowAddition = form.scheme !== "" && form.scheme !== "market";
        const unlText = (key: RegimeTextKey) =>
            unlicensed ? optionalText(form[key]) : null;

        const body: Schemas["RegimeOperationInput"] = {
            operation: form.mode,
            revision: shownRevision,
            ...(form.mode === "correct" && form.entry !== undefined
                ? { entry: form.entry }
                : {}),
            first_day: form.first_day,
            ...(form.licence_kind ? { licence_kind: form.licence_kind } : {}),
            licence_power_mwe: mwe,
            licence_power_mwm: mwm,
            connection_power_mw: connMw,
            ...(form.seller ? { seller: form.seller } : {}),
            aggregator_name:
                form.seller === "aggregator"
                    ? optionalText(form.aggregator_name)
                    : null,
            aggregator_code:
                form.seller === "aggregator"
                    ? optionalText(form.aggregator_code)
                    : null,
            seller_other:
                form.seller === "other"
                    ? optionalText(form.seller_other)
                    : null,
            imbalance_cost_share_pct: share,
            seller_fee_per_mwh: fee,
            seller_fee_currency:
                hasCommercial && fee !== null
                    ? (optionalText(form.seller_fee_currency) ?? "TRY")
                    : null,
            scheme: form.scheme || null,
            scheme_other:
                form.scheme === "other"
                    ? optionalText(form.scheme_other)
                    : null,
            scheme_version: allowDetails
                ? optionalText(form.scheme_version)
                : null,
            has_scheme_addition: allowAddition
                ? fromTri(form.has_scheme_addition)
                : null,
            scheme_addition:
                allowAddition && form.has_scheme_addition === "yes"
                    ? optionalText(form.scheme_addition)
                    : null,
            scheme_ends_on: allowDetails
                ? optionalText(form.scheme_ends_on)
                : null,
            call_letter_reference: unlText("call_letter_reference"),
            call_letter_date: unlText("call_letter_date"),
            connection_agreement_date: unlText("connection_agreement_date"),
            acceptance_date: unlText("acceptance_date"),
            purchase_start: unlText("purchase_start"),
            grid_level: licensed ? form.grid_level || null : null,
            feeds_consumer_at_connection_point: feedsConsumer,
            consumption_sites: sites,
        };

        const own = submission();
        setSavingSub(own);
        try {
            const saved = await api.post(regimePath, { path: scope, body });
            own.confirm();
            onSaved(saved);
        } catch (caught) {
            if (liftedInPlace(caught)) return;
            const current = conflictPlant(caught, plantId);
            let changes: FieldChange[] = [];
            if (current) {
                onConflict(current);
                setShownRevision(current.regime?.revision ?? null);
                if (form.mode === "correct" && form.entry !== undefined) {
                    const serverRow = current.regime?.rows.find(
                        (row) => row.entry === form.entry,
                    );
                    if (!serverRow) {
                        setDeletedConflict(true);
                    } else {
                        if (baseRow)
                            changes = diffRows(
                                baseRow,
                                serverRow,
                                current.display_units,
                            );
                        setBaseRow(serverRow);
                        setInputUnits(current.display_units);
                        setConfirmedConnDecimal(null);
                        setConnDotIssue(null);
                        setForm(
                            draftFromRow(
                                serverRow,
                                format.editableDecimal,
                                current.display_units.scale,
                            ),
                        );
                        setDirty(false);
                    }
                }
            }
            const fields = caught instanceof ApiError ? caught.fields : {};
            setAlert({
                error: caught,
                fields,
                entries: fieldEntries(formRef.current, fields),
                changes,
                seq: ++alertSeq.current,
            });
        } finally {
            setSavingSub(null);
        }
    }

    const allowedSellers = form.licence_kind
        ? sellersByLicence[form.licence_kind]
        : [];
    const allowedSchemes = form.licence_kind
        ? schemesByLicence[form.licence_kind]
        : [];
    const showCommercial =
        form.seller === "aggregator" || form.seller === "other";
    const showSchemeDetails =
        form.scheme !== "" && schemeDetailSchemes.has(form.scheme);
    const showSchemeAddition = form.scheme !== "" && form.scheme !== "market";
    const unlicensedGrid = inheritUnlicensedGridLevel(
        rows,
        form.first_day,
        baseRow,
    );
    const currencyOptions =
        form.seller_fee_currency &&
        !(currencies as readonly string[]).includes(form.seller_fee_currency)
            ? [...currencies, form.seller_fee_currency]
            : currencies;
    const yesNo = [
        ["yes", t("yes")],
        ["no", t("no")],
    ] as const;

    const text = (
        key: RegimeTextKey,
        labelText: string,
        extra?: {
            type?: string;
            maxLength?: number;
            inputMode?: "decimal" | "numeric";
            required?: boolean;
        },
    ) => (
        <Field
            key={key}
            label={labelText}
            name={key}
            value={form[key]}
            onChange={(e) => update(key, e.currentTarget.value)}
            {...extra}
        />
    );

    const siteText = (
        i: number,
        key:
            | "name"
            | "contract_power_kw"
            | "subscriber_group_other"
            | "meter_code",
        labelText: string,
        extra?: {
            maxLength?: number;
            inputMode?: "decimal";
            required?: boolean;
        },
    ) => (
        <Field
            label={labelText}
            name={`consumption_sites.${i}.${key}`}
            value={form.consumption_sites[i]![key]}
            onChange={(e) => updateSite(i, { [key]: e.currentTarget.value })}
            {...extra}
        />
    );

    return (
        <div className="capacity-editor" ref={editorRef}>
            <form
                ref={formRef}
                onSubmit={(event) => void handleSubmit(event)}
                noValidate
            >
                {liveUnits.scale !== inputUnits.scale && (
                    <Notice>
                        {configText("unitChangedDuringEdit", {
                            current: liveUnits.power,
                            form: inputUnits.power,
                        })}
                    </Notice>
                )}
                {alert && (
                    <FormAlert
                        alertRef={alertRef}
                        title={errorTitle(alert.error, common("saveFailed"))}
                        message={writeErrorMessage(alert.error)}
                        entries={alert.entries}
                        onSelect={(name) => focusControl(formRef.current, name)}
                    >
                        {alert.changes.length > 0 && (
                            <ChangedFields changes={alert.changes} />
                        )}
                    </FormAlert>
                )}
                <FieldErrors value={alert?.fields ?? {}}>
                    <fieldset disabled={saving}>
                        <div className="form-grid">
                            {text("first_day", t("appliesFrom"), {
                                type: "date",
                                required: true,
                            })}
                            <RadioGroup
                                name="licence_kind"
                                legend={t("licenceQuestion")}
                                value={form.licence_kind}
                                required
                                options={licenceKinds.map(
                                    (v) =>
                                        [v, label("LicenceKind", v)] as const,
                                )}
                                onChange={selectLicence}
                            />
                            {form.licence_kind && (
                                <RadioGroup
                                    name="seller"
                                    legend={t("sellerQuestion")}
                                    value={form.seller}
                                    required
                                    options={allowedSellers.map(
                                        (v) =>
                                            [
                                                v,
                                                label("SellerKind", v),
                                            ] as const,
                                    )}
                                    onChange={selectSeller}
                                />
                            )}
                            {form.seller === "aggregator" && (
                                <>
                                    {text(
                                        "aggregator_name",
                                        t("aggregatorName"),
                                        { maxLength: 200 },
                                    )}
                                    {text(
                                        "aggregator_code",
                                        t("aggregatorCode"),
                                        { maxLength: 64 },
                                    )}
                                </>
                            )}
                            {form.seller === "other" &&
                                text("seller_other", t("sellerOther"), {
                                    maxLength: 200,
                                    required: true,
                                })}
                            {showCommercial && (
                                <>
                                    {text(
                                        "imbalance_cost_share_pct",
                                        t("imbalanceShare"),
                                        { inputMode: "decimal" },
                                    )}
                                    {text(
                                        "seller_fee_per_mwh",
                                        t("feePerMwh"),
                                        { inputMode: "decimal" },
                                    )}
                                    <ChoiceSelect
                                        label={t("currency")}
                                        name="seller_fee_currency"
                                        value={form.seller_fee_currency}
                                        options={currencyOptions.map(
                                            (c) => [c, c] as const,
                                        )}
                                        onChange={(v) =>
                                            update("seller_fee_currency", v)
                                        }
                                    />
                                </>
                            )}
                            {form.licence_kind === "licensed" && (
                                <>
                                    {text(
                                        "licence_power_mwe",
                                        t("licencePowerMwe"),
                                        { inputMode: "decimal" },
                                    )}
                                    {text(
                                        "licence_power_mwm",
                                        t("licencePowerMwm"),
                                        { inputMode: "decimal" },
                                    )}
                                </>
                            )}
                            {form.licence_kind && (
                                <div>
                                    <Field
                                        label={t("connectionPowerMw", {
                                            unit: inputUnits.power,
                                        })}
                                        name="connection_power_mw"
                                        inputMode="decimal"
                                        value={form.connection_power_mw}
                                        hint={connEquivalent}
                                        onChange={(e) => {
                                            setConfirmedConnDecimal(null);
                                            setConnDotIssue(null);
                                            update(
                                                "connection_power_mw",
                                                e.currentTarget.value,
                                            );
                                        }}
                                    />
                                    {connDotIssue && (
                                        <ThousandsDotWarning
                                            issue={connDotIssue}
                                            unit={inputUnits.power}
                                            onUseWhole={(whole) => {
                                                setConfirmedConnDecimal(null);
                                                setConnDotIssue(null);
                                                update(
                                                    "connection_power_mw",
                                                    whole,
                                                );
                                            }}
                                            onConfirm={(typed) => {
                                                setConfirmedConnDecimal(typed);
                                                setConnDotIssue(null);
                                            }}
                                        />
                                    )}
                                </div>
                            )}
                            {form.licence_kind && (
                                <>
                                    <ChoiceSelect
                                        label={t("scheme")}
                                        name="scheme"
                                        value={form.scheme}
                                        empty={t("notSet")}
                                        options={allowedSchemes.map(
                                            (v) =>
                                                [
                                                    v,
                                                    label("SchemeKind", v),
                                                ] as const,
                                        )}
                                        onChange={selectScheme}
                                    />
                                    {form.scheme === "other" &&
                                        text("scheme_other", t("schemeOther"), {
                                            maxLength: 200,
                                        })}
                                    {showSchemeDetails &&
                                        text(
                                            "scheme_version",
                                            t("schemeVersion"),
                                            { maxLength: 64 },
                                        )}
                                    {showSchemeAddition && (
                                        <ChoiceSelect
                                            label={t("hasSchemeAddition")}
                                            name="has_scheme_addition"
                                            value={form.has_scheme_addition}
                                            empty={t("notKnown")}
                                            options={yesNo}
                                            onChange={(v) =>
                                                update("has_scheme_addition", v)
                                            }
                                        />
                                    )}
                                    {showSchemeAddition &&
                                        form.has_scheme_addition === "yes" &&
                                        text(
                                            "scheme_addition",
                                            t("schemeAddition"),
                                            { maxLength: 200 },
                                        )}
                                    {showSchemeDetails &&
                                        text(
                                            "scheme_ends_on",
                                            t("schemeEndsOn"),
                                            { type: "date" },
                                        )}
                                </>
                            )}
                            {form.licence_kind === "licensed" && (
                                <ChoiceSelect
                                    label={t("gridLevel")}
                                    name="grid_level"
                                    value={form.grid_level}
                                    empty={t("notSet")}
                                    options={gridLevels.map(
                                        (v) =>
                                            [v, label("GridLevel", v)] as const,
                                    )}
                                    onChange={(v) => update("grid_level", v)}
                                />
                            )}
                            {form.licence_kind === "unlicensed" && (
                                <>
                                    <div className="field">
                                        <span className="capacity-layout-heading">
                                            {t("gridLevel")}
                                        </span>
                                        <p className="field-static capacity-period">
                                            <span>
                                                {label(
                                                    "GridLevel",
                                                    unlicensedGrid.gridLevel,
                                                )}
                                            </span>
                                            {unlicensedGrid.assumed && (
                                                <Tag tone="neutral">
                                                    {label(
                                                        "ValueSource",
                                                        "assumed",
                                                    )}
                                                </Tag>
                                            )}
                                        </p>
                                        <span className="field-hint">
                                            {t("gridLevelUnlicensedNote")}
                                        </span>
                                    </div>
                                    {text(
                                        "call_letter_reference",
                                        t("callLetterReference"),
                                        { maxLength: 120 },
                                    )}
                                    {unlicensedDateFields.map(([key, msg]) =>
                                        text(key, t(msg), { type: "date" }),
                                    )}
                                    <RadioGroup
                                        name="feeds_consumer_at_connection_point"
                                        legend={t("feedsConsumer")}
                                        value={
                                            form.feeds_consumer_at_connection_point
                                        }
                                        options={[
                                            ["", t("notKnown")],
                                            ...yesNo,
                                        ]}
                                        onChange={selectFeedsConsumer}
                                    />
                                </>
                            )}
                        </div>
                        {form.licence_kind === "unlicensed" &&
                            form.feeds_consumer_at_connection_point ===
                                "yes" && (
                                <div className="capacity-layout-group">
                                    <div className="section-heading">
                                        <h3>{t("consumersHeading")}</h3>
                                        <button
                                            type="button"
                                            className="button secondary"
                                            onClick={() => {
                                                setDirty(true);
                                                const key =
                                                    nextSiteKey.current++;
                                                setForm((c) => ({
                                                    ...c,
                                                    consumption_sites: [
                                                        ...c.consumption_sites,
                                                        emptySiteDraft(key),
                                                    ],
                                                }));
                                            }}
                                        >
                                            {t("addConsumptionSite")}
                                        </button>
                                    </div>
                                    {form.consumption_sites.map((site, i) => (
                                        <div
                                            key={site.key}
                                            className="capacity-layout"
                                        >
                                            <div className="form-grid">
                                                {siteText(
                                                    i,
                                                    "name",
                                                    t("siteName"),
                                                    {
                                                        maxLength: 120,
                                                        required: true,
                                                    },
                                                )}
                                                {siteText(
                                                    i,
                                                    "contract_power_kw",
                                                    t("contractPowerKw"),
                                                    { inputMode: "decimal" },
                                                )}
                                                <ChoiceSelect
                                                    label={t(
                                                        "sameMeteringPoint",
                                                    )}
                                                    name={`consumption_sites.${i}.same_metering_point`}
                                                    value={
                                                        site.same_metering_point
                                                    }
                                                    empty={t("notKnown")}
                                                    options={yesNo}
                                                    onChange={(v) =>
                                                        updateSite(i, {
                                                            same_metering_point:
                                                                v,
                                                        })
                                                    }
                                                />
                                                <ChoiceSelect
                                                    label={t("subscriberGroup")}
                                                    name={`consumption_sites.${i}.subscriber_group`}
                                                    value={
                                                        site.subscriber_group
                                                    }
                                                    empty={t("notSet")}
                                                    options={subscriberGroups.map(
                                                        (v) =>
                                                            [
                                                                v,
                                                                label(
                                                                    "SubscriberGroup",
                                                                    v,
                                                                ),
                                                            ] as const,
                                                    )}
                                                    onChange={(v) =>
                                                        updateSite(i, {
                                                            subscriber_group: v,
                                                        })
                                                    }
                                                />
                                                {site.subscriber_group ===
                                                    "other" &&
                                                    siteText(
                                                        i,
                                                        "subscriber_group_other",
                                                        t(
                                                            "subscriberGroupOther",
                                                        ),
                                                        { maxLength: 120 },
                                                    )}
                                                <ChoiceSelect
                                                    label={t("voltageLevel")}
                                                    name={`consumption_sites.${i}.voltage_level`}
                                                    value={site.voltage_level}
                                                    empty={t("notSet")}
                                                    options={voltageLevels.map(
                                                        (v) =>
                                                            [
                                                                v,
                                                                label(
                                                                    "VoltageLevel",
                                                                    v,
                                                                ),
                                                            ] as const,
                                                    )}
                                                    onChange={(v) =>
                                                        updateSite(i, {
                                                            voltage_level: v,
                                                        })
                                                    }
                                                />
                                                <ChoiceSelect
                                                    label={t(
                                                        "tariffTimeStructure",
                                                    )}
                                                    name={`consumption_sites.${i}.tariff_time_structure`}
                                                    value={
                                                        site.tariff_time_structure
                                                    }
                                                    empty={t("notSet")}
                                                    options={tariffStructures.map(
                                                        (v) =>
                                                            [
                                                                v,
                                                                label(
                                                                    "TariffTimeStructure",
                                                                    v,
                                                                ),
                                                            ] as const,
                                                    )}
                                                    onChange={(v) =>
                                                        updateSite(i, {
                                                            tariff_time_structure:
                                                                v,
                                                        })
                                                    }
                                                />
                                                {siteText(
                                                    i,
                                                    "meter_code",
                                                    t("meterCode"),
                                                    { maxLength: 64 },
                                                )}
                                            </div>
                                            <button
                                                type="button"
                                                className="button secondary"
                                                onClick={() => {
                                                    setDirty(true);
                                                    setForm((c) => ({
                                                        ...c,
                                                        consumption_sites:
                                                            c.consumption_sites.filter(
                                                                (_, idx) =>
                                                                    idx !== i,
                                                            ),
                                                    }));
                                                }}
                                            >
                                                {t("removeConsumptionSite")}
                                            </button>
                                        </div>
                                    ))}
                                </div>
                            )}
                        <div className="form-footer">
                            <button
                                type="button"
                                className="button secondary"
                                onClick={onCancel}
                            >
                                {t("cancel")}
                            </button>
                            <button
                                type="submit"
                                className="button"
                                disabled={deletedConflict}
                            >
                                {saving ? common("saving") : t("save")}
                            </button>
                        </div>
                    </fieldset>
                </FieldErrors>
            </form>
        </div>
    );
}

function ParticipantSummaryPanel({
    tenantId,
    today,
}: {
    tenantId: number;
    today: string;
}) {
    const t = useTranslations("MarketParticipant");
    const canManage = useCanManageWorkspace();
    const format = useFormat();
    const participant = useApiQuery(
        "/api/tenants/{tenant_id}/market-participant/",
        { path: { tenant_id: tenantId } },
    );

    return (
        <section className="panel">
            <div className="section-heading">
                <div>
                    <h2>{t("title")}</h2>
                    <p className="fine">{t("sharedNote")}</p>
                </div>
                {canManage && (
                    <AppLink
                        className="button secondary"
                        href={`${routes.members(tenantId)}#market-participant`}
                    >
                        {t("edit")}
                    </AppLink>
                )}
            </div>
            <Resource resource={participant} loading={t("loading")}>
                {(data: MarketParticipant) => (
                    <>
                        <dl className="capacity-layout-facts">
                            <Fact label={t("organizationId")}>
                                {data.organization_id ?? t("notSet")}
                            </Fact>
                            <Fact label={t("companyName")}>
                                {data.name ?? t("notSet")}
                            </Fact>
                        </dl>
                        {data.balance_groups.length > 0 && (
                            <div className="capacity-layout-group">
                                <p className="capacity-layout-sub">
                                    {t("balanceGroups")}
                                </p>
                                <ul className="capacity-layout-list">
                                    {data.balance_groups.map((bg) => (
                                        <li key={bg.id}>
                                            <strong>
                                                {balanceGroupPeriodLabel(
                                                    bg,
                                                    format.longDay,
                                                    today,
                                                    t,
                                                )}
                                            </strong>
                                            {bg.group_name
                                                ? ` · ${bg.group_name}`
                                                : ""}
                                            {bg.group_code
                                                ? ` (${bg.group_code})`
                                                : ""}
                                            {bg.damping_pct !== null
                                                ? ` · ${t("dampingValue", { value: format.recorded(Number(bg.damping_pct)) })}`
                                                : ""}
                                        </li>
                                    ))}
                                </ul>
                            </div>
                        )}
                    </>
                )}
            </Resource>
        </section>
    );
}
