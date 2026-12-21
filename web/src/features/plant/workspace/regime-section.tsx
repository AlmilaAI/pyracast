"use client";
import { useTranslations } from "next-intl";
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
import { resourceState } from "@/ui/resource-state";
import { Notice, Tag } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { balanceGroupPeriodLabel } from "@/features/workspace/balance-group-period";

type Schemas = components["schemas"];
type RegimeRow = Schemas["RegimeRowOutput"];
type LicenceKind = Schemas["LicenceKindEnum"];
type SellerKind = Schemas["SellerKindEnum"];
type GridLevel = Schemas["GridLevelEnum"];
type MarketParticipant = Schemas["MarketParticipantOutput"];

const regimePath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/regime/";

const licenceKinds: readonly LicenceKind[] = ["licensed", "unlicensed"];
const sellersByLicence: Record<LicenceKind, readonly SellerKind[]> = {
    licensed: ["self", "aggregator", "other"],
    unlicensed: ["incumbent_supplier", "aggregator", "none", "other"],
};
const gridLevels: readonly GridLevel[] = ["transmission", "distribution"];

type TriState = "" | "yes" | "no";

type RegimeDraft = {
    mode: "add" | "correct";
    entry?: number;
    first_day: string;
    licence_kind: LicenceKind | "";
    seller: SellerKind | "";
    seller_other: string;
    grid_level: GridLevel | "";
    feeds_consumer_at_connection_point: TriState;
};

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

type InheritedField =
    | "licence_kind"
    | "seller"
    | "seller_other"
    | "grid_level"
    | "feeds_consumer_at_connection_point";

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

function draftGridLevel(row: RegimeRow): GridLevel | "" {
    if (
        row.licence_kind === "licensed" ||
        row.field_sources.grid_level === "declared"
    ) {
        return row.grid_level ?? "";
    }
    return "";
}

function fieldsFromRow(
    row: RegimeRow | null,
): Pick<RegimeDraft, InheritedField> {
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
        seller: row.seller,
        seller_other: row.seller_other ?? "",
        grid_level: draftGridLevel(row),
        feeds_consumer_at_connection_point:
            row.licence_kind === "unlicensed"
                ? toTri(row.feeds_consumer_at_connection_point)
                : "",
    };
}

function applyInForce(
    current: RegimeDraft,
    base: RegimeRow | null,
    touched: ReadonlySet<InheritedField>,
): RegimeDraft {
    const inherited = fieldsFromRow(base);
    const licence_kind = touched.has("licence_kind")
        ? current.licence_kind
        : inherited.licence_kind;
    let seller = touched.has("seller") ? current.seller : inherited.seller;
    if (
        seller &&
        (!licence_kind || !sellersByLicence[licence_kind].includes(seller))
    ) {
        seller = "";
    }
    const seller_other =
        seller !== "other"
            ? ""
            : touched.has("seller_other")
              ? current.seller_other
              : inherited.seller_other;
    const grid_level = touched.has("grid_level")
        ? current.grid_level
        : inherited.grid_level;
    const feeds_consumer_at_connection_point = touched.has(
        "feeds_consumer_at_connection_point",
    )
        ? current.feeds_consumer_at_connection_point
        : inherited.feeds_consumer_at_connection_point;
    return {
        ...current,
        licence_kind,
        seller,
        seller_other,
        grid_level,
        feeds_consumer_at_connection_point,
    };
}

function newDraft(plant: Plant, timezone: string): RegimeDraft {
    const first_day =
        plant.regime === null
            ? (plant.parameters?.production_start ?? plantDay(timezone))
            : plantDay(timezone);
    const base =
        plant.regime === null ? null : rowInForce(plant.regime.rows, first_day);
    return {
        mode: "add",
        first_day,
        ...fieldsFromRow(base),
    };
}

