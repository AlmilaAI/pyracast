import type { Locator, Route } from "@playwright/test";
import { expect, type Page } from "./test";
import { errorBody } from "./errors";
import {
    answer,
    defaultDisplayUnits,
    mockApi,
    paged,
    tenantRow,
    user,
    type Mock,
} from "./workspace";
import { nativeProductionHistory } from "./native-production";
import type { components } from "../../src/lib/schema";

type Schemas = components["schemas"];
type Row = Partial<Parameters<typeof nativeProductionHistory>[2][number]>;
type Language = "en" | "tr";

export const now = new Date("2026-11-10T12:00:00Z");

const reading = {
    energy_mwh: 1,
    quality: "valid",
    source: "meter",
    source_kind: "manual",
    provisional: false,
    aggregated: false,
} as const;

type Role = Schemas["WorkspaceRoleEnum"];

export async function signIn(
    page: Page,
    {
        language = "en",
        role = "admin",
    }: { language?: Language; role?: Role } = {},
) {
    let current = language;
    let currentRole = role;
    const session = () => ({
        user: { ...user, language_preference: current },
        language: current,
        csrf_token: "signed-token",
    });
    await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({ json: session() }),
    );
    await page.route("**/api/session/language/", (route) => {
        current = (route.request().postDataJSON() as { language: Language })
            .language;
        return route.fulfill({ json: session() });
    });
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({
                    id: 1,
                    name: "Sunfield Energy",
                    role: currentRole,
                }),
            ]),
        }),
    );
    await page.route("**/change-requests/?*", (route) =>
        route.fulfill({ json: paged([]) }),
    );
    return {
        language: () => current,
        changeLanguage: (next: Language) => {
            current = next;
        },
        changeRole: (next: Role) => {
            currentRole = next;
        },
    };
}

function productionDay(date: string, rows: Row[], configurationId = 31) {
    return {
        ...nativeProductionHistory(
            date,
            "Europe/Istanbul",
            rows.map((row, index) => {
                const minutes = 8 * 60 + index * 30;
                const clock = (value: number) =>
                    `${String(Math.floor(value / 60)).padStart(2, "0")}:${String(value % 60).padStart(2, "0")}`;
                return {
                    starts_at: `${date}T${clock(minutes)}:00+03:00`,
                    ends_at: `${date}T${clock(minutes + 30)}:00+03:00`,
                    effective: reading,
                    ...row,
                };
            }),
        ),
        configuration_id: configurationId,
    };
}

export async function serveProduction(
    page: Page,
    rows: Row[],
    configurationId: () => number = () => 31,
) {
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: productionDay(date, rows, configurationId()),
        });
    });
}

export async function openPlant(page: Page, section?: string) {
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    await expect(
        page.getByRole("heading", { level: 1, name: "East array" }),
    ).toBeVisible();
    if (section) {
        const tab = page.getByRole("button", { name: section, exact: true });
        await tab.click();
        await expect(tab).toHaveAttribute("aria-current", "page");
    }
    if (!section || section === "Forecast" || section === "Tahmin") {
        await expect(page.getByLabel(/^(Day|Gün)$/)).toBeVisible();
    } else if (section === "Outages" || section === "Kesintiler") {
        await expect(
            page.getByRole("heading", { level: 2, name: section, exact: true }),
        ).toBeVisible();
    } else if (section === "Production" || section === "Üretim") {
        await expect(
            page.getByRole("navigation", {
                name: /^(Production views|Üretim görünümleri)$/,
            }),
        ).toBeVisible();
    } else if (section === "Settings" || section === "Ayarlar") {
        await expect(
            page.getByRole("navigation", {
                name: /^(Plant settings|Santral ayarları)$/,
            }),
        ).toBeVisible();
    }
}

