"use client";
import { PlantDataCard } from "@/ui/plant-link";
import { useQueryClient } from "@tanstack/react-query";
import { useLocale, useTranslations } from "next-intl";
import { useRef, useState } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, DisplayError } from "@/lib/api/errors";
import { keys } from "@/lib/api/keys";
import { useOwner } from "@/lib/api/query";
import {
    ambiguousThousandsDot,
    scaleDecimal,
    unscaleDecimal,
    type ThousandsDotIssue,
} from "@/lib/format/number";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { plantExport } from "@/lib/exports";
import { plantViews, type PlantAddress, type PlantView } from "@/lib/routes";
import {
    MountingField,
    mountingInput,
    meterPointInput,
    type Configuration,
} from "@/features/portfolio/plant-configuration-fields";
import { decimalValue } from "@/features/portfolio/capacity-value-fields";
import { MoveToRecycleBin } from "@/features/trash/move-to-recycle-bin";
import { ViewNav } from "@/ui/action";
import { ExportDownload } from "@/ui/export-download";
import { ActionForm, Field, Select, formText } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { sameDisplayUnits, usePlantUnits } from "@/ui/plant-units";
import {
    ThousandsDotWarning,
    thousandsDotText,
} from "@/ui/thousands-dot-warning";
import { useLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { ProductionAbovePower } from "../production-above-power";
import { onDemandSection } from "../on-demand-section";
import { RegionSettings } from "../region-settings";
import { Reminders } from "../reminders";
import { PanelCare } from "./panel-care";
import { CapacityList } from "./capacity-list";
import { stationsHoldAc } from "./capacity-rows";
import { ParameterConflict } from "./parameter-conflict";
import { conflictDraft, loadedDraft } from "./parameters-draft";

const plantCode = onDemandSection(() =>
    import("./plant-code").then((module) => module.PlantCode),
);
const regime = onDemandSection(() =>
    import("./regime-section").then((module) => module.RegimeSection),
);
const PlantCode = plantCode.Section;
const RegimeSection = regime.Section;

export function SettingsSection({
    plant,
    sitesUpdates,
    scope,
    region,
    timezone,
    view,
    leaving,
    show,
    onSaved,
    onChanged,
    onDeleted,
}: {
    plant: Plant;
    sitesUpdates: number;
    scope: PlantScope;
    region: Site;
    timezone: string;
    view: PlantView<"settings">;
    leaving: boolean;
    show: (next: PlantAddress) => void;
    onSaved: (plant: Plant) => void;
    onChanged: () => Promise<unknown>;
    onDeleted: () => Promise<void>;
}) {
    const t = useTranslations("PlantWorkspace");
    const exportFile = useTranslations("ExportFile");
    const label = useLabel();
    const { manage: canManage, write: canWrite } = useWorkspaceCapabilities();
    const editable = canManage && !region.edit_blocked_reason;
    const intervalEditable = canWrite && !region.edit_blocked_reason;
    const labels = {
        reminders: t("emailReminders"),
        configuration: t("technicalDetails"),
        sales: t("sales"),
    };
    const activeViewRef = useRef<HTMLButtonElement>(null);
    const commonProps = { plant, scope, onSaved, onChanged };
    const prepareView = (next: PlantView<"settings">) => {
        if (next === "sales") regime.prepare();
        else if (next === "configuration" && editable) plantCode.prepare();
    };
    return (
        <>
            <ViewNav
                label={t("plantSettings")}
                views={plantViews.settings.map((name) => [name, labels[name]])}
                current={view}
                activeRef={activeViewRef}
                onSelect={(next) => show({ view: next })}
                onApproach={prepareView}
            />
            <fieldset
                disabled={leaving}
                inert={leaving}
                aria-busy={leaving || undefined}
            >
                {view === "configuration" ? (
                    <>
                        {canManage && region.edit_blocked_reason && (
                            <Notice>
                                {label(
                                    "PlantEditBlock",
                                    region.edit_blocked_reason,
                                )}
                            </Notice>
                        )}
                        <ProductionAbovePower
                            reasons={plant.parameters?.forecast_reasons}
                            surface="settings"
                        />
                        {plant.parameters && (
                            <CapacityList
                                {...commonProps}
                                productionStart={
                                    plant.parameters.production_start
                                }
                                timezone={timezone}
                                permitted={editable}
                                canEnterInverterCapacity={canWrite}
                            />
                        )}
                        <PlantConfiguration
                            {...commonProps}
                            region={region}
                            editable={editable}
                            showForecastInterval={!intervalEditable}
                            timezone={timezone}
                        />
                        {intervalEditable && (
                            <ForecastIntervalSection
                                plant={plant}
                                sitesUpdates={sitesUpdates}
                                scope={scope}
                                onSaved={onSaved}
                                onChanged={onChanged}
                            />
                        )}
                        {canManage && (
                            <PanelCare
                                key={plant.id}
                                scope={scope}
                                editable={editable}
                                tracking={
                                    plant.capacity.rows
                                        .find((row) => row.state === "current")
                                        ?.arrays.some(
                                            (array) =>
                                                array.mount === "single_axis" ||
                                                array.mount === "dual_axis",
                                        ) ?? false
                                }
                                onChanged={onChanged}
                            />
                        )}
                        {canManage && (
                            <PlantDataCard
                                tenant={scope.tenant_id}
                                region={region}
                            />
                        )}
                        {editable && (
                            <PlantCode
                                scope={scope}
                                plantName={plant.name}
                                onlyWhenUsed={isUnlicensed(plant)}
                            />
                        )}
                        <div className="plant-download">
                            <ExportDownload
                                label={t("downloadPlant")}
                                build={() =>
                                    plantExport(
                                        {
                                            ...plant,
                                            timezone,
                                            displayUnits: plant.display_units,
                                        },
                                        region,
                                        plant.parameters,
                                        plant.capacity,
                                        exportFile("files.technical_details"),
                                    )
                                }
                            />
                        </div>
                    </>
                ) : view === "sales" ? (
                    <RegimeSection
                        {...commonProps}
                        region={region}
                        timezone={timezone}
                        editable={editable}
                    />
                ) : (
                    <Reminders
                        scope={scope}
                        region={region}
                        focusFallback={activeViewRef}
                    />
                )}
            </fieldset>
            {canManage && view === "configuration" && (
                <section className="panel">
                    <h2 className="sr-only">{t("deletion")}</h2>
                    <MoveToRecycleBin
                        name={plant.name}
                        scope={scope}
                        onDeleted={() => void onDeleted()}
                    />
                </section>
            )}
        </>
    );
}

function isUnlicensed(plant: Plant) {
    const rows = plant.regime?.rows ?? [];
    return (
        rows.find((row) => row.state === "current")?.licence_kind ===
            "unlicensed" && !rows.some((row) => row.licence_kind === "licensed")
    );
}

function conflictPlant(error: unknown, id: number): Plant | null {
    if (
        !(error instanceof ApiError) ||
        error.code !== "plant_parameters_changed"
    )
        return null;
    const current = (error.body as { current?: Partial<Plant> } | null)
        ?.current;
    return current &&
        typeof current === "object" &&
        current.id === id &&
        typeof current.parameters_revision === "number"
        ? (current as Plant)
        : null;
}

type ForecastIntervalState =
    | {
          status: "synced";
          base: string;
          value: string;
          formKey: number;
      }
    | {
          status: "awaiting";
          after: number;
          savedKey: string;
          value: string;
          formKey: number;
      };

function reconcileForecastInterval(
    state: ForecastIntervalState,
    serverKey: string,
    serverValue: string,
    sitesUpdates: number,
): ForecastIntervalState {
    if (state.status === "awaiting") {
        if (sitesUpdates <= state.after) return state;
        if (serverKey === state.savedKey) {
            return {
                status: "synced",
                base: serverKey,
                value: state.value,
                formKey: state.formKey,
            };
        }
        return {
            status: "synced",
            base: serverKey,
            value: serverValue,
            formKey: state.formKey + 1,
        };
    }
    if (state.base === serverKey) return state;
    return {
        status: "synced",
        base: serverKey,
        value: serverValue,
        formKey: state.formKey + 1,
    };
}

function ForecastIntervalSection({
    plant,
    sitesUpdates,
    scope,
    onSaved,
    onChanged,
}: {
    plant: Plant;
    sitesUpdates: number;
    scope: PlantScope;
    onSaved: (plant: Plant) => void;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantWorkspace");
    const client = useQueryClient();
    const owner = useOwner();
    const sitesKey = keys.request(owner, "/api/tenants/{tenant_id}/sites/", {
        path: { tenant_id: scope.tenant_id },
    });
    const serverValue = String(plant.forecast_interval_minutes);
    const serverKey = `${plant.id}:${serverValue}`;
    const [state, setState] = useState<ForecastIntervalState>(() => ({
        status: "synced",
        base: serverKey,
        value: serverValue,
        formKey: 0,
    }));
    const current = reconcileForecastInterval(
        state,
        serverKey,
        serverValue,
        sitesUpdates,
    );
    if (current !== state) setState(current);
    return (
        <section className="panel">
            <h2>{t("forecastInterval")}</h2>
            <ActionForm
                key={current.formKey}
                submit={t("save")}
                onSubmit={async (data) => {
                    const interval =
                        formText(data, "forecast_interval_minutes") === "15"
                            ? 15
                            : 60;
                    const saved = await api.put(
                        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast-interval/",
                        {
                            path: scope,
                            body: { forecast_interval_minutes: interval },
                        },
                    );
                    const savedValue = String(saved.forecast_interval_minutes);
                    const savedKey = `${saved.id}:${savedValue}`;
                    const after =
                        client.getQueryState(sitesKey)?.dataUpdateCount ?? 0;
                    setState((previous) => ({
                        status: "awaiting",
                        after,
                        savedKey,
                        value: savedValue,
                        formKey: previous.formKey,
                    }));
                    onSaved(saved);
                    return onChanged;
                }}
            >
                <div className="form-grid">
                    <Select
                        label={t("forecastInterval")}
                        hideLabel
                        name="forecast_interval_minutes"
                        value={current.value}
                        onChange={(event) => {
                            const nextValue = event.currentTarget.value;
                            setState((previous) => ({
                                ...previous,
                                value: nextValue,
                            }));
                        }}
                    >
                        <option value="60">
                            {t("forecastIntervalHourly")}
                        </option>
                        <option value="15">
                            {t("forecastIntervalQuarter")}
                        </option>
                    </Select>
                </div>
            </ActionForm>
        </section>
    );
}

function PlantConfiguration({
    plant,
    region,
    scope,
    editable,
    showForecastInterval,
    timezone,
    onSaved,
    onChanged,
}: {
    plant: Plant;
    region: Site;
    scope: PlantScope;
    editable: boolean;
    showForecastInterval: boolean;
    timezone: string;
    onSaved: (plant: Plant) => void;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantWorkspace");
    const intervalValue =
        plant.forecast_interval_minutes === 15
            ? t("forecastIntervalQuarter")
            : t("forecastIntervalHourly");
    const standaloneIntervalRow =
        showForecastInterval && (!plant.parameters || editable);
    return (
        <section className="panel">
            <h2 className="sr-only">{t("technicalDetails")}</h2>
            {plant.parameters ? (
                editable ? (
                    <TechnicalDetails
                        plant={plant}
                        parameters={plant.parameters}
                        scope={scope}
                        timezone={timezone}
                        onSaved={onSaved}
                        onChanged={onChanged}
                    />
                ) : (
                    <RecordedDetails
                        plant={plant}
                        parameters={plant.parameters}
                        forecastInterval={
                            showForecastInterval ? intervalValue : undefined
                        }
                    />
                )
            ) : (
                <Notice>{t("approvalDetailsRequired")}</Notice>
            )}
            <RegionSettings
                region={region}
                scope={scope}
                editable={editable}
                forecastsStopped={
                    region.status === "pending" && !!plant.current_configuration
                }
            />
            {standaloneIntervalRow && (
                <dl className="review-grid">
                    <div>
                        <dt>{t("forecastInterval")}</dt>
                        <dd>{intervalValue}</dd>
                    </div>
                </dl>
            )}
        </section>
    );
}

function MeterPointField({
    initial,
    saved,
}: {
    initial: Configuration["measurement_basis"];
    saved: Configuration["measurement_basis"];
}) {
    const t = useTranslations("PlantConfiguration");
    const [selected, setSelected] = useState<string>(initial);
    return (
        <Select
            label={t("measurementPoint")}
            name="measurement_basis"
            value={selected}
            onChange={(event) => setSelected(event.currentTarget.value)}
            hint={selected === saved ? undefined : t("meterPointChangeHint")}
            warningHint
        >
            <option value="net_export">{t("netExport")}</option>
            <option value="ac_generation">{t("acGeneration")}</option>
        </Select>
    );
}

function TechnicalDetails({
    plant,
    parameters,
    scope,
    timezone,
    onSaved,
    onChanged,
}: {
    plant: Plant;
    parameters: Configuration;
    scope: PlantScope;
    timezone: string;
    onSaved: (plant: Plant) => void;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantWorkspace");
    const labels = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const liveUnits = usePlantUnits();
    const [draft, setDraft] = useState(() => loadedDraft(plant, parameters, 0));
    if (
        !draft.edited &&
        (draft.base !== plant.parameters_revision ||
            !sameDisplayUnits(draft.inputUnits, plant.display_units))
    )
        setDraft(loadedDraft(plant, parameters, draft.key + 1));
    const values = draft.values;
    const inputUnits = draft.inputUnits;
    const initialInverter = format.editableDecimal(
        values.inverter_capacity_mw == null
            ? null
            : scaleDecimal(values.inverter_capacity_mw, inputUnits.scale),
    );
    const [inverterField, setInverterField] = useState<{
        key: number;
        text: string;
        confirmed: string | null;
        dotIssue: ThousandsDotIssue | null;
    }>(() => ({
        key: draft.key,
        text: initialInverter,
        confirmed: null,
        dotIssue: null,
    }));
    const invState =
        inverterField.key === draft.key
            ? inverterField
            : {
                  key: draft.key,
                  text: initialInverter,
                  confirmed: null,
                  dotIssue: null,
              };
    const acTargetRow =
        plant.capacity.rows.find((row) => row.state === "current") ??
        plant.capacity.rows[0];
    const stationAcWarning =
        acTargetRow !== undefined &&
        plant.capacity.rows.some(
            (row) =>
                row.inverter_capacity_mw === acTargetRow.inverter_capacity_mw &&
                stationsHoldAc(row),
        );
    return (
        <ActionForm
            submit={t("saveConfiguration")}
            onEdit={() => {
                if (!draft.edited) setDraft({ ...draft, edited: true });
            }}
            onSubmit={async (data) => {
                const rawInverter = formText(data, "inverter_capacity_mw");
                const dot = ambiguousThousandsDot(
                    rawInverter,
                    inputUnits.scale,
                    initialInverter,
                    invState.confirmed,
                    locale,
                );
                if (dot) {
                    setInverterField({ ...invState, dotIssue: dot });
                    throw new DisplayError(
                        thousandsDotText(
                            dot,
                            inputUnits.ac_power,
                            format,
                            labels,
                        ),
                    );
                }
                const inverter = decimalValue(rawInverter);
                if (Number.isNaN(inverter))
                    throw new DisplayError(labels("invalidInverterCapacity"));
                const inverterMw =
                    inverter === undefined
                        ? null
                        : unscaleDecimal(inverter, inputUnits.scale);
                const mounting =
                    draft.values.mounting_type === null
                        ? null
                        : mountingInput(data);
                const typed = {
                    name: formText(data, "name"),
                    mounting_type: mounting,
                    production_start: formText(data, "production_start"),
                    inverter_capacity_mw: inverterMw,
                    measurement_basis: meterPointInput(data),
                };
                try {
                    const saved = await api.put(
                        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/",
                        {
                            path: scope,
                            body: {
                                name: typed.name,
                                ...(mounting !== null && {
                                    mounting_type: mounting,
                                }),
                                production_start: typed.production_start,
                                inverter_capacity_mw:
                                    typed.inverter_capacity_mw,
                                measurement_basis: typed.measurement_basis,
                                expected_revision: draft.base,
                            },
                        },
                    );
                    setDraft(
                        loadedDraft(
                            saved,
                            saved.parameters ?? typed,
                            draft.key + 1,
                        ),
                    );
                    onSaved(saved);
                } catch (error) {
                    const current = conflictPlant(error, plant.id);
                    if (current?.parameters) {
                        setDraft(
                            conflictDraft(
                                draft,
                                typed,
                                current,
                                current.parameters,
                            ),
                        );
                        onSaved(current);
                    }
                    throw error;
                }
                return onChanged;
            }}
        >
            {liveUnits.scale !== inputUnits.scale && (
                <Notice>
                    {labels("unitChangedDuringEdit", {
                        current: liveUnits.ac_power,
                        form: inputUnits.ac_power,
                    })}
                </Notice>
            )}
            {draft.conflict && <ParameterConflict conflict={draft.conflict} />}
            <div className="form-grid" key={draft.key}>
                <Field
                    label={labels("plantName")}
                    name="name"
                    defaultValue={values.name}
                    maxLength={200}
                    required
                />
                {values.mounting_type !== null && (
                    <MountingField initial={values.mounting_type} />
                )}
                <Field
                    label={labels("productionStart")}
                    name="production_start"
                    type="date"
                    defaultValue={values.production_start}
                    max={plantDay(timezone)}
                    required
                />
                <div>
                    <Field
                        label={labels("inverterCapacityLabel", {
                            unit: inputUnits.ac_power,
                        })}
                        name="inverter_capacity_mw"
                        inputMode="decimal"
                        value={invState.text}
                        hint={
                            stationAcWarning
                                ? labels("stationAcClearedHint")
                                : undefined
                        }
                        onChange={(event) => {
                            const control = event.currentTarget;
                            control.setCustomValidity(
                                Number.isNaN(decimalValue(control.value))
                                    ? labels("invalidInverterCapacity")
                                    : "",
                            );
                            setInverterField({
                                key: draft.key,
                                text: control.value,
                                confirmed: null,
                                dotIssue: null,
                            });
                        }}
                    />
                    {invState.dotIssue && (
                        <ThousandsDotWarning
                            issue={invState.dotIssue}
                            unit={inputUnits.ac_power}
                            onUseWhole={(whole) =>
                                setInverterField({
                                    ...invState,
                                    text: whole,
                                    confirmed: null,
                                    dotIssue: null,
                                })
                            }
                            onConfirm={(typed) =>
                                setInverterField({
                                    ...invState,
                                    confirmed: typed,
                                    dotIssue: null,
                                })
                            }
                        />
                    )}
                </div>
                <MeterPointField
                    initial={values.measurement_basis}
                    saved={draft.server.measurement_basis}
                />
            </div>
        </ActionForm>
    );
}

function RecordedDetails({
    plant,
    parameters,
    forecastInterval,
}: {
    plant: Plant;
    parameters: Configuration;
    forecastInterval?: string;
}) {
    const t = useTranslations("PlantConfiguration");
    const workspace = useTranslations("PlantWorkspace");
    const format = useFormat();
    const code = plant.market_code;
    const rows = [
        [t("plantName"), plant.name],
        [t("productionStart"), format.longDay(parameters.production_start)],
        ...(code || !isUnlicensed(plant)
            ? [
                  [
                      t("eicCode"),
                      code
                          ? code.registered_name
                              ? `${code.registered_name} · ${code.code}`
                              : code.code
                          : t(
                                plant.readings_unavailable
                                    ? "notReadable"
                                    : "notSet",
                            ),
                  ],
              ]
            : []),
        [
            t("measurementPoint"),
            t(
                parameters.measurement_basis === "net_export"
                    ? "netExport"
                    : "acGeneration",
            ),
        ],
        ...(forecastInterval
            ? [[workspace("forecastInterval"), forecastInterval]]
            : []),
    ];
    return (
        <dl className="review-grid">
            {rows.map(([label, value]) => (
                <div key={label}>
                    <dt>{label}</dt>
                    <dd>{value}</dd>
                </div>
            ))}
        </dl>
    );
}
