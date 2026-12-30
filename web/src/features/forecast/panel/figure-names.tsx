import type { useTranslations } from "next-intl";
import type { Against, DayView, FigureKind, Reference } from "./day-view";
import styles from "./forecast-day-view.module.css";

type Mark = "output" | "forecast" | "other" | "solid" | "dashed";

/** How the figure is drawn in the chart. */
export function SeriesMark({ mark }: { mark: Mark | null }) {
    return (
        mark && (
            <i className={styles.mark} data-mark={mark} aria-hidden="true" />
        )
    );
}

/** The one place that names the figures of the day. */
export function figureNames(
    t: ReturnType<typeof useTranslations<"Forecast">>,
    { primary, against, same, other, phase }: DayView,
) {
    const name = (kind: FigureKind) => {
        if (kind === "output") return t("output");
        if (kind === "forecast") return t("forecast");
        return t(kind === "kgup_forecast" ? "kgupForecast" : "kgup");
    };
    const isMeasured = against.length > 0 || same !== null;
    return {
        primary:
            primary === "forecast" && isMeasured
                ? t("currentForecast")
                : name(primary),
        name,
        /** The short name that fits a table head. */
        column: (kind: Against["kind"]) =>
            kind === "published" || kind === "confirmed"
                ? t("kgupShort")
                : name(kind),
        /** Where a KGÜP figure comes from. */
        source: (kind: Reference["kind"]) => {
            if (kind === "published") return t("publishedSource");
            if (kind === "confirmed") return t("confirmedSource");
            return t(phase === "today" ? "yesterday1530" : "deadline1530");
        },
        other: other && t(other.name),
    };
}

export type FigureNames = ReturnType<typeof figureNames>;
