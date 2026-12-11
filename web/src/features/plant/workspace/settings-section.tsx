"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import type { Plant, PlantScope, Site } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, DisplayError } from "@/lib/api/errors";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { plantExport } from "@/lib/exports";
import { plantViews, type PlantAddress, type PlantView } from "@/lib/routes";
import { useSessionState } from "@/lib/session-client";
import {
    EicField,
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
import { ParameterConflict } from "./parameter-conflict";
import { conflictDraft, loadedDraft } from "./parameters-draft";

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
    const { session, supportVisit } = useSessionState();
    const readOnlySupportVisit =
        supportVisit !== undefined &&
        !(
            session?.support?.visit_id === supportVisit.visit_id &&
            session.support.editing
        );
    const canEnterInverterCapacity = canManage && !readOnlySupportVisit;
    const editable = canManage && !region.edit_blocked_reason;
    const labels = {
        configuration: t("technicalDetails"),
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
                            canEnterInverterCapacity={canEnterInverterCapacity}
                            timezone={timezone}
                            onSaved={onSaved}
                            onChanged={onChanged}
                        />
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
                                    {
                                        id: plant.id,
                                        name: plant.name,
                                        timezone,
                                    },
                                    region,
                                    plant.parameters,
                                    plant.capacity,
                                    csvFile("files.technical_details"),
                                )
                            }
                        />
                    </>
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

function isPlant(value: unknown): value is Plant {
    return (
        !!value &&
        typeof value === "object" &&
        "id" in value &&
        typeof value.id === "number" &&
        "parameters_revision" in value &&
        typeof value.parameters_revision === "number"
    );
}

function conflictPlant(error: unknown, id: number): Plant | null {
    if (
        !(error instanceof ApiError) ||
        error.code !== "plant_parameters_changed" ||
        !error.body ||
        typeof error.body !== "object" ||
        !("current" in error.body)
    )
        return null;
    const current = error.body.current;
    return isPlant(current) && current.id === id ? current : null;
}

type ForecastUnavailableReason = NonNullable<
    Configuration["forecast_unavailable_reason"]
>;
type ForecastNoticeKey =
    | `forecastNotice.${ForecastUnavailableReason}`
    | "forecastNotice.missing_inverter_capacity_readonly";

function forecastNoticeKey(
    reason: Configuration["forecast_unavailable_reason"],
    canEnterInverterCapacity: boolean,
): ForecastNoticeKey | null {
    if (reason === null) return null;
    if (reason === "missing_inverter_capacity" && !canEnterInverterCapacity) {
        return "forecastNotice.missing_inverter_capacity_readonly";
    }
    return `forecastNotice.${reason}`;
}

function PlantConfiguration({
    plant,
    scope,
    blocked,
    editable,
    canEnterInverterCapacity,
    timezone,
    onSaved,
    onChanged,
}: {
    plant: Plant;
    scope: PlantScope;
    blocked: Site["edit_blocked_reason"];
    editable: boolean;
    canEnterInverterCapacity: boolean;
    timezone: string;
    onSaved: (plant: Plant) => void;
    onChanged: () => Promise<unknown>;
}) {
    const t = useTranslations("PlantWorkspace");
    const label = useLabel();
    const forecastNotice = plant.parameters
        ? forecastNoticeKey(
              plant.parameters.forecast_unavailable_reason,
              canEnterInverterCapacity,
          )
        : null;
    return (
        <section className="panel">
            <h2>{t("technicalDetails")}</h2>
            {blocked && <Notice>{label("PlantEditBlock", blocked)}</Notice>}
            {plant.parameters ? (
                editable ? (
                    <TechnicalDetails
                        plant={plant}
                        parameters={plant.parameters}
                        forecastNotice={forecastNotice}
                        scope={scope}
                        timezone={timezone}
                        onSaved={onSaved}
                        onChanged={onChanged}
                    />
                ) : (
                    <RecordedDetails
                        name={plant.name}
                        parameters={plant.parameters}
                        forecastNotice={forecastNotice}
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
    forecastNotice,
    scope,
    timezone,
    onSaved,
    onChanged,
}: {
    plant: Plant;
    parameters: Configuration;
    forecastNotice: ForecastNoticeKey | null;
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
                    eic: formText(data, "eic"),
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
                                eic: typed.eic,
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
                    defaultValue={draft.values.name}
                    maxLength={200}
                    required
                />
                {draft.values.mounting_type !== null && (
                    <MountingField initial={draft.values.mounting_type} />
                )}
                <Field
                    label={labels("productionStart")}
                    name="production_start"
                    type="date"
                    defaultValue={draft.values.production_start}
                    max={plantDay(timezone)}
                    required
                />
                <EicField initial={draft.values.eic} />
                <Field
                    label={labels("inverterCapacityLabel")}
                    name="inverter_capacity_mw"
                    inputMode="decimal"
                    defaultValue={format.editableDecimal(
                        draft.values.inverter_capacity_mw,
                    )}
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
                    defaultValue={draft.values.measurement_basis}
                >
                    <option value="net_export">{labels("netExport")}</option>
                    <option value="ac_generation">
                        {labels("acGeneration")}
                    </option>
                </Select>
            </div>
            {forecastNotice && (
                <p className="fine field-warning">{labels(forecastNotice)}</p>
            )}
        </ActionForm>
    );
}

function RecordedDetails({
    name,
    parameters,
    forecastNotice,
}: {
    name: string;
    parameters: Configuration;
    forecastNotice: ForecastNoticeKey | null;
}) {
    const t = useTranslations("PlantConfiguration");
    const format = useFormat();
    const rows = [
        [t("plantName"), name],
        [t("productionStart"), format.longDay(parameters.production_start)],
        [t("eicCode"), parameters.eic || t("notSet")],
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
            {forecastNotice && (
                <p className="fine field-warning">{t(forecastNotice)}</p>
            )}
        </>
    );
}
