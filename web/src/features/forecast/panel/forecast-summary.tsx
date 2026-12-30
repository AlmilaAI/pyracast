"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import { MISSING } from "@/lib/format/number";
import { shiftDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { focusTableCell } from "@/ui/scroll-region";
import { Notice, Tag } from "@/ui/ui";
import { forecastHourId } from "../day-forecast";
import type { Deadline } from "./day-clock";
import type { Against, DayView } from "./day-view";
import { SeriesMark, type FigureNames } from "./figure-names";
import type { ForecastRenewal } from "./forecast-actions";
import styles from "./forecast-day-view.module.css";

export function ForecastHeading({
    date,
    today,
    deadlines,
    children,
    actions,
}: {
    date: string;
    today: string;
    deadlines: readonly Deadline[];
    children?: ReactNode;
    actions?: ReactNode;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const day = date && format.weekdayDay(date);
    const label =
        date === shiftDay(today, 1)
            ? t("dayTomorrow", { day })
            : date === today
              ? t("dayToday", { day })
              : date === shiftDay(today, -1)
                ? t("dayYesterday", { day })
                : date && format.weekdayDay(date, today);
    return (
        <div className={`${styles.top} forecast-heading`}>
            <div className={styles.headingBlock}>
                {label && <h2 className={styles.dayTitle}>{label}</h2>}
                {deadlines.length > 0 && (
                    <div className={`${styles.deadlines} forecast-changes`}>
                        {deadlines.map(({ label, value }) => (
                            <p className={styles.due} key={label}>
                                <svg
                                    className={styles.dueIcon}
                                    width="16"
                                    height="16"
                                    viewBox="0 0 16 16"
                                    fill="none"
                                    stroke="currentColor"
                                    strokeWidth="1.6"
                                    strokeLinecap="round"
                                    aria-hidden="true"
                                >
                                    <circle cx="8" cy="8" r="6.2" />
                                    <path d="M8 4.6V8l2.3 1.6" />
                                </svg>
                                <span>
                                    {label} <b>{value}</b>
                                </span>
                            </p>
                        ))}
                    </div>
                )}
                {children}
            </div>
            {actions}
        </div>
    );
}

function AgainstFigure({
    figure: { kind, line, value, delta, shared },
    names,
    note,
}: {
    figure: Against;
    names: FigureNames;
    note: string | null;
}) {
    const t = useTranslations("Forecast");
    const compared = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    return (
        <div className={`${styles.figGroup} ${styles.figCompare}`}>
            <div className={styles.figLabel}>
                <SeriesMark mark={line} />
                <span>{names.name(kind)}</span>
                {note && <small>{note}</small>}
            </div>
            <div className={styles.cmpValues}>
                <span>
                    {value == null ? MISSING : format.hourly(value, units)}
                </span>
                <span className={styles.cmpDelta}>
                    <small>{t("difference")}</small>
                    {delta == null
                        ? MISSING
                        : format.signedHourly(delta, units)}
                </span>
                {shared && <small>{compared("compared_hours", shared)}</small>}
            </div>
        </div>
    );
}

/** The totals of the day: the figure to act on first, then what it is measured against. */
export function DayFigures({
    view,
    names,
    formatWhen,
    timezone,
    renewal: {
        version: { updating, time: made },
        refreshState,
    },
    priceAwaited,
}: {
    view: DayView;
    names: FigureNames;
    formatWhen: (at: string) => string;
    timezone: string;
    renewal: ForecastRenewal;
    priceAwaited?: boolean;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const { primary, total, against, same, other, largest } = view;
    const isOutput = primary === "output";
    const version =
        !view.calculatedAfterwards &&
        (made.kind === "updated" || made.kind === "prepared")
            ? t(
                  made.kind === "prepared" && view.phase === "past"
                      ? "preparedAt"
                      : "updatedAt",
                  { when: formatWhen(made.at) },
              )
            : null;
    const hasFigures =
        total != null || against.length > 0 || other?.total != null;
    return (
        <>
            {hasFigures && (
                <div className={`${styles.figs} day-totals`}>
                    <div
                        className={`${styles.figGroup} ${styles.figPrimary}${total == null ? "" : " day-total"}`}
                    >
                        <div className={styles.figLabel}>
                            {against.length > 0 && (
                                <SeriesMark mark={primary} />
                            )}
                            <span>{names.primary}</span>
                            {!isOutput && version && <small>{version}</small>}
                            {isOutput &&
                                view.hours.some(
                                    (hour) => hour.bar.provisional,
                                ) && <small>{t("provisionalOutput")}</small>}
                        </div>
                        {total != null && (
                            <div className={styles.bigTotal}>
                                <strong>
                                    {format.hourly(total, units)}
                                    {"\u00a0"}
                                    <small>{units.energy}</small>
                                </strong>
                            </div>
                        )}
                    </div>
                    {against.map((figure) => (
                        <AgainstFigure
                            key={figure.kind}
                            figure={figure}
                            names={names}
                            note={
                                figure.kind === "forecast"
                                    ? version
                                    : names.source(figure.kind)
                            }
                        />
                    ))}
                    {same && (
                        <div className={styles.sameBadge}>
                            <svg
                                width="16"
                                height="16"
                                viewBox="0 0 16 16"
                                fill="none"
                                stroke="currentColor"
                                strokeWidth="2"
                                strokeLinecap="round"
                                strokeLinejoin="round"
                                aria-hidden="true"
                            >
                                <path d="M3 8.5l3.2 3.2L13 4.8" />
                            </svg>
                            <span>
                                {t(
                                    same === "kgup_forecast"
                                        ? "sameAsKgupForecast"
                                        : "sameAsKgup",
                                )}
                            </span>
                        </div>
                    )}
                    {other?.total != null && (
                        <div
                            className={`${styles.figGroup} ${styles.figCompare} day-total`}
                        >
                            <div className={styles.figLabel}>
                                <SeriesMark mark="other" />
                                <span>{names.other}</span>
                            </div>
                            <div className={styles.cmpValues}>
                                <span>
                                    {format.hourly(other.total, units)}
                                    {"\u00a0"}
                                    <small>{units.energy}</small>
                                </span>
                            </div>
                        </div>
                    )}
                </div>
            )}
            {largest && (
                <button
                    type="button"
                    className={styles.largestJump}
                    onClick={() =>
                        focusTableCell(forecastHourId(largest.start))
                    }
                >
                    <span>
                        {t("largestOpenDiff", {
                            hour: format.clock(largest.start, timezone),
                        })}
                    </span>
                    <span className={styles.largestJumpDelta}>
                        {format.signedHourly(largest.delta, units)}
                        {"\u00a0"}
                        {units.energy}
                    </span>
                </button>
            )}
            <div className={styles.tags}>
                {!hasFigures && version && (
                    <span className="fine">{version}</span>
                )}
                {view.calculatedAfterwards && (
                    <Tag tone="neutral">{t("calculated_afterwards")}</Tag>
                )}
                {updating && <Tag tone="neutral">{t("updating")}</Tag>}
                {priceAwaited && <Tag tone="neutral">{t("priceAwaited")}</Tag>}
                {!updating && refreshState === "calculating" && (
                    <Tag tone="neutral">{t("refreshCalculating")}</Tag>
                )}
                {refreshState === "failed" && (
                    <span className="fine">{t("refreshFailed")}</span>
                )}
            </div>
        </>
    );
}

/** Why the day has no total. */
export function NoTotalNotice({ noDaylight }: { noDaylight: boolean }) {
    const t = useTranslations("Forecast");
    return noDaylight ? (
        <p className="fine">{t("no_daylight_on_this_date")}</p>
    ) : (
        <Notice>{t("some_forecast_data_is_missing")}</Notice>
    );
}