export async function loseConnection(page: Page) {
    let lost = true;
    await page.route("**/api/**", (route) =>
        lost ? route.abort("internetdisconnected") : route.fallback(),
    );
    await page.evaluate(() => window.dispatchEvent(new Event("offline")));
    return async () => {
        lost = false;
        await page.evaluate(() => window.dispatchEvent(new Event("online")));
    };
}

export async function focusWindow(page: Page) {
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
}

type Outage = Schemas["IncidentListOutput"];

export const activeOutage: Outage = {
    id: 51,
    kind: "inverter",
    title: "Inverter disconnected",
    status: "active",
    revision: 1,
    starts_at: "2026-11-09T08:00:00Z",
    ends_at: null,
    planned: false,
    ended_from_production: false,
    effect: "plant_stopped",
    stations_out: [],
    available_dc_mw: null,
    grid_limit_mw: null,
    declared_configuration_id: 31,
    notes: "",
    created_at: "2026-11-09T08:00:00Z",
    updated_at: "2026-11-09T08:00:00Z",
    pending_request_id: null,
    pending_return_request_id: null,
    open_loss_question: null,
    open_loss_next_ask_on: null,
    open_loss_answer_id: null,
    open_loss_recorded_by: null,
    open_loss_confirmed_on: null,
    open_loss_stations_back: [],
    open_loss_reopened_from: null,
    acknowledgement_status: "pending",
    acknowledgement: null,
};

export async function serveOutages(page: Page, outages: Outage[]) {
    await page.route("**/plants/21/outages/", (route) =>
        route.request().method() === "GET"
            ? route.fulfill({
                  json: answer("IncidentPage", {
                      ...paged(outages),
                      can_propose: false,
                      proposal_unavailable_reason: "admin_edits_directly",
                  }),
              })
            : route.fallback(),
    );
}

// "drop" never reaches the server; the lost answers come after the server applied the write.
type Gateway = 502 | 504 | 520 | 521 | 522 | 523 | 524;
type Lost = "abort" | "cut" | "maintenance" | Gateway;
export type Answering =
    "answer" | Lost | "drop" | "busy" | "throttled" | "refuse";

export function answers(...list: Answering[]) {
    let sent = 0;
    return () => list[sent++] ?? "answer";
}

function refusedEarly(route: Route, answering: Answering) {
    if (answering === "drop") return route.abort("failed");
    if (answering === "busy")
        return route.fulfill({
            status: 429,
            json: errorBody("session_busy", "The session is busy.", {
                retry_after: 0,
            }),
        });
    if (answering === "throttled")
        return route.fulfill({
            status: 429,
            json: errorBody("throttled", "Too many requests.", {
                retry_after: 0,
            }),
        });
    if (answering === "refuse")
        return route.fulfill({
            status: 400,
            json: errorBody("invalid_request", "The request is invalid."),
        });
    return null;
}

function fulfil(route: Route, answering: Answering, json: unknown) {
    if (answering === "abort") return route.abort("failed");
    if (answering === "cut")
        return route.fulfill({
            status: 200,
            contentType: "application/json",
            body: "{",
        });
    if (answering === "maintenance")
        return route.fulfill({
            status: 503,
            contentType: "application/json",
            headers: { "Retry-After": "60" },
            body: '{"code": "maintenance", "message": "Pyracast is being updated. Try again in a minute; your data is safe.", "retry_after": 60}',
        });
    if (typeof answering === "number")
        return route.fulfill({
            status: answering,
            contentType: "text/plain",
            body: "Bad Gateway",
        });
    return route.fulfill({ json });
}

const conflict = () =>
    errorBody(
        "production_revision_changed",
        "Production changed. Reload the current values and review them.",
    );

type ChangeRow = Schemas["ProductionChangeRow"];
type Revision = {
    id: number;
    supersedes: number | null;
    energy: number;
    quality: string;
    source: string;
    reverted: boolean;
    by: "person" | "operator";
};

