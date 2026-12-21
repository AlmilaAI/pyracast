"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { productionSource, qualityOf } from "@/lib/production";
import type { Vocabulary } from "@/lib/vocabulary";
import { usePlantUnits } from "@/ui/plant-units";
import { useLabel } from "@/ui/vocabulary";
import { sameInterval, type Interval } from "./model";

export type ProviderOriginalReading = Interval["provider_originals"][number];

export function providerOriginalKey(original: ProviderOriginalReading) {
    return `${original.source_kind}/${original.starts_at}/${original.ends_at}`;
}

export function ProviderOriginal({
    original,
    time,
    showInterval,
}: {
    original: ProviderOriginalReading;
    time: (value: string) => string;
    showInterval: boolean;
}) {
    const t = useTranslations("ProductionHistory");
    const format = useFormat();
    const units = usePlantUnits();
    return (
        <div className="production-original">
            <span>
                {t(
                    showInterval
                        ? "provider_original_interval"
                        : "provider_original",
                    {
                        interval: `${time(original.starts_at)}–${time(original.ends_at)}`,
                        value: format.hourly(original.energy_mwh, units),
                    },
                )}
            </span>
            {" · "}
            {original.provisional ? (
                t("provisional")
            ) : (
                <abbr title={t("settlement_title")}>{t("settlement")}</abbr>
            )}
        </div>
    );
}

export function ProductionReading({
    row,
    basis,
    time,
    hideOriginals,
}: {
    row: Interval;
    basis?: Vocabulary["MeasurementBasis"];
    time: (value: string) => string;
    hideOriginals?: ReadonlySet<string>;
}) {
    const t = useTranslations("ProductionHistory");
    const format = useFormat();
    const units = usePlantUnits();
    const label = useLabel();
    const effective = row.effective;
    const entered = row.observation != null || effective?.aggregated === true;
    const originals = row.provider_originals;
    const other = row.other_basis_observations;
    const corrected = entered && originals.length > 0;
    const visibleOriginals = hideOriginals
        ? originals.filter(
              (original) => !hideOriginals.has(providerOriginalKey(original)),
          )
        : originals;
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
                    : format.hourly(effective.energy_mwh, units)}
                {effective &&
                    (corrected ? (
                        <>
                            {" "}
                            <span className="production-correction">
                                {t("corrected")}
                            </span>
                        </>
                    ) : (
                        <>
                            {" "}
                            <span className="fine">
                                {source === "settlement"
                                    ? settlement
                                    : t(source)}
                            </span>
                        </>
                    ))}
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
                visibleOriginals.map((original) => (
                    <ProviderOriginal
                        key={providerOriginalKey(original)}
                        original={original}
                        time={time}
                        showInterval={
                            originals.length > 1 || !sameInterval(original, row)
                        }
                    />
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
                            value: format.hourlyQuantity(
                                observation.energy_mwh,
                                units,
                            ),
                        },
                    )}
                </div>
            ))}
        </>
    );
}
