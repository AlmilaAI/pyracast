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
          sunny: readonly number[];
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
    if (!dated.length) {
        return {
            available: false,
            answer: "Bu günün piyasa saatleri bilinmiyor.",
            clockLabel: null,
        };
    }
    const view = kgupViewOf(dated, now, kgupStart);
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
        sunny: view.sunny,
        hours: view.hours,
    };
}