// The server's replay rule: an expected revision already superseded by the very change asked for was applied.
function replays(
    change: ChangeRow,
    head: Revision | undefined,
    energy: number,
) {
    if (!head || head.supersedes !== change.expected_revision_id) return false;
    if (change.action === "revert") return head.reverted;
    return (
        !head.reverted &&
        head.energy === energy &&
        head.quality === (change.quality ?? "valid") &&
        head.source === (change.source ?? "operator")
    );
}

// The 08:00 interval of an administrator before `others`; a repeat of an applied change answers as its first application did.
export async function serveDirectProduction(
    page: Page,
    next: () => Answering,
    others: Row[] = [],
    configurationId: () => number = () => 31,
) {
    const revisions: Revision[] = [];
    const requests: unknown[] = [];
    const head = () => revisions.at(-1);
    const day = (date: string) => {
        const current = head();
        return productionDay(
            date,
            [
                {
                    can_edit: true,
                    can_revert: !!current && !current.reverted,
                    revision_id: current?.id ?? null,
                    effective:
                        current && !current.reverted
                            ? { ...reading, energy_mwh: current.energy }
                            : reading,
                    revert_effective:
                        current && !current.reverted
                            ? { intervals: [], token: "v1:empty" }
                            : null,
                },
                ...others,
            ],
            configurationId(),
        );
    };
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: day(
                new URL(route.request().url()).searchParams.get("start_date")!,
            ),
        }),
    );
    const change = (body: { changes: ChangeRow[] }) => {
        const [row] = body.changes;
        if (!row) throw new Error("A production change has no row.");
        const current = head();
        const energy = row.energy ?? current?.energy ?? 0;
        if ((current?.id ?? null) === row.expected_revision_id)
            revisions.push({
                id: revisions.length + 1,
                supersedes: current?.id ?? null,
                energy,
                quality: row.quality ?? "valid",
                source: row.source ?? "operator",
                reverted: row.action === "revert",
                by: "person",
            });
        else if (!replays(row, current, energy))
            return { status: 409, json: conflict() };
        return {
            status: 200,
            json: { created: 1, existing: 0, count: 1, ids: [head()!.id] },
        };
    };
    await page.route("**/production/changes/", (route) => {
        const body = route.request().postDataJSON() as { changes: ChangeRow[] };
        requests.push(body);
        const answering = next();
        const early = refusedEarly(route, answering);
        if (early) return early;
        const { status, json } = change(body);
        return status === 409
            ? route.fulfill({ status, json })
            : fulfil(route, answering, json);
    });
    return {
        requests,
        change,
        day,
        applied: () => revisions.filter((row) => row.by === "person").length,
        energy: () => head()?.energy,
        changeByOperator(energy: number) {
            revisions.push({
                id: revisions.length + 1,
                supersedes: head()?.id ?? null,
                energy,
                quality: "valid",
                source: "operator",
                reverted: false,
                by: "operator",
            });
        },
    };
}

