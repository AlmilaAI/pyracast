"use client";

import { useState } from "react";
import type { PricedDay } from "./hour-cost";
import { comparison, type Scenario } from "./hour-comparison";
import { CaseChips } from "./instruments/case-chips";
import home from "./home.module.css";

const options = [
    ["short", "1 MWh eksik"],
    ["extra", "1 MWh fazla"],
    ["cloud", "Beklenmeyen bulut"],
    ["fault", "İstasyon arızası"],
] as const;
const plans = [
    ["revised", "KGÜP’ü düşür"],
    ["fault", "Aynı bırak"],
] as const;
const lira = new Intl.NumberFormat("tr-TR", { maximumFractionDigits: 0 });
const mwh = new Intl.NumberFormat("tr-TR", {
    maximumFractionDigits: 2,
    signDisplay: "exceptZero",
});
const energyScale = 8;
const pct = (value: number) => value * 100 + "%";

export function PriceExample({ day, href }: { day: PricedDay; href?: string }) {
    const [scenario, choose] = useState<Scenario>("short");
    const [kupstWash, setKupstWash] = useState({ id: 0, active: false });
    const result = comparison(day, scenario);
    const { rows } = result;
    const { scale } = day;
    const fault = scenario === "fault" || scenario === "revised";
    function clearKupstWash(id: number) {
        setKupstWash((current) =>
            current.id === id && current.active
                ? { ...current, active: false }
                : current,
        );
    }
    function selectOption(next: Scenario) {
        if (next === "fault" && fault) return;
        setKupstWash((current) =>
            current.active ? { ...current, active: false } : current,
        );
        choose(next);
    }
    function selectPlan(next: Scenario) {
        if (next === scenario) return;
        choose(next);
        if (
            typeof window !== "undefined" &&
            window.matchMedia("(prefers-reduced-motion: reduce)").matches
        ) {
            setKupstWash((current) =>
                current.active ? { ...current, active: false } : current,
            );
            return;
        }
        setKupstWash((current) => ({ id: current.id + 1, active: true }));
    }
    function choices(
        name: string,
        items: typeof options | typeof plans,
        selected: Scenario,
        onSelect: (id: Scenario) => void,
    ) {
        return (
            <CaseChips
                className={home.choices}
                label={name}
                cases={items.map(([id, label]) => ({ id, label }))}
                selected={selected}
                onSelect={onSelect}
            />
        );
    }

    return (
        <section
            className="solar-price"
            aria-labelledby="hour-cost"
            data-nosnippet=""
        >
            <div className={home.wrap}>
                <div className="solar-price-lead">
                    <h2 id="hour-cost">
                        Aynı 1 MWh, <em>her saat başka bedel.</em>
                    </h2>
                    <p aria-live="polite" aria-atomic="true">
                        {day.date}’da{" "}
                        {result.pair ? (
                            <>
                                1 MWh {scenario === "short" ? "eksik" : "fazla"}{" "}
                                üretim{" "}
                                <span>
                                    saat&nbsp;13’te{" "}
                                    <strong>
                                        {lira.format(result.noon)} TL
                                    </strong>
                                    ,
                                </span>{" "}
                                <span>
                                    saat&nbsp;16’da{" "}
                                    <strong>
                                        {lira.format(result.afternoon)} TL
                                    </strong>{" "}
                                    tuttu.
                                </span>
                            </>
                        ) : (
                            <>
                                {fault
                                    ? "11.00–14.00 arasında dört istasyondan biri durdu. Satış değişmedi."
                                    : "öğle saatlerinde bulutlar üretimi düşürdü."}{" "}
                                {scenario === "revised" &&
                                    "11.00 saati kilitliydi; sonraki saatlerin KGÜP’ü düşürüldü. "}
                                Dengesizlik{" "}
                                <strong>{lira.format(result.loss)} TL</strong>,
                                KÜPST{" "}
                                <strong className="solar-figure-wrap">
                                    {kupstWash.active && (
                                        <span
                                            key={kupstWash.id}
                                            aria-hidden="true"
                                            className="solar-settle-wash"
                                            onAnimationEnd={() =>
                                                clearKupstWash(kupstWash.id)
                                            }
                                        />
                                    )}
                                    {lira.format(result.charge)} TL
                                </strong>{" "}
                                tuttu.
                            </>
                        )}
                    </p>
                </div>
                <div className="solar-price-energy">
                    {choices(
                        "Üretim senaryosu",
                        options,
                        fault ? "fault" : scenario,
                        selectOption,
                    )}
                    {fault && (
                        <>
                            <small aria-hidden="true">Arıza sonrası plan</small>
                            {choices(
                                "Arıza sonrası plan",
                                plans,
                                scenario,
                                selectPlan,
                            )}
                        </>
                    )}
                    <div className="solar-price-legend" aria-hidden="true">
                        <span>Üretim</span>
                        <span>Satış</span>
                        <span>Fark (MWh)</span>
                    </div>
                    <div className="solar-price-bars" aria-hidden="true">
                        {rows.map(({ hour, soldMwh, change }) => (
                            <div key={hour}>
                                <b>{change !== 0 && mwh.format(change)}</b>
                                <i
                                    style={{
                                        height: pct(
                                            Math.abs(change) / energyScale,
                                        ),
                                    }}
                                />
                                <i
                                    style={{
                                        height: pct(
                                            (soldMwh + Math.min(change, 0)) /
                                                energyScale,
                                        ),
                                    }}
                                />
                                <span
                                    style={{
                                        bottom: pct(soldMwh / energyScale),
                                    }}
                                />
                            </div>
                        ))}
                    </div>
                </div>
                <div className="solar-price-cost">
                    <div className="solar-price-bars">
                        {rows.map(
                            ({
                                hour,
                                soldMwh,
                                change,
                                loss,
                                charge,
                                total,
                            }) => (
                                <div key={hour}>
                                    <span className={home.sr}>
                                        {hour}.00, satış{" "}
                                        {soldMwh.toLocaleString("tr-TR")} MWh,
                                        fark {mwh.format(change)} MWh,
                                        dengesizlik {lira.format(loss)} TL,
                                        KÜPST {lira.format(charge)} TL, toplam{" "}
                                        {lira.format(total)} TL.
                                    </span>
                                    <time aria-hidden="true">
                                        {String(hour).padStart(2, "0")}
                                    </time>
                                    <i style={{ height: pct(loss / scale) }} />
                                    <i
                                        style={{ height: pct(charge / scale) }}
                                    />
                                    <b aria-hidden="true">
                                        {lira.format(total)}
                                    </b>
                                </div>
                            ),
                        )}
                    </div>
                </div>
                <div className="solar-price-note">
                    <div className="solar-price-legend" aria-hidden="true">
                        <span>Dengesizlik farkı</span>
                        <span>KÜPST</span> Toplam (TL)
                    </div>
                    <p>
                        Konya’da 10 MW’lık örnek GES, denge grubu dışında kendi
                        adına satıyor. Tutarlar o günün EPİAŞ fiyatları ve
                        kurallarıyla hesaplandı; tam TL’ye yuvarlandı.
                    </p>
                    {href && (
                        <a href={href}>
                            Kendi saatiniz için KÜPST hesaplayın ↗
                        </a>
                    )}
                </div>
            </div>
        </section>
    );
}
