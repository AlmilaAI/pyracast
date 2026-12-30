"use client";

import { useEffect, useState, type ReactNode } from "react";
import { plantDay, shiftDay } from "@/lib/format/time";
import { useClientEnabled } from "@/features/public-site/calculator-parts";
import { useCaseFragment } from "../case-actions";
import { CaseChips } from "../case-chips";
import { GateTrack } from "../gate-track";
import { clock, deliveryHours, hourSpan } from "../gates";
import kit from "../instrument.module.css";
import { ResultStrip } from "../result-strip";
import { Share } from "../share";
import { Day } from "./day";
import {
    adviceOf,
    ahead,
    answerOf,
    answerText,
    clockOf,
    leadOf,
    linkFields,
    openLink,
    plants,
    summaryOf,
    viewOf,
    type DatedGates,
    type Plant,
    type State,
    type View,
} from "./model";
import { useMinute } from "./use-minute";
import styles from "./page.module.css";

type StageProps = {
    served: number;
    gates: DatedGates;
    // What the uncorrected hour cost: a fixed, dated example.
    children: ReactNode;
};

// A link opens without walking there: the drawings mount anew.
export function Stage(props: StageProps) {
    const link = useCaseFragment();
    return <Board key={link?.toString()} {...props} opened={openLink(link)} />;
}

function hasDay(gates: DatedGates, day: string) {
    return gates.some((entry) => entry.day === day);
}

function hasDays(gates: DatedGates, today: string, tomorrow: string) {
    return hasDay(gates, today) && hasDay(gates, tomorrow);
}

function isGatesPayload(
    value: unknown,
    requiredDays: readonly string[],
): value is { gates: DatedGates } {
    if (!value || typeof value !== "object" || !("gates" in value))
        return false;
    const { gates } = value;
    return (
        Array.isArray(gates) &&
        gates.every((entry) => Boolean(entry) && typeof entry === "object") &&
        requiredDays.every((day) => hasDay(gates as DatedGates, day))
    );
}

function mergeGates(
    previous: DatedGates,
    incoming: DatedGates,
    preserveDays: readonly string[],
): DatedGates {
    const byDay = new Map(incoming.map((entry) => [entry.day, entry]));
    for (const day of preserveDays) {
        if (byDay.has(day)) continue;
        const kept = previous.find((entry) => entry.day === day);
        if (kept) byDay.set(day, kept);
    }
    return [...byDay.values()].sort((a, b) => a.day.localeCompare(b.day));
}

function useFreshGates(initial: DatedGates, now: Date, pinnedDay?: string) {
    const [activeGates, setActiveGates] = useState(initial);
    const [failedDay, setFailedDay] = useState<string | null>(null);
    const [attempt, setAttempt] = useState(0);
    const today = plantDay("Europe/Istanbul", 0, now);
    const tomorrow = shiftDay(today, 1);
    const missingPinned = Boolean(pinnedDay && !hasDay(activeGates, pinnedDay));
    const missingLive = !hasDays(activeGates, today, tomorrow);
    const targetDay = missingPinned ? pinnedDay! : missingLive ? today : null;

    useEffect(() => {
        if (!targetDay) return;
        const required = targetDay === today ? [today, tomorrow] : [targetDay];
        const preserve =
            targetDay === today && pinnedDay ? [pinnedDay] : [today, tomorrow];
        const controller = new AbortController();
        void fetch(`/kgup-gates.json?day=${encodeURIComponent(targetDay)}`, {
            cache: "no-store",
            signal: controller.signal,
        })
            .then((response) => {
                if (!response.ok) throw new Error(String(response.status));
                return response.json() as Promise<unknown>;
            })
            .then((body) => {
                if (!isGatesPayload(body, required))
                    throw new Error("missing day");
                setActiveGates((prev) =>
                    mergeGates(prev, body.gates, preserve),
                );
                setFailedDay(null);
            })
            .catch(() => {
                if (!controller.signal.aborted) setFailedDay(targetDay);
            });
        return () => controller.abort();
    }, [targetDay, today, tomorrow, pinnedDay, attempt]);

    const status = !targetDay
        ? "fresh"
        : failedDay === targetDay
          ? "failed"
          : "loading";
    const retry = () => {
        setFailedDay(null);
        setAttempt((n) => n + 1);
    };
    return { activeGates, status, retry } as const;
}