// A half-hour correction at 08:00 without a provider value: once removed, the day reads as one hourly gap.
export async function serveHalfHourCorrection(
    page: Page,
    next: () => Answering,
) {
    const correction: Revision = {
        id: 1,
        supersedes: null,
        energy: 0.4,
        quality: "valid",
        source: "operator",
        reverted: false,
        by: "operator",
    };
    const revisions: Revision[] = [correction];
    const requests: unknown[] = [];
    const head = () => revisions.at(-1)!;
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const corrected = !head().reverted;
        return route.fulfill({
            json: nativeProductionHistory(date, "Europe/Istanbul", [
                corrected
                    ? {
                          starts_at: `${date}T08:00:00+03:00`,
                          ends_at: `${date}T08:30:00+03:00`,
                          effective: { ...reading, energy_mwh: 0.4 },
                          revert_effective: {
                              intervals: [],
                              token: "v1:empty",
                          },
                          revision_id: head().id,
                          can_revert: true,
                      }
                    : {
                          starts_at: `${date}T08:00:00+03:00`,
                          ends_at: `${date}T09:00:00+03:00`,
                          revision_id: head().id,
                      },
                ...(corrected
                    ? [
                          {
                              starts_at: `${date}T08:30:00+03:00`,
                              ends_at: `${date}T09:00:00+03:00`,
                          },
                      ]
                    : []),
            ]),
        });
    });
    await page.route("**/production/changes/", (route) => {
        const body = route.request().postDataJSON() as { changes: ChangeRow[] };
        requests.push(body);
        const answering = next();
        const early = refusedEarly(route, answering);
        if (early) return early;
        const [change] = body.changes;
        if (change?.action !== "revert")
            throw new Error("This interval only takes its revert.");
        const current = head();
        if (current.id === change.expected_revision_id && !current.reverted)
            revisions.push({
                ...current,
                id: current.id + 1,
                supersedes: current.id,
                reverted: true,
                by: "person",
            });
        else if (!replays(change, current, current.energy))
            return route.fulfill({ status: 409, json: conflict() });
        return fulfil(route, answering, {
            created: 1,
            existing: 0,
            count: 1,
            ids: [head().id],
        });
    });
    return {
        requests,
        applied: () => revisions.filter((row) => row.by === "person").length,
    };
}

// A half hour at 08:00 with a provider reading beside another operator's half-hour correction at 08:30; once that
// correction is removed and 08:00 holds no person's change, the day reads as one hourly interval without a value. A
// person's change appends a revision to 08:00; a repeat of an applied change is a replay that appends nothing.
export async function serveSplitSlot(page: Page, next: () => Answering) {
    let corrected = true;
    const requests: unknown[] = [];
    const revisions: Revision[] = [];
    const head = () => revisions.at(-1);
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const at = (time: string) => `${date}T${time}:00+03:00`;
        const current = head();
        return route.fulfill({
            json: nativeProductionHistory(
                date,
                "Europe/Istanbul",
                corrected || current
                    ? [
                          {
                              starts_at: at("08:00"),
                              ends_at: at("08:30"),
                              effective: current
                                  ? { ...reading, energy_mwh: current.energy }
                                  : reading,
                              revision_id: current?.id ?? null,
                              can_revert: !!current,
                          },
                          {
                              starts_at: at("08:30"),
                              ends_at: at("09:00"),
                              effective: corrected
                                  ? { ...reading, energy_mwh: 0.4 }
                                  : null,
                              revision_id: corrected ? 1 : null,
                              can_revert: corrected,
                          },
                      ]
                    : [{ starts_at: at("08:00"), ends_at: at("09:00") }],
            ),
        });
    });
    await page.route("**/production/changes/", (route) => {
        const body = route.request().postDataJSON() as { changes: ChangeRow[] };
        requests.push(body);
        const answering = next();
        const early = refusedEarly(route, answering);
        if (early) return early;
        const [change] = body.changes;
        if (!change?.starts_at.endsWith("T08:00:00+03:00"))
            throw new Error("Only the half hour at 08:00 takes a change.");
        const current = head();
        const energy = change.energy ?? 0;
        if ((current?.id ?? null) === change.expected_revision_id)
            revisions.push({
                id: revisions.length + 2,
                supersedes: current?.id ?? null,
                energy,
                quality: change.quality ?? "valid",
                source: change.source ?? "operator",
                reverted: change.action === "revert",
                by: "person",
            });
        else if (!replays(change, current, energy))
            return route.fulfill({ status: 409, json: conflict() });
        return fulfil(route, answering, {
            created: 1,
            existing: 0,
            count: 1,
            ids: [head()!.id],
        });
    });
    return {
        requests,
        applied: () => revisions.length,
        merge() {
            corrected = false;
        },
    };
}

