"use client";
import { useTranslations } from "next-intl";
import { ChoiceCards } from "@/features/portfolio/choice-cards";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { Select } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import type { Form } from "./reminder-body";
import { updatesFollow, type Answer, type Draft } from "./reminder-draft";

type SendTime = Answer["send_time"];

const MARKET_ZONE = "Europe/Istanbul";
const OFFERS_NEAR: SendTime = "12:00";
const SEND_TIMES = [
    "09:00",
    "09:30",
    "10:00",
    "10:30",
    "11:00",
    "11:30",
    "12:00",
    "12:30",
    "13:00",
    "13:30",
    "14:00",
    "14:30",
    "15:00",
    "15:30",
    "16:00",
    "16:30",
    "17:00",
    "17:30",
    "18:00",
    "18:30",
    "19:00",
    "19:30",
    "20:00",
] as const satisfies readonly SendTime[];

export function ReminderTiming({
    answer,
    form,
    timezone,
    update,
}: {
    answer: Answer;
    form: Form;
    timezone: string;
    update: (change: (draft: Draft) => Draft) => void;
}) {
    const t = useTranslations("Reminders");
    const format = useFormat();
    const sells = usePlantUnits().regime !== "unlicensed";
    const next = answer.next_send_at;
    const today =
        !!next && plantDay(timezone, 0, new Date(next)) === plantDay(timezone);
    const over = form.sendTime <= format.clock(new Date(), timezone);
    const ahead = !!next && new Date(next) > new Date();
    const noMore = (updates: Answer["updates"]) =>
        updatesFollow(updates, form.sendTime) ? undefined : t("noUpdatesAfter");
    const nextEmail = () => {
        if (!next || !form.enabled || answer.first_email) return undefined;
        if (form.sendTime !== answer.send_time)
            return today && ahead && over ? t("leavesOnSave") : undefined;
        return t(today ? "nextToday" : "nextTomorrow", {
            time: format.clock(next, timezone),
        });
    };
    return (
        <>
            <Select
                label={t("sendTimeLabel")}
                name="send_time"
                hint={nextEmail()}
                value={form.sendTime}
                onChange={(event) => {
                    const sendTime = SEND_TIMES.find(
                        (time) => time === event.target.value,
                    );
                    if (sendTime) update((now) => ({ ...now, sendTime }));
                }}
                required
            >
                {SEND_TIMES.map((time) => (
                    <option key={time}>{time}</option>
                ))}
            </Select>
            {answer.files_plan && form.sendTime >= OFFERS_NEAR && (
                <p className="fine">
                    {t(sells ? "marketDeadlines" : "planDeadline")}
                </p>
            )}
            {timezone === MARKET_ZONE && (
                <ChoiceCards
                    name="updates"
                    legend={t("ifForecastChanges")}
                    options={[
                        { value: "none", label: t("updates.none") },
                        {
                            value: "plan",
                            label: t(
                                answer.files_plan
                                    ? "updates.plan"
                                    : "updates.untilPlanTime",
                            ),
                            description: noMore("plan"),
                        },
                        ...(answer.files_plan || answer.updates === "day"
                            ? [
                                  {
                                      value: "day" as const,
                                      label: t("updates.day"),
                                      description:
                                          noMore("day") ?? t("dayChanges"),
                                  },
                              ]
                            : []),
                    ]}
                    value={form.updates}
                    onChange={(updates) =>
                        update((now) => ({ ...now, updates }))
                    }
                />
            )}
        </>
    );
}
