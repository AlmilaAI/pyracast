import { outstandingAfter } from "@/lib/idempotency";
import { contentOf, hasPendingChange } from "./change";
import { returnOpen } from "@/lib/outage-days";
import type { components } from "@/lib/schema";

export type Outage = components["schemas"]["IncidentOutput"];
type OutageInput = components["schemas"]["IncidentInput"];
type StatedStations = components["schemas"]["StatedStationsInput"];
export type OutageRow = components["schemas"]["IncidentListOutput"];
export type NamedOutage = Pick<Outage, "title" | "kind">;

// `stations_asked` are those whose passed end was asked about: the answer leaves the rest of the record as it is.
export type OutageChange =
    | {
          action: "create";
          values: OutageInput;
          further?: Period[];
          stations?: StatedStations;
      }
    | {
          action: "update";
          outage: Outage;
          values: OutageInput;
          stations?: StatedStations;
          stations_asked?: number[];
      }
    | {
          action: "resolve";
          outage: Outage;
          ends_at: string;
          // Left out when everything the record names is back.
          stations_back?: number[];
          // The new total of a record of panels, left out when all are back.
          available_dc_mw?: number;
          stations_asked?: number[];
      }
    | { action: "cancel"; outage: Outage; reason: string };

export type Stale = { before: Outage; current: Outage };

type Offer = {
    can_propose: boolean;
    proposal_unavailable_reason: string | null;
    results: readonly OutageRow[];
};

// What the screen reads besides its own state: the list, whether the viewer writes directly, whether a configuration exists.
export type Live = {
    offer: Offer | undefined;
    direct: boolean;
    configured: boolean;
};

// Why an open workflow cannot send: a member's outage holds their own pending request or they reached the limit, or
// anyone's outage was cancelled, resolved (for a resolution) or left the list. A workflow stays held until closed.
export type Hold = "held" | "pending_request_limit" | Ending;

export type Ending = "cancelled" | "resolved" | "removed";

// `payload` names the request apart from the revision it is sent against; `change` is what it sends.
type Attempt = { payload: string; key: string; change: OutageChange };

type Phase =
    | { status: "idle" }
    | { status: "sending"; sent: Attempt }
    | { status: "saved" }
    | { status: "held"; hold: Hold };

export type Period = components["schemas"]["PeriodInput"];

// A detected full stop that a member reports as an outage.
export type FoundStop = Pick<
    components["schemas"]["OutageCandidate"],
    "id" | "starts_at" | "ends_at"
>;

export type InverterReport = { start: string; notes: string };

export type OutageTarget =
    | {
          kind: "create";
          foundStop?: FoundStop;
          inverters?: InverterReport;
      }
    | { kind: "update" | "resolve" | "cancel"; outage: Outage };

// `outage` is the version the workflow sends against; `form` counts restarts of its form after a discarded stale change.
export type Workflow = OutageTarget & {
    phase: Phase;
    stale: Stale | null;
    form: number;
};

type Status = components["schemas"]["ChangeRequestStatusEnum"];

export type OutageScreen = {
    workflow: Workflow | null;
    receipt: Status | null;
    attempt: Attempt | null;
};

export const INITIAL_OUTAGES: OutageScreen = {
    workflow: null,
    receipt: null,
    attempt: null,
};

export type OutageEvent =
    | { type: "open"; target: OutageTarget; live: Live }
    | { type: "clearReceipt" }
    | { type: "close" }
    | { type: "discard" }
    | { type: "send"; payload: string; key: string; change: OutageChange }
    | { type: "answered" }
    // The answer and the reload that follows it have both finished.
    | { type: "sent"; receipt: Status | null }
    | SendFailed
    | { type: "rowsLoaded"; live: Live };

type SendFailed = {
    type: "sendFailed";
    change: OutageChange;
    current: OutageRow | null;
    error: unknown;
    direct: boolean;
};

export type OutageControls = {
    create: boolean;
    acts: boolean;
    offered: ReadonlySet<number>;
    send: boolean;
    editable: boolean;
    close: boolean;
    hold: Hold | null;
    pending: "unanswered" | "confirmed" | null;
};

const atLimit = (live: Live) =>
    live.offer?.proposal_unavailable_reason === "pending_request_limit";

const sending = (workflow: Workflow | null) =>
    workflow?.phase.status === "sending" || workflow?.phase.status === "saved";

const targetOf = (workflow: Workflow | null) =>
    workflow && workflow.kind !== "create" ? workflow.outage.id : null;

