"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { flushSync } from "react-dom";
import { sendsPreviousDay } from "./email-update";
import { parseSendTime, type Row } from "./reminder-draft";
import { RemoveReminderRow, useReminderRows } from "./reminder-rows";

export function DeliveryTimes({
    rows,
    limit,
    morning,
    change,
}: {
    rows: Row[];
    limit: number;
    morning: string | null;
    change: (apply: (rows: Row[]) => Row[]) => void;
}) {
    const t = useTranslations("Reminders");
    const { prefix, setText, remove, append } = useReminderRows(rows, change);
    const [invalidRows, setInvalidRows] = useState<number[]>([]);
    const correction = t("invalidSendTime");
    const exampleId = `${prefix}-example`;
    const clearInvalidRow = (id: number) =>
        setInvalidRows((now) =>
            now.includes(id) ? now.filter((failed) => failed !== id) : now,
        );
    return (
        <fieldset
            className="reminder-recipients"
            onInvalid={(event) => {
                event.preventDefault();
                const first =
                    event.currentTarget.querySelector<HTMLInputElement>(
                        "input:invalid",
                    );
                if (event.target !== first) return;
                const failed = rows
                    .filter((row) => parseSendTime(row.text) === null)
                    .map((row) => row.id);
                flushSync(() => setInvalidRows(failed));
                first.focus();
            }}
        >
            <legend>{t("deliveryTimes")}</legend>
            <p className="field-hint" id={exampleId}>
                {t("sendTimeExample")}
            </p>
            {rows.map((row, index) => {
                const id = `${prefix}-${row.id}`;
                const time = parseSendTime(row.text);
                const invalid = time === null;
                const error = invalid && invalidRows.includes(row.id);
                const yesterday =
                    time && morning && sendsPreviousDay(time, morning);
                const note = error
                    ? correction
                    : yesterday
                      ? t("sendsForecastMadeYesterday")
                      : undefined;
                const noteId = `${id}-note`;
                return (
                    <div className="reminder-send-time" key={row.id}>
                        <div className="recipient-row">
                            <label className="field" htmlFor={id}>
                                {t("deliveryTime", { index: index + 1 })}
                                <input
                                    id={id}
                                    type="text"
                                    autoComplete="off"
                                    name="times"
                                    value={row.text}
                                    aria-invalid={error || undefined}
                                    aria-describedby={
                                        note
                                            ? `${exampleId} ${noteId}`
                                            : exampleId
                                    }
                                    ref={(input) => {
                                        input?.setCustomValidity(
                                            invalid ? correction : "",
                                        );
                                    }}
                                    onChange={(event) => {
                                        const text = event.currentTarget.value;
                                        if (
                                            error &&
                                            parseSendTime(text) !== null
                                        )
                                            clearInvalidRow(row.id);
                                        setText(row.id, text);
                                    }}
                                    onBlur={(event) => {
                                        const text = event.currentTarget.value;
                                        const committed = parseSendTime(text);
                                        if (committed && committed !== text)
                                            setText(row.id, committed);
                                    }}
                                />
                            </label>
                            {rows.length > 1 && (
                                <RemoveReminderRow
                                    label={t("removeDeliveryTime", {
                                        index: index + 1,
                                    })}
                                    onRemove={() => {
                                        clearInvalidRow(row.id);
                                        remove(row, index);
                                    }}
                                />
                            )}
                        </div>
                        {note && (
                            <p
                                className={`${error ? "field-error" : "field-hint"} reminder-update-line`}
                                id={noteId}
                            >
                                {note}
                            </p>
                        )}
                    </div>
                );
            })}
            {rows.length < limit && (
                <button
                    type="button"
                    className="button secondary"
                    onClick={append}
                >
                    {t("addTime")}
                </button>
            )}
            <span className="fine"> {t("dailyLimit", { limit })}</span>
        </fieldset>
    );
}
