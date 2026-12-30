import { clock, hourSpan } from "./instruments/gates";
import {
    answerText,
    start as kgupStart,
    viewOf as kgupViewOf,
    type DatedGates,
} from "./instruments/kgup/model";

export type KgupHubAnswer =
    | {
          available: true;
          answer: string;
          clockLabel: string;
          tomorrow: boolean;
          hour: number;
          at: number;
          hours: readonly { id: number; sale: boolean; plan: boolean }[];
      }
    | {
          available: false;
          answer: string;
          clockLabel: null;
      };

export function computeKgupHubAnswer(
    dated: DatedGates,
    now: Date,
): KgupHubAnswer {
    const view = dated.length ? kgupViewOf(dated, now, kgupStart) : null;
    // An open page or a rule that ends must not borrow another day's gates.
    if (!view || !dated.some(({ day }) => day === view.day))
        return {
            available: false,
            answer: "Bu günün piyasa saatleri bilinmiyor.",
            clockLabel: null,
        };
    const body = answerText(view).replace(/\.$/, "");
    const span = hourSpan(view.hour);
    const prefix = view.tomorrow ? `Yarın ${span}` : span;
    return {
        available: true,
        answer: `${prefix}: ${body}`,
        clockLabel: `Şimdi ${clock(view.at)}`,
        tomorrow: view.tomorrow,
        hour: view.hour,
        at: view.at,
        hours: view.hours,
    };
}
