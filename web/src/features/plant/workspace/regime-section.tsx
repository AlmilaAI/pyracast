"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { decimalValue } from "@/features/portfolio/decimal";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import {
    ApiError,
    DisplayError,
    UnconfirmedError,
    liftedInPlace,
} from "@/lib/api/errors";
import { ambiguousThousandsDot } from "@/lib/format/number";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import {
    submission,
    useLeaveGuard,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import type { components } from "@/lib/schema";
import { ConfirmAction } from "@/ui/action";
import { ChangedFields, type FieldChange } from "@/ui/changed-fields";
import {
    Field,
    FieldErrors,
    FormAlert,
    Select,
    WriteFailure,
    fieldEntries,
    useErrorTitle,
    useWriteErrorMessage,
    type FieldEntry,
} from "@/ui/form";
import { RadioGroup } from "@/ui/radio-group";
import { thousandsDotText } from "@/ui/thousands-dot-warning";
import { Notice, Tag } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";

type Schemas = components["schemas"];
type RegimeRow = Schemas["RegimeRowOutput"];
type LicenceKind = Schemas["LicenceKindEnum"];
type SellerKind = Schemas["SellerKindEnum"];
type GridLevel = Schemas["GridLevelEnum"];
type SupportPriceUnit = Schemas["SupportPriceUnitEnum"];

const regimePath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/regime/";

const licenceKinds: readonly LicenceKind[] = ["licensed", "unlicensed"];
const sellersByLicence: Record<LicenceKind, readonly SellerKind[]> = {
    licensed: ["self", "aggregator", "other"],
    unlicensed: ["incumbent_supplier", "aggregator", "none", "other"],
};
const gridLevels: readonly GridLevel[] = ["transmission", "distribution"];
const supportPriceUnits: readonly SupportPriceUnit[] = [
    "us_cent_kwh",
    "tl_mwh",
];

type TriState = "" | "yes" | "no";

type EditedRow = {
    mode: "add" | "correct";
    entry?: number;
    first_day: string;
};

type RegimeDraft = EditedRow & {
    licence_kind: LicenceKind | "";
    seller: SellerKind | "";
    seller_other: string;
    grid_level: GridLevel | "";
    feeds_consumer_at_connection_point: TriState;
};

/** What the person changed of the support price; the saved one stands for the rest. */
type OwnSupportPrice = { amount?: string; unit?: SupportPriceUnit | "" };

type EditorAlert = {
    error: unknown;
    fields: Record<string, string>;
    entries: FieldEntry[];
    changes: FieldChange[];
    seq: number;
};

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

type RegimeAnswers = Omit<RegimeDraft, keyof EditedRow>;

function rowInForce(
    rows: readonly RegimeRow[],
    firstDay: string,
): RegimeRow | null {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(firstDay)) return null;
    let match: RegimeRow | null = null;
    for (const row of rows) {
        if (
            row.first_day <= firstDay &&
            (!match || row.first_day > match.first_day)
        ) {
            match = row;
        }
    }
    return match;
}

/** Whether support runs on the first day of a period with the pay of `row`. */
const paysSupport = (
    row: RegimeRow | null,
    firstDay = row?.first_day ?? "",
): boolean =>
    (row?.scheme === "yekdem" || row?.scheme === "yeka") &&
    (!row.scheme_ends_on || firstDay <= row.scheme_ends_on);

/** The day since when this price holds: a row added for another reason took the price over. */
function priceHoldsSince(rows: readonly RegimeRow[], row: RegimeRow): string {
    const earlier = rows
        .filter((other) => other.first_day < row.first_day)
        .toSorted((a, b) => b.first_day.localeCompare(a.first_day));
    const change = earlier.findIndex(
        (other) =>
            other.scheme !== row.scheme ||
            other.support_price !== row.support_price ||
            other.support_price_unit !== row.support_price_unit,
    );
    const same = change < 0 ? earlier : earlier.slice(0, change);
    return same.at(-1)?.first_day ?? row.first_day;
}

