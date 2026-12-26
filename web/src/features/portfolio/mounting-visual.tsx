"use client";
import { useLocale, useTranslations } from "next-intl";
import type { MountCardValue, PanelDirectionValue } from "./registration-draft";
import styles from "./mounting-visual.module.css";

const DIRECTION_ANGLES: Partial<Record<PanelDirectionValue, number>> = {
    north: 0,
    north_east: 45,
    east: 90,
    south_east: 135,
    south: 180,
    south_west: 225,
    west: 270,
    north_west: 315,
};

function compassLetters(locale: string): {
    n: string;
    e: string;
    s: string;
    w: string;
} {
    return locale.startsWith("tr")
        ? { n: "K", e: "D", s: "G", w: "B" }
        : { n: "N", e: "E", s: "S", w: "W" };
}

function TrackerDiagram({ locale }: { locale: string }) {
    const c = compassLetters(locale);
    return (
        <svg className={styles.diagram} viewBox="0 0 112 96" aria-hidden="true">
            <rect
                x="14"
                y="12"
                width="84"
                height="72"
                rx="10"
                className={styles.ring}
            />
            <text
                x="56"
                y="10"
                textAnchor="middle"
                className={styles.compassLabel}
            >
                {c.n}
            </text>
            <text
                x="56"
                y="94"
                textAnchor="middle"
                className={styles.compassLabel}
            >
                {c.s}
            </text>
            <text
                x="106"
                y="51"
                textAnchor="middle"
                className={styles.compassLabel}
            >
                {c.e}
            </text>
            <text
                x="6"
                y="51"
                textAnchor="middle"
                className={styles.compassLabel}
            >
                {c.w}
            </text>
            {[32, 56, 80].map((x) => (
                <g key={x}>
                    <rect
                        x={x - 7}
                        y="24"
                        width="14"
                        height="44"
                        rx="2"
                        className={styles.panel}
                    />
                    <line
                        x1={x}
                        y1="20"
                        x2={x}
                        y2="72"
                        className={styles.axis}
                    />
                </g>
            ))}
            <path d="M 38 77 L 74 77" className={styles.arrow} />
            <polygon points="34,77 41,73 41,81" className={styles.arrowHead} />
            <polygon points="78,77 71,73 71,81" className={styles.arrowHead} />
        </svg>
    );
}

function FixedCompassDiagram({
    direction,
    locale,
}: {
    direction: PanelDirectionValue | "";
    locale: string;
}) {
    const c = compassLetters(locale);
    const angle = direction ? DIRECTION_ANGLES[direction] : undefined;
    return (
        <svg className={styles.diagram} viewBox="0 0 112 96" aria-hidden="true">
            <circle cx="56" cy="48" r="34" className={styles.ring} />
            <text
                x="56"
                y="10"
                textAnchor="middle"
                className={styles.compassLabel}
            >
                {c.n}
            </text>
            <text
                x="56"
                y="94"
                textAnchor="middle"
                className={styles.compassLabel}
            >
                {c.s}
            </text>
            <text
                x="98"
                y="51"
                textAnchor="middle"
                className={styles.compassLabel}
            >
                {c.e}
            </text>
            <text
                x="14"
                y="51"
                textAnchor="middle"
                className={styles.compassLabel}
            >
                {c.w}
            </text>
            {angle !== undefined ? (
                <g transform={`rotate(${angle} 56 48)`}>
                    <rect
                        x="38"
                        y="46"
                        width="36"
                        height="11"
                        rx="2"
                        className={styles.panel}
                    />
                    <path d="M 56 46 L 56 26" className={styles.arrow} />
                    <polygon
                        points="56,20 50,30 62,30"
                        className={styles.arrowHead}
                    />
                </g>
            ) : direction === "east_west" ? (
                <g>
                    <rect
                        x="51"
                        y="30"
                        width="10"
                        height="36"
                        rx="2"
                        className={styles.panel}
                    />
                    <path d="M 62 48 L 78 48" className={styles.arrow} />
                    <polygon
                        points="83,48 74,43 74,53"
                        className={styles.arrowHead}
                    />
                    <path d="M 50 48 L 34 48" className={styles.arrow} />
                    <polygon
                        points="29,48 38,43 38,53"
                        className={styles.arrowHead}
                    />
                </g>
            ) : (
                <text
                    x="56"
                    y="55"
                    textAnchor="middle"
                    className={styles.question}
                >
                    ?
                </text>
            )}
        </svg>
    );
}

export function MountingVisual({
    mountCard,
    direction,
    mountOther,
}: {
    mountCard: MountCardValue;
    direction: PanelDirectionValue | "";
    mountOther: string;
}) {
    const t = useTranslations("PlantOnboarding");
    const locale = useLocale();

    let title = t(`mountCard.${mountCard}`);
    let detail: string;

    if (mountCard === "tracker") {
        detail = t("mountingVisualTracker");
    } else if (mountCard === "other") {
        detail = mountOther.trim() || t("otherMountForecastNotice");
    } else if (direction === "east_west") {
        title = `${title} · ${t("directionOption.east_west")}`;
        detail = t("mountingVisualEastWest");
    } else if (
        direction &&
        direction !== "not_sure" &&
        direction !== "several_directions"
    ) {
        title = `${title} · ${t(`directionOption.${direction}`)}`;
        detail = t("mountingVisualFixedFacing", {
            direction: t(`directionOption.${direction}`),
        });
    } else if (direction === "several_directions") {
        title = `${title} · ${t("directionOption.several_directions")}`;
        detail = t("severalDirectionsNotKnown");
    } else {
        detail = t("directionNotKnown");
    }

    return (
        <div className={styles.card}>
            {mountCard === "tracker" ? (
                <TrackerDiagram locale={locale} />
            ) : mountCard === "roof" || mountCard === "ground_fixed" ? (
                <FixedCompassDiagram direction={direction} locale={locale} />
            ) : null}
            <div className={styles.body}>
                <p className={styles.title}>{title}</p>
                <p className={styles.detail}>{detail}</p>
            </div>
        </div>
    );
}
