"use client";

import {
    useId,
    useMemo,
    useRef,
    useState,
    useSyncExternalStore,
    type KeyboardEvent,
} from "react";
import { guidePath, instrumentSlugs } from "@/lib/content/paths";
import { formatClock, formatDay, plantDay, shiftDay } from "@/lib/format/time";
import { useClientEnabled } from "@/features/public-site/calculator-parts";
import { formatInputNumber } from "@/features/public-site/number-input";
import { clock } from "../gates";
import kit from "../instrument.module.css";
import { useMinute } from "../kgup/use-minute";
import shared from "../stage.module.css";
import {
    DEFAULT_INPUT,
    DRAG_STEP_MIN,
    MW_PROBLEMS,
    TIME_PROBLEM,
    evaluateOutage,
    inferStartDay,
    returnDayOf,
    parseClock,
    readLossMw,
    rulesForDay,
    minuteOf,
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

type StageDraft = {
    seller: Seller;
    lostMw: number;
    startClockMin: number;
    // Absolute YYYY-MM-DD once the reader edits; null while showing Örnek.
    startDay: string | null;
    startDayChosen: boolean;
    returnDay: string | null;
    returnClockMin: number;
    isExample: boolean;
};

const INITIAL_DRAFT: StageDraft = {
    seller: DEFAULT_INPUT.seller,
    lostMw: DEFAULT_INPUT.lostMw,
    startClockMin: DEFAULT_INPUT.startMin,
    startDay: null,
    startDayChosen: false,
    returnDay: null,
    returnClockMin: DEFAULT_INPUT.returnClockMin,
    isExample: true,
};

function revised(
    prev: StageDraft,
    patch: Partial<StageDraft>,
    today: string,
    nowClockMin: number,
): StageDraft {
    const typedStart = patch.startClockMin;
    const startDay =
        patch.startDay ??
        (typedStart !== undefined &&
        !prev.startDayChosen &&
        (prev.startDay === null || prev.startDay === today)
            ? inferStartDay(today, nowClockMin, typedStart)
            : (prev.startDay ?? today));
    const next = { ...prev, ...patch, startDay, isExample: false };
    // Correcting the clock of an older start leaves the entered return where it is.
    const keepsReturn =
        next.returnClockMin === prev.returnClockMin &&
        startDay === prev.startDay &&
        (startDay < today || next.startClockMin === prev.startClockMin);
    if (patch.returnDay || (prev.returnDay && keepsReturn)) return next;
    return { ...next, returnDay: returnDayOf({ ...next, today, nowClockMin }) };
}

function OutageAnswer({
    evaluation,
    stale,
    enabled,
    canShare,
    copyState,
    onAction,
}: {
    evaluation: ReturnType<typeof evaluateOutage>;
    stale: boolean;
    enabled: boolean;
    canShare: boolean;
    copyState: CopyState;
    onAction: () => void;
}) {
    const filing = (
        <>
            <p className={styles.dbpLine}>{evaluation.dbpLine}</p>
            {evaluation.notes.map((note) => (
                <p key={note} className={styles.ownNote}>
                    {note}
                </p>
            ))}
        </>
    );
    const hours = (
        <>
            {evaluation.saleLine && (
                <p className={styles.saleLine}>{evaluation.saleLine}</p>
            )}
            {evaluation.tomorrowLine && (
                <p className={styles.tomorrowLine}>{evaluation.tomorrowLine}</p>
            )}
        </>
    );
    return (
        <div
            className={`${shared.result} ${styles.answer}`}
            data-stale={stale}
            id="yanit"
        >
            <output className={styles.headline} aria-label="Bildirim kararı">
                {evaluation.headline}
            </output>
            {evaluation.seller === "aggregator" ? (
                <>
                    {hours}
                    {filing}
                </>
            ) : (
                <>
                    {filing}
                    {hours}
                </>
            )}
            <div className={`${styles.messageAction} ${kit.controls}`}>
                <button
                    type="button"
                    className={styles.messageButton}
                    disabled={!enabled || stale}
                    onClick={onAction}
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
    );
}

export function OutageRippleStage({
    dated,
    served,
}: {
    dated: readonly OutageRules[];
    served: number;
}) {
    const enabled = useClientEnabled();
    const mwId = useId();
    const mwErrorId = `${mwId}-problem`;
    const startId = useId();
    const startErrorId = `${startId}-problem`;
    const returnId = useId();
    const returnErrorId = `${returnId}-problem`;
    const sellerLabelId = useId();

    const now = useMinute(served);
    const serverRules = dated[0]!;
    const today = plantDay(ISTANBUL, 0, now);
    const yesterday = shiftDay(today, -1);
    const nowClockMin = parseClock(formatClock(now, ISTANBUL)) ?? 0;

    const [draft, setDraft] = useState<StageDraft>(INITIAL_DRAFT);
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

    const shownDay = draft.isExample ? serverRules.day : today;
    const effectiveRules = useMemo(
        () => (draft.isExample ? serverRules : rulesForDay(dated, shownDay)),
        [dated, draft.isExample, serverRules, shownDay],
    );
    const activeStartDay = draft.isExample
        ? shownDay
        : (draft.startDay ?? today);
    const startMin = draft.isExample
        ? draft.startClockMin
        : minuteOf(activeStartDay, draft.startClockMin, shownDay);

    const evaluation = useMemo(
        () =>
            evaluateOutage(
                {
                    seller: draft.seller,
                    lostMw: draft.lostMw,
                    startMin,
                    returnClockMin: draft.returnClockMin,
                    nowMin: draft.isExample ? startMin : nowClockMin,
                    returnDay: draft.returnDay ?? undefined,
                    isExample: draft.isExample,
                },
                effectiveRules,
            ),
        [
            draft.isExample,
            draft.lostMw,
            draft.returnClockMin,
            draft.returnDay,
            draft.seller,
            effectiveRules,
            nowClockMin,
            startMin,
        ],
    );

    const selectValue = draft.isExample ? today : (draft.startDay ?? today);
    const extraStartDay =
        !draft.isExample && selectValue !== today && selectValue !== yesterday
            ? selectValue
            : null;

    const resetCopy = () => {
        copySeqRef.current += 1;
        setCopyState((prev) =>
            prev.kind === "idle" ? prev : { kind: "idle" },
        );
    };

    const edit = (patch: Partial<StageDraft>) => {
        resetCopy();
        setDraft((prev) => revised(prev, patch, today, nowClockMin));
    };

    const handleMwChange = (raw: string) => {
        resetCopy();
        setMwText(raw);
        const parsed = readLossMw(raw);
        if ("problem" in parsed) {
            setMwProblem(MW_PROBLEMS[parsed.problem]);
            return;
        }
        setMwProblem(undefined);
        edit({ lostMw: parsed.value });
    };

    const handleMwSettle = () => {
        const parsed = readLossMw(mwText);
        if ("problem" in parsed) {
            setMwProblem(MW_PROBLEMS[parsed.problem]);
        } else {
            setMwProblem(undefined);
            setMwText(formatInputNumber(parsed.value));
        }
    };

    const handleStartDayChange = (day: string) => {
        edit({ startDay: day, startDayChosen: true });
    };

    const handleStartText = (raw: string) => {
        resetCopy();
        setStartText(raw);
        const parsed = parseClock(raw);
        // Two digits can be the hour or the prefix of a compact clock.
        if (parsed === null || raw.trim().length === 2) return;
        setStartProblem(undefined);
        edit({ startClockMin: parsed });
    };

    const handleStartSettle = () => {
        const parsed = parseClock(startText);
        if (parsed === null) {
            setStartProblem(TIME_PROBLEM);
            return;
        }
        setStartProblem(undefined);
        setStartText(clock(parsed));
        if (parsed !== draft.startClockMin) edit({ startClockMin: parsed });
    };

    const handleReturnText = (raw: string) => {
        resetCopy();
        setReturnText(raw);
        const parsed = parseClock(raw);
        if (parsed === null) return;
        setReturnProblem(undefined);
        edit({ returnClockMin: parsed });
    };

    const handleReturnSettle = () => {
        const parsed = parseClock(returnText);
        if (parsed === null) {
            setReturnProblem(TIME_PROBLEM);
            return;
        }
        setReturnProblem(undefined);
        setReturnText(clock(parsed));
        if (parsed !== draft.returnClockMin) edit({ returnClockMin: parsed });
    };

    const handleStartKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
        if (!enabled) return;
        if (event.key === "ArrowUp" || event.key === "ArrowDown") {
            event.preventDefault();
            const base = parseClock(startText) ?? draft.startClockMin;
            const next = stepMinute(
                base,
                event.key === "ArrowUp" ? DRAG_STEP_MIN : -DRAG_STEP_MIN,
            );
            resetCopy();
            setStartProblem(undefined);
            setStartText(clock(next));
            edit({ startClockMin: next });
        } else if (event.key === "Enter" && !event.nativeEvent.isComposing) {
            handleStartSettle();
        }
    };

    const handleReturnKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
        if (!enabled) return;
        if (event.key === "ArrowUp" || event.key === "ArrowDown") {
            event.preventDefault();
            const base = parseClock(returnText) ?? draft.returnClockMin;
            const next = stepMinute(
                base,
                event.key === "ArrowUp" ? DRAG_STEP_MIN : -DRAG_STEP_MIN,
            );
            resetCopy();
            setReturnProblem(undefined);
            setReturnText(clock(next));
            edit({ returnClockMin: next });
        } else if (event.key === "Enter" && !event.nativeEvent.isComposing) {
            handleReturnSettle();
        }
    };

    const handleStartDrag = (minute: number) => {
        resetCopy();
        setStartProblem(undefined);
        setStartText(clock(minute));
        edit({ startClockMin: minute, startDay: today });
    };

    const handleReturnDrag = (minute: number) => {
        resetCopy();
        setReturnProblem(undefined);
        const normalized = minute % DAY_MINUTES;
        setReturnText(clock(normalized));
        edit({
            returnClockMin: normalized,
            // The drawing shows today: a drag on it means today.
            ...(draft.startDay && draft.startDay < today
                ? { returnDay: today }
                : {}),
        });
    };

    const setNow = () => {
        resetCopy();
        const current = new Date();
        const currentDay = plantDay(ISTANBUL, 0, current);
        const nowClock = formatClock(current, ISTANBUL);
        const parsed = parseClock(nowClock);
        if (parsed === null) return;
        setStartProblem(undefined);
        setStartText(nowClock);
        setDraft((prev) =>
            revised(
                prev,
                { startClockMin: parsed, startDay: currentDay },
                currentDay,
                parsed,
            ),
        );
    };

    const setSeller = (seller: Seller) => {
        edit({ seller });
    };

    const copyMessage = async (seq: number, text: string) => {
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
    };

    const returnFieldProblem =
        returnProblem ??
        (evaluation.endMin < evaluation.startMin
            ? "Dönüş, başlangıçtan önce. Saatlerden birini düzeltin."
            : undefined);
    const stale = Boolean(mwProblem || startProblem || returnFieldProblem);

    const handleMessageAction = async () => {
        if (
            stale ||
            parseClock(startText) === null ||
            parseClock(returnText) === null
        ) {
            return;
        }
        const seq = ++copySeqRef.current;
        const text = evaluation.messageText;
        if (canShare && typeof navigator.share === "function") {
            try {
                await navigator.share({
                    title:
                        evaluation.seller === "aggregator"
                            ? "Arıza bildirimi"
                            : "Arıza bilgisi",
                    text,
                });
                return;
            } catch (error) {
                if (error instanceof Error && error.name === "AbortError") {
                    return;
                }
                if (seq !== copySeqRef.current) {
                    return;
                }
            }
        }
        await copyMessage(seq, text);
    };

    return (
        <form
            id="ariza-etkisi"
            className={shared.stage}
            aria-label="Arıza bildirimi ve piyasa saatleri"
            data-stage=""
            onSubmit={(event) => event.preventDefault()}
        >
            <div className={shared.ask}>
                <p className={styles.caseLabel}>
                    <strong>
                        {evaluation.isExample ? "Örnek" : "Sizin hesabınız"}
                    </strong>
                    {!evaluation.isExample && (
                        <> · {clock(evaluation.askedAt)} itibarıyla</>
                    )}
                </p>

                <div className={`${shared.sentence} ${styles.inputs}`}>
                    <div className={styles.topRow}>
                        <span className={styles.fieldGroup}>
                            <label htmlFor={mwId}>Kayıp güç</label>{" "}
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
                            <select
                                name="startDay"
                                aria-label="Başlangıç günü"
                                className={`${kit.inlineSelect} ${styles.daySelect}`}
                                disabled={!enabled}
                                value={selectValue}
                                onChange={(event) =>
                                    handleStartDayChange(event.target.value)
                                }
                            >
                                <option value={today}>bugün</option>
                                <option value={yesterday}>dün</option>
                                {extraStartDay && (
                                    <option value={extraStartDay}>
                                        {formatDay("tr", extraStartDay)}
                                    </option>
                                )}
                            </select>{" "}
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
                                aria-invalid={Boolean(returnFieldProblem)}
                                aria-describedby={
                                    returnFieldProblem
                                        ? returnErrorId
                                        : undefined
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
                            {evaluation.returnLabel && (
                                <span className={styles.nextDay}>
                                    {evaluation.returnLabel}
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
                    {returnFieldProblem && (
                        <small id={returnErrorId} className={kit.inlineProblem}>
                            {returnFieldProblem}
                        </small>
                    )}
                </div>

                <OutageAnswer
                    evaluation={evaluation}
                    stale={stale}
                    enabled={enabled}
                    canShare={canShare}
                    copyState={copyState}
                    onAction={() => void handleMessageAction()}
                />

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