function draftFromRow(row: RegimeRow): RegimeDraft {
    return {
        mode: "correct",
        entry: row.entry,
        first_day: row.first_day,
        ...fieldsFromRow(row),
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
                                    draft: newDraft(plant, timezone),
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
                                        draft: draftFromRow(row),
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
                    {row.seller_other ? ` — ${row.seller_other}` : ""}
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
    const format = useFormat();
    const label = useLabel();
    const writeErrorMessage = useWriteErrorMessage();
    const errorTitle = useErrorTitle();

    const [form, setForm] = useState<RegimeDraft>(initial);
    const [shownRevision, setShownRevision] = useState<number | null>(
        initialRevision,
    );
    const [baseRows, setBaseRows] = useState<readonly RegimeRow[]>(rows);
    const [baseRow, setBaseRow] = useState<RegimeRow | null>(initialRow);
    const [touched, setTouched] = useState<ReadonlySet<InheritedField>>(
        () => new Set(),
    );
    const [dirty, setDirty] = useState(false);
    const [deletedConflict, setDeletedConflict] = useState(false);
    const [savingSub, setSavingSub] = useState<Submission | null>(null);
    const [alert, setAlert] = useState<EditorAlert | null>(null);

    const saving = savingSub !== null;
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

    function updateFirstDay(nextFirstDay: string) {
        setDirty(true);
        setForm((c) => {
            const next = { ...c, first_day: nextFirstDay };
            if (c.mode === "add" && /^\d{4}-\d{2}-\d{2}$/.test(nextFirstDay)) {
                return applyInForce(
                    next,
                    rowInForce(baseRows, nextFirstDay),
                    touched,
                );
            }
            return next;
        });
    }

    function updateField<K extends InheritedField>(
        key: K,
        value: RegimeDraft[K],
    ) {
        setDirty(true);
        setTouched((prev) => new Set(prev).add(key));
        setForm((c) => ({ ...c, [key]: value }));
    }

    function selectLicence(next: LicenceKind) {
        setDirty(true);
        setTouched((prev) => new Set(prev).add("licence_kind"));
        setForm((c) => {
            const seller =
                c.seller && sellersByLicence[next].includes(c.seller)
                    ? c.seller
                    : "";
            return {
                ...c,
                licence_kind: next,
                seller,
                ...(seller !== "other" ? { seller_other: "" } : {}),
            };
        });
    }

    function selectSeller(next: SellerKind) {
        setDirty(true);
        const autoFeed =
            form.licence_kind === "unlicensed" &&
            next === "none" &&
            form.feeds_consumer_at_connection_point === "";
        setTouched((prev) => {
            const updated = new Set(prev).add("seller");
            if (autoFeed) updated.add("feeds_consumer_at_connection_point");
            return updated;
        });
        setForm((c) => ({
            ...c,
            seller: next,
            ...(next !== "other" ? { seller_other: "" } : {}),
            ...(autoFeed
                ? { feeds_consumer_at_connection_point: "yes" as const }
                : {}),
        }));
    }

    function diffRows(prev: RegimeRow, next: RegimeRow): FieldChange[] {
        const unset = t("notSet");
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
            ["seller_other", t("sellerOther"), (r) => r.seller_other ?? unset],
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
                        setForm(draftFromRow(serverRow));
                        setDirty(false);
                    }
                } else if (form.mode === "add") {
                    const prevInForce = rowInForce(baseRows, form.first_day);
                    const nextInForce = rowInForce(serverRows, form.first_day);
                    if (prevInForce && nextInForce) {
                        changes = diffRows(prevInForce, nextInForce);
                    }
                    setForm((c) => applyInForce(c, nextInForce, touched));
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
    const unlicensedGrid = inheritUnlicensedGridLevel(
        baseRows,
        form.first_day,
        baseRow,
    );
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
                            {form.seller === "other" && (
                                <Field
                                    label={t("sellerOther")}
                                    name="seller_other"
                                    value={form.seller_other}
                                    maxLength={200}
                                    required
                                    onChange={(e) =>
                                        updateField(
                                            "seller_other",
                                            e.currentTarget.value,
                                        )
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
                                    onChange={(v) =>
                                        updateField("grid_level", v)
                                    }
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
                                        onChange={(next) =>
                                            updateField(
                                                "feeds_consumer_at_connection_point",
                                                next,
                                            )
                                        }
                                    />
                                </>
                            )}
                        </div>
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
    const state = resourceState(participant);
    if (state.status === "loading") return null;
    if (
        state.status === "ready" &&
        state.data.organization_id === null &&
        state.data.name === null &&
        state.data.balance_groups.length === 0
    ) {
        return null;
    }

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