export const isEnding = (hold: Hold | null): hold is Ending =>
    hold === "cancelled" || hold === "resolved" || hold === "removed";

// An outage that is gone or cancelled takes no change at all, and one whose return is recorded takes no resolution.
function endingOf(
    kind: OutageTarget["kind"],
    row: Outage | undefined,
): Ending | null {
    if (!row) return "removed";
    if (row.status === "cancelled") return "cancelled";
    return kind === "resolve" && (row.status !== "active" || !returnOpen(row))
        ? "resolved"
        : null;
}

// An ending holds anyone; only a member is held by their own request or the limit.
function holdOf(workflow: Workflow, live: Live): Hold | null {
    const id = targetOf(workflow);
    const row = live.offer?.results.find((row) => row.id === id);
    const ending =
        workflow.kind === "create" ? null : endingOf(workflow.kind, row);
    if (ending || live.direct) return ending;
    if (row && hasPendingChange(row)) return "held";
    return atLimit(live) ? "pending_request_limit" : null;
}

export function outageControls(
    screen: OutageScreen,
    live: Live,
): OutageControls {
    const { workflow } = screen;
    const busy = sending(workflow);
    const open = targetOf(workflow);
    const offered = new Set(
        (live.offer?.results ?? [])
            .filter(
                (row) =>
                    row.status !== "cancelled" &&
                    row.id !== open &&
                    (live.direct || (!atLimit(live) && !hasPendingChange(row))),
            )
            .map((row) => row.id),
    );
    const free = !!workflow && workflow.phase.status !== "held";
    return {
        create: live.direct ? live.configured : !!live.offer?.can_propose,
        acts: !busy,
        offered,
        send: free && !busy,
        editable: free,
        close: !!workflow && !busy,
        hold: workflow?.phase.status === "held" ? workflow.phase.hold : null,
        pending: busy
            ? workflow?.phase.status === "saved"
                ? "confirmed"
                : "unanswered"
            : null,
    };
}

function isOpen(workflow: Workflow | null, target: OutageTarget) {
    if (!workflow || workflow.kind !== target.kind) return false;
    return target.kind === "create" || targetOf(workflow) === target.outage.id;
}

export function reduceOutages(
    screen: OutageScreen,
    event: OutageEvent,
): OutageScreen {
    const { workflow } = screen;
    switch (event.type) {
        case "open": {
            const derived = outageControls(screen, event.live);
            const { target } = event;
            const allowed =
                target.kind === "create"
                    ? derived.create
                    : derived.offered.has(target.outage.id) &&
                      !endingOf(target.kind, target.outage);
            if (!derived.acts || !allowed || isOpen(workflow, target))
                return screen;
            return {
                ...screen,
                receipt: null,
                workflow: {
                    ...target,
                    phase: { status: "idle" },
                    stale: null,
                    form: 0,
                },
            };
        }
        case "clearReceipt":
            return screen.receipt ? { ...screen, receipt: null } : screen;
        case "close":
            if (!workflow || sending(workflow)) return screen;
            return { ...screen, workflow: null, attempt: null };
        case "discard":
            if (!workflow?.stale || sending(workflow)) return screen;
            // A held workflow cannot send, so discarding its change leaves nothing to start again.
            if (workflow.phase.status === "held")
                return { ...screen, workflow: null, attempt: null };
            return {
                ...screen,
                workflow: { ...workflow, stale: null, form: workflow.form + 1 },
            };
        case "send": {
            if (workflow?.phase.status !== "idle") return screen;
            const { payload, key, change } = event;
            const sent =
                screen.attempt?.payload === payload
                    ? screen.attempt
                    : { payload, key, change };
            return {
                ...screen,
                receipt: null,
                workflow: { ...workflow, phase: { status: "sending", sent } },
            };
        }
        case "sent": {
            if (!sending(workflow)) return screen;
            const { attempt } = reduceOutages(screen, { type: "answered" });
            return { workflow: null, receipt: event.receipt, attempt };
        }
        case "answered":
        case "sendFailed": {
            if (workflow?.phase.status !== "sending") return screen;
            const { sent } = workflow.phase;
            const attempt = outstandingAfter(
                screen.attempt,
                sent,
                event.type === "sendFailed" ? event.error : undefined,
            );
            if (
                event.type === "answered" ||
                (screen.attempt?.payload === sent.payload &&
                    lostAnswerApplied(event))
            )
                return {
                    ...screen,
                    attempt,
                    workflow: { ...workflow, phase: { status: "saved" } },
                };
            const { current } = event;
            // Only a conflict about the outage the workflow sends against moves it to that outage's current version.
            if (
                workflow.kind === "create" ||
                current?.id !== workflow.outage.id
            )
                return {
                    ...screen,
                    attempt,
                    workflow: { ...workflow, phase: { status: "idle" } },
                };
            const hold =
                endingOf(workflow.kind, current) ??
                (!event.direct && hasPendingChange(current) ? "held" : null);
            return {
                ...screen,
                attempt,
                workflow: {
                    ...workflow,
                    outage: current,
                    stale: {
                        before: workflow.stale?.before ?? workflow.outage,
                        current,
                    },
                    phase: hold ? { status: "held", hold } : { status: "idle" },
                },
            };
        }
        case "rowsLoaded": {
            if (!workflow || sending(workflow)) return screen;
            const hold = holdOf(workflow, event.live);
            // Only an ending replaces a hold, and nothing replaces an ending.
            if (
                !hold ||
                (workflow.phase.status === "held" &&
                    (isEnding(workflow.phase.hold) || !isEnding(hold)))
            )
                return screen;
            return {
                ...screen,
                workflow: { ...workflow, phase: { status: "held", hold } },
            };
        }
    }
}

