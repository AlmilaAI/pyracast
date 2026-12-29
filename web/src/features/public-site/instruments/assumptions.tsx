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
    typedPrices?: boolean;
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
    typedPrices,
    plantName,
    faults,
    inGroup,
    saleEqualsPlan,
    children,
}: AssumptionsProps) {
    const parts = [
        formatDay("tr", day),
        ...(dayAheadPrice !== undefined && systemMarginalPrice !== undefined
            ? [
                  `PTF\u00a0${decimal(dayAheadPrice)}`,
                  `SMF\u00a0${energyPrice(systemMarginalPrice)}`,
                  ...(typedPrices ? ["sizin fiyatınız"] : []),
              ]
            : missingPrices
              ? ["fiyat eksik"]
              : []),
        plantName,
        ...(faults ? [faults] : []),
        ...(inGroup ? ["DSG"] : []),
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
