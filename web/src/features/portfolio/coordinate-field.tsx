"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    useCallback,
    useMemo,
    useRef,
    useState,
    type ClipboardEvent,
    type RefObject,
} from "react";
import { decimalMark, formatStoredCoordinate } from "@/lib/format/number";
import { Field } from "@/ui/form";
import { useAnnounce } from "@/ui/live-region";
import {
    coordinateMapUrl,
    coordinatePair,
    coordinatePattern,
    pastedCoordinate,
    type CoordinateAxis,
} from "./site-location";
import styles from "./coordinate-field.module.css";

const coordinateDraft = /^-?\d*(?:[.,]\d{0,6})?$/u;

function insertAtSelection(field: HTMLInputElement, text: string) {
    const start = field.selectionStart ?? 0;
    const end = field.selectionEnd ?? field.value.length;
    return field.value.slice(0, start) + text + field.value.slice(end);
}

function attachCoordinateEditing(
    field: HTMLInputElement,
    decimal: string,
    composing: RefObject<boolean>,
) {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    const readSelection = () =>
        [
            field.selectionStart!,
            field.selectionEnd!,
            field.selectionDirection!,
        ] as const;
    let draft = field.value;
    let selection = readSelection();
    function rememberSelection() {
        selection = readSelection();
    }
    function acceptDraft() {
        draft = field.value;
        rememberSelection();
    }
    function finishEdit() {
        if (coordinateDraft.test(field.value)) {
            acceptDraft();
        } else {
            field.value = draft;
            field.setSelectionRange(...selection);
        }
    }

    function rememberUnchangedSelection() {
        if (!composing.current && field.value === draft) rememberSelection();
    }

    field.addEventListener(
        "selectionchange",
        rememberUnchangedSelection,
        options,
    );
    field.addEventListener("drop", rememberUnchangedSelection, options);
    field.addEventListener(
        "beforeinput",
        (event) => {
            if (event.isComposing || composing.current) return;
            if (event.inputType !== "insertFromDrop") rememberSelection();
            if (
                event.inputType === "insertText" &&
                !coordinateDraft.test(
                    insertAtSelection(field, event.data ?? ""),
                )
            )
                event.preventDefault();
        },
        options,
    );
    field.addEventListener(
        "input",
        (event) => {
            if (!composing.current && !(event as InputEvent).isComposing)
                finishEdit();
        },
        options,
    );
    field.addEventListener(
        "compositionstart",
        () => {
            rememberSelection();
            composing.current = true;
        },
        options,
    );
    field.addEventListener(
        "compositionend",
        () => {
            composing.current = false;
            const before = field.value;
            finishEdit();
            if (field.value !== before) {
                field.dispatchEvent(new Event("input", { bubbles: true }));
            }
        },
        options,
    );
    field.addEventListener(
        "blur",
        () => {
            if (composing.current || !field.validity.valid) return;
            const settled = field.value.trim().replace(/[.,]/u, decimal);
            if (settled !== field.value) field.value = settled;
            acceptDraft();
        },
        options,
    );
    return () => controller.abort();
}

function enter(field: HTMLInputElement, text: string) {
    if (field.value !== text) {
        // setRangeText lets React see the input event as an edit even though its value setter tracks assignments.
        field.setRangeText(text, 0, field.value.length, "end");
    }
    field.dispatchEvent(new Event("input", { bubbles: true }));
}

export function CoordinateField({
    axis,
    label,
    defaultValue,
}: {
    axis: CoordinateAxis;
    label: string;
    defaultValue?: number;
}) {
    const t = useTranslations("CoordinateField");
    const locale = useLocale();
    const announce = useAnnounce();
    const [pasteRefusal, setPasteRefusal] = useState<
        "valid" | "invalid" | "dismissed" | null
    >(null);
    const composing = useRef(false);
    const error = t(axis);
    const decimal = useMemo(() => decimalMark(locale), [locale]);
    const initialText = useMemo(
        () => formatStoredCoordinate(locale, defaultValue),
        [locale, defaultValue],
    );
    const attach = useCallback(
        (field: HTMLInputElement | null) =>
            field
                ? attachCoordinateEditing(field, decimal, composing)
                : undefined,
        [decimal],
    );
    const localize = (text: string) => text.replace(/[.,]/u, decimal);

    function paste(event: ClipboardEvent<HTMLInputElement>) {
        if (composing.current) return;
        event.preventDefault();
        const field = event.currentTarget;
        const text = event.clipboardData.getData("text/plain").trim();
        const pair = coordinatePair(text);
        const isLatitude = axis === "latitude";
        if (pair) {
            const peer = field.form!.querySelector<HTMLInputElement>(
                isLatitude
                    ? 'input[name="longitude"]'
                    : 'input[name="latitude"]',
            )!;
            enter(field, localize(pair[isLatitude ? 0 : 1]));
            enter(peer, localize(pair[isLatitude ? 1 : 0]));
            return;
        }
        const single = pastedCoordinate(axis, text);
        if (single !== null) {
            enter(field, localize(single));
            return;
        }
        setPasteRefusal(field.validity.valid ? "valid" : "invalid");
        announce(error);
    }

    // Türkiye plants use positive coordinates. Type negatives or paste if the keypad lacks minus.
    return (
        <Field
            ref={attach}
            label={label}
            name={axis}
            pattern={coordinatePattern(axis)}
            title={error}
            defaultValue={initialText}
            hint={axis === "latitude" ? t("pasteHint") : undefined}
            feedback={
                pasteRefusal
                    ? { message: error, status: pasteRefusal }
                    : undefined
            }
            onInput={() => setPasteRefusal(null)}
            onBlur={() => setPasteRefusal((current) => current && "dismissed")}
            onPaste={paste}
            inputMode="decimal"
            autoCapitalize="none"
            spellCheck={false}
            required
        />
    );
}

export function MapLink({ href }: { href: string }) {
    const t = useTranslations("PlantOnboarding");
    return (
        <a
            href={href}
            target="_blank"
            rel="noopener noreferrer"
            className={styles.mapLink}
        >
            {t("seeOnMap")}
        </a>
    );
}

export function CoordinateMapLink({
    latitude,
    longitude,
}: {
    latitude: string;
    longitude: string;
}) {
    const href = coordinateMapUrl(latitude, longitude);
    if (!href) return null;
    return (
        <p className={styles.mapLinkRow}>
            <MapLink href={href} />
        </p>
    );
}