export async function serveImport(
    page: Page,
    next: () => Answering = answers(),
    options: {
        written?: number;
        unchanged?: number;
        confirmed?: (body: Record<string, unknown>) => void;
        units?: Schemas["DisplayUnitsOutput"];
    } = {},
) {
    const requests: unknown[] = [];
    const written = options.written ?? 1;
    const unchanged = options.unchanged ?? 0;
    let status: "idle" | "review" | "succeeded" | "cancelled" = "idle";
    const job = () => ({
        id: 61,
        review_version: 1,
        status,
        file_name: "meter.csv",
        measurement_basis: "net_export",
        timezone: "Europe/Istanbul",
        display_units: options.units ?? defaultDisplayUnits,
        file_unit: "kWh",
        interval_minutes: 30,
        has_refused_rows: false,
        progress: { written: status === "succeeded" ? written : 0, unchanged },
        review: {
            column_options: [
                {
                    column: "Production",
                    inferred_unit: "kWh",
                    unit_choices: [],
                },
            ],
            questions: [],
            warnings: [],
            writable: written,
            unchanged,
            capacity_min_mw: 1.2,
            capacity_max_mw: 1.2,
            samples: [
                { start: "08:00", end: "08:30", raw: "250", energy_mwh: 0.25 },
                { start: "08:30", end: "09:00", raw: "2400", energy_mwh: 2.4 },
            ],
        },
    });
    await page.route("**/production/imports/**", (route) => {
        const request = route.request();
        if (request.method() === "GET")
            return route.fulfill({
                json: {
                    active: status === "review" ? job() : null,
                    latest:
                        status === "succeeded" || status === "cancelled"
                            ? job()
                            : null,
                },
            });
        if (request.url().endsWith("/imports/")) {
            expect(request.headers()["content-type"]).toContain(
                "multipart/form-data",
            );
            status = "review";
            return route.fulfill({ status: 201, json: job() });
        }
        if (request.url().endsWith("/cancel/")) {
            status = "cancelled";
            return route.fulfill({ json: job() });
        }
        expect(request.url()).toMatch(/\/imports\/61\/confirm\/$/);
        const body = request.postDataJSON();
        expect(body).toEqual({ review_version: 1 });
        requests.push(body);
        const answering = next();
        const early = refusedEarly(route, answering);
        if (early) return early;
        status = "succeeded";
        options.confirmed?.(body);
        return fulfil(route, answering, job());
    });
    return { requests, applied: () => (status === "succeeded" ? written : 0) };
}

type Status = Schemas["ChangeRequestStatusEnum"];
type Payload = Record<string, unknown>;

type Stored = {
    id: number;
    payload: Payload;
    status: Status;
    configuration: number | null;
};

// A repeat under a key answers with its first request as it now is; other content under the key is refused.
function proposalStore(
    kind: Schemas["ChangeRequestKindEnum"],
    configuration: (payload: Payload) => number | null,
) {
    const requests: Payload[] = [];
    const stored = new Map<string, Stored>();
    return {
        requests,
        created: () => stored.size,
        stored: () => [...stored.values()],
        // Someone decides every request stored so far.
        decide(status: Status) {
            for (const request of stored.values()) request.status = status;
        },
        pendingFor: (match: (payload: Payload) => boolean) =>
            [...stored.values()].find(
                (request) =>
                    request.status === "pending" && match(request.payload),
            )?.id ?? null,
        async answer(route: Route, next: () => Answering) {
            const body = route.request().postDataJSON() as Payload;
            requests.push(body);
            const answering = next();
            const early = refusedEarly(route, answering);
            if (early) return early;
            const { idempotency_key: key, ...payload } = body;
            if (typeof key !== "string")
                return route.fulfill({
                    status: 400,
                    json: errorBody("invalid_request", "A key is required."),
                });
            const earlier = stored.get(key);
            if (
                earlier &&
                JSON.stringify(earlier.payload) !== JSON.stringify(payload)
            )
                return route.fulfill({
                    status: 409,
                    json: errorBody(
                        "idempotency_key_reused",
                        "Something went wrong. Try again.",
                    ),
                });
            const request = earlier ?? {
                id: stored.size + 1,
                payload,
                status: "pending",
                configuration: configuration(payload),
            };
            stored.set(key, request);
            return fulfil(route, answering, {
                id: request.id,
                kind,
                status: request.status,
            });
        },
    };
}

