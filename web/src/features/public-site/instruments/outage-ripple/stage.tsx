"use client";

import {
    useCallback,
    useId,
    useMemo,
    useRef,
    useState,
    useSyncExternalStore,
    type KeyboardEvent,
} from "react";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";
import { formatClock, plantDay } from "@/lib/format/time";
import { useClientEnabled } from "@/features/public-site/calculator-parts";
import { formatInputNumber } from "@/features/public-site/number-input";
import { clock } from "../gates";
import kit from "../instrument.module.css";
import shared from "../stage.module.css";
import {
    DEFAULT_INPUT,
    DRAG_STEP_MIN,
    MW_PROBLEMS,
    TIME_PROBLEM,
    evaluateOutage,
    parseClock,
    readLossMw,
    type OutageInput,
    type OutageRules,
    type Seller,
} from "./model";
import { OutageScene } from "./scene";
import styles from "./page.module.css";

const imbalancePath = guidePath(instrumentSlugs["imbalance-instrument"]);
const ISTANBUL = "Europe/Istanbul";
const DESKTOP_MEDIA = "(min-width: 64rem)";
const DAY_MINUTES = 24 * 60;

const noopSubscribe = () => () => {};

function subscribeDesktop(onChange: () => void) {
    const media = window.matchMedia(DESKTOP_MEDIA);
    media.addEventListener("change", onChange);
    return () => media.removeEventListener("change", onChange);
}

function stepMinute(minute: number, delta: number): number {
    return (((minute + delta) % DAY_MINUTES) + DAY_MINUTES) % DAY_MINUTES;
}

type CopyState =
    { kind: "idle" } | { kind: "copied" } | { kind: "failed"; text: string };