function useSupportPriceText() {
    const t = useTranslations("PlantRegime");
    const format = useFormat();
    const label = useLabel();
    return (row: RegimeRow) =>
        row.support_price == null || !row.support_price_unit
            ? t("notSet")
            : `${format.recorded(row.support_price)} ${label("SupportPriceUnit", row.support_price_unit)}`;
}

function draftGridLevel(row: RegimeRow): GridLevel | "" {
    if (
        row.licence_kind === "licensed" ||
        row.field_sources.grid_level === "declared"
    ) {
        return row.grid_level ?? "";
    }
    return "";
}

function draftSeller(row: RegimeRow): SellerKind | "" {
    return row.field_sources.seller === "assumed" ? "" : row.seller;
}

function fieldsFromRow(row: RegimeRow | null): RegimeAnswers {
    if (!row) {
        return {
            licence_kind: "",
            seller: "",
            seller_other: "",
            grid_level: "",
            feeds_consumer_at_connection_point: "",
        };
    }
    return {
        licence_kind: row.licence_kind,
        seller: draftSeller(row),
        seller_other: row.seller_other ?? "",
        grid_level: draftGridLevel(row),
        feeds_consumer_at_connection_point:
            row.licence_kind === "unlicensed"
                ? toTri(row.feeds_consumer_at_connection_point)
                : "",
    };
}

/** The person's own answers over those of the row in force, as far as they fit the licence. */
function answersInForce(
    row: RegimeRow | null,
    own: Partial<RegimeAnswers>,
): RegimeAnswers {
    const inherited = fieldsFromRow(row);
    const answers = { ...inherited, ...own };
    const { licence_kind } = answers;
    const seller =
        answers.seller &&
        licence_kind &&
        sellersByLicence[licence_kind].includes(answers.seller)
            ? answers.seller
            : "";
    const allUsedOnSite =
        licence_kind === "unlicensed" &&
        seller === "none" &&
        own.seller === "none";
    return {
        ...answers,
        seller,
        seller_other: seller === "other" ? answers.seller_other : "",
        feeds_consumer_at_connection_point:
            own.feeds_consumer_at_connection_point ??
            (inherited.feeds_consumer_at_connection_point ||
                (allUsedOnSite ? "yes" : "")),
    };
}

function newRow(plant: Plant, timezone: string): EditedRow {
    return {
        mode: "add",
        first_day:
            (plant.regime === null && plant.parameters?.production_start) ||
            plantDay(timezone),
    };
}

