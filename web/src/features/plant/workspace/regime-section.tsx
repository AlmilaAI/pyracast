"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, DisplayError, liftedInPlace } from "@/lib/api/errors";
import { useApiQuery } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { decimalValue } from "@/features/portfolio/capacity-value-fields";
import { ConfirmAction } from "@/ui/action";
import { AppLink } from "@/ui/app-link";
import {
    Field,
    FieldErrors,
    Select,
    WriteFailure,
    useFieldError,
    useWriteErrorMessage,
} from "@/ui/form";
import { Resource } from "@/ui/resource";
import { Notice, Tag } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";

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
const gridLevels: readonly GridLevel[] = ["transmission", "distribution"];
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
    name: string;
    contract_power_kw: string;
    same_metering_point: TriState;
    subscriber_group: SubscriberGroup | "";
    subscriber_group_other: string;
    voltage_level: VoltageLevel | "";
    tariff_time_structure: TariffTimeStructure | "";
    meter_code: string;
};

type RegimeDraft = {
    mode: "add" | "correct";
    entry?: number;
    first_day: string;
    licence_kind: LicenceKind | "";
    licence_power_mwe: string;
    licence_power_mwm: string;
    connection_power_mw: string;
    seller: SellerKind | "";
    aggregator_name: string;
    aggregator_code: string;
    seller_other: string;
    imbalance_cost_share_pct: string;
    seller_fee_per_mwh: string;
    seller_fee_currency: string;
    scheme: SchemeKind | "";
    scheme_other: string;
    scheme_version: string;
    has_scheme_addition: TriState;
    scheme_addition: string;
    scheme_ends_on: string;
    call_letter_reference: string;
    call_letter_date: string;
    connection_agreement_date: string;
    acceptance_date: string;
    purchase_start: string;
    grid_level: GridLevel | "";
    unlicensed_grid_level: GridLevel | null;
    unlicensed_grid_assumed: boolean;
    feeds_consumer_at_connection_point: TriState;
    consumption_sites: SiteDraft[];
};

function tenYearsAfter(day: string): string {
    const [year = 0, month = 1, date = 1] = day.split("-").map(Number);
    const targetYear = year + 10;
    const isLeap =
        (targetYear % 4 === 0 && targetYear % 100 !== 0) ||
        targetYear % 400 === 0;
    const clampedDay = month === 2 && date === 29 && !isLeap ? 28 : date;
    return `${String(targetYear).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(clampedDay).padStart(2, "0")}`;
}

function purchasePhase(
    row: RegimeRow,
    today: string,
): { key: "withinTenYears" | "afterTenYears"; endsOn: string } | null {
    if (row.licence_kind !== "unlicensed" || !row.purchase_start) return null;
    const endsOn = tenYearsAfter(row.purchase_start);
    return {
        key: today < endsOn ? "withinTenYears" : "afterTenYears",
        endsOn,
    };
}

function canDeleteRegimeRow(
    rows: readonly RegimeRow[],
    row: RegimeRow,
    today: string,
): boolean {
    if (rows.length <= 1) return false;
    return rows.some(
        (candidate) =>
            candidate.entry !== row.entry && candidate.first_day <= today,
    );
}

function toTriState(value: boolean | null | undefined): TriState {
    if (value === true) return "yes";
    if (value === false) return "no";
    return "";
}

function fromTriState(value: TriState): boolean | null {
    if (value === "yes") return true;
    if (value === "no") return false;
    return null;
}

