"use client";
import dynamic from "next/dynamic";
import { useTranslations } from "next-intl";
import { useState } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, DisplayError } from "@/lib/api/errors";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { plantExport } from "@/lib/exports";
import { sectionUnavailable } from "@/lib/on-demand";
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
import { CsvDownload } from "@/ui/csv-download";
import { ActionForm, Field, Select, formText } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { RegionSettings } from "../region-settings";
import { Reminders } from "../reminders";
import { CapacityList } from "./capacity-list";
import { stationsHoldAc } from "./capacity-rows";
import { ParameterConflict } from "./parameter-conflict";
import { conflictDraft, loadedDraft } from "./parameters-draft";

const PlantCode = dynamic(() =>
    import("./plant-code").then(
        (module) => module.PlantCode,
        sectionUnavailable,
    ),
);
const RegimeSection = dynamic(() =>
    import("./regime-section").then(
        (module) => module.RegimeSection,
        sectionUnavailable,
    ),
);

export function SettingsSection({
    plant,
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
    const csvFile = useTranslations("CsvFile");
    const canManage = useCanManageWorkspace();
    const editable = canManage && !region.edit_blocked_reason;
    const labels = {
        configuration: t("technicalDetails"),
        sales: t("sales"),
        location: t("location"),
        reminders: t("emailReminders"),
    };
    return (
        <>
            <ViewNav
                label={t("plantSettings")}
                views={plantViews.settings.map((name) => [name, labels[name]])}
                current={view}
                onSelect={(next) => show({ view: next })}
            />
            <fieldset
                disabled={leaving}
                inert={leaving}
                aria-busy={leaving || undefined}
            >
                {view === "configuration" ? (
                    <>
                        <PlantConfiguration
                            plant={plant}
                            scope={scope}
                            blocked={
                                canManage ? region.edit_blocked_reason : null
                            }
                            editable={editable}
                            timezone={timezone}
                            onSaved={onSaved}
                            onChanged={onChanged}
                        />
                        {editable && <PlantCode scope={scope} />}
                        {plant.parameters && (
                            <CapacityList
                                plant={plant}
                                productionStart={
                                    plant.parameters.production_start
                                }
                                timezone={timezone}
                                permitted={editable}
                                scope={scope}
                                onSaved={onSaved}
                                onChanged={onChanged}
                            />
                        )}
                        <CsvDownload
                            label={t("downloadPlantCSV")}
                            build={() =>
                                plantExport(
                                    { ...plant, timezone },
                                    region,
                                    plant.parameters,
                                    plant.capacity,
                                    csvFile("files.technical_details"),
                                )
                            }
                        />
                    </>
                ) : view === "sales" ? (
                    <RegimeSection
                        plant={plant}
                        scope={scope}
                        region={region}
                        timezone={timezone}
                        editable={editable}
                        onSaved={onSaved}
                        onChanged={onChanged}
                    />
                ) : view === "location" ? (
                    <RegionSettings
                        region={region}
                        scope={scope}
                        editable={editable}
                        forecastsStopped={
                            region.status === "pending" &&
                            !!plant.current_configuration
                        }
                    />
                ) : (
                    <Reminders scope={scope} region={region} />
                )}
            </fieldset>
            {canManage && view === "configuration" && (
                <section className="panel">
                    <h2>{t("deletion")}</h2>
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

function showsFixedForecastNotice(plant: Plant): boolean {
    if (!plant.parameters || plant.parameters.forecast_available) return false;
    const currentRow = plant.capacity.rows.find(
        (row) => row.state === "current",
    );
    return (
        currentRow !== undefined &&
        currentRow.arrays.length === 1 &&
        currentRow.arrays[0]?.mount === "fixed"
    );
}

function PlantConfiguration({
    plant,
    scope,
    blocked,
    editable,
    timezone,
    onSaved,
    onChanged,
}: {
    plant: Plant;
    scope: PlantScope;
    blocked: Site["edit_blocked_reason"];
    editable: boolean;
    timezone: string;
    onSaved: (plant: Plant) => void;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantWorkspace");
    const label = useLabel();
    return (
        <section className="panel">
            <h2>{t("technicalDetails")}</h2>
            {blocked && <Notice>{label("PlantEditBlock", blocked)}</Notice>}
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
                        fixedForecastNotice={showsFixedForecastNotice(plant)}
                    />
                )
            ) : (
                <Notice>{t("approvalDetailsRequired")}</Notice>
            )}
        </section>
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
    const format = useFormat();
    const [draft, setDraft] = useState(() => loadedDraft(plant, parameters, 0));
    if (!draft.edited && draft.base !== plant.parameters_revision)
        setDraft(loadedDraft(plant, parameters, draft.key + 1));
    const values = draft.values;
    const fixedForecastNotice = showsFixedForecastNotice(plant);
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
                const inverter = decimalValue(
                    formText(data, "inverter_capacity_mw"),
                );
                if (Number.isNaN(inverter))
                    throw new DisplayError(labels("invalidInverterCapacity"));
                const mounting =
                    draft.values.mounting_type === null
                        ? null
                        : mountingInput(data);
                const typed = {
                    name: formText(data, "name"),
                    mounting_type: mounting,
                    production_start: formText(data, "production_start"),
                    inverter_capacity_mw: inverter ?? null,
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
                <Field
                    label={labels("inverterCapacityLabel")}
                    name="inverter_capacity_mw"
                    inputMode="decimal"
                    defaultValue={format.editableDecimal(
                        values.inverter_capacity_mw,
                    )}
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
                    }}
                />
                <Select
                    label={labels("measurementPoint")}
                    name="measurement_basis"
                    defaultValue={values.measurement_basis}
                >
                    <option value="net_export">{labels("netExport")}</option>
                    <option value="ac_generation">
                        {labels("acGeneration")}
                    </option>
                </Select>
            </div>
            {fixedForecastNotice && draft.values.mounting_type === null && (
                <p className="fine field-warning">
                    {labels("fixedForecastNotice")}
                </p>
            )}
        </ActionForm>
    );
}

function RecordedDetails({
    plant,
    parameters,
    fixedForecastNotice,
}: {
    plant: Plant;
    parameters: Configuration;
    fixedForecastNotice: boolean;
}) {
    const t = useTranslations("PlantConfiguration");
    const format = useFormat();
    const code = plant.market_code;
    const rows = [
        [t("plantName"), plant.name],
        [t("productionStart"), format.longDay(parameters.production_start)],
        [
            t("registeredPlant"),
            code
                ? code.registered_name
                    ? `${code.registered_name} · ${code.code}`
                    : code.code
                : t("notSet"),
        ],
        [
            t("measurementPoint"),
            t(
                parameters.measurement_basis === "net_export"
                    ? "netExport"
                    : "acGeneration",
            ),
        ],
    ];
    return (
        <>
            <dl className="review-grid">
                {rows.map(([label, value]) => (
                    <div key={label}>
                        <dt>{label}</dt>
                        <dd>{value}</dd>
                    </div>
                ))}
            </dl>
            {fixedForecastNotice && (
                <p className="fine field-warning">{t("fixedForecastNotice")}</p>
            )}
        </>
    );
}
