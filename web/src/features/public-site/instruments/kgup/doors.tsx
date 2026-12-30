"use client";

import { useState, type CSSProperties } from "react";
import { formatDay, plantDay, shiftDay } from "@/lib/format/time";
import { clock, deliveryMinute, timeLeft } from "../gates";
import kit from "../instrument.module.css";
import type { DatedGates } from "./model";
import { useMinute } from "./use-minute";
import styles from "./page.module.css";

const before = 12;
const pixels = 0.8;

export function Doors({
    served,
    dated,
    delay,
}: {
    served: number;
    dated: DatedGates;
    delay?: { minutes: number; from: string };
}) {
    const now = useMinute(served);
    const [late, setLate] = useState(false);
    const today = plantDay("Europe/Istanbul", 0, now);
    const tomorrow = shiftDay(today, 1);
    const gates = dated.find(({ day }) => day === tomorrow) ?? dated.at(-1)!;
    const at = deliveryMinute(now, tomorrow);
    const slip = late && delay ? delay.minutes : 0;
    const offers = gates.offers + slip;
    const results = gates.results + slip;
    const doors = [
        { id: "gop", at: offers, name: "GÖP teklifi", side: "sale" },
        { id: "kesin", at: results, name: "Kesin fiyat", side: "sale" },
        {
            id: "gip-acilis",
            at: gates.intradayOpen,
            name: "GİP açılır",
            side: "sale",
        },
        {
            id: "bytm",
            at: gates.withoutAccess,
            name: "BYTM",
            side: "plan",
        },
        {
            id: "eak",
            at: gates.plan,
            name: "KGÜP ve kullanılabilir güç (EAK)",
            side: "plan",
        },
    ];
    const next = doors
        .filter((door) => door.at > at)
        .sort((a, b) => a.at - b.at)[0];
    const start = gates.offers - before;
    const end = gates.intradayOpen;
    // From the final price to the plan, as it is without a delay.
    const window = gates.plan - gates.results;
    const down = (minute: number) =>
        ({
            "--down": Math.round(
                (Math.min(end, Math.max(start, minute)) - start) * pixels,
            ),
        }) as CSSProperties;
    const list = (side: string) => (
        <ul data-side={side}>
            {doors
                .filter((door) => door.side === side)
                .map(({ id, at: minute, name }) => (
                    <li
                        key={id}
                        id={id}
                        className={kit.walk}
                        style={down(minute)}
                        data-past={minute <= at}
                    >
                        <strong>{clock(minute)}</strong> {name}
                        {next?.id === id && (
                            <em>{timeLeft(minute - at)} kaldı</em>
                        )}
                    </li>
                ))}
        </ul>
    );
    return (
        <div className={styles.doors}>
            <p>
                Sisteme erişemiyorsanız yarının üretim planını (KGÜP) ve
                kullanılabilir gücünü (EAK){" "}
                {clock(gates.withoutAccess).replace(":", ".")}&apos;a kadar
                Bölgesel Yük Tevzi Merkezine (BYTM) bildirin.
            </p>
            {delay && (
                <label className={kit.controls}>
                    <input
                        id="kgup-delay"
                        name="delay"
                        type="checkbox"
                        role="switch"
                        checked={late}
                        onChange={(event) => setLate(event.target.checked)}
                    />
                    <span>
                        Gün öncesi piyasa (GÖP) {delay.minutes} dk gecikirse
                        <small>
                            en çok
                            {delay.from > today &&
                                `, ${formatDay("tr", delay.from)} itibarıyla`}
                        </small>
                    </span>
                </label>
            )}
            <div className={styles.heads}>
                <b>
                    Satış · EPİAŞ
                    <br />
                    Gün içi piyasa (GİP)
                </b>
                <b>Plan · TEİAŞ</b>
            </div>
            <div className={styles.axis}>
                {list("sale")}
                <div
                    className={kit.walk}
                    style={
                        {
                            ...down(results),
                            "--long": Math.round(window * pixels),
                            "--left":
                                Math.max(0, gates.plan - results) / window,
                        } as CSSProperties
                    }
                    aria-hidden="true"
                />
                <i aria-hidden="true">
                    <i className={kit.walk} style={down(at)} />
                </i>
                {list("plan")}
            </div>
            <p role="status">
                {results < gates.plan
                    ? `Kesin fiyattan plan sınırına ${timeLeft(gates.plan - results)} var.`
                    : `Plan sınırı ${clock(gates.plan)}: fiyatı beklemeden bildirin.`}
            </p>
        </div>
    );
}