// The configuration the server validates a change against: the plant's current one for a new or ongoing outage,
// the outage's own once it has an end, none for a resolution or a cancellation.
function configurationOf(change: OutageChange, current: number | null) {
    if (change.action === "create") return current;
    if (change.action !== "update") return null;
    return change.values.ends_at == null
        ? current
        : change.outage.declared_configuration_id;
}

const stationsOf = (change: OutageChange) =>
    "stations" in change ? change.stations : undefined;

// The request the input asks for under the viewer's access and the plant's configuration, whatever revision it meets.
export function attemptPayload(
    change: OutageChange,
    direct: boolean,
    configuration: number | null,
    lost: Attempt | null = null,
) {
    const payload = (stations: StatedStations | undefined) =>
        JSON.stringify({
            direct,
            configuration: configurationOf(change, configuration),
            stations,
            ...contentOf(change),
        });
    const stated = stationsOf(change);
    // Once the plant's record holds the number of stations that the lost request carried, the form asks for it no more.
    if (lost && !stated && payload(stationsOf(lost.change)) === lost.payload)
        return lost.payload;
    return payload(stated);
}

const VALUE_FIELDS = [
    "kind",
    "title",
    "starts_at",
    "ends_at",
    "effect",
    "stations_out",
    "available_dc_mw",
    "grid_limit_mw",
    "notes",
] as const satisfies readonly (keyof OutageInput)[];

export const recordedValues = (outage: Outage): OutageInput => ({
    kind: outage.kind,
    title: outage.title,
    notes: outage.notes,
    starts_at: outage.starts_at,
    ends_at: outage.ends_at,
    effect: outage.effect,
    stations_out: outage.stations_out,
    available_dc_mw: outage.available_dc_mw,
    grid_limit_mw: outage.grid_limit_mw,
});

// Instants compare by time and stations by the canonical list the server validates: ascending, joined by a comma.
function sameValue(field: string, left: unknown, right: unknown) {
    const comparable = (value: unknown) =>
        field.endsWith("_at") && typeof value === "string"
            ? Date.parse(value)
            : Array.isArray(value)
              ? [...new Set(value.map(Number))].sort((a, b) => a - b).join(",")
              : value;
    return comparable(left) === comparable(right);
}

const blankValue = (field: (typeof VALUE_FIELDS)[number]) =>
    field === "notes" ? "" : field === "stations_out" ? [] : null;

function lostAnswerApplied({ change, current, direct }: SendFailed): boolean {
    if (
        !direct ||
        change.action !== "update" ||
        current?.id !== change.outage.id
    )
        return false;
    const { outage, values } = change;
    return (
        current.revision === outage.revision + 1 &&
        current.status !== "cancelled" &&
        VALUE_FIELDS.every((field) =>
            sameValue(
                field,
                values[field] ?? blankValue(field),
                current[field],
            ),
        )
    );
}

const OUTAGE_FIELDS = [
    "status",
    ...VALUE_FIELDS,
] as const satisfies readonly (keyof Outage)[];

export type OutageField = (typeof OUTAGE_FIELDS)[number];

export function changedFields(before: Outage, after: Outage): OutageField[] {
    return OUTAGE_FIELDS.filter(
        (field) => !sameValue(field, before[field], after[field]),
    );
}
