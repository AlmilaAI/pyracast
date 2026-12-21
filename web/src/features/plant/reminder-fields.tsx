"use client";
import { useTranslations } from "next-intl";
import { sendsPreviousDay } from "./email-update";
import { parseSendTime, type Row } from "./reminder-draft";
import styles from "./reminder-recipients.module.css";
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
    return (
        <fieldset className={styles.fieldset}>
            <legend>{t("deliveryTimes")}</legend>
            {rows.map((row, index) => {
                const id = `${prefix}-${row.id}`;
                const time = parseSendTime(row.text);
                const yesterday =
                    time && morning && sendsPreviousDay(time, morning);
                const note = yesterday
                    ? t("sendsForecastMadeYesterday")
                    : undefined;
                const noteId = `${id}-note`;
                return (
                    <div className={styles.sendTime} key={row.id}>
                        <div className={styles.row}>
                            <label className="field" htmlFor={id}>
                                {t("deliveryTime", { index: index + 1 })}
                                <input
                                    id={id}
                                    type="time"
                                    step={60}
                                    name="times"
                                    value={row.text}
                                    aria-describedby={note ? noteId : undefined}
                                    onChange={(event) => {
                                        setText(
                                            row.id,
                                            event.currentTarget.value,
                                        );
                                    }}
                                />
                            </label>
                            {rows.length > 1 && (
                                <RemoveReminderRow
                                    label={t("removeDeliveryTime", {
                                        index: index + 1,
                                    })}
                                    onRemove={() => remove(row, index)}
                                />
                            )}
                        </div>
                        {note && (
                            <p
                                className="field-hint reminder-update-line"
                                id={noteId}
                            >
                                {note}
                            </p>
                        )}
                    </div>
                );
            })}
            {rows.length < limit ? (
                <button
                    type="button"
                    className="button secondary"
                    onClick={append}
                >
                    {t("addTime")}
                </button>
            ) : (
                <p className="fine">{t("dailyLimit", { limit })}</p>
            )}
        </fieldset>
    );
}
