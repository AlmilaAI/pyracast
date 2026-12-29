"use client";

import { decimal, energy, money, percent } from "@/lib/content/figures";
import { kupstOfHour, kupstRules, type PlantKind } from "@/lib/kupst";
import copy from "@/features/public-site/kupst-calculator.tr.json";
import { ruleOn } from "@/lib/market-rules";
import { countsConsumption } from "@/features/public-site/kupst-input";
import { Ruler } from "../ruler";
import { useCase } from "./case";
import type { Plant } from "./model";
import { energyDomain } from "./sum";
import styles from "./page.module.css";

const row = (kind: PlantKind, faults = false): Plant => ({ kind, faults });
const rows = [
    row("licensed"),
    row("licensed", true),
    row("storage"),
    row("unlicensedTransmission"),
    row("unlicensedDistribution"),
];

export function Plants() {
    const { book, view, act, opened } = useCase();
    const { charge, plant, day, frame } = view;
    const { planMwh, producedMwh } = charge;
    const threshold = ruleOn(book, "kupst.manyFaults", day);
    const domain = energyDomain({
        ...view,
        frame: { ...frame, reach: Math.max(frame.reach, 0.4) },
    });
    return (
        <div className={styles.plants} data-stale={view.stale} key={opened}>
            <p>
                {view.label}: {energy(planMwh)} plan, {energy(producedMwh)}{" "}
                üretim.
            </p>
            {rows.map(({ kind, faults }) => {
                const rules = kupstRules(book, kind, faults, day);
                if (!rules || (faults && !threshold))
                    return (
                        <button key={kind + faults} type="button" disabled>
                            <span>
                                {copy.kinds[kind].name}
                                {faults && ", sık arıza"}
                            </span>
                            <strong>Oran yok</strong>
                        </button>
                    );
                const { amount, toleranceMwh } = kupstOfHour(charge, rules);
                const edges = [
                    planMwh - toleranceMwh,
                    planMwh + toleranceMwh,
                ] as const;
                const short = producedMwh < planMwh;
                const name = faults
                    ? `${copy.kinds[kind].name}, ayda ${decimal(threshold!.value)}+ arıza`
                    : copy.kinds[kind].name;
                const counted =
                    view.priced &&
                    (countsConsumption(kind) || producedMwh >= 0);
                return (
                    <button
                        key={kind + faults}
                        type="button"
                        aria-pressed={
                            plant.kind === kind && plant.faults === faults
                        }
                        onClick={() =>
                            act({ type: "plant", plant: { kind, faults } })
                        }
                    >
                        <span>{name}</span>
                        <strong>{counted ? money(amount) : "—"}</strong>
                        <Ruler
                            domain={domain}
                            spans={[
                                {
                                    id: "band",
                                    from: edges[0],
                                    to: edges[1],
                                    look: "band",
                                },
                                {
                                    id: "charged",
                                    from: short ? producedMwh : edges[1],
                                    to: short ? edges[0] : producedMwh,
                                    look: "charged",
                                },
                            ]}
                            marks={[
                                { id: "plan", at: planMwh, look: "plan" },
                                { id: "made", at: producedMwh, look: "dot" },
                            ]}
                        />
                        <small>
                            Tolerans {percent(rules.tolerance.value)}, katsayı{" "}
                            {percent(rules.coefficient.value)}
                            {kind === "unlicensedDistribution" &&
                                ", portföy toplamı için"}
                        </small>
                    </button>
                );
            })}
        </div>
    );
}
