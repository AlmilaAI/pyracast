"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { productionSource, qualityOf } from "@/lib/production";
import type { Vocabulary } from "@/lib/vocabulary";
import { usePlantUnits } from "@/ui/plant-units";
import { useLabel } from "@/ui/vocabulary";
import { sameInterval, type Interval } from "./model";

export function ProductionReading({
    row,
    basis,
    time,
}: {
    row: Interval;
    basis?: Vocabulary["MeasurementBasis"];
    time: (value: string) => string;
}) {
    const t = useTranslations("ProductionHistory");
    const comparison = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const label = useLabel();
    const effective = row.effective;
    const entered = row.observation != null || effective?.aggregated === true;
    const originals = row.provider_originals;
    const other = row.other_basis_observations;
    const corrected = entered && originals.length > 0;
    const source = productionSource(row);
    const quality = effective?.quality;
    const settlement = (
        <abbr title={t("settlement_title")}>{t("settlement")}</abbr>
    );
    const basisName = (value: Vocabulary["MeasurementBasis"]) =>
        label("MeasurementBasis", value);
    return (
        <>
            <div className="production-value">
                {effective == null
                    ? t("missing")
                    : format.recordedScaled(
                          effective.energy_mwh,
                          units.scale,
                      )}{" "}
                {effective && (
                    <span className="fine">
                        {source === "settlement" ? settlement : t(source)}
                    </span>
                )}
                {corrected && (
                    <>
                        {" "}
                        <span className="production-correction">
                            {t("corrected")}
                        </span>
                    </>
                )}
            </div>
            {other.length > 0 && basis && (
                <div className="fine">{basisName(basis)}</div>
            )}
            {quality && quality !== "valid" && (
                <div className="fine">
                    {label("ObservationQuality", qualityOf(quality))}
                </div>
            )}
            {corrected &&
                originals.map((original) => (
                    <div
                        className="production-original"
                        key={`${original.source_kind}/${original.starts_at}/${original.ends_at}`}
                    >
                        <span>
                            {t(
                                originals.length > 1 ||
                                    !sameInterval(original, row)
                                    ? "provider_original_interval"
                                    : "provider_original",
                                {
                                    interval: `${time(original.starts_at)}–${time(original.ends_at)}`,
                                    value: format.recordedQuantityScaled(
                                        original.energy_mwh,
                                        units.energy,
                                        units.scale,
                                    ),
                                },
                            )}
                        </span>
                        {" · "}
                        {original.provisional
                            ? `${t("provisional")} · ${comparison("provisional_production")}`
                            : settlement}
                    </div>
                ))}
            {other.map((observation) => (
                <div className="production-original" key={observation.id}>
                    {t(
                        sameInterval(observation, row)
                            ? "other_basis"
                            : "other_basis_interval",
                        {
                            basis: basisName(observation.measurement_basis),
                            interval: `${time(observation.starts_at)}–${time(observation.ends_at)}`,
                            value: format.recordedQuantityScaled(
                                observation.energy_mwh,
                                units.energy,
                                units.scale,
                            ),
                        },
                    )}
                </div>
            ))}
        </>
    );
}