function Board({
    served,
    gates,
    children,
    opened,
}: StageProps & { opened: State }) {
    const [state, setState] = useState(opened);
    const clientEnabled = useClientEnabled();
    const now = useMinute(served);
    const { activeGates, status, retry } = useFreshGates(
        gates,
        now,
        state.example?.day,
    );
    const view = viewOf(activeGates, now, state);
    const { day, hour, stale } = view;
    const change = (part: Partial<State>) =>
        setState((before) => ({ ...before, ...part }));
    const pick = (chosen: number) =>
        change({ pick: { day, hour: chosen }, ordered: false });
    return (
        <form
            aria-label="Satış ve plan için kalan süre"
            className={styles.stage}
            data-stage=""
            onSubmit={(event) => event.preventDefault()}
        >
            <Answer
                view={view}
                refreshStatus={status}
                retry={retry}
                resume={() => change({ example: undefined })}
            />
            {!stale && (
                <>
                    <div className={styles.picture} id="saat">
                        <Day view={view} pick={pick} />
                        <Track
                            view={view}
                            move={(at) =>
                                change({
                                    example: { day, at },
                                    pick: { day, hour },
                                })
                            }
                        />
                        <p className={styles.key} aria-hidden="true">
                            <span>
                                {view.sale ? "Satış ve plan" : "Plan"} açık
                            </span>
                            {view.sale && (
                                <span data-look="plan">Yalnız plan</span>
                            )}
                            <span data-look="shut">Kapandı</span>
                            <span data-look="now">Şimdi</span>
                        </p>
                        <div className={`${styles.controls} ${kit.controls}`}>
                            <select
                                id="kgup-plant"
                                name="plant"
                                aria-label="Santral türü"
                                className={kit.inlineSelect}
                                value={view.plant}
                                onChange={(event) =>
                                    change({
                                        plant: event.target.value as Plant,
                                    })
                                }
                            >
                                {Object.entries(plants).map(
                                    ([id, { name }]) => (
                                        <option key={id} value={id}>
                                            {name}
                                        </option>
                                    ),
                                )}
                            </select>
                            <button
                                type="button"
                                aria-pressed={view.ordered}
                                disabled={!clientEnabled || !view.canOrder}
                                onClick={() =>
                                    change({
                                        pick: { day, hour },
                                        ordered: !view.ordered,
                                    })
                                }
                            >
                                TEİAŞ talimatı geldi (planı kilitler)
                            </button>
                        </div>
                        <p className={styles.advice} role="status">
                            {adviceOf(view)}
                        </p>
                        {children}
                    </div>
                    <div>
                        <details className={`${kit.fold} ${kit.controls}`}>
                            <summary>Gece saatleri</summary>
                            <CaseChips
                                label="Gece saatleri"
                                className={styles.night}
                                cases={deliveryHours
                                    .filter((id) => !view.sunny.includes(id))
                                    .map((id) => ({
                                        id,
                                        label: clock(id * 60),
                                    }))}
                                selected={hour}
                                onSelect={pick}
                            />
                        </details>
                        <Share
                            title="KGÜP ve satış saatleri"
                            fields={linkFields(view)}
                            summary={summaryOf(view)}
                        />
                    </div>
                    <ResultStrip result="kalan" until="saat">
                        <span className={styles.brief}>
                            <span>
                                {clockOf(view)} · {leadOf(view)}
                            </span>
                            <strong>{answerText(view)}</strong>
                        </span>
                    </ResultStrip>
                </>
            )}
        </form>
    );
}

function Answer({
    view,
    refreshStatus,
    retry,
    resume,
}: {
    view: View;
    refreshStatus: "fresh" | "loading" | "failed";
    retry: () => void;
    resume: () => void;
}) {
    const { example, automatic, tomorrow, hour, stale } = view;
    const loading = refreshStatus === "loading";
    const uncertain = stale || (!example && refreshStatus === "failed");
    return (
        <div className={styles.ask}>
            <div className={styles.clock}>
                <noscript>Sayfa açıldığında</noscript>
                <span data-example={example}>{clockOf(view)}</span>
                {example ? (
                    <button type="button" onClick={resume}>
                        Şimdi&apos;ye dön
                    </button>
                ) : (
                    !stale && (
                        <span>
                            {automatic
                                ? `${tomorrow ? "Yarının ilk" : "Günün ilk"} açık saati:`
                                : tomorrow && "Yarın"}
                        </span>
                    )
                )}
            </div>
            {uncertain && (
                <p
                    className={styles.staleNotice}
                    role="status"
                    data-stale="true"
                >
                    <span>
                        {loading
                            ? "Güncel piyasa saatleri ve gün ışığı yükleniyor…"
                            : "Bu günün piyasa saatleri ve gün ışığı yenilenemedi."}
                    </span>
                    {!loading && (
                        <button type="button" onClick={retry}>
                            Tekrar dene
                        </button>
                    )}
                </p>
            )}
            <p className={styles.answer} id="kalan">
                {stale ? (
                    <span>
                        {loading
                            ? "Güncel saatler yükleniyor…"
                            : "Güncel saatler alınamadığı için kalan süre gösterilmiyor."}
                    </span>
                ) : (
                    <>
                        <span>{hourSpan(hour)} için</span>{" "}
                        {answerOf(view).map(
                            ([before, figure, after], index) => (
                                <span key={index}>
                                    {before}
                                    <strong>{figure}</strong>
                                    {after}{" "}
                                </span>
                            ),
                        )}
                    </>
                )}
            </p>
        </div>
    );
}

function Track({ view, move }: { view: View; move: (at: number) => void }) {
    const { at, hour, gates, sale, plan, example } = view;
    const delivery = hour * 60;
    const from = delivery - ahead;
    const label = `${example ? "örnek" : "şimdi"} ${clock(at)}`;
    return (
        <div className={styles.zoom}>
            <GateTrack
                from={from}
                delivery={delivery}
                now={at}
                nowLabel={
                    at < from
                        ? `‹ ${label}`
                        : at > delivery
                          ? `${label} ›`
                          : label
                }
                gates={[
                    ...(sale
                        ? [
                              {
                                  id: "sale",
                                  name: "Satış",
                                  closes: delivery - gates.intradayGate,
                                  ...(sale.opens !== undefined && {
                                      held: "henüz açılmadı",
                                  }),
                              } as const,
                          ]
                        : []),
                    {
                        id: "plan",
                        name: "Plan",
                        closes: delivery - gates.planGate,
                        ...(plan.step === "frozen" && { held: "kilitli" }),
                    },
                ]}
                mover={{
                    name: "Saat kaç olsun?",
                    valueText: `${clock(at)}: ${answerText(view)}`,
                    onChange: move,
                }}
            />
        </div>
    );
}
