import type { components } from "@/lib/schema";
import type { Language } from "@/i18n/language";

type Schemas = components["schemas"];
export type Answer = Schemas["ReminderOutput"];
export type Addresses = Schemas["ReminderAddressesOutput"];
export type Role = Schemas["RecipientRoleEnum"];
export type Choice = Role | null;
export type Body = Schemas["ReminderInput"];
export type Previewed = Schemas["ReminderPreviewOutput"];

export type Row = { id: number; text: string };
export const rowsOf = (values: string[]): Row[] =>
    (values.length ? values : [""]).map((text, id) => ({ id, text }));

export function parseSendTime(text: string): string | null {
    const time = text.trim();
    if (time === "") return "";
    if (!/^(?:[01]?[0-9]|2[0-3]):[0-5][0-9]$/.test(time)) return null;
    return time.padStart(5, "0");
}

// What a draft was opened at: a save is refused once the schedule or the members changed.
export type Base = Pick<Answer, "revision" | "member_set">;

export type Target = {
    kind: "typed" | "member";
    address: string;
    memberships: number[];
};
type Decision = Target & { role: Choice };

export type Draft = {
    enabled?: boolean;
    times?: Row[];
    language?: Language;
    hide?: boolean;
    include?: boolean;
    rows?: Row[];
    decisions: ReadonlyMap<string, Decision>;
    base?: Base;
};
export const EMPTY: Draft = { decisions: new Map() };

export const edited = ({ decisions, ...fields }: Draft) =>
    decisions.size > 0 ||
    Object.entries(fields).some(
        ([name, value]) => name !== "base" && value !== undefined,
    );

export type Outcome =
    "none" | "saved" | "changed" | "refused" | "lost" | "unknown";
export type Ending = {
    outcome: Exclude<Outcome, "none">;
    path: "saved" | "conflict" | "refusal" | "unknown";
};
export type Panel = {
    draft: Draft;
    outcome: Outcome;
    dropped: { address: string; role: Choice }[];
};
export type Desk = {
    panel: Panel;
    change: (change: (now: Panel) => Panel) => void;
    finish: (ending: Ending, sent: Draft) => void;
};
