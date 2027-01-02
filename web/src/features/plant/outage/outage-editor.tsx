"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";
import { DisplayError } from "@/lib/api/errors";
import {
    ambiguousThousandsDot,
    scaleDecimal,
    type ThousandsDotIssue,
} from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { revealElement } from "@/lib/on-demand";
import { formText, type Submitted } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { thousandsDotText } from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import type {
    FoundStop,
    InverterReport,
    Outage,
    OutageChange,
    OutageRow,
    Stale,
} from "./model";
import styles from "./outage-editor.module.css";
import { OutageFields, outageValues, type Ceilings } from "./outage-fields";
import {
    OutageWorkflowForm,
    type OutageFormState,
} from "./outage-workflow-form";
import { useStatedStations } from "./station-choice";

export function OutageEditor({
    outage,
    foundStop,
    inverters,
    stale,
    outages,
    onShowRecord,
    ceilings,
    inServiceDcMw = null,
    otherInServiceDcMw,
    onSubmit,
    onClose,
    ...form
}: OutageFormState & {
    outage?: Outage;
    foundStop?: FoundStop;
    inverters?: InverterReport;
    stale: Stale | null;
    outages: readonly OutageRow[];
    onShowRecord: (id: number) => void;
    ceilings?: Ceilings;
    inServiceDcMw?: number | null;
    otherInServiceDcMw?: Record<string, number | null>;
    onSubmit: (change: OutageChange) => Promise<Submitted>;
    onClose: () => void;
}) {
    const { timezone } = form;
    const t = useTranslations("Outages");
    const candidates = useTranslations("OutageCandidates");
    const configText = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const title = useRef<HTMLHeadingElement>(null);
    useEffect(() => {
        revealElement(title.current);
    }, []);
    const liveUnits = usePlantUnits();
    const [inputUnits] = useState(liveUnits);
    const [confirmedDecimal, setConfirmedDecimal] = useState<string | null>(
        null,
    );
    const [dotIssue, setDotIssue] = useState<ThousandsDotIssue | null>(null);
    const recorded = outage?.grid_limit_mw ?? outage?.available_dc_mw;
    const initialPanels = format.editableDecimal(
        recorded == null ? null : scaleDecimal(recorded, inputUnits.scale),
    );
    const heading = t(outage ? "editOutage" : "reportOutage");
    const statedStations = useStatedStations(inputUnits.scale);
    const changeOf = (data: FormData): OutageChange => {
        const stations = statedStations(data);
        const { values, further } = outageValues(
            data,
            timezone,
            t,
            inputUnits.scale,
        );
        return outage
            ? { action: "update", outage, values, stations }
            : { action: "create", values, further, stations };
    };
    return (
        <section className={styles.editor} aria-label={heading}>
            <h3 ref={title} tabIndex={-1}>
                {heading}
            </h3>
            {liveUnits.scale !== inputUnits.scale && (
                <Notice>
                    {configText("unitChangedDuringEdit", {
                        current: liveUnits.dc_power,
                        form: inputUnits.dc_power,
                    })}
                </Notice>
            )}
            <OutageWorkflowForm
                {...form}
                stale={stale}
                saveLabel={t("save")}
                dateField='input[name="starts_at"], input[name="ends_at"]'
                changeOf={changeOf}
                onDiscard={onClose}
                close={{ label: t("closeForm"), onClose }}
                onSubmit={(data) => {
                    const grid = data.get("effect") === "grid_limit";
                    if (grid || data.get("effect") === "reduced_capacity") {
                        const dot = ambiguousThousandsDot(
                            formText(
                                data,
                                grid ? "grid_limit_mw" : "available_dc_mw",
                            ),
                            inputUnits.scale,
                            initialPanels,
                            confirmedDecimal,
                            locale,
                        );
                        if (dot) {
                            setDotIssue(dot);
                            return Promise.reject(
                                new DisplayError(
                                    thousandsDotText(
                                        dot,
                                        grid
                                            ? inputUnits.ac_power
                                            : inputUnits.dc_power,
                                        format,
                                        configText,
                                    ),
                                ),
                            );
                        }
                    }
                    setDotIssue(null);
                    return onSubmit(changeOf(data));
                }}
            >
                <OutageFields
                    inverters={inverters}
                    outage={outage}
                    candidate={
                        foundStop && {
                            ...foundStop,
                            effect: "plant_stopped",
                            title: candidates("recordTitle"),
                        }
                    }
                    timezone={timezone}
                    outages={outages}
                    onShowRecord={onShowRecord}
                    ceilings={ceilings}
                    unconfirmed={!!form.attempt}
                    inServiceDcMw={inServiceDcMw}
                    otherInServiceDcMw={otherInServiceDcMw}
                    inputUnits={inputUnits}
                    dotIssue={dotIssue}
                    onPanelsChange={() => {
                        setConfirmedDecimal(null);
                        setDotIssue(null);
                    }}
                    onConfirmDecimal={(typed) => {
                        setConfirmedDecimal(typed);
                        setDotIssue(null);
                    }}
                />
            </OutageWorkflowForm>
        </section>
    );
}
