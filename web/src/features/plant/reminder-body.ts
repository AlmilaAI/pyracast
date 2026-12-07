import {
    edited,
    parseSendTime,
    rowsOf,
    type Addresses,
    type Answer,
    type Body,
    type Draft,
    type Row,
    type Target,
} from "./reminder-draft";

export const identity = (address: string) =>
    address.replace(/[A-Z]/g, (letter) => letter.toLowerCase());
export const typedIdentity = (text: string) => identity(text.trim());

const keyOf = ({ kind, address, memberships }: Target) =>
    JSON.stringify([kind, identity(address), memberships]);

const entered = (rows: Row[]) =>
    rows.map((row) => row.text.trim()).filter(Boolean);

function prepareSendTimes(rows: Row[]) {
    const times: string[] = [];
    const committed: Row[] = [];
    for (const row of rows) {
        const time = parseSendTime(row.text);
        if (time === null) return null;
        if (time) times.push(time);
        committed.push(
            time && time !== row.text ? { ...row, text: time } : row,
        );
    }
    return {
        times,
        changedRows: committed.some((row, index) => row !== rows[index])
            ? committed
            : null,
    };
}

export function formOf(answer: Answer, draft: Draft) {
    return {
        enabled: draft.enabled ?? answer.enabled,
        times: draft.times ?? rowsOf(answer.times),
        language: draft.language ?? answer.language,
        hide: draft.hide ?? answer.hide_recipients,
        include: draft.include ?? answer.include_workspace_members,
        rows: draft.rows ?? rowsOf(answer.addresses?.recipients ?? []),
    };
}
export type Form = ReturnType<typeof formOf>;

export type Control = { target: Target; key: string; sent: boolean };

export function controlsOf(addresses: Addresses, form: Form) {
    const typed = new Map(
        addresses.added
            .filter((item) => item.eligible)
            .map((item) => [identity(item.address), item]),
    );
    const listed = new Set(form.rows.map((row) => typedIdentity(row.text)));
    const controls = new Map<string, Control>();
    const offer = (
        kind: Target["kind"],
        { address, memberships }: Omit<Target, "kind">,
        sent: boolean,
    ) => {
        const target: Target = {
            kind,
            address,
            memberships: [...memberships].sort((a, b) => a - b),
        };
        controls.set(identity(address), { target, key: keyOf(target), sent });
    };
    for (const member of addresses.members)
        if (!typed.has(identity(member.address))) offer("member", member, true);
    for (const [key, item] of typed) offer("typed", item, listed.has(key));
    return controls;
}

export function prepareReminderSubmission(
    answer: Answer,
    addresses: Addresses,
    draft: Draft,
) {
    const form = formOf(answer, draft);
    const schedule = prepareSendTimes(form.times);
    if (schedule === null) return null;
    const base = (edited(draft) ? draft.base : undefined) ?? answer;
    const controls = controlsOf(addresses, form);
    const address_roles: NonNullable<Body["address_roles"]> = [];
    const member_roles: NonNullable<Body["member_roles"]> = [];
    for (const [key, { address, role }] of draft.decisions) {
        const control = controls.get(identity(address));
        if (control?.key !== key || !control.sent) continue;
        const { kind, ...target } = control.target;
        if (kind === "typed") address_roles.push({ ...target, role });
        if (target.memberships.length) member_roles.push({ ...target, role });
    }
    const body = {
        enabled: form.enabled,
        times: schedule.times,
        language: form.language,
        include_workspace_members: form.include,
        recipients: entered(form.rows),
        hide_recipients: form.hide,
        expected_revision: base.revision,
        expected_member_set: base.member_set ?? "",
        ...(address_roles.length > 0 && { address_roles }),
        ...(member_roles.length > 0 && { member_roles }),
    } satisfies Body;
    return {
        body,
        draft: schedule.changedRows
            ? { ...draft, times: schedule.changedRows }
            : draft,
    };
}