function emptySiteDraft(key: number): SiteDraft {
    return {
        key,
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

function draftFromSite(site: ConsumptionSiteOutput, key: number): SiteDraft {
    return {
        key,
        name: site.name,
        contract_power_kw:
            site.contract_power_kw === null
                ? ""
                : String(site.contract_power_kw),
        same_metering_point: toTriState(site.same_metering_point),
        subscriber_group: site.subscriber_group ?? "",
        subscriber_group_other: site.subscriber_group_other ?? "",
        voltage_level: site.voltage_level ?? "",
        tariff_time_structure: site.tariff_time_structure ?? "",
        meter_code: site.meter_code ?? "",
    };
}

function newDraft(plant: Plant, timezone: string): RegimeDraft {
    const firstDay =
        plant.regime === null
            ? (plant.parameters?.production_start ?? plantDay(timezone))
            : plantDay(timezone);
    return {
        mode: "add",
        first_day: firstDay,
        licence_kind: "",
        licence_power_mwe: "",
        licence_power_mwm: "",
        connection_power_mw: "",
        seller: "",
        aggregator_name: "",
        aggregator_code: "",
        seller_other: "",
        imbalance_cost_share_pct: "",
        seller_fee_per_mwh: "",
        seller_fee_currency: "TRY",
        scheme: "",
        scheme_other: "",
        scheme_version: "",
        has_scheme_addition: "",
        scheme_addition: "",
        scheme_ends_on: "",
        call_letter_reference: "",
        call_letter_date: "",
        connection_agreement_date: "",
        acceptance_date: "",
        purchase_start: "",
        grid_level: "",
        unlicensed_grid_level: "distribution",
        unlicensed_grid_assumed: true,
        feeds_consumer_at_connection_point: "",
        consumption_sites: [],
    };
}

function draftFromRow(row: RegimeRow): RegimeDraft {
    return {
        mode: "correct",
        entry: row.entry,
        first_day: row.first_day,
        licence_kind: row.licence_kind,
        licence_power_mwe:
            row.licence_power_mwe === null ? "" : String(row.licence_power_mwe),
        licence_power_mwm:
            row.licence_power_mwm === null ? "" : String(row.licence_power_mwm),
        connection_power_mw:
            row.connection_power_mw === null
                ? ""
                : String(row.connection_power_mw),
        seller: row.seller,
        aggregator_name: row.aggregator_name ?? "",
        aggregator_code: row.aggregator_code ?? "",
        seller_other: row.seller_other ?? "",
        imbalance_cost_share_pct: row.imbalance_cost_share_pct ?? "",
        seller_fee_per_mwh: row.seller_fee_per_mwh ?? "",
        seller_fee_currency: row.seller_fee_currency ?? "TRY",
        scheme: row.scheme ?? "",
        scheme_other: row.scheme_other ?? "",
        scheme_version: row.scheme_version ?? "",
        has_scheme_addition: toTriState(row.has_scheme_addition),
        scheme_addition: row.scheme_addition ?? "",
        scheme_ends_on: row.scheme_ends_on ?? "",
        call_letter_reference: row.call_letter_reference ?? "",
        call_letter_date: row.call_letter_date ?? "",
        connection_agreement_date: row.connection_agreement_date ?? "",
        acceptance_date: row.acceptance_date ?? "",
        purchase_start: row.purchase_start ?? "",
        grid_level:
            row.licence_kind === "licensed" ? (row.grid_level ?? "") : "",
        unlicensed_grid_level:
            row.licence_kind === "unlicensed"
                ? (row.grid_level ?? "distribution")
                : "distribution",
        unlicensed_grid_assumed:
            row.licence_kind === "unlicensed"
                ? row.field_sources.grid_level === "assumed"
                : true,
        feeds_consumer_at_connection_point: toTriState(
            row.feeds_consumer_at_connection_point,
        ),
        consumption_sites: row.consumption_sites.map((site, index) =>
            draftFromSite(site, index + 1),
        ),
    };
}

function conflictPlant(error: unknown, id: number): Plant | null {
    if (!(error instanceof ApiError) || error.code !== "regime_entry_changed")
        return null;
    const current = (error.body as { current?: Partial<Plant> } | null)
        ?.current;
    return current && typeof current === "object" && current.id === id
        ? (current as Plant)
        : null;
}

function optionalText(value: string): string | null {
    const trimmed = value.trim();
    return trimmed === "" ? null : trimmed;
}

function optionalNumber(value: string, invalidMessage: string): number | null {
    const parsed = decimalValue(value);
    if (Number.isNaN(parsed)) throw new DisplayError(invalidMessage);
    return parsed === undefined ? null : parsed;
}

function optionalDecimalString(
    value: string,
    invalidMessage: string,
): string | null {
    const trimmed = value.trim().replace(",", ".");
    if (trimmed === "") return null;
    if (!/^-?\d+(?:\.\d+)?$/.test(trimmed))
        throw new DisplayError(invalidMessage);
    return trimmed;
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
    const label = useLabel();
    const canManage = useCanManageWorkspace();
    const blocked = canManage ? region.edit_blocked_reason : null;
    const today = plantDay(timezone);
    const panel = useRef<HTMLElement>(null);
    const [draft, setDraft] = useState<RegimeDraft | null>(null);
    const [focusTarget, setFocusTarget] = useState<{
        id: string;
        seq: number;
    } | null>(null);
    const [receipt, setReceipt] = useState<"saved" | "deleted">();
    const [deletingEntry, setDeletingEntry] = useState<number | null>(null);
    const [deleteBusy, setDeleteBusy] = useState(false);
    const [deleteError, setDeleteError] = useState<unknown>(null);

    const activeDraft = editable ? draft : null;

    useEffect(() => {
        if (activeDraft || !focusTarget) return;
        const target =
            panel.current?.querySelector<HTMLElement>(
                `[data-regime-focus="${focusTarget.id}"]`,
            ) ??
            panel.current?.querySelector<HTMLElement>(
                '[data-regime-focus="add"]',
            );
        target?.focus();
    }, [activeDraft, focusTarget]);

    function closeEditor(target: string) {
        setDraft(null);
        setFocusTarget((current) => ({
            id: target,
            seq: (current?.seq ?? 0) + 1,
        }));
    }

    async function confirmDelete(row: RegimeRow) {
        if (!plant.regime || deleteBusy) return;
        setDeleteBusy(true);
        setDeleteError(null);
        try {
            const saved = await api.post(regimePath, {
                path: scope,
                body: {
                    operation: "delete",
                    revision: plant.regime.revision,
                    entry: row.entry,
                },
            });
            onSaved(saved);
            setDeletingEntry(null);
            setReceipt("deleted");
            setFocusTarget((current) => ({
                id: "add",
                seq: (current?.seq ?? 0) + 1,
            }));
            void onChanged();
        } catch (error) {
            if (liftedInPlace(error)) return;
            const current = conflictPlant(error, plant.id);
            if (current) {
                onSaved(current);
                void onChanged();
            }
            setDeleteError(error);
        } finally {
            setDeleteBusy(false);
        }
    }

    const rows = plant.regime?.rows ?? [];

    return (
        <>
            <section className="panel" ref={panel}>
                <div className="section-heading">
                    <h2>{t("title")}</h2>
                    {editable && !activeDraft && rows.length > 0 && (
                        <button
                            type="button"
                            className="button secondary"
                            data-regime-focus="add"
                            onClick={() => {
                                setReceipt(undefined);
                                setDeleteError(null);
                                setDraft(newDraft(plant, timezone));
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
                        : receipt === "deleted"
                          ? t("deleted")
                          : ""}
                </div>
                {deleteError !== null && <WriteFailure error={deleteError} />}
                {activeDraft ? (
                    <RegimeEditor
                        initial={activeDraft}
                        plant={plant}
                        scope={scope}
                        onCancel={() =>
                            closeEditor(
                                activeDraft.mode === "correct" &&
                                    activeDraft.entry !== undefined
                                    ? `edit-${activeDraft.entry}`
                                    : "add",
                            )
                        }
                        onSaved={(saved) => {
                            onSaved(saved);
                            setReceipt("saved");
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
                        <p className="fine">{t("notDeclaredHelp")}</p>
                        {editable && (
                            <button
                                type="button"
                                className="button"
                                data-regime-focus="add"
                                onClick={() => {
                                    setReceipt(undefined);
                                    setDraft(newDraft(plant, timezone));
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
                                confirmingDelete={deletingEntry === row.entry}
                                deleteBusy={deleteBusy}
                                onEdit={() => {
                                    setReceipt(undefined);
                                    setDeleteError(null);
                                    setDraft(draftFromRow(row));
                                }}
                                onAskDelete={() => {
                                    setDeleteError(null);
                                    setDeletingEntry(row.entry);
                                }}
                                onCancelDelete={() => setDeletingEntry(null)}
                                onConfirmDelete={() => void confirmDelete(row)}
                            />
                        ))}
                    </div>
                )}
            </section>
            <ParticipantSummaryPanel tenantId={scope.tenant_id} />
        </>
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
    const label = useLabel();
    const phase = purchasePhase(row, today);
    const tone =
        row.state === "current"
            ? "success"
            : row.state === "planned"
              ? "neutral"
              : "neutral";

    return (
        <article className="capacity-layout">
            <div className="section-heading">
                <div className="capacity-period">
                    <strong>
                        {row.state === "planned"
                            ? t("from", {
                                  date: format.longDay(row.first_day),
                              })
                            : t("since", {
                                  date: format.longDay(row.first_day),
                              })}
                    </strong>
                    <Tag tone={tone}>
                        {row.state === "current"
                            ? t("current")
                            : row.state === "planned"
                              ? t("planned")
                              : t("past")}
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
            {row.warnings.map((warning) => (
                <Notice key={warning}>{label("RegimeWarning", warning)}</Notice>
            ))}
            <dl className="capacity-layout-facts">
                <div>
                    <dt>{t("licenceQuestion")}</dt>
                    <dd>{label("LicenceKind", row.licence_kind)}</dd>
                </div>
                <div>
                    <dt>{t("sellerQuestion")}</dt>
                    <dd>
                        {label("SellerKind", row.seller)}
                        {row.aggregator_name ? ` — ${row.aggregator_name}` : ""}
                        {row.aggregator_code ? ` (${row.aggregator_code})` : ""}
                        {row.seller_other ? ` — ${row.seller_other}` : ""}
                    </dd>
                </div>
                {row.licence_kind === "licensed" &&
                    row.licence_power_mwe !== null && (
                        <div>
                            <dt>{t("licencePowerMwe")}</dt>
                            <dd>
                                {t("mwe", {
                                    value: format.recorded(
                                        row.licence_power_mwe,
                                    ),
                                })}
                            </dd>
                        </div>
                    )}
                {row.licence_kind === "licensed" &&
                    row.licence_power_mwm !== null && (
                        <div>
                            <dt>{t("licencePowerMwm")}</dt>
                            <dd>
                                {t("mwm", {
                                    value: format.recorded(
                                        row.licence_power_mwm,
                                    ),
                                })}
                            </dd>
                        </div>
                    )}
                <div>
                    <dt>{t("connectionPowerMw")}</dt>
                    <dd>
                        {row.connection_power_mw !== null
                            ? t("mw", {
                                  value: format.recorded(
                                      row.connection_power_mw,
                                  ),
                              })
                            : t("notSet")}
                    </dd>
                </div>
                {row.imbalance_cost_share_pct !== null && (
                    <div>
                        <dt>{t("imbalanceShare")}</dt>
                        <dd>
                            {t("percent", {
                                value: format.recorded(
                                    Number(row.imbalance_cost_share_pct),
                                ),
                            })}
                        </dd>
                    </div>
                )}
                {row.seller_fee_per_mwh !== null && row.seller_fee_currency && (
                    <div>
                        <dt>{t("feePerMwh")}</dt>
                        <dd>
                            {t("feeWithCurrency", {
                                value: format.recorded(
                                    Number(row.seller_fee_per_mwh),
                                ),
                                currency: row.seller_fee_currency,
                            })}
                        </dd>
                    </div>
                )}
                {row.scheme && (
                    <div>
                        <dt>{t("scheme")}</dt>
                        <dd>
                            {label("SchemeKind", row.scheme)}
                            {row.scheme_other ? ` — ${row.scheme_other}` : ""}
                            {row.scheme_version
                                ? ` (${row.scheme_version})`
                                : ""}
                        </dd>
                    </div>
                )}
                {row.has_scheme_addition !== null && (
                    <div>
                        <dt>{t("hasSchemeAddition")}</dt>
                        <dd>
                            {row.has_scheme_addition ? t("yes") : t("no")}
                            {row.scheme_addition
                                ? ` — ${row.scheme_addition}`
                                : ""}
                        </dd>
                    </div>
                )}
                {row.scheme_ends_on && (
                    <div>
                        <dt>{t("schemeEndsOn")}</dt>
                        <dd>{format.longDay(row.scheme_ends_on)}</dd>
                    </div>
                )}
                <div>
                    <dt>{t("gridLevel")}</dt>
                    <dd className="capacity-period">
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
                    </dd>
                </div>
                {row.licence_kind === "unlicensed" && (
                    <>
                        {row.call_letter_reference && (
                            <div>
                                <dt>{t("callLetterReference")}</dt>
                                <dd>{row.call_letter_reference}</dd>
                            </div>
                        )}
                        {row.call_letter_date && (
                            <div>
                                <dt>{t("callLetterDate")}</dt>
                                <dd>{format.longDay(row.call_letter_date)}</dd>
                            </div>
                        )}
                        {row.connection_agreement_date && (
                            <div>
                                <dt>{t("connectionAgreementDate")}</dt>
                                <dd>
                                    {format.longDay(
                                        row.connection_agreement_date,
                                    )}
                                </dd>
                            </div>
                        )}
                        {row.acceptance_date && (
                            <div>
                                <dt>{t("acceptanceDate")}</dt>
                                <dd>{format.longDay(row.acceptance_date)}</dd>
                            </div>
                        )}
                        {row.purchase_start && (
                            <div>
                                <dt>{t("purchaseStart")}</dt>
                                <dd>{format.longDay(row.purchase_start)}</dd>
                            </div>
                        )}
                        {phase && (
                            <div>
                                <dt>{t("purchasePeriod")}</dt>
                                <dd>
                                    {phase.key === "withinTenYears"
                                        ? t("withinTenYears", {
                                              date: format.longDay(
                                                  phase.endsOn,
                                              ),
                                          })
                                        : t("afterTenYears", {
                                              date: format.longDay(
                                                  phase.endsOn,
                                              ),
                                          })}
                                </dd>
                            </div>
                        )}
                        <div>
                            <dt>{t("feedsConsumer")}</dt>
                            <dd>
                                {row.feeds_consumer_at_connection_point === true
                                    ? t("yes")
                                    : row.feeds_consumer_at_connection_point ===
                                        false
                                      ? t("no")
                                      : t("notSet")}
                            </dd>
                        </div>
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
                            {row.consumption_sites.map((site) => (
                                <li key={site.position}>
                                    <strong>{site.name}</strong>
                                    {" · "}
                                    <span>
                                        {t("contractPowerKw")}:{" "}
                                        {site.contract_power_kw !== null
                                            ? t("kw", {
                                                  value: format.recorded(
                                                      site.contract_power_kw,
                                                  ),
                                              })
                                            : t("notSet")}
                                    </span>
                                    {site.same_metering_point !== null && (
                                        <>
                                            {" · "}
                                            <span>
                                                {t("sameMeteringPoint")}{" "}
                                                {site.same_metering_point
                                                    ? t("yes")
                                                    : t("no")}
                                            </span>
                                        </>
                                    )}
                                    {site.subscriber_group && (
                                        <>
                                            {" · "}
                                            <span>
                                                {label(
                                                    "SubscriberGroup",
                                                    site.subscriber_group,
                                                )}
                                                {site.subscriber_group_other
                                                    ? ` (${site.subscriber_group_other})`
                                                    : ""}
                                            </span>
                                        </>
                                    )}
                                    {site.voltage_level && (
                                        <>
                                            {" · "}
                                            <span>
                                                {label(
                                                    "VoltageLevel",
                                                    site.voltage_level,
                                                )}
                                            </span>
                                        </>
                                    )}
                                    {site.tariff_time_structure && (
                                        <>
                                            {" · "}
                                            <span>
                                                {label(
                                                    "TariffTimeStructure",
                                                    site.tariff_time_structure,
                                                )}
                                            </span>
                                        </>
                                    )}
                                    {site.meter_code && (
                                        <>
                                            {" · "}
                                            <span>{site.meter_code}</span>
                                        </>
                                    )}
                                </li>
                            ))}
                        </ul>
                    </div>
                )}
        </article>
    );
}

function RegimeEditor({
    initial,
    plant,
    scope,
    onCancel,
    onSaved,
    onConflict,
}: {
    initial: RegimeDraft;
    plant: Plant;
    scope: PlantScope;
    onCancel: () => void;
    onSaved: (plant: Plant) => void;
    onConflict: (plant: Plant) => void;
}) {
    const t = useTranslations("PlantRegime");
    const common = useTranslations("Common");
    const label = useLabel();
    const writeErrorMessage = useWriteErrorMessage();
    const [form, setForm] = useState<RegimeDraft>(initial);
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState<unknown>(null);
    const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
    const nextSiteKey = useRef(initial.consumption_sites.length + 1);
    const editorRef = useRef<HTMLDivElement>(null);

    useEffect(() => {
        const node = editorRef.current;
        if (!node) return;
        function handleKeyDown(event: KeyboardEvent) {
            if (event.key === "Escape" && !saving) {
                event.preventDefault();
                onCancel();
            }
        }
        node.addEventListener("keydown", handleKeyDown);
        return () => node.removeEventListener("keydown", handleKeyDown);
    }, [saving, onCancel]);

    function update<K extends keyof RegimeDraft>(
        key: K,
        value: RegimeDraft[K],
    ) {
        setForm((current) => ({ ...current, [key]: value }));
    }

    function selectLicence(next: LicenceKind) {
        setForm((current) => {
            const validSeller =
                current.seller &&
                sellersByLicence[next].includes(current.seller)
                    ? current.seller
                    : "";
            const validScheme =
                current.scheme &&
                schemesByLicence[next].includes(current.scheme)
                    ? current.scheme
                    : "";
            return {
                ...current,
                licence_kind: next,
                seller: validSeller,
                scheme: validScheme,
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

    function updateSite(index: number, patch: Partial<Omit<SiteDraft, "key">>) {
        setForm((current) => ({
            ...current,
            consumption_sites: current.consumption_sites.map((site, i) =>
                i === index ? { ...site, ...patch } : site,
            ),
        }));
    }

    function addSite() {
        const key = nextSiteKey.current++;
        setForm((current) => ({
            ...current,
            consumption_sites: [
                ...current.consumption_sites,
                emptySiteDraft(key),
            ],
        }));
    }

    function removeSite(index: number) {
        setForm((current) => ({
            ...current,
            consumption_sites: current.consumption_sites.filter(
                (_, i) => i !== index,
            ),
        }));
    }

    async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (saving) return;
        setSaving(true);
        setError(null);
        setFieldErrors({});
        try {
            const fee = optionalDecimalString(
                form.seller_fee_per_mwh,
                t("invalidNumber"),
            );
            const hasCommercial =
                form.seller === "aggregator" || form.seller === "other";
            const feedsConsumer =
                form.licence_kind === "unlicensed"
                    ? fromTriState(form.feeds_consumer_at_connection_point)
                    : null;
            const sites =
                form.licence_kind === "unlicensed" && feedsConsumer === true
                    ? form.consumption_sites.map((site) => ({
                          name: site.name.trim(),
                          contract_power_kw: optionalNumber(
                              site.contract_power_kw,
                              t("invalidNumber"),
                          ),
                          same_metering_point: fromTriState(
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

            const body: Schemas["RegimeOperationInput"] = {
                operation: form.mode,
                revision: plant.regime?.revision ?? null,
                ...(form.mode === "correct" && form.entry !== undefined
                    ? { entry: form.entry }
                    : {}),
                first_day: form.first_day,
                ...(form.licence_kind
                    ? { licence_kind: form.licence_kind }
                    : {}),
                licence_power_mwe:
                    form.licence_kind === "licensed"
                        ? optionalNumber(
                              form.licence_power_mwe,
                              t("invalidNumber"),
                          )
                        : null,
                licence_power_mwm:
                    form.licence_kind === "licensed"
                        ? optionalNumber(
                              form.licence_power_mwm,
                              t("invalidNumber"),
                          )
                        : null,
                connection_power_mw: optionalNumber(
                    form.connection_power_mw,
                    t("invalidNumber"),
                ),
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
                imbalance_cost_share_pct: hasCommercial
                    ? optionalDecimalString(
                          form.imbalance_cost_share_pct,
                          t("invalidNumber"),
                      )
                    : null,
                seller_fee_per_mwh: hasCommercial ? fee : null,
                seller_fee_currency:
                    hasCommercial && fee !== null
                        ? (optionalText(form.seller_fee_currency) ?? "TRY")
                        : null,
                scheme: form.scheme || null,
                scheme_other:
                    form.scheme === "other"
                        ? optionalText(form.scheme_other)
                        : null,
                scheme_version: optionalText(form.scheme_version),
                has_scheme_addition: fromTriState(form.has_scheme_addition),
                scheme_addition:
                    form.has_scheme_addition === "yes"
                        ? optionalText(form.scheme_addition)
                        : null,
                scheme_ends_on: optionalText(form.scheme_ends_on),
                call_letter_reference:
                    form.licence_kind === "unlicensed"
                        ? optionalText(form.call_letter_reference)
                        : null,
                call_letter_date:
                    form.licence_kind === "unlicensed"
                        ? optionalText(form.call_letter_date)
                        : null,
                connection_agreement_date:
                    form.licence_kind === "unlicensed"
                        ? optionalText(form.connection_agreement_date)
                        : null,
                acceptance_date:
                    form.licence_kind === "unlicensed"
                        ? optionalText(form.acceptance_date)
                        : null,
                purchase_start:
                    form.licence_kind === "unlicensed"
                        ? optionalText(form.purchase_start)
                        : null,
                grid_level:
                    form.licence_kind === "licensed"
                        ? form.grid_level || null
                        : null,
                feeds_consumer_at_connection_point: feedsConsumer,
                consumption_sites: sites,
            };

            const saved = await api.post(regimePath, {
                path: scope,
                body,
            });
            onSaved(saved);
        } catch (caught) {
            if (liftedInPlace(caught)) return;
            const current = conflictPlant(caught, plant.id);
            if (current) onConflict(current);
            if (caught instanceof ApiError) setFieldErrors(caught.fields);
            setError(caught);
        } finally {
            setSaving(false);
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

    return (
        <div className="capacity-editor" ref={editorRef}>
            <form onSubmit={(event) => void handleSubmit(event)} noValidate>
                <FieldErrors value={fieldErrors}>
                    <fieldset disabled={saving}>
                        <div className="form-grid">
                            <Field
                                label={t("appliesFrom")}
                                name="first_day"
                                type="date"
                                required
                                value={form.first_day}
                                onChange={(e) =>
                                    update("first_day", e.currentTarget.value)
                                }
                            />
                            <RadioGroupError name="licence_kind">
                                {(err) => (
                                    <fieldset className="mounting-field">
                                        <legend>{t("licenceQuestion")}</legend>
                                        <div className="mounting-options">
                                            {licenceKinds.map((value) => (
                                                <label
                                                    key={value}
                                                    className="check-field"
                                                >
                                                    <input
                                                        type="radio"
                                                        name="licence_kind"
                                                        value={value}
                                                        checked={
                                                            form.licence_kind ===
                                                            value
                                                        }
                                                        required
                                                        onChange={() =>
                                                            selectLicence(value)
                                                        }
                                                    />
                                                    {label(
                                                        "LicenceKind",
                                                        value,
                                                    )}
                                                </label>
                                            ))}
                                        </div>
                                        {err && (
                                            <span className="field-error">
                                                {err}
                                            </span>
                                        )}
                                    </fieldset>
                                )}
                            </RadioGroupError>
                            {form.licence_kind && (
                                <RadioGroupError name="seller">
                                    {(err) => (
                                        <fieldset className="mounting-field">
                                            <legend>
                                                {t("sellerQuestion")}
                                            </legend>
                                            <div className="mounting-options">
                                                {allowedSellers.map((value) => (
                                                    <label
                                                        key={value}
                                                        className="check-field"
                                                    >
                                                        <input
                                                            type="radio"
                                                            name="seller"
                                                            value={value}
                                                            checked={
                                                                form.seller ===
                                                                value
                                                            }
                                                            required
                                                            onChange={() =>
                                                                update(
                                                                    "seller",
                                                                    value,
                                                                )
                                                            }
                                                        />
                                                        {label(
                                                            "SellerKind",
                                                            value,
                                                        )}
                                                    </label>
                                                ))}
                                            </div>
                                            {err && (
                                                <span className="field-error">
                                                    {err}
                                                </span>
                                            )}
                                        </fieldset>
                                    )}
                                </RadioGroupError>
                            )}
                            {form.seller === "aggregator" && (
                                <>
                                    <Field
                                        label={t("aggregatorName")}
                                        name="aggregator_name"
                                        maxLength={200}
                                        value={form.aggregator_name}
                                        onChange={(e) =>
                                            update(
                                                "aggregator_name",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <Field
                                        label={t("aggregatorCode")}
                                        name="aggregator_code"
                                        maxLength={64}
                                        value={form.aggregator_code}
                                        onChange={(e) =>
                                            update(
                                                "aggregator_code",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                </>
                            )}
                            {form.seller === "other" && (
                                <Field
                                    label={t("sellerOther")}
                                    name="seller_other"
                                    maxLength={200}
                                    value={form.seller_other}
                                    onChange={(e) =>
                                        update(
                                            "seller_other",
                                            e.currentTarget.value,
                                        )
                                    }
                                />
                            )}
                            {showCommercial && (
                                <>
                                    <Field
                                        label={t("imbalanceShare")}
                                        name="imbalance_cost_share_pct"
                                        inputMode="decimal"
                                        value={form.imbalance_cost_share_pct}
                                        onChange={(e) =>
                                            update(
                                                "imbalance_cost_share_pct",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <Field
                                        label={t("feePerMwh")}
                                        name="seller_fee_per_mwh"
                                        inputMode="decimal"
                                        value={form.seller_fee_per_mwh}
                                        onChange={(e) =>
                                            update(
                                                "seller_fee_per_mwh",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <Field
                                        label={t("currency")}
                                        name="seller_fee_currency"
                                        maxLength={3}
                                        value={form.seller_fee_currency}
                                        onChange={(e) =>
                                            update(
                                                "seller_fee_currency",
                                                e.currentTarget.value.toUpperCase(),
                                            )
                                        }
                                    />
                                </>
                            )}
                            {form.licence_kind === "licensed" && (
                                <>
                                    <Field
                                        label={t("licencePowerMwe")}
                                        name="licence_power_mwe"
                                        inputMode="decimal"
                                        value={form.licence_power_mwe}
                                        onChange={(e) =>
                                            update(
                                                "licence_power_mwe",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <Field
                                        label={t("licencePowerMwm")}
                                        name="licence_power_mwm"
                                        inputMode="decimal"
                                        value={form.licence_power_mwm}
                                        onChange={(e) =>
                                            update(
                                                "licence_power_mwm",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                </>
                            )}
                            {form.licence_kind && (
                                <Field
                                    label={t("connectionPowerMw")}
                                    name="connection_power_mw"
                                    inputMode="decimal"
                                    value={form.connection_power_mw}
                                    onChange={(e) =>
                                        update(
                                            "connection_power_mw",
                                            e.currentTarget.value,
                                        )
                                    }
                                />
                            )}
                            {form.licence_kind && (
                                <>
                                    <Select
                                        label={t("scheme")}
                                        name="scheme"
                                        value={form.scheme}
                                        onChange={(e) =>
                                            update(
                                                "scheme",
                                                e.currentTarget.value as
                                                    SchemeKind | "",
                                            )
                                        }
                                    >
                                        <option value="">{t("choose")}</option>
                                        {allowedSchemes.map((value) => (
                                            <option key={value} value={value}>
                                                {label("SchemeKind", value)}
                                            </option>
                                        ))}
                                    </Select>
                                    {form.scheme === "other" && (
                                        <Field
                                            label={t("schemeOther")}
                                            name="scheme_other"
                                            maxLength={200}
                                            value={form.scheme_other}
                                            onChange={(e) =>
                                                update(
                                                    "scheme_other",
                                                    e.currentTarget.value,
                                                )
                                            }
                                        />
                                    )}
                                    <Field
                                        label={t("schemeVersion")}
                                        name="scheme_version"
                                        maxLength={64}
                                        value={form.scheme_version}
                                        onChange={(e) =>
                                            update(
                                                "scheme_version",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <Select
                                        label={t("hasSchemeAddition")}
                                        name="has_scheme_addition"
                                        value={form.has_scheme_addition}
                                        onChange={(e) =>
                                            update(
                                                "has_scheme_addition",
                                                e.currentTarget
                                                    .value as TriState,
                                            )
                                        }
                                    >
                                        <option value="">{t("notSet")}</option>
                                        <option value="yes">{t("yes")}</option>
                                        <option value="no">{t("no")}</option>
                                    </Select>
                                    {form.has_scheme_addition === "yes" && (
                                        <Field
                                            label={t("schemeAddition")}
                                            name="scheme_addition"
                                            maxLength={200}
                                            value={form.scheme_addition}
                                            onChange={(e) =>
                                                update(
                                                    "scheme_addition",
                                                    e.currentTarget.value,
                                                )
                                            }
                                        />
                                    )}
                                    <Field
                                        label={t("schemeEndsOn")}
                                        name="scheme_ends_on"
                                        type="date"
                                        value={form.scheme_ends_on}
                                        onChange={(e) =>
                                            update(
                                                "scheme_ends_on",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                </>
                            )}
                            {form.licence_kind === "licensed" && (
                                <Select
                                    label={t("gridLevel")}
                                    name="grid_level"
                                    value={form.grid_level}
                                    onChange={(e) =>
                                        update(
                                            "grid_level",
                                            e.currentTarget.value as
                                                GridLevel | "",
                                        )
                                    }
                                >
                                    <option value="">{t("notSet")}</option>
                                    {gridLevels.map((value) => (
                                        <option key={value} value={value}>
                                            {label("GridLevel", value)}
                                        </option>
                                    ))}
                                </Select>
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
                                                    form.unlicensed_grid_level ??
                                                        "distribution",
                                                )}
                                            </span>
                                            {form.unlicensed_grid_assumed && (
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
                                    <Field
                                        label={t("callLetterReference")}
                                        name="call_letter_reference"
                                        maxLength={120}
                                        value={form.call_letter_reference}
                                        onChange={(e) =>
                                            update(
                                                "call_letter_reference",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <Field
                                        label={t("callLetterDate")}
                                        name="call_letter_date"
                                        type="date"
                                        value={form.call_letter_date}
                                        onChange={(e) =>
                                            update(
                                                "call_letter_date",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <Field
                                        label={t("connectionAgreementDate")}
                                        name="connection_agreement_date"
                                        type="date"
                                        value={form.connection_agreement_date}
                                        onChange={(e) =>
                                            update(
                                                "connection_agreement_date",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <Field
                                        label={t("acceptanceDate")}
                                        name="acceptance_date"
                                        type="date"
                                        value={form.acceptance_date}
                                        onChange={(e) =>
                                            update(
                                                "acceptance_date",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <Field
                                        label={t("purchaseStart")}
                                        name="purchase_start"
                                        type="date"
                                        value={form.purchase_start}
                                        onChange={(e) =>
                                            update(
                                                "purchase_start",
                                                e.currentTarget.value,
                                            )
                                        }
                                    />
                                    <RadioGroupError name="feeds_consumer_at_connection_point">
                                        {(err) => (
                                            <fieldset className="mounting-field">
                                                <legend>
                                                    {t("feedsConsumer")}
                                                </legend>
                                                <div className="mounting-options">
                                                    {(
                                                        [
                                                            ["", t("notSet")],
                                                            ["yes", t("yes")],
                                                            ["no", t("no")],
                                                        ] as const
                                                    ).map(([val, text]) => (
                                                        <label
                                                            key={val || "unset"}
                                                            className="check-field"
                                                        >
                                                            <input
                                                                type="radio"
                                                                name="feeds_consumer_at_connection_point"
                                                                value={val}
                                                                checked={
                                                                    form.feeds_consumer_at_connection_point ===
                                                                    val
                                                                }
                                                                onChange={() =>
                                                                    update(
                                                                        "feeds_consumer_at_connection_point",
                                                                        val,
                                                                    )
                                                                }
                                                            />
                                                            {text}
                                                        </label>
                                                    ))}
                                                </div>
                                                {err && (
                                                    <span className="field-error">
                                                        {err}
                                                    </span>
                                                )}
                                            </fieldset>
                                        )}
                                    </RadioGroupError>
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
                                            onClick={addSite}
                                        >
                                            {t("addConsumptionSite")}
                                        </button>
                                    </div>
                                    {form.consumption_sites.map(
                                        (site, index) => (
                                            <div
                                                key={site.key}
                                                className="capacity-layout"
                                            >
                                                <div className="form-grid">
                                                    <Field
                                                        label={t("siteName")}
                                                        name={`consumption_sites.${index}.name`}
                                                        maxLength={120}
                                                        required
                                                        value={site.name}
                                                        onChange={(e) =>
                                                            updateSite(index, {
                                                                name: e
                                                                    .currentTarget
                                                                    .value,
                                                            })
                                                        }
                                                    />
                                                    <Field
                                                        label={t(
                                                            "contractPowerKw",
                                                        )}
                                                        name={`consumption_sites.${index}.contract_power_kw`}
                                                        inputMode="decimal"
                                                        value={
                                                            site.contract_power_kw
                                                        }
                                                        onChange={(e) =>
                                                            updateSite(index, {
                                                                contract_power_kw:
                                                                    e
                                                                        .currentTarget
                                                                        .value,
                                                            })
                                                        }
                                                    />
                                                    <Select
                                                        label={t(
                                                            "sameMeteringPoint",
                                                        )}
                                                        name={`consumption_sites.${index}.same_metering_point`}
                                                        value={
                                                            site.same_metering_point
                                                        }
                                                        onChange={(e) =>
                                                            updateSite(index, {
                                                                same_metering_point:
                                                                    e
                                                                        .currentTarget
                                                                        .value as TriState,
                                                            })
                                                        }
                                                    >
                                                        <option value="">
                                                            {t("notSet")}
                                                        </option>
                                                        <option value="yes">
                                                            {t("yes")}
                                                        </option>
                                                        <option value="no">
                                                            {t("no")}
                                                        </option>
                                                    </Select>
                                                    <Select
                                                        label={t(
                                                            "subscriberGroup",
                                                        )}
                                                        name={`consumption_sites.${index}.subscriber_group`}
                                                        value={
                                                            site.subscriber_group
                                                        }
                                                        onChange={(e) =>
                                                            updateSite(index, {
                                                                subscriber_group:
                                                                    e
                                                                        .currentTarget
                                                                        .value as
                                                                        | SubscriberGroup
                                                                        | "",
                                                            })
                                                        }
                                                    >
                                                        <option value="">
                                                            {t("notSet")}
                                                        </option>
                                                        {subscriberGroups.map(
                                                            (value) => (
                                                                <option
                                                                    key={value}
                                                                    value={
                                                                        value
                                                                    }
                                                                >
                                                                    {label(
                                                                        "SubscriberGroup",
                                                                        value,
                                                                    )}
                                                                </option>
                                                            ),
                                                        )}
                                                    </Select>
                                                    {site.subscriber_group ===
                                                        "other" && (
                                                        <Field
                                                            label={t(
                                                                "subscriberGroupOther",
                                                            )}
                                                            name={`consumption_sites.${index}.subscriber_group_other`}
                                                            maxLength={120}
                                                            value={
                                                                site.subscriber_group_other
                                                            }
                                                            onChange={(e) =>
                                                                updateSite(
                                                                    index,
                                                                    {
                                                                        subscriber_group_other:
                                                                            e
                                                                                .currentTarget
                                                                                .value,
                                                                    },
                                                                )
                                                            }
                                                        />
                                                    )}
                                                    <Select
                                                        label={t(
                                                            "voltageLevel",
                                                        )}
                                                        name={`consumption_sites.${index}.voltage_level`}
                                                        value={
                                                            site.voltage_level
                                                        }
                                                        onChange={(e) =>
                                                            updateSite(index, {
                                                                voltage_level: e
                                                                    .currentTarget
                                                                    .value as
                                                                    | VoltageLevel
                                                                    | "",
                                                            })
                                                        }
                                                    >
                                                        <option value="">
                                                            {t("notSet")}
                                                        </option>
                                                        {voltageLevels.map(
                                                            (value) => (
                                                                <option
                                                                    key={value}
                                                                    value={
                                                                        value
                                                                    }
                                                                >
                                                                    {label(
                                                                        "VoltageLevel",
                                                                        value,
                                                                    )}
                                                                </option>
                                                            ),
                                                        )}
                                                    </Select>
                                                    <Select
                                                        label={t(
                                                            "tariffTimeStructure",
                                                        )}
                                                        name={`consumption_sites.${index}.tariff_time_structure`}
                                                        value={
                                                            site.tariff_time_structure
                                                        }
                                                        onChange={(e) =>
                                                            updateSite(index, {
                                                                tariff_time_structure:
                                                                    e
                                                                        .currentTarget
                                                                        .value as
                                                                        | TariffTimeStructure
                                                                        | "",
                                                            })
                                                        }
                                                    >
                                                        <option value="">
                                                            {t("notSet")}
                                                        </option>
                                                        {tariffStructures.map(
                                                            (value) => (
                                                                <option
                                                                    key={value}
                                                                    value={
                                                                        value
                                                                    }
                                                                >
                                                                    {label(
                                                                        "TariffTimeStructure",
                                                                        value,
                                                                    )}
                                                                </option>
                                                            ),
                                                        )}
                                                    </Select>
                                                    <Field
                                                        label={t("meterCode")}
                                                        name={`consumption_sites.${index}.meter_code`}
                                                        maxLength={64}
                                                        value={site.meter_code}
                                                        onChange={(e) =>
                                                            updateSite(index, {
                                                                meter_code:
                                                                    e
                                                                        .currentTarget
                                                                        .value,
                                                            })
                                                        }
                                                    />
                                                </div>
                                                <button
                                                    type="button"
                                                    className="button secondary"
                                                    onClick={() =>
                                                        removeSite(index)
                                                    }
                                                >
                                                    {t("removeConsumptionSite")}
                                                </button>
                                            </div>
                                        ),
                                    )}
                                </div>
                            )}
                        {error !== null && (
                            <Notice error>{writeErrorMessage(error)}</Notice>
                        )}
                        <div className="form-footer">
                            <button
                                type="button"
                                className="button secondary"
                                onClick={onCancel}
                            >
                                {t("cancel")}
                            </button>
                            <button type="submit" className="button">
                                {saving ? common("saving") : t("save")}
                            </button>
                        </div>
                    </fieldset>
                </FieldErrors>
            </form>
        </div>
    );
}

function RadioGroupError({
    name,
    children,
}: {
    name: string;
    children: (error: string | undefined) => React.ReactNode;
}) {
    const error = useFieldError(name);
    return <>{children(error)}</>;
}

function ParticipantSummaryPanel({ tenantId }: { tenantId: number }) {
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
                            <div>
                                <dt>{t("organizationId")}</dt>
                                <dd>
                                    {data.organization_id !== null
                                        ? String(data.organization_id)
                                        : t("notSet")}
                                </dd>
                            </div>
                            <div>
                                <dt>{t("companyName")}</dt>
                                <dd>{data.name ?? t("notSet")}</dd>
                            </div>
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
                                                {bg.ends_before
                                                    ? t("periodRange", {
                                                          start: format.longDay(
                                                              bg.starts_on,
                                                          ),
                                                          end: format.longDay(
                                                              bg.ends_before,
                                                          ),
                                                      })
                                                    : t("periodOngoing", {
                                                          start: format.longDay(
                                                              bg.starts_on,
                                                          ),
                                                      })}
                                            </strong>
                                            {bg.group_name
                                                ? ` · ${bg.group_name}`
                                                : ""}
                                            {bg.group_code
                                                ? ` (${bg.group_code})`
                                                : ""}
                                            {bg.damping_pct !== null
                                                ? ` · ${t("percent", { value: format.recorded(Number(bg.damping_pct)) })}`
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