// The 08:00 interval of a member; it shows the member's pending request once one exists.
export async function serveProposals(page: Page, next: () => Answering) {
    const proposals = proposalStore(
        "production",
        (payload) => payload.configuration_id as number,
    );
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: productionDay(date, [
                {
                    can_edit: false,
                    can_propose: true,
                    pending_request_id: proposals.pendingFor(() => true),
                },
            ]),
        });
    });
    await page.route("**/change-requests/production/", (route) =>
        proposals.answer(route, next),
    );
    return proposals;
}

type OutageWrite = Partial<Outage> & {
    idempotency_key?: string;
    expected_revision?: number;
    further_periods?: Pick<Outage, "starts_at" | "ends_at">[];
};

// Tomorrow's lunch hour keeps its price between two spells at price zero.
const zeroPriceHours = {
    periods: [
        { starts_at: "2026-11-11T06:00:00Z", ends_at: "2026-11-11T09:00:00Z" },
        { starts_at: "2026-11-11T10:00:00Z", ends_at: "2026-11-11T15:00:00Z" },
    ],
    energy_mwh: 41.2,
};

const outagePage = (outages: Outage[], member: boolean, zeroPrice = false) =>
    answer("IncidentPage", {
        ...paged(outages),
        can_propose: member,
        proposal_unavailable_reason: member ? null : "admin_edits_directly",
        ...(zeroPrice && !outages.some(({ kind }) => kind === "price")
            ? { zero_price_hours: zeroPriceHours }
            : {}),
    });

const VALUES = [
    "kind",
    "title",
    "notes",
    "starts_at",
    "ends_at",
    "effect",
    "stations_out",
    "available_dc_mw",
    "grid_limit_mw",
] as const;

function standing({
    starts_at,
    ends_at,
}: Partial<Pick<Outage, "starts_at" | "ends_at">>): Pick<
    Outage,
    "status" | "planned"
> {
    const at = now.getTime();
    if (Date.parse(starts_at ?? "") > at)
        return { status: "planned", planned: true };
    const ended = !!ends_at && Date.parse(ends_at) <= at;
    return {
        status: ended ? "resolved" : "active",
        planned: !!ends_at && !ended,
    };
}

