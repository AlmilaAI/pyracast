"use client";

import {
    useId,
    useMemo,
    useRef,
    useState,
    useSyncExternalStore,
    type ComponentProps,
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
    liveWindow,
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

function useOpenedMinute(served: number): Date {
    const [opened] = useState(() => {
        let value: number | null = null;
        return {
            subscribe: (notify: () => void) => {
                if (value === null) {
                    value = Math.floor(Date.now() / 60_000);
                    notify();
                }
                return () => {};
            },
            snapshot: () => value ?? served,
        };
    });
    const minute = useSyncExternalStore(
        opened.subscribe,
        opened.snapshot,
        () => served,
    );
    return useMemo(() => new Date(minute * 60_000), [minute]);
}

function CaseHeader({
    evaluation,
    lossKnown,
    enabled,
    onLoadExample,
}: {
    evaluation: ReturnType<typeof evaluateOutage>;
    lossKnown: boolean;
    enabled: boolean;
    onLoadExample: () => void;
}) {
    return (
        <div className={styles.caseBar}>
            <p className={styles.caseLabel}>
                <strong>
                    {evaluation.isExample ? "Örnek" : "Sizin hesabınız"}
                </strong>
                {!evaluation.isExample && (
                    <>
                        {" "}
                        · {clock(evaluation.askedAt)} itibarıyla
                        {!lossKnown && " · kayıp MW girilmedi"}
                    </>
                )}
            </p>
            <button
                type="button"
                className={`${styles.sampleButton} ${kit.controls}`}
                disabled={!enabled}
                aria-pressed={evaluation.isExample}
                onClick={onLoadExample}
            >
                Örnek
            </button>
        </div>
    );
}

const SELLERS: readonly { id: Seller; label: string }[] = [
    { id: "aggregator", label: "Toplayıcı" },
    { id: "own", label: "Kendimiz" },
    { id: "supplier", label: "Görevli tedarik şirketi (lisanssız)" },
];

function SellerToggle({
    labelId,
    seller,
    enabled,
    onSelect,
}: {
    labelId: string;
    seller: Seller;
    enabled: boolean;
    onSelect: (seller: Seller) => void;
}) {
    return (
        <div className={styles.sellerBlock}>
            <span id={labelId} className={styles.sellerLabel}>
                Satışı kim yapıyor?
            </span>
            <div
                role="group"
                aria-labelledby={labelId}
                className={styles.sellerGroup}
            >
                {SELLERS.map(({ id, label }) => (
                    <button
                        key={id}
                        type="button"
                        aria-pressed={seller === id}
                        disabled={!enabled}
                        onClick={() => onSelect(id)}
                    >
                        {label}
                    </button>
                ))}
            </div>
        </div>
    );
}

function subscribeDesktop(onChange: () => void) {
    const media = window.matchMedia(DESKTOP_MEDIA);
    media.addEventListener("change", onChange);
    return () => media.removeEventListener("change", onChange);
}

function stepMinute(minute: number, delta: number): number {
    return (((minute + delta) % DAY_MINUTES) + DAY_MINUTES) % DAY_MINUTES;
}

function completeClock(raw: string): number | null {
    return /^(?:\d{1,2}:\d{2}|\d{2}\.\d{2}|\d{4})$/.test(raw.trim())
        ? parseClock(raw)
        : null;
}

type CopyState =
    { kind: "idle" } | { kind: "copied" } | { kind: "failed"; text: string };

type StageDraft = {
    seller: Seller;
    // User's entered live MW (null while untouched); preserved across Örnek → Şimdi.
    userLostMw: number | null;
    startClockMin: number;
    // Absolute YYYY-MM-DD once captured/edited; null while showing Örnek or before client capture.
    startDay: string | null;
    startDayChosen: boolean;
    returnDay: string | null;
    returnClockMin: number;
    isExample: boolean;
    captured: boolean;
};

function liveDraftOf(
    day: string,
    clockMin: number,
    seller: Seller = DEFAULT_INPUT.seller,
    userLostMw: number | null = null,
    captured = false,
): StageDraft {
    const win = liveWindow(day, clockMin);
    return {
        seller,
        userLostMw,
        startClockMin: win.startClockMin,
        startDay: win.startDay,
        startDayChosen: false,
        returnDay: win.returnDay,
        returnClockMin: win.returnClockMin,
        isExample: false,
        captured,
    };
}

function exampleDraftOf(seller: Seller, userLostMw: number | null): StageDraft {
    return {
        seller,
        userLostMw,
        startClockMin: DEFAULT_INPUT.startMin,
        startDay: null,
        startDayChosen: false,
        returnDay: null,
        returnClockMin: DEFAULT_INPUT.returnClockMin,
        isExample: true,
        captured: true,
    };
}

function revised(
    prev: StageDraft,
    patch: Partial<StageDraft>,
    today: string,
    nowClockMin: number,
): StageDraft {
    const base = prev;
    const typedStart = patch.startClockMin;
    const startDay =
        patch.startDay ??
        (typedStart !== undefined &&
        !base.startDayChosen &&
        (base.startDay === null || base.startDay === today)
            ? inferStartDay(today, nowClockMin, typedStart)
            : (base.startDay ?? today));
    const next = {
        ...base,
        ...patch,
        startDay,
        isExample: patch.isExample ?? false,
        captured: true,
    };
    // Correcting the clock of an older start leaves the entered return where it is.
    const keepsReturn =
        next.returnClockMin === base.returnClockMin &&
        startDay === base.startDay &&
        (startDay < today || next.startClockMin === base.startClockMin);
    if (patch.returnDay || (base.returnDay && keepsReturn)) return next;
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
    const primary =
        evaluation.seller === "aggregator" ? (
            evaluation.saleLine && (
                <p className={styles.saleLine}>{evaluation.saleLine}</p>
            )
        ) : (
            <p className={styles.dbpLine}>{evaluation.dbpLine}</p>
        );
    const secondary = (
        <>
            {evaluation.seller === "own" && evaluation.saleLine && (
                <p className={styles.saleLine}>{evaluation.saleLine}</p>
            )}
            {evaluation.tomorrowLine && (
                <p className={styles.tomorrowLine}>{evaluation.tomorrowLine}</p>
            )}
            {evaluation.seller === "aggregator" && (
                <p className={styles.dbpLine}>{evaluation.dbpLine}</p>
            )}
            {evaluation.notes.map((note) => (
                <p key={note} className={styles.ownNote}>
                    {note}
                </p>
            ))}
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
            {primary}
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
            {secondary}
        </div>
    );
}

function ValidationProblems({
    mwErrorId,
    mwProblem,
    startErrorId,
    startProblem,
    returnErrorId,
    returnFieldProblem,
}: {
    mwErrorId: string;
    mwProblem?: string;
    startErrorId: string;
    startProblem?: string;
    returnErrorId: string;
    returnFieldProblem?: string;
}) {
    return (
        <>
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
        </>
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
    const opened = useOpenedMinute(served);
    const today = plantDay(ISTANBUL, 0, now);
    const yesterday = shiftDay(today, -1);
    const nowClockMin = parseClock(formatClock(now, ISTANBUL)) ?? 0;

    const openedDay = plantDay(ISTANBUL, 0, opened);
    const openedClockMin = parseClock(formatClock(opened, ISTANBUL)) ?? 0;

    const [draft, setDraft] = useState<StageDraft>(() =>
        liveDraftOf(openedDay, openedClockMin),
    );
    const [userMwText, setUserMwText] = useState<string>("");
    const [mwProblem, setMwProblem] = useState<string>();
    const [startText, setStartText] = useState<string>("");
    const [startProblem, setStartProblem] = useState<string>();
    const [returnText, setReturnText] = useState<string>("");
    const [returnProblem, setReturnProblem] = useState<string>();

    const activeDraft = draft.captured
        ? draft
        : liveDraftOf(
              openedDay,
              openedClockMin,
              draft.seller,
              draft.userLostMw,
              false,
          );
    const shownMwText = activeDraft.isExample
        ? formatInputNumber(DEFAULT_INPUT.lostMw)
        : userMwText;
    const shownStartText = draft.captured
        ? startText
        : clock(activeDraft.startClockMin);
    const shownReturnText = draft.captured
        ? returnText
        : clock(activeDraft.returnClockMin);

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

    const shownDay = today;
    const effectiveRules = useMemo(
        () => rulesForDay(dated, shownDay),
        [dated, shownDay],
    );
    const activeStartDay = activeDraft.isExample
        ? shownDay
        : (activeDraft.startDay ?? today);
    const startMin = activeDraft.isExample
        ? activeDraft.startClockMin
        : minuteOf(activeStartDay, activeDraft.startClockMin, shownDay);

    const effectiveLostMw = activeDraft.isExample
        ? DEFAULT_INPUT.lostMw
        : activeDraft.userLostMw;

    const evaluation = useMemo(
        () =>
            evaluateOutage(
                {
                    seller: activeDraft.seller,
                    lostMw: effectiveLostMw,
                    startMin,
                    returnClockMin: activeDraft.returnClockMin,
                    nowMin: activeDraft.isExample ? startMin : nowClockMin,
                    returnDay: activeDraft.returnDay ?? undefined,
                    isExample: activeDraft.isExample,
                },
                effectiveRules,
            ),
        [
            activeDraft.isExample,
            activeDraft.returnClockMin,
            activeDraft.returnDay,
            activeDraft.seller,
            effectiveLostMw,
            effectiveRules,
            nowClockMin,
            startMin,
        ],
    );

    const selectValue = activeDraft.isExample
        ? today
        : (activeDraft.startDay ?? today);
    const extraStartDay =
        !activeDraft.isExample &&
        selectValue !== today &&
        selectValue !== yesterday
            ? selectValue
            : null;

    const resetCopy = () => {
        copySeqRef.current += 1;
        setCopyState((prev) =>
            prev.kind === "idle" ? prev : { kind: "idle" },
        );
    };

    const ensureCaptured = (overrides?: { start?: string; ret?: string }) => {
        if (draft.captured) return;
        setStartText(overrides?.start ?? clock(activeDraft.startClockMin));
        setReturnText(overrides?.ret ?? clock(activeDraft.returnClockMin));
        setDraft({ ...activeDraft, captured: true });
    };

    const edit = (patch: Partial<StageDraft>, textAlreadySynced = false) => {
        resetCopy();
        if (!draft.captured && !textAlreadySynced) {
            setStartText(clock(activeDraft.startClockMin));
            setReturnText(clock(activeDraft.returnClockMin));
        }
        setDraft((prev) =>
            revised(
                prev.captured ? prev : { ...activeDraft, captured: true },
                patch,
                today,
                nowClockMin,
            ),
        );
    };

    const handleMwChange = (raw: string) => {
        resetCopy();
        setUserMwText(raw);
        if (!raw.trim()) {
            setMwProblem(undefined);
            edit({ userLostMw: null });
            return;
        }
        const parsed = readLossMw(raw);
        if ("problem" in parsed) {
            if (activeDraft.isExample) edit({});
            setMwProblem(MW_PROBLEMS[parsed.problem]);
            return;
        }
        setMwProblem(undefined);
        edit({ userLostMw: parsed.value });
    };

    const handleMwSettle = () => {
        if (activeDraft.isExample || !userMwText.trim()) {
            setMwProblem(undefined);
            return;
        }
        const parsed = readLossMw(userMwText);
        if ("problem" in parsed) {
            setMwProblem(MW_PROBLEMS[parsed.problem]);
        } else {
            setMwProblem(undefined);
            setUserMwText(formatInputNumber(parsed.value));
        }
    };

    const handleStartDayChange = (day: string) => {
        edit({ startDay: day, startDayChosen: true });
    };

    const blocked = evaluation.endMin <= evaluation.startMin;
    const handleClock = (
        field: "startClockMin" | "returnClockMin",
        raw: string,
        action: "input" | "blur" | "enter",
    ) => {
        const start = field === "startClockMin";
        const setValue = start ? setStartText : setReturnText;
        const setProblem = start ? setStartProblem : setReturnProblem;
        const typing = action === "input";
        const complete = completeClock(raw);
        const minute = typing ? complete : parseClock(raw);
        const nextVal = typing || minute === null ? raw : clock(minute);
        ensureCaptured(start ? { start: nextVal } : { ret: nextVal });
        setProblem(minute === null && !typing ? TIME_PROBLEM : undefined);
        setValue(nextVal);
        if (minute === null) {
            resetCopy();
            return;
        }
        const repair = !start && blocked;
        if (!typing && complete !== null && !(repair && action === "enter"))
            return;
        if (repair) {
            edit(
                {
                    returnClockMin: minute,
                    returnDay:
                        minute > activeDraft.startClockMin
                            ? activeStartDay
                            : shiftDay(activeStartDay, 1),
                },
                true,
            );
        } else {
            edit({ [field]: minute }, true);
        }
    };

    const fieldOf = (input: HTMLInputElement) =>
        input.id === startId ? "startClockMin" : "returnClockMin";
    const clockProps = {
        className: `${kit.inlineField} ${styles.timeInput}`,
        type: "text",
        inputMode: "numeric",
        autoComplete: "off",
        spellCheck: false,
        readOnly: !enabled,
        onFocus: ({ currentTarget }) => currentTarget.select(),
        // Replacing a blocked return with identical text still fires input.
        onInput: ({ currentTarget: input }) =>
            handleClock(fieldOf(input), input.value, "input"),
        onBlur: ({ currentTarget: input }) =>
            handleClock(fieldOf(input), input.value, "blur"),
        onKeyDown: (event) => {
            if (!enabled) return;
            const field = fieldOf(event.currentTarget);
            const raw = event.currentTarget.value;
            if (event.key === "ArrowUp" || event.key === "ArrowDown") {
                event.preventDefault();
                const next = stepMinute(
                    parseClock(raw) ?? activeDraft[field],
                    event.key === "ArrowUp" ? DRAG_STEP_MIN : -DRAG_STEP_MIN,
                );
                handleClock(field, clock(next), "input");
            } else if (
                event.key === "Enter" &&
                !event.nativeEvent.isComposing
            ) {
                handleClock(field, raw, "enter");
            }
        },
    } satisfies ComponentProps<"input">;

    const handleStartDrag = (minute: number) => {
        resetCopy();
        setStartProblem(undefined);
        const text = clock(minute);
        ensureCaptured({ start: text });
        setStartText(text);
        edit({ startClockMin: minute, startDay: today }, true);
    };

    const handleReturnDrag = (minute: number) => {
        resetCopy();
        setReturnProblem(undefined);
        const normalized = minute % DAY_MINUTES;
        const text = clock(normalized);
        ensureCaptured({ ret: text });
        setReturnText(text);
        edit(
            {
                returnClockMin: normalized,
                // The drawing shows today: a drag on it means today.
                ...(activeDraft.startDay && activeDraft.startDay < today
                    ? { returnDay: today }
                    : {}),
            },
            true,
        );
    };

    const setNow = () => {
        resetCopy();
        const current = new Date();
        const currentDay = plantDay(ISTANBUL, 0, current);
        const nowClock = formatClock(current, ISTANBUL);
        const parsed = parseClock(nowClock);
        if (parsed === null) return;
        const win = liveWindow(currentDay, parsed);
        setStartProblem(undefined);
        setReturnProblem(undefined);
        setMwProblem(undefined);
        setStartText(clock(win.startClockMin));
        setReturnText(clock(win.returnClockMin));
        setUserMwText(
            activeDraft.userLostMw === null
                ? ""
                : formatInputNumber(activeDraft.userLostMw),
        );
        setDraft((prev) =>
            liveDraftOf(currentDay, parsed, prev.seller, prev.userLostMw, true),
        );
    };

    const loadExample = () => {
        resetCopy();
        setMwProblem(undefined);
        setStartProblem(undefined);
        setReturnProblem(undefined);
        setStartText(clock(DEFAULT_INPUT.startMin));
        setReturnText(clock(DEFAULT_INPUT.returnClockMin));
        setDraft((prev) => exampleDraftOf(prev.seller, prev.userLostMw));
    };

    const setSeller = (seller: Seller) => {
        resetCopy();
        if (!draft.captured) {
            setStartText(clock(activeDraft.startClockMin));
            setReturnText(clock(activeDraft.returnClockMin));
        }
        setDraft((prev) => {
            if (prev.isExample) return { ...prev, seller };
            const base = prev.captured
                ? prev
                : { ...activeDraft, captured: true };
            return { ...base, seller };
        });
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
        (blocked
            ? "Dönüş, başlangıçtan önce. Saatlerden birini düzeltin."
            : undefined);
    const stale =
        Boolean(mwProblem || returnFieldProblem) ||
        completeClock(shownStartText) === null ||
        completeClock(shownReturnText) === null;

    const handleMessageAction = async () => {
        if (stale) return;
        const seq = ++copySeqRef.current;
        const text = evaluation.messageText;
        if (canShare && typeof navigator.share === "function") {
            try {
                await navigator.share({
                    title: evaluation.shareTitle,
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
                <CaseHeader
                    evaluation={evaluation}
                    lossKnown={effectiveLostMw !== null}
                    enabled={enabled}
                    onLoadExample={loadExample}
                />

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
                                placeholder={formatInputNumber(
                                    DEFAULT_INPUT.lostMw,
                                )}
                                aria-invalid={Boolean(mwProblem)}
                                aria-describedby={
                                    mwProblem ? mwErrorId : undefined
                                }
                                readOnly={!enabled}
                                value={shownMwText}
                                onFocus={(event) => event.target.select()}
                                onChange={(event) =>
                                    handleMwChange(event.target.value)
                                }
                                onBlur={handleMwSettle}
                            />{" "}
                            <span>MW</span>
                        </span>

                        <SellerToggle
                            labelId={sellerLabelId}
                            seller={evaluation.seller}
                            enabled={enabled}
                            onSelect={setSeller}
                        />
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
                                {...clockProps}
                                value={shownStartText}
                                aria-invalid={Boolean(startProblem)}
                                aria-describedby={
                                    startProblem ? startErrorId : undefined
                                }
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
                                {...clockProps}
                                value={shownReturnText}
                                aria-invalid={Boolean(returnFieldProblem)}
                                aria-describedby={
                                    returnFieldProblem
                                        ? returnErrorId
                                        : undefined
                                }
                            />
                            {evaluation.returnLabel && (
                                <span className={styles.nextDay}>
                                    {evaluation.returnLabel}
                                </span>
                            )}
                        </span>
                    </div>

                    <ValidationProblems
                        mwErrorId={mwErrorId}
                        mwProblem={mwProblem}
                        startErrorId={startErrorId}
                        startProblem={startProblem}
                        returnErrorId={returnErrorId}
                        returnFieldProblem={returnFieldProblem}
                    />
                </div>

                <OutageAnswer
                    evaluation={evaluation}
                    stale={stale}
                    enabled={enabled}
                    canShare={canShare}
                    copyState={copyState}
                    onAction={() => void handleMessageAction()}
                />

                {evaluation.assumptionLine && (
                    <p className={styles.assumptions}>
                        {evaluation.assumptionLine}
                    </p>
                )}

                {evaluation.seller !== "supplier" && (
                    <a className={styles.nextStep} href={imbalancePath}>
                        Düzeltilmeyen saat kaça mal olur? →
                    </a>
                )}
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