export function OutageRippleStage({ rules }: { rules: OutageRules }) {
    const enabled = useClientEnabled();
    const mwId = useId();
    const mwErrorId = `${mwId}-problem`;
    const startId = useId();
    const startErrorId = `${startId}-problem`;
    const returnId = useId();
    const returnErrorId = `${returnId}-problem`;
    const sellerLabelId = useId();

    const [input, setInput] = useState<OutageInput>(DEFAULT_INPUT);
    const [activeDay, setActiveDay] = useState<string>(rules.day);
    const [mwText, setMwText] = useState<string>(
        formatInputNumber(DEFAULT_INPUT.lostMw),
    );
    const [mwProblem, setMwProblem] = useState<string>();
    const [startText, setStartText] = useState<string>(
        clock(DEFAULT_INPUT.startMin),
    );
    const [startProblem, setStartProblem] = useState<string>();
    const [returnText, setReturnText] = useState<string>(
        clock(DEFAULT_INPUT.returnClockMin),
    );
    const [returnProblem, setReturnProblem] = useState<string>();

    const [copyState, setCopyState] = useState<CopyState>({ kind: "idle" });
    const copySeqRef = useRef(0);
    const canShare = useSyncExternalStore(
        noopSubscribe,
        () =>
            typeof navigator.share === "function" &&
            window.matchMedia("(pointer: coarse)").matches,
        () => false,
    );
    const isDesktop = useSyncExternalStore(
        subscribeDesktop,
        () => window.matchMedia(DESKTOP_MEDIA).matches,
        () => false,
    );
    const [toggledOpen, setToggledOpen] = useState<boolean | null>(null);
    const messageOpen = toggledOpen ?? isDesktop;

    const effectiveRules = useMemo<OutageRules>(
        () =>
            activeDay === rules.day
                ? rules
                : {
                      ...rules,
                      day: activeDay,
                      dbpInForce: activeDay >= rules.dbpStartDay,
                  },
        [rules, activeDay],
    );

    const evaluation = useMemo(
        () => evaluateOutage(input, effectiveRules),
        [input, effectiveRules],
    );

    const resetCopy = useCallback(() => {
        copySeqRef.current += 1;
        setCopyState((prev) =>
            prev.kind === "idle" ? prev : { kind: "idle" },
        );
    }, []);

    const handleMwChange = useCallback(
        (raw: string) => {
            resetCopy();
            setMwText(raw);
            const parsed = readLossMw(raw);
            if ("problem" in parsed) {
                setMwProblem(MW_PROBLEMS[parsed.problem]);
                return;
            }
            setMwProblem(undefined);
            setInput((prev) => ({
                ...prev,
                lostMw: parsed.value,
                isExample: false,
            }));
        },
        [resetCopy],
    );

    const handleMwSettle = useCallback(() => {
        const parsed = readLossMw(mwText);
        if ("problem" in parsed) {
            setMwProblem(MW_PROBLEMS[parsed.problem]);
        } else {
            setMwProblem(undefined);
            setMwText(formatInputNumber(parsed.value));
        }
    }, [mwText]);

    const handleStartText = useCallback(
        (raw: string) => {
            resetCopy();
            setStartText(raw);
            const parsed = parseClock(raw);
            if (parsed === null) return;
            setStartProblem(undefined);
            setInput((prev) => ({
                ...prev,
                startMin: parsed,
                isExample: false,
            }));
        },
        [resetCopy],
    );

    const handleStartSettle = useCallback(() => {
        const parsed = parseClock(startText);
        if (parsed === null) {
            setStartProblem(TIME_PROBLEM);
            return;
        }
        setStartProblem(undefined);
        setStartText(clock(parsed));
        setInput((prev) =>
            prev.startMin === parsed
                ? prev
                : { ...prev, startMin: parsed, isExample: false },
        );
    }, [startText]);

    const handleReturnText = useCallback(
        (raw: string) => {
            resetCopy();
            setReturnText(raw);
            const parsed = parseClock(raw);
            if (parsed === null) return;
            setReturnProblem(undefined);
            setInput((prev) => ({
                ...prev,
                returnClockMin: parsed,
                isExample: false,
            }));
        },
        [resetCopy],
    );

    const handleReturnSettle = useCallback(() => {
        const parsed = parseClock(returnText);
        if (parsed === null) {
            setReturnProblem(TIME_PROBLEM);
            return;
        }
        setReturnProblem(undefined);
        setReturnText(clock(parsed));
        setInput((prev) =>
            prev.returnClockMin === parsed
                ? prev
                : { ...prev, returnClockMin: parsed, isExample: false },
        );
    }, [returnText]);

    const handleStartKeyDown = useCallback(
        (event: KeyboardEvent<HTMLInputElement>) => {
            if (!enabled) return;
            if (event.key === "ArrowUp" || event.key === "ArrowDown") {
                event.preventDefault();
                const base = parseClock(startText) ?? input.startMin;
                const next = stepMinute(
                    base,
                    event.key === "ArrowUp" ? DRAG_STEP_MIN : -DRAG_STEP_MIN,
                );
                resetCopy();
                setStartProblem(undefined);
                setStartText(clock(next));
                setInput((prev) => ({
                    ...prev,
                    startMin: next,
                    isExample: false,
                }));
            } else if (event.key === "Enter") {
                handleStartSettle();
            }
        },
        [enabled, handleStartSettle, input.startMin, resetCopy, startText],
    );

    const handleReturnKeyDown = useCallback(
        (event: KeyboardEvent<HTMLInputElement>) => {
            if (!enabled) return;
            if (event.key === "ArrowUp" || event.key === "ArrowDown") {
                event.preventDefault();
                const base = parseClock(returnText) ?? input.returnClockMin;
                const next = stepMinute(
                    base,
                    event.key === "ArrowUp" ? DRAG_STEP_MIN : -DRAG_STEP_MIN,
                );
                resetCopy();
                setReturnProblem(undefined);
                setReturnText(clock(next));
                setInput((prev) => ({
                    ...prev,
                    returnClockMin: next,
                    isExample: false,
                }));
            } else if (event.key === "Enter") {
                handleReturnSettle();
            }
        },
        [
            enabled,
            handleReturnSettle,
            input.returnClockMin,
            resetCopy,
            returnText,
        ],
    );

    const handleStartDrag = useCallback(
        (minute: number) => {
            resetCopy();
            setStartProblem(undefined);
            setStartText(clock(minute));
            setInput((prev) => ({
                ...prev,
                startMin: minute,
                isExample: false,
            }));
        },
        [resetCopy],
    );

    const handleReturnDrag = useCallback(
        (minute: number) => {
            resetCopy();
            setReturnProblem(undefined);
            const normalized = minute % DAY_MINUTES;
            setReturnText(clock(normalized));
            setInput((prev) => ({
                ...prev,
                returnClockMin: normalized,
                isExample: false,
            }));
        },
        [resetCopy],
    );

    const setNow = useCallback(() => {
        resetCopy();
        const now = new Date();
        const today = plantDay(ISTANBUL, 0, now);
        const nowClock = formatClock(now, ISTANBUL);
        const parsed = parseClock(nowClock);
        if (parsed === null) return;
        setStartProblem(undefined);
        setActiveDay(today);
        setStartText(nowClock);
        setInput((prev) => ({
            ...prev,
            startMin: parsed,
            isExample: false,
        }));
    }, [resetCopy]);

    const setSeller = useCallback(
        (seller: Seller) => {
            resetCopy();
            setInput((prev) =>
                prev.seller === seller && !prev.isExample
                    ? prev
                    : { ...prev, seller, isExample: false },
            );
        },
        [resetCopy],
    );

    const copyMessage = useCallback(async () => {
        const seq = ++copySeqRef.current;
        const text = evaluation.messageText;
        try {
            if (!navigator.clipboard?.writeText) {
                throw new Error("clipboard unavailable");
            }
            await navigator.clipboard.writeText(text);
            if (seq === copySeqRef.current) {
                setCopyState({ kind: "copied" });
            }
        } catch {
            if (seq === copySeqRef.current) {
                setCopyState({ kind: "failed", text });
            }
        }
    }, [evaluation.messageText]);

    const stale = Boolean(mwProblem || startProblem || returnProblem);

    const handleMessageAction = useCallback(async () => {
        if (
            stale ||
            parseClock(startText) === null ||
            parseClock(returnText) === null
        ) {
            return;
        }
        if (canShare && typeof navigator.share === "function") {
            try {
                await navigator.share({
                    title:
                        evaluation.seller === "aggregator"
                            ? "Arıza bildirimi"
                            : "Arıza bilgisi",
                    text: evaluation.messageText,
                });
                return;
            } catch (error) {
                if (error instanceof Error && error.name === "AbortError") {
                    return;
                }
            }
        }
        await copyMessage();
    }, [
        canShare,
        copyMessage,
        evaluation.messageText,
        evaluation.seller,
        returnText,
        stale,
        startText,
    ]);

    return (
        <form
            id="ariza-etkisi"
            className={shared.stage}
            aria-label="Arıza bildirimi ve piyasa saatleri"
            data-stage=""
            onSubmit={(event) => event.preventDefault()}
        >
            <div className={shared.ask}>
                <strong>
                    {evaluation.isExample ? "Örnek" : "Sizin hesabınız"}
                </strong>

                <div className={`${shared.sentence} ${styles.inputs}`}>
                    <div className={styles.topRow}>
                        <span className={styles.fieldGroup}>
                            <label htmlFor={mwId}>Kayıp</label>{" "}
                            <input
                                id={mwId}
                                name="lostMw"
                                className={`${kit.inlineField} ${styles.mwInput}`}
                                type="text"
                                inputMode="decimal"
                                autoComplete="off"
                                aria-invalid={Boolean(mwProblem)}
                                aria-describedby={
                                    mwProblem ? mwErrorId : undefined
                                }
                                readOnly={!enabled}
                                value={mwText}
                                onFocus={(event) => event.target.select()}
                                onChange={(event) =>
                                    handleMwChange(event.target.value)
                                }
                                onBlur={handleMwSettle}
                            />{" "}
                            <span>MW</span>
                        </span>

                        <div className={styles.sellerBlock}>
                            <span
                                id={sellerLabelId}
                                className={styles.sellerLabel}
                            >
                                Satışı kim yapıyor?
                            </span>
                            <div
                                role="group"
                                aria-labelledby={sellerLabelId}
                                className={styles.sellerGroup}
                            >
                                <button
                                    type="button"
                                    aria-pressed={
                                        evaluation.seller === "aggregator"
                                    }
                                    disabled={!enabled}
                                    onClick={() => setSeller("aggregator")}
                                >
                                    Toplayıcı
                                </button>
                                <button
                                    type="button"
                                    aria-pressed={evaluation.seller === "own"}
                                    disabled={!enabled}
                                    onClick={() => setSeller("own")}
                                >
                                    Kendimiz
                                </button>
                            </div>
                        </div>
                    </div>

                    <div className={styles.timeRow}>
                        <span className={styles.fieldGroup}>
                            <label htmlFor={startId}>Başladı</label>{" "}
                            <input
                                id={startId}
                                name="startTime"
                                className={`${kit.inlineField} ${styles.timeInput}`}
                                type="text"
                                inputMode="numeric"
                                autoComplete="off"
                                spellCheck={false}
                                aria-invalid={Boolean(startProblem)}
                                aria-describedby={
                                    startProblem ? startErrorId : undefined
                                }
                                readOnly={!enabled}
                                value={startText}
                                onFocus={(event) => event.target.select()}
                                onChange={(event) =>
                                    handleStartText(event.target.value)
                                }
                                onBlur={handleStartSettle}
                                onKeyDown={handleStartKeyDown}
                            />{" "}
                            <button
                                type="button"
                                className={`${styles.nowButton} ${kit.controls}`}
                                disabled={!enabled}
                                onClick={setNow}
                            >
                                Şimdi
                            </button>
                        </span>
                        <span className={styles.fieldGroup}>
                            <label htmlFor={returnId}>Dönecek</label>{" "}
                            <input
                                id={returnId}
                                name="returnTime"
                                className={`${kit.inlineField} ${styles.timeInput}`}
                                type="text"
                                inputMode="numeric"
                                autoComplete="off"
                                spellCheck={false}
                                aria-invalid={Boolean(returnProblem)}
                                aria-describedby={
                                    returnProblem ? returnErrorId : undefined
                                }
                                readOnly={!enabled}
                                value={returnText}
                                onFocus={(event) => event.target.select()}
                                onChange={(event) =>
                                    handleReturnText(event.target.value)
                                }
                                onBlur={handleReturnSettle}
                                onKeyDown={handleReturnKeyDown}
                            />
                            {evaluation.returnNextDay && (
                                <span className={styles.nextDay}>
                                    ertesi gün
                                </span>
                            )}
                        </span>
                    </div>

                    {mwProblem && (
                        <small id={mwErrorId} className={kit.inlineProblem}>
                            {mwProblem}
                        </small>
                    )}
                    {startProblem && (
                        <small id={startErrorId} className={kit.inlineProblem}>
                            {startProblem}
                        </small>
                    )}
                    {returnProblem && (
                        <small id={returnErrorId} className={kit.inlineProblem}>
                            {returnProblem}
                        </small>
                    )}
                </div>

                <div
                    className={`${shared.result} ${styles.answer}`}
                    data-stale={stale}
                    id="yanit"
                >
                    <output
                        className={styles.headline}
                        aria-label="Bildirim kararı"
                    >
                        {evaluation.headline}
                    </output>
                    <p className={styles.dbpLine}>{evaluation.dbpLine}</p>
                    {evaluation.ownNotes.map((note) => (
                        <p key={note} className={styles.ownNote}>
                            {note}
                        </p>
                    ))}
                    {evaluation.saleLine && (
                        <p className={styles.saleLine}>{evaluation.saleLine}</p>
                    )}
                    {evaluation.tomorrowLine && (
                        <p className={styles.tomorrowLine}>
                            {evaluation.tomorrowLine}
                        </p>
                    )}
                    <div className={`${styles.messageAction} ${kit.controls}`}>
                        <button
                            type="button"
                            className={styles.messageButton}
                            disabled={!enabled || stale}
                            onClick={() => void handleMessageAction()}
                        >
                            {canShare ? "Mesajı gönder" : "Mesajı kopyala"}
                        </button>
                        <span
                            className={styles.copyStatus}
                            role="status"
                            aria-label="Kopyalama durumu"
                            data-copy-state={copyState.kind}
                        >
                            {copyState.kind === "copied" && "Mesaj kopyalandı."}
                            {copyState.kind === "failed" &&
                                "Kopyalanamadı. Metni seçip kopyalayın."}
                        </span>
                    </div>
                    {copyState.kind === "failed" && (
                        <textarea
                            className={`${kit.manual} ${styles.manualCopy}`}
                            aria-label="Kopyalanacak arıza mesajı"
                            readOnly
                            value={copyState.text}
                            onFocus={(event) => event.currentTarget.select()}
                        />
                    )}
                </div>

                <p className={styles.assumptions}>
                    {evaluation.assumptionLine}
                </p>

                <a className={styles.nextStep} href={imbalancePath}>
                    Düzeltilmeyen saat kaça mal olur? →
                </a>
            </div>

            <div className={`${shared.picture} ${styles.rightColumn}`}>
                <OutageScene
                    evaluation={evaluation}
                    enabled={enabled}
                    onDragStart={handleStartDrag}
                    onDragReturn={handleReturnDrag}
                />

                <details
                    className={`${kit.fold} ${styles.messageFold}`}
                    open={messageOpen}
                    onToggle={(event) => {
                        const open = event.currentTarget.open;
                        if (open !== messageOpen) {
                            setToggledOpen(open);
                        }
                    }}
                >
                    <summary>Hazır mesaj</summary>
                    <div className={styles.messageBody} data-stale={stale}>
                        <pre className={styles.messagePreview}>
                            {evaluation.messageText}
                        </pre>
                    </div>
                </details>
            </div>
        </form>
    );
}