// A keyed create repeated with the values of its first application answers with that outage as it now is.
export async function serveOutageWrites(
    page: Page,
    next: () => Answering,
    initial: Outage[] = [],
    {
        zeroPrice = false,
        member = false,
    }: { zeroPrice?: boolean; member?: boolean } = {},
) {
    let outages = [...initial];
    let applied = 0;
    const created = new Map<string, { id: number; values: OutageWrite }>();
    const writes: { url: string; body: OutageWrite }[] = [];
    await page.route("**/plants/21/outages/**", (route) => {
        const request = route.request();
        if (request.method() === "GET")
            return route.fulfill({
                json: outagePage(outages, member, zeroPrice),
            });
        const url = new URL(request.url()).pathname;
        const body = request.postDataJSON() as OutageWrite;
        writes.push({ url, body });
        const answering = next();
        const early = refusedEarly(route, answering);
        if (early) return early;
        const {
            idempotency_key: key,
            expected_revision: expected,
            ...values
        } = body;
        const target = outages.find((row) =>
            url.includes(`/outages/${row.id}/`),
        );
        if (!target) {
            const earlier = key === undefined ? undefined : created.get(key);
            if (earlier) {
                const same = VALUES.every(
                    (field) =>
                        JSON.stringify(earlier.values[field] ?? null) ===
                        JSON.stringify(values[field] ?? null),
                );
                if (!same)
                    return route.fulfill({
                        status: 409,
                        json: errorBody(
                            "idempotency_key_reused",
                            "Something went wrong. Try again.",
                        ),
                    });
                const now = outages.find((row) => row.id === earlier.id)!;
                return fulfil(route, answering, now);
            }
            const { further_periods: further = [], ...first } = values;
            const id = 61 + created.size;
            const recorded = [first, ...further].map(
                (period, index): Outage => ({
                    ...activeOutage,
                    ...first,
                    ...period,
                    id: id + index,
                    revision: 1,
                    created_at: now.toISOString(),
                    ...standing({ ...first, ...period }),
                    ...(first.effect === "grid_limit"
                        ? { planned: false }
                        : {}),
                }),
            );
            const outage = recorded[0]!;
            if (key !== undefined) created.set(key, { id: outage.id, values });
            outages = [...recorded, ...outages];
            applied++;
            return fulfil(route, answering, outage);
        }
        if (expected !== target.revision)
            return route.fulfill({
                status: 409,
                json: answer("IncidentConflict", {
                    ...errorBody(
                        "incident_revision_changed",
                        "The outage changed in the meantime. Check its current values and save again.",
                    ),
                    current: target,
                }),
            });
        const changed = { ...target, ...values };
        const saved: Outage = {
            ...changed,
            revision: target.revision + 1,
            ...standing(changed),
            ...(url.endsWith("/cancel/") ? { status: "cancelled" } : {}),
        };
        outages = outages.map((row) => (row.id === saved.id ? saved : row));
        applied++;
        return fulfil(route, answering, saved);
    });
    return {
        writes,
        outages: () => outages,
        applied: () => applied,
        changeTitle(title: string) {
            outages = outages.map((row) => ({
                ...row,
                title,
                revision: row.revision + 1,
            }));
        },
    };
}

// The active outage of a member's plant; it shows the member's pending request once a proposal about it exists.
export async function serveOutageProposals(
    page: Page,
    next: () => Answering,
    direct: () => boolean = () => false,
    configuration: () => number = () => 31,
) {
    // The server's rule: a new or ongoing outage follows the plant, an ended edit its outage, the rest neither.
    const proposals = proposalStore("incident", (payload) => {
        if (payload.action === "create") return configuration();
        if (payload.action !== "update") return null;
        return (payload.values as { ends_at?: string | null }).ends_at == null
            ? configuration()
            : [activeOutage].find((row) => row.id === payload.incident_id)!
                  .declared_configuration_id;
    });
    const writes: { url: string; body: unknown }[] = [];
    await page.route("**/plants/21/outages/**", (route) => {
        const request = route.request();
        if (request.method() !== "GET") {
            writes.push({
                url: new URL(request.url()).pathname,
                body: request.postDataJSON(),
            });
            return route.fulfill({
                json: { ...activeOutage, revision: 2, status: "resolved" },
            });
        }
        return route.fulfill({
            json: outagePage(
                [
                    {
                        ...activeOutage,
                        pending_request_id: proposals.pendingFor(
                            (payload) =>
                                payload.incident_id === activeOutage.id,
                        ),
                        pending_return_request_id: proposals.pendingFor(
                            (payload) =>
                                payload.incident_id === activeOutage.id &&
                                payload.action === "resolve",
                        ),
                    },
                ],
                !direct(),
            ),
        });
    });
    await page.route("**/change-requests/incidents/", (route) =>
        proposals.answer(route, next),
    );
    return Object.assign(proposals, { direct: writes });
}