function correctedRow(row: RegimeRow): EditedRow {
    return { mode: "correct", entry: row.entry, first_day: row.first_day };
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
    const label = useLabel();
    const canManage = useCanManageWorkspace();
    const blocked = canManage ? region.edit_blocked_reason : null;
    const today = plantDay(timezone);
    const panel = useRef<HTMLElement>(null);
    const [editing, setEditing] = useState<{
        target: EditedRow;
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

    return (
        <section className="panel" ref={panel}>
            <h2 className="sr-only">{t("title")}</h2>
            {editable && !activeEdit && rows.length > 0 && (
                <div className="section-heading">
                    <button
                        type="button"
                        className="button secondary"
                        data-regime-focus="add"
                        onClick={() => {
                            setReceipt(undefined);
                            setDeleteError(null);
                            setEditing({
                                target: newRow(plant, timezone),
                                row: null,
                            });
                        }}
                    >
                        {t("addChange")}
                    </button>
                </div>
            )}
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
                    initial={activeEdit.target}
                    initialRow={activeEdit.row}
                    initialRevision={plant.regime?.revision ?? null}
                    rows={rows}
                    plantId={plant.id}
                    scope={scope}
                    onCancel={() =>
                        closeEditor(
                            activeEdit.target.mode === "correct" &&
                                activeEdit.target.entry !== undefined
                                ? `edit-${activeEdit.target.entry}`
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
                    {editable && (
                        <button
                            type="button"
                            className="button"
                            data-regime-focus="add"
                            onClick={() => {
                                setReceipt(undefined);
                                setEditing({
                                    target: newRow(plant, timezone),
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
                            priceSince={priceHoldsSince(rows, row)}
                            today={today}
                            editable={editable}
                            canDelete={canDeleteRegimeRow(rows, row, today)}
                            confirmingDelete={activeDelete?.entry === row.entry}
                            deleteBusy={deleteSub !== null}
                            onEdit={() => {
                                setReceipt(undefined);
                                setDeleteError(null);
                                setEditing({
                                    target: correctedRow(row),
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
    hint,
    options,
    onChange,
}: {
    label: string;
    name: string;
    value: T | "";
    empty?: string;
    hint?: string;
    options: readonly (readonly [T, string])[];
    onChange: (next: T | "") => void;
}) {
    return (
        <Select
            label={label}
            name={name}
            value={value}
            hint={hint}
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

function SavedSchemeFacts({
    row,
    phase,
}: {
    row: RegimeRow;
    phase: ReturnType<typeof purchasePhase>;
}) {
    const t = useTranslations("PlantRegime");
    const onboarding = useTranslations("PlantOnboarding");
    const format = useFormat();
    const label = useLabel();

    if (!row.scheme) return null;
    if (row.scheme === "unlicensed_purchase" && phase) return null;

    const isMarket = row.scheme === "market";
    const schemeTitle = isMarket
        ? onboarding("schemeLabel")
        : row.scheme === "unlicensed_purchase"
          ? onboarding("schemeLabel")
          : t("supportScheme");
    const schemeValue =
        row.scheme === "market" ||
        row.scheme === "yekdem" ||
        row.scheme === "yeka" ||
        row.scheme === "other"
            ? onboarding(`schemeOption.${row.scheme}`)
            : t("unlicensedPurchase");

    return (
        <>
            <Fact label={schemeTitle} className="capacity-period">
                <span>{schemeValue}</span>
                {row.field_sources.scheme === "assumed" && (
                    <Tag tone="neutral">{label("ValueSource", "assumed")}</Tag>
                )}
            </Fact>
            {row.scheme_ends_on && (
                <Fact label={t("schemeEndsOn")} className="capacity-period">
                    <span>{format.longDay(row.scheme_ends_on)}</span>
                    {row.field_sources.scheme_ends_on === "assumed" && (
                        <Tag tone="neutral">
                            {label("ValueSource", "assumed")}
                        </Tag>
                    )}
                </Fact>
            )}
        </>
    );
}

function RegimeRowCard({
    row,
    priceSince,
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
    priceSince: string;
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
    const canManage = useCanManageWorkspace();
    const supportPriceText = useSupportPriceText();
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
                <Fact label={t("sellerLabel")} className="capacity-period">
                    <span>
                        {label("SellerKind", row.seller)}
                        {row.seller_other ? ` — ${row.seller_other}` : ""}
                    </span>
                    {row.field_sources.seller === "assumed" && (
                        <Tag tone="neutral">
                            {label("ValueSource", "assumed")}
                        </Tag>
                    )}
                </Fact>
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
                <SavedSchemeFacts
                    row={row}
                    phase={row.licence_kind === "unlicensed" ? phase : null}
                />
                {paysSupport(row) && (
                    <Fact label={t("supportPrice")}>
                        {supportPriceText(row)}
                        {row.support_price_unit === "tl_mwh" &&
                            ` (${t("since", { date: format.longDay(priceSince) })})`}
                    </Fact>
                )}
                {row.licence_kind === "unlicensed" && (
                    <>
                        {phase && (
                            <Fact label={t("purchasePeriod")}>
                                {t(phase.key, {
                                    date: format.longDay(phase.date),
                                })}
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
        </article>
    );
}

function SupportPriceFields({
    amount,
    unit,
    onChange,
}: {
    amount: string;
    unit: SupportPriceUnit | "";
    onChange: (change: OwnSupportPrice) => void;
}) {
    const t = useTranslations("PlantRegime");
    const label = useLabel();
    return (
        <div className="form-grid">
            <Field
                label={t("supportPrice")}
                name="support_price"
                inputMode="decimal"
                autoComplete="off"
                value={amount}
                hint={t("supportPriceHint")}
                onChange={(e) => onChange({ amount: e.currentTarget.value })}
            />
            <ChoiceSelect
                label={t("supportPriceUnit")}
                name="support_price_unit"
                value={unit}
                empty={t("chooseUnit")}
                hint={unit === "tl_mwh" ? t("liraPriceHint") : undefined}
                options={supportPriceUnits.map(
                    (v) => [v, label("SupportPriceUnit", v)] as const,
                )}
                onChange={(next) => onChange({ unit: next })}
            />
        </div>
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
    initial: EditedRow;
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
    const onboarding = useTranslations("PlantOnboarding");
    const common = useTranslations("Common");
    const format = useFormat();
    const label = useLabel();
    const writeErrorMessage = useWriteErrorMessage();
    const errorTitle = useErrorTitle();

    const [target, setTarget] = useState(initial);
    const [own, setOwn] = useState<Partial<RegimeAnswers>>({});
    const [ownPrice, setOwnPrice] = useState<OwnSupportPrice>({});
    const [shownRevision, setShownRevision] = useState<number | null>(
        initialRevision,
    );
    const [baseRows, setBaseRows] = useState<readonly RegimeRow[]>(rows);
    const [baseRow, setBaseRow] = useState<RegimeRow | null>(
        () => initialRow ?? rowInForce(rows, initial.first_day),
    );
    const [dirty, setDirty] = useState(false);
    const [deletedConflict, setDeletedConflict] = useState(false);
    const [savingSub, setSavingSub] = useState<Submission | null>(null);
    const [alert, setAlert] = useState<EditorAlert | null>(null);

    const numbers = useTranslations("PlantConfiguration");
    const supportPriceText = useSupportPriceText();

    const form: RegimeDraft = { ...target, ...answersInForce(baseRow, own) };
    const asksPrice =
        form.licence_kind === "licensed" &&
        paysSupport(baseRow, form.first_day);
    const price = {
        amount:
            ownPrice.amount ?? format.editableDecimal(baseRow?.support_price),
        unit: ownPrice.unit ?? baseRow?.support_price_unit ?? "",
    };
    const saving = savingSub !== null;
    const alertSeq = useRef(0);
    const editorRef = useRef<HTMLDivElement>(null);
    const formRef = useRef<HTMLFormElement>(null);
    const alertRef = useRef<HTMLDivElement>(null);

    useSubmissionGuard(savingSub);
    const unsaved = dirty || alert?.error instanceof UnconfirmedError;
    useLeaveGuard(!saving && unsaved);

    useEffect(() => {
        if (alert) alertRef.current?.focus();
    }, [alert]);

    useEffect(() => {
        const node = editorRef.current;
        if (!node) return;
        const onKeyDown = (event: KeyboardEvent) => {
            if (event.key === "Escape" && !saving && !unsaved) {
                event.preventDefault();
                onCancel();
            }
        };
        node.addEventListener("keydown", onKeyDown);
        return () => node.removeEventListener("keydown", onKeyDown);
    }, [saving, unsaved, onCancel]);

    function updateFirstDay(first_day: string) {
        setDirty(true);
        setTarget((current) => ({ ...current, first_day }));
        if (target.mode === "add" && first_day)
            setBaseRow(rowInForce(baseRows, first_day));
    }

    function answer(change: Partial<RegimeAnswers>) {
        setDirty(true);
        setOwn((current) => ({ ...current, ...change }));
    }

    /** The price as it is sent. Left alone it is not sent, so the saved one stays. */
    function enteredPrice(
        issues: [string, string][],
    ): Pick<
        Schemas["RegimeOperationInput"],
        "support_price" | "support_price_unit"
    > {
        if (
            !asksPrice ||
            (ownPrice.amount === undefined && ownPrice.unit === undefined)
        )
            return {};
        if (!price.amount.trim())
            return { support_price: null, support_price_unit: null };
        if (!price.unit) {
            issues.push(["support_price_unit", t("unitRequired")]);
            return {};
        }
        const amount = decimalValue(price.amount) ?? Number.NaN;
        // No support price stands below 100 TL/MWh, so 6.650 is meant as 6650.
        const thousands =
            price.unit === "tl_mwh" && amount < 100
                ? ambiguousThousandsDot(price.amount, 1000, "", null, "en")
                : null;
        if (thousands || Number.isNaN(amount)) {
            issues.push([
                "support_price",
                thousands
                    ? thousandsDotText(
                          thousands,
                          label("SupportPriceUnit", price.unit),
                          format,
                          numbers,
                          undefined,
                          false,
                      )
                    : t("enterPrice"),
            ]);
            return {};
        }
        return { support_price: amount, support_price_unit: price.unit };
    }

    function diffRows(prev: RegimeRow, next: RegimeRow): FieldChange[] {
        const unset = t("notSet");
        const tri = (v: boolean | null) =>
            t(v === true ? "yes" : v === false ? "no" : "notKnown");
        const schemeText = (r: RegimeRow) => {
            if (!r.scheme) return unset;
            if (
                r.scheme === "market" ||
                r.scheme === "yekdem" ||
                r.scheme === "yeka" ||
                r.scheme === "other"
            ) {
                return onboarding(`schemeOption.${r.scheme}`);
            }
            return t("unlicensedPurchase");
        };
        const entries: [string, string, (r: RegimeRow) => string][] = [
            ["first_day", t("appliesFrom"), (r) => format.longDay(r.first_day)],
            [
                "licence_kind",
                t("licenceLabel"),
                (r) => label("LicenceKind", r.licence_kind),
            ],
            ["seller", t("sellerLabel"), (r) => label("SellerKind", r.seller)],
            ["seller_other", t("sellerOther"), (r) => r.seller_other ?? unset],
            [
                "grid_level",
                t("gridLevel"),
                (r) =>
                    r.grid_level ? label("GridLevel", r.grid_level) : unset,
            ],
            ["scheme", t("supportScheme"), schemeText],
            [
                "scheme_ends_on",
                t("schemeEndsOn"),
                (r) =>
                    r.scheme_ends_on ? format.longDay(r.scheme_ends_on) : unset,
            ],
            ["support_price", t("supportPrice"), supportPriceText],
            [
                "feeds_consumer_at_connection_point",
                t("feedsConsumerLabel"),
                (r) => tri(r.feeds_consumer_at_connection_point),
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
        if (form.seller === "other" && !optionalText(form.seller_other)) {
            fieldIssues.push(["seller_other", t("sellerOtherRequired")]);
        }
        const sentPrice = enteredPrice(fieldIssues);
        const [firstIssue] = fieldIssues;
        if (firstIssue) {
            const fields = Object.fromEntries(fieldIssues);
            setAlert({
                // As the server's refusals do; the box lists it once, at its field.
                error: new DisplayError(firstIssue[1]),
                fields,
                entries: fieldEntries(formRef.current, fields),
                changes: [],
                seq: ++alertSeq.current,
            });
            return;
        }

        const unlicensed = form.licence_kind === "unlicensed";
        const body: Schemas["RegimeOperationInput"] = {
            operation: form.mode,
            revision: shownRevision,
            ...(form.mode === "correct" && form.entry !== undefined
                ? { entry: form.entry }
                : {}),
            first_day: form.first_day,
            ...(form.licence_kind ? { licence_kind: form.licence_kind } : {}),
            ...(form.seller ? { seller: form.seller } : {}),
            ...(form.seller === "other"
                ? { seller_other: optionalText(form.seller_other) }
                : {}),
            ...(form.licence_kind === "licensed"
                ? { grid_level: form.grid_level || null }
                : {}),
            ...(unlicensed
                ? {
                      feeds_consumer_at_connection_point: fromTri(
                          form.feeds_consumer_at_connection_point,
                      ),
                  }
                : {}),
            ...sentPrice,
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
                const serverRows = current.regime?.rows ?? [];
                onConflict(current);
                setShownRevision(current.regime?.revision ?? null);
                setBaseRows(serverRows);
                if (form.mode === "correct" && form.entry !== undefined) {
                    const serverRow = serverRows.find(
                        (row) => row.entry === form.entry,
                    );
                    if (!serverRow) {
                        setDeletedConflict(true);
                    } else {
                        if (baseRow) changes = diffRows(baseRow, serverRow);
                        setBaseRow(serverRow);
                        setTarget(correctedRow(serverRow));
                        setOwn({});
                        setOwnPrice({});
                        setDirty(false);
                    }
                } else if (form.mode === "add") {
                    const nextRow = rowInForce(serverRows, form.first_day);
                    if (baseRow && nextRow)
                        changes = diffRows(baseRow, nextRow);
                    setBaseRow(nextRow);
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
    const sellerAssumed =
        baseRow !== null &&
        baseRow.field_sources.seller === "assumed" &&
        form.licence_kind === baseRow.licence_kind;
    const yesNo = [
        ["yes", t("yes")],
        ["no", t("no")],
    ] as const;

    return (
        <div className="capacity-editor" ref={editorRef}>
            <form
                ref={formRef}
                onSubmit={(event) => void handleSubmit(event)}
                noValidate
            >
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
                            <Field
                                label={t("appliesFrom")}
                                name="first_day"
                                type="date"
                                value={form.first_day}
                                required
                                onChange={(e) =>
                                    updateFirstDay(e.currentTarget.value)
                                }
                            />
                            <RadioGroup
                                name="licence_kind"
                                legend={t("licenceQuestion")}
                                value={form.licence_kind}
                                required
                                options={licenceKinds.map(
                                    (v) =>
                                        [v, label("LicenceKind", v)] as const,
                                )}
                                onChange={(licence_kind) =>
                                    answer({ licence_kind })
                                }
                            />
                            {form.licence_kind && (
                                <RadioGroup
                                    name="seller"
                                    legend={t("sellerQuestion")}
                                    value={form.seller}
                                    required={!sellerAssumed}
                                    options={allowedSellers.map(
                                        (v) =>
                                            [
                                                v,
                                                label("SellerKind", v),
                                            ] as const,
                                    )}
                                    onChange={(seller) => answer({ seller })}
                                />
                            )}
                            {form.seller === "other" && (
                                <Field
                                    label={t("sellerOther")}
                                    name="seller_other"
                                    value={form.seller_other}
                                    maxLength={200}
                                    required
                                    onChange={(e) =>
                                        answer({
                                            seller_other: e.currentTarget.value,
                                        })
                                    }
                                />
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
                                    onChange={(grid_level) =>
                                        answer({ grid_level })
                                    }
                                />
                            )}
                            {form.licence_kind === "unlicensed" && (
                                <RadioGroup
                                    name="feeds_consumer_at_connection_point"
                                    legend={t("feedsConsumer")}
                                    value={
                                        form.feeds_consumer_at_connection_point
                                    }
                                    options={[["", t("notKnown")], ...yesNo]}
                                    onChange={(next) =>
                                        answer({
                                            feeds_consumer_at_connection_point:
                                                next,
                                        })
                                    }
                                />
                            )}
                        </div>
                        {baseRow?.scheme &&
                            (form.mode === "correct" || asksPrice) && (
                                <dl
                                    className="capacity-layout-facts"
                                    data-regime-saved-scheme=""
                                >
                                    <SavedSchemeFacts
                                        row={baseRow}
                                        phase={null}
                                    />
                                </dl>
                            )}
                        {asksPrice && (
                            <SupportPriceFields
                                {...price}
                                onChange={(change) => {
                                    setDirty(true);
                                    setOwnPrice((current) => ({
                                        ...current,
                                        ...change,
                                    }));
                                }}
                            />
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
