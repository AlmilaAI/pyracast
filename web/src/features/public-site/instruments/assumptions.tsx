"use client";

import type { ReactNode } from "react";
import { decimal, energyPrice } from "@/lib/content/figures";
import { formatDay } from "@/lib/format/time";
import kit from "./instrument.module.css";
import shared from "./stage.module.css";

type AssumptionsProps = {
    day: string;
    dayAheadPrice?: number;
    systemMarginalPrice?: number;
    missingPrices?: boolean;
    assumedPrices?: boolean;
    hourlyPrices?: string;
    plantName: string;
    faults?: string;
    inGroup?: boolean;
    saleEqualsPlan?: boolean;
    children: ReactNode;
};

export function Assumptions({
    day,
    dayAheadPrice,
    systemMarginalPrice,
    missingPrices,
    assumedPrices,
    hourlyPrices,
    plantName,
    faults,
    inGroup,
    saleEqualsPlan,
    children,
}: AssumptionsProps) {
    const parts = [
        formatDay("tr", day),
        ...(hourlyPrices
            ? [hourlyPrices]
            : dayAheadPrice !== undefined && systemMarginalPrice !== undefined
              ? [
                    `Gün öncesi fiyatı (PTF)\u00a0${decimal(dayAheadPrice)}`,
                    `Sistem fiyatı (SMF)\u00a0${energyPrice(systemMarginalPrice)}`,
                    ...(assumedPrices ? ["fiyat varsayımı"] : []),
                ]
              : missingPrices
                ? ["fiyat eksik"]
                : []),
        plantName,
        ...(faults ? [faults] : []),
        ...(inGroup ? ["Dengeden sorumlu grup (DSG)"] : []),
    ];
    return (
        <details className={shared.assumptions}>
            <summary>
                <span>{parts.join(" · ")}</span>
                {saleEqualsPlan && (
                    <>
                        {" · "}
                        <span className={shared.nowrap}>satış = plan</span>
                    </>
                )}{" "}
                <span className={`${shared.change} ${kit.controls}`}>
                    Değiştir
                </span>
            </summary>
            {children}
        </details>
    );
}