const pendingRequest = {
    id: 1,
    kind: "production",
    status: "pending",
    plant_id: 21,
    region_id: 11,
    plant_name: "East array",
    configuration_id: 31,
    timezone: "Europe/Istanbul",
    item_count: 0,
    period_start: "2026-11-09T08:00:00+03:00",
    period_end: "2026-11-09T08:30:00+03:00",
    incident_action: null,
    incident_title: null,
    proposed_by: { name: "Member" },
    created_at: "2026-11-09T12:00:00Z",
    reason: "Verified meter reading",
    reviewed_by: null,
    closed_at: null,
    decision_reason: "",
    former_member: false,
    can_review: true,
    can_withdraw: false,
    unread: false,
    conflict: null,
    review_fingerprint: "context-1",
    incident: null,
    production_items: [],
    display_units: defaultDisplayUnits,
} satisfies Mock<Schemas["ChangeRequestOutput"]>;

// A decision applies once; a repeat of the same outcome answers with the decided request.
export async function reviewRequest(
    page: Page,
    next: () => Answering,
    language: Language = "en",
) {
    const labels = {
        en: {
            inbox: "Change requests",
            details: "Review",
            approve: "Approve",
            refresh: "Refresh details",
        },
        tr: {
            inbox: "Değişiklik talepleri",
            details: "İncele",
            approve: "Onayla",
            refresh: "Ayrıntıları yenile",
        },
    }[language];
    await page.clock.install({ time: now });
    await signIn(page, { language });
    const request = {
        ...pendingRequest,
        status: "pending" as Status,
        can_review: true,
        decision_reason: "",
    };
    const decisions: unknown[] = [];
    let applied = 0;
    await page.route("**/change-requests/?*", (route) =>
        route.fulfill({
            json: paged(request.status === "pending" ? [request] : []),
        }),
    );
    await page.route("**/change-requests/1/", (route) =>
        route.fulfill({ json: request }),
    );
    await page.route(/change-requests\/1\/(approve|reject)\/$/, (route) => {
        const outcome = route.request().url().includes("/approve/")
            ? "approved"
            : "rejected";
        const body = route.request().postDataJSON() as {
            review_fingerprint?: string;
            reason?: string;
        };
        decisions.push(body);
        const answering = next();
        const early = refusedEarly(route, answering);
        if (early) return early;
        if (request.status === "pending") {
            if (
                outcome === "approved" &&
                body.review_fingerprint !== request.review_fingerprint
            )
                return route.fulfill({
                    status: 409,
                    json: errorBody(
                        "review_context_changed",
                        "The submission changed. Review it again.",
                    ),
                });
            Object.assign(request, {
                status: outcome,
                can_review: false,
                decision_reason: body.reason ?? "",
            });
            applied++;
        } else if (request.status !== outcome)
            return route.fulfill({
                status: 409,
                json: errorBody(
                    "request_already_closed",
                    "This request is already closed.",
                ),
            });
        return fulfil(route, answering, request);
    });
    await page.goto("/app/");
    await page.getByRole("button", { name: labels.inbox, exact: true }).click();
    const detail = page.locator(".inbox-detail");
    const approve = detail.getByRole("button", {
        name: labels.approve,
        exact: true,
    });
    // A case's own route on the detail must not catch the detail's first read.
    await expect(approve).toBeEnabled();
    return {
        request,
        decisions,
        applied: () => applied,
        detail,
        approve,
        refresh: detail.getByRole("button", { name: labels.refresh }),
    };
}

type Form = Page | Locator;

// What the outage form calls out of service, and whether its end is known.
export const effectChoice = (form: Form, effect: Schemas["OutageEffectEnum"]) =>
    form.locator(`[name="effect"][value="${effect}"]`);

export const endChoice = (form: Form, choice: "given" | "unknown") =>
    form.locator(`[name="end_choice"][value="${choice}"]`);

// Title and notes are folded away until a person asks for them.
export async function writeTitle(form: Form, title: string) {
    const field = form.locator('input[name="title"]');
    await field.evaluate((input) => {
        input.closest("details")!.open = true;
    });
    await field.fill(title);
}
