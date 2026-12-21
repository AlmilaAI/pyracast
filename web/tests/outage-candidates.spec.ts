import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import {
    activeOutage,
    focusWindow,
    now,
    openPlant,
    serveOutages,
    signIn,
} from "./support/plant-screens";
import { answer, paged, plant, region } from "./support/workspace";
import type { components } from "../src/lib/schema";

type Schemas = components["schemas"];
type Candidate = Schemas["OutageCandidate"];
const weatherName = /solcast|open[ _-]?meteo|(?<![a-z])(?:dwd|mtg)(?![a-z])/i;

const recovered: Candidate = {
    id: 1,
    revision: 1,
    kind: "short_stop",
    status: "recovered",
    review_status: "pending",
    priority: "yellow",
    starts_at: "2026-11-09T08:00:00Z",
    ends_at: "2026-11-09T10:00:00Z",
    observed_through: "2026-11-09T10:00:00Z",
    comparison_start: "2026-11-09T08:00:00Z",
    comparison_end: "2026-11-09T10:00:00Z",
    actual_mwh: 0.12,
    expected_mwh: 2.2,
    expected_lower_mwh: 1.8,
    severity: 0.945,
    evidence_start: "2026-11-09T07:00:00Z",
    evidence_end: "2026-11-09T11:00:00Z",
    evaluated_at: "2026-11-10T11:00:00Z",
    meter_sources: ["settlement_injection"],
    compared_hours: 2,
    incident_id: null,
    reviewed_at: null,
    decision_reason: "",
};

const sustained: Candidate = {
    ...recovered,
    id: 2,
    kind: "persistent_derating",
    status: "ongoing",
    priority: "red",
    starts_at: "2026-07-13T07:00:00Z",
    ends_at: null,
    observed_through: "2026-11-09T12:00:00Z",
    comparison_start: "2026-11-02T07:00:00Z",
    comparison_end: "2026-11-09T12:00:00Z",
    evidence_start: "2026-07-13T07:00:00Z",
    evidence_end: "2026-11-09T12:00:00Z",
    actual_mwh: 22.57,
    expected_mwh: 38.18,
    expected_lower_mwh: 34.4,
    compared_hours: 28,
    meter_sources: ["manual", "realtime_generation"],
};

const atBoundary = {
    ...activeOutage,
    id: 52,
    title: "Later outage",
    starts_at: recovered.observed_through,
};

function candidatePage(
    rows: Candidate[],
    data_status: Schemas["OutageCandidatePage"]["data_status"] = "available",
) {
    return answer("OutageCandidatePage", {
        ...paged(rows),
        data_status,
        evaluated_at: recovered.evaluated_at,
        last_usable_at:
            data_status === "missing_production"
                ? null
                : recovered.observed_through,
        processed_through: "2026-11-09",
    });
}

async function serveCandidates(
    page: Page,
    read: () => ReturnType<typeof candidatePage>,
) {
    await page.route("**/plants/21/outage-candidates/", (route) =>
        route.fulfill({ json: read() }),
    );
}

const article = (page: Page, name = "Possible short stop") =>
    page.getByRole("article", { name });

test("possible outages pause automatic refreshes during a review and keep manual Retry", async ({
    page,
}) => {
    await page.clock.install({ time: now });
    await signIn(page);
    await serveOutages(page, []);
    let reads = 0;
    let unavailable = false;
    await page.route("**/plants/21/outage-candidates/", (route) => {
        reads++;
        return unavailable
            ? route.abort("internetdisconnected")
            : route.fulfill({ json: candidatePage([recovered]) });
    });
    await openPlant(page, "Outages");
    const candidate = article(page);
    const refreshError = page
        .getByRole("region", { name: "Possible outages" })
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(candidate).toBeVisible();

    function visibility(value: "hidden" | "visible") {
        return page.evaluate((visibilityState) => {
            Object.defineProperty(document, "visibilityState", {
                configurable: true,
                value: visibilityState,
            });
            document.dispatchEvent(
                new Event("visibilitychange", { bubbles: true }),
            );
        }, value);
    }

    const first = reads;
    await visibility("hidden");
    await page.clock.runFor(125_000);
    expect(reads).toBe(first);
    await visibility("visible");
    await expect.poll(() => reads).toBeGreaterThan(first);

    const review = candidate.getByRole("button", {
        name: "Review",
        exact: true,
    });
    await review.click();
    const duringReview = reads;
    await page.clock.runFor(125_000);
    await focusWindow(page);
    await page.clock.runFor(100);
    expect(reads).toBe(duringReview);
    await candidate.getByRole("button", { name: "Close", exact: true }).click();

    unavailable = true;
    await page.clock.runFor(125_000);
    await expect(refreshError).toContainText("Pyracast could not be reached.");
    await review.click();
    unavailable = false;
    await refreshError.getByRole("button", { name: "Try again" }).click();
    await expect(refreshError).toHaveCount(0);
    await expect(
        candidate.getByRole("heading", { name: "Review possible outage" }),
    ).toBeVisible();
});

test("an administrator checks evidence and records an edited, open outage", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    const outages: Schemas["IncidentListOutput"][] = [];
    await serveOutages(page, outages);
    let rows = [sustained, recovered];
    await serveCandidates(page, () => candidatePage(rows));
    await page.route(
        "**/plants/21/outage-candidates/2/confirm/",
        async (route) => {
            expect(route.request().headers()["x-csrftoken"]).toBe(
                "signed-token",
            );
            const values = route
                .request()
                .postDataJSON() as Schemas["OutageCandidateConfirm"];
            expect(values).toEqual({
                expected_revision: 1,
                kind: "grid",
                title: "Reduced grid export",
                notes: "",
                starts_at: "2026-07-14T06:00:00.000Z",
                ends_at: null,
                expected_return_on: null,
                effect: "plant_stopped",
                stations_out: [],
                available_dc_mw: null,
            });
            outages.push({
                ...activeOutage,
                kind: values.kind,
                title: values.title,
                starts_at: values.starts_at,
            });
            const saved = {
                ...sustained,
                revision: 2,
                review_status: "confirmed",
                incident_id: activeOutage.id,
                reviewed_at: now.toISOString(),
            } as const;
            rows = [saved, recovered];
            await route.fulfill({ json: answer("OutageCandidate", saved) });
        },
    );
    await openPlant(page, "Outages");

    const candidate = article(page, "Possible sustained underproduction");
    await expect(candidate.getByText("End undetermined")).toBeVisible();
    await expect(candidate.getByText("High priority")).toBeVisible();
    await expect(candidate.getByText("Provisional production")).toBeVisible();
    await expect(candidate.getByText("22.57 MWh")).toBeVisible();
    await expect(candidate.getByText("38.18 MWh")).toBeVisible();
    const energyWindow = candidate.getByText(/28 compared hours/);
    await expect(energyWindow).toBeVisible();
    await expect(energyWindow).toContainText(/2 Nov.*9 Nov/);
    await candidate.getByText("Evidence", { exact: true }).click();
    await expect(
        candidate.getByText("Real-time generation", { exact: false }),
    ).toBeVisible();
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await expect(
        candidate.getByRole("heading", { name: "Review possible outage" }),
    ).toBeFocused();
    await expect(
        page.getByRole("button", { name: "Report outage" }),
    ).toBeDisabled();
    await candidate.getByRole("button", { name: "Confirm as outage" }).click();
    const form = candidate.getByRole("region", { name: "Confirm as outage" });
    await expect(form.getByLabel("Type")).toHaveValue("other");
    await expect(form.getByLabel("End (optional)")).toHaveValue("");
    await expect(form.getByLabel("Effect")).toHaveValue("unknown");
    await form.getByLabel("Type").selectOption("grid");
    await form.getByLabel("Title").fill("Reduced grid export");
    await form.getByLabel("Start", { exact: true }).fill("2026-07-14T09:00");
    await form.getByLabel("Effect").selectOption("plant_stopped");
    expect(await accessibilityViolations(page, ".outage-candidates")).toEqual(
        [],
    );
    await form.getByRole("button", { name: "Record outage" }).click();
    await expect(
        page.getByText("Outage recorded from candidate."),
    ).toBeFocused();
    await expect(candidate).toHaveCount(0);
    await expect(
        page.getByRole("heading", { name: "Reduced grid export" }),
    ).toBeVisible();
});

test("an administrator records a possible outage with the default type and unknown effect", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await signIn(page);
    await page.clock.setFixedTime(now);
    await serveOutages(page, []);
    let row = sustained;
    await serveCandidates(page, () => candidatePage([row]));
    await page.route(
        "**/plants/21/outage-candidates/2/confirm/",
        async (route) => {
            row = {
                ...row,
                revision: 2,
                review_status: "confirmed",
                incident_id: activeOutage.id,
                reviewed_at: now.toISOString(),
            };
            await route.fulfill({ json: answer("OutageCandidate", row) });
        },
    );
    await openPlant(page, "Outages");

    const candidate = article(page, "Possible sustained underproduction");
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await candidate.getByRole("button", { name: "Confirm as outage" }).click();
    const form = candidate.getByRole("region", { name: "Confirm as outage" });
    const type = form.getByLabel("Type");
    await expect.soft(type).toHaveValue("other");
    await expect
        .soft(
            form.getByText(
                "Check the start and end times. Leave the end empty while the outage continues.",
                { exact: true },
            ),
        )
        .toBeVisible();
    await expect(
        type.locator("option").filter({ hasText: /^Choose an outage type\.$/ }),
    ).toHaveCount(0);
    await expect(type.locator("option:checked")).toHaveText("Other");
    await expect(form.getByLabel("Effect")).toHaveValue("unknown");
    await expect(form.getByLabel("End (optional)")).toHaveValue("");
    expect(await accessibilityViolations(page, ".outage-candidates")).toEqual(
        [],
    );
    const sent = page.waitForRequest(
        "**/plants/21/outage-candidates/2/confirm/",
    );
    await form.getByRole("button", { name: "Record outage" }).click();
    const request = await sent;
    expect(request.method()).toBe("POST");
    expect.soft(request.postDataJSON()).toEqual({
        expected_revision: 1,
        kind: "other",
        title: "Sustained underproduction",
        notes: "",
        starts_at: "2026-07-13T07:00:00.000Z",
        ends_at: null,
        expected_return_on: null,
        effect: "unknown",
        stations_out: [],
        available_dc_mw: null,
    });
    await expect(
        page.getByText("Outage recorded from candidate."),
    ).toBeFocused();
});

test("confirming an outage keeps the suggested start in the second occurrence of a repeated hour", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([{ ...region, timezone: "Europe/Berlin", plant }]),
            ),
        }),
    );
    await serveOutages(page, []);
    const starts = "2026-10-25T02:00:00.0+01:00";
    const ends = "2026-10-25T03:00:00Z";
    const row = {
        ...recovered,
        starts_at: starts,
        ends_at: ends,
        observed_through: ends,
        comparison_start: starts,
        comparison_end: ends,
        evidence_start: starts,
        evidence_end: ends,
    };
    await serveCandidates(page, () => candidatePage([row]));
    await page.route("**/plants/21/outage-candidates/1/confirm/", (route) =>
        route.fulfill({
            json: answer("OutageCandidate", {
                ...row,
                revision: 2,
                review_status: "confirmed",
                incident_id: activeOutage.id,
                reviewed_at: now.toISOString(),
            }),
        }),
    );
    await openPlant(page, "Outages");
    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await candidate.getByRole("button", { name: "Confirm as outage" }).click();
    const form = candidate.getByRole("region", { name: "Confirm as outage" });
    await expect(form.getByLabel("Start", { exact: true })).toHaveValue(
        "2026-10-25T02:00",
    );

    const sent = page.waitForRequest(
        "**/plants/21/outage-candidates/1/confirm/",
    );
    await form.getByRole("button", { name: "Record outage" }).click();
    expect((await sent).postDataJSON()).toMatchObject({
        starts_at: "2026-10-25T01:00:00.000Z",
    });
});

for (const { scenario, outages, recordedText } of [
    {
        scenario: "no outages are recorded",
        outages: [],
        recordedText: "No outages recorded.",
    },
    {
        scenario: "the only outage starts at the observation boundary",
        outages: [atBoundary],
        recordedText: atBoundary.title,
    },
]) {
    test(`the review omits Link when ${scenario}`, async ({ page }) => {
        await signIn(page);
        await page.clock.setFixedTime(now);
        await serveOutages(page, outages);
        await serveCandidates(page, () => candidatePage([recovered]));
        await openPlant(page, "Outages");
        await expect(
            page.getByText(recordedText, { exact: true }),
        ).toBeVisible();

        const candidate = article(page);
        await candidate
            .getByRole("button", { name: "Review", exact: true })
            .click();
        const choices = candidate.getByRole("region", {
            name: "Review possible outage",
        });
        await expect(
            choices.getByRole("button", { name: "Confirm as outage" }),
        ).toBeVisible();
        await expect(
            choices.getByRole("button", { name: "Reject candidate" }),
        ).toBeVisible();
        await expect
            .soft(
                choices.getByRole("button", {
                    name: "Link to recorded outage",
                }),
            )
            .toHaveCount(0);
        await expect(
            choices.getByText(
                "No recorded outage overlaps the observed period.",
            ),
        ).toHaveCount(0);
    });
}

test("the review omits Link and explains an unavailable outage list", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await page.route("**/plants/21/outages/", (route) =>
        route.fulfill({
            status: 503,
            json: errorBody("busy", "Service is busy."),
        }),
    );
    await serveCandidates(page, () => candidatePage([recovered]));
    await openPlant(page, "Outages");
    await expect(
        page.getByRole("alert").filter({ hasText: "Service is busy." }),
    ).toBeVisible();

    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    const choices = candidate.getByRole("region", {
        name: "Review possible outage",
    });
    await expect(
        choices.getByText("Recorded outages are currently unavailable."),
    ).toBeVisible();
    await expect(
        choices.getByRole("button", { name: "Link to recorded outage" }),
    ).toHaveCount(0);
});

test("an administrator can review and open the confirmation on a narrow Turkish screen", async ({
    page,
}) => {
    await page.setViewportSize({ width: 375, height: 812 });
    await signIn(page, { language: "tr" });
    await page.clock.setFixedTime(now);
    await serveOutages(page, []);
    await serveCandidates(page, () =>
        candidatePage([{ ...recovered, status: "ongoing", ends_at: null }]),
    );
    await openPlant(page, "Kesintiler");
    await expect(page.getByText("Kayıtlı kesinti yok.")).toBeVisible();

    const candidate = article(page, "Olası kısa süreli duruş");
    await candidate
        .getByRole("button", { name: "İncele", exact: true })
        .click();
    const choices = candidate.getByRole("region", {
        name: "Olası kesintiyi incele",
    });
    await expect(
        choices.getByRole("button", { name: "Kesinti olarak onayla" }),
    ).toBeVisible();
    await expect(
        choices.getByRole("button", { name: "Adayı reddet" }),
    ).toBeVisible();
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(375);
    await expect(
        choices.getByRole("button", { name: "Mevcut kesintiye bağla" }),
    ).toHaveCount(0);
    await expect(
        choices.getByText(
            "Gözlem aralığıyla çakışan kesinti kaydı bulunamadı.",
        ),
    ).toHaveCount(0);

    await choices
        .getByRole("button", { name: "Kesinti olarak onayla" })
        .click();
    const form = candidate.getByRole("region", {
        name: "Kesinti olarak onayla",
    });
    await expect(form.getByLabel("Tür").locator("option:checked")).toHaveText(
        "Diğer",
    );
    await expect(form.getByLabel("Etki").locator("option:checked")).toHaveText(
        "Etkisi bilinmiyor",
    );
    await expect(form.getByLabel("Bitiş (isteğe bağlı)")).toHaveValue("");
    await expect
        .soft(form.getByLabel("Başlık"))
        .toHaveValue("Kısa süreli duruş");
    await expect
        .soft(
            form.getByText(
                "Başlangıç ve bitiş saatlerini kontrol edin. Kesinti sürüyorsa bitişi boş bırakın.",
                { exact: true },
            ),
        )
        .toBeVisible();
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(375);
});

test("an administrator links only an overlapping recorded outage", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await serveOutages(page, [activeOutage, atBoundary]);
    let row = recovered;
    await serveCandidates(page, () => candidatePage([row]));
    await page.route(
        "**/plants/21/outage-candidates/1/link/",
        async (route) => {
            expect(route.request().postDataJSON()).toEqual({
                expected_revision: 1,
                incident_id: 51,
            });
            row = {
                ...row,
                revision: 2,
                review_status: "linked",
                incident_id: 51,
                reviewed_at: now.toISOString(),
            };
            await route.fulfill({ json: answer("OutageCandidate", row) });
        },
    );
    await openPlant(page, "Outages");
    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await candidate.getByRole("button", { name: "Close", exact: true }).click();
    await expect(
        candidate.getByRole("button", { name: "Review", exact: true }),
    ).toBeFocused();
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await candidate
        .getByRole("button", { name: "Link to recorded outage" })
        .click();
    const picker = candidate.getByLabel("Recorded outage", { exact: true });
    await expect(
        picker.getByRole("option", { name: /Later outage/ }),
    ).toHaveCount(0);
    await picker.selectOption("51");
    await candidate
        .getByRole("button", { name: "Link outage", exact: true })
        .click();
    await expect(
        page.getByText("Candidate linked to recorded outage."),
    ).toBeFocused();
    await expect(
        page.getByRole("heading", { name: activeOutage.title }),
    ).toBeVisible();
});

test("focus returns to the review heading when a refresh removes the focused Link choice", async ({
    page,
}) => {
    await signIn(page);
    const outages = [activeOutage];
    await serveOutages(page, outages);
    await serveCandidates(page, () => candidatePage([recovered]));
    await openPlant(page, "Outages");

    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    const heading = candidate.getByRole("heading", {
        name: "Review possible outage",
    });
    const link = candidate.getByRole("button", {
        name: "Link to recorded outage",
    });
    await expect(heading).toBeFocused();
    await expect(link).toBeEnabled();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Tab");
    await expect(link).toBeFocused();

    outages.length = 0;
    await page.clock.runFor(5_000);
    await focusWindow(page);
    await expect(page.getByText("No outages recorded.")).toBeVisible();
    await expect.soft(link).toHaveCount(0);
    await expect(heading).toBeFocused();
});

test("focus moves to Back to decisions when a refresh empties the open Link form", async ({
    page,
}) => {
    await signIn(page);
    const outages = [activeOutage];
    await serveOutages(page, outages);
    await serveCandidates(page, () => candidatePage([recovered]));
    const linkRequests: string[] = [];
    page.on("request", (request) => {
        if (request.url().endsWith("/outage-candidates/1/link/"))
            linkRequests.push(request.method());
    });
    await openPlant(page, "Outages");

    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await candidate
        .getByRole("button", { name: "Link to recorded outage" })
        .click();
    const submit = candidate.getByRole("button", {
        name: "Link outage",
        exact: true,
    });
    await submit.focus();
    await expect(submit).toBeFocused();

    outages.length = 0;
    await page.clock.runFor(5_000);
    await focusWindow(page);
    await expect(
        candidate.getByText("No recorded outage overlaps the observed period."),
    ).toBeVisible();
    await expect(submit).toHaveCount(0);
    await expect
        .soft(candidate.getByRole("button", { name: "Back to decisions" }))
        .toBeFocused();
    expect(linkRequests).toEqual([]);
});

test("focus goes to Close when the reviewer loses permission with Link focused", async ({
    page,
}) => {
    const session = await signIn(page);
    await serveOutages(page, [activeOutage]);
    await serveCandidates(page, () => candidatePage([recovered]));
    await openPlant(page, "Outages");

    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    const link = candidate.getByRole("button", {
        name: "Link to recorded outage",
    });
    await link.focus();
    await expect(link).toBeFocused();

    session.changeRole("viewer");
    await page.clock.runFor(120_001);
    await expect(
        candidate.getByText(
            "A workspace administrator can review this candidate.",
        ),
    ).toBeVisible();
    await expect(
        candidate.getByRole("button", { name: "Close" }),
    ).toBeFocused();
});

test("a stale decision requires reviewing the current candidate before resubmitting", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await serveOutages(page, []);
    let row = recovered;
    await serveCandidates(page, () => candidatePage([row]));
    let allowAnswer: () => void = () => {};
    const waitForAnswer = new Promise<void>((resolve) => {
        allowAnswer = resolve;
    });
    await page.route(
        "**/plants/21/outage-candidates/1/reject/",
        async (route) => {
            const body = route
                .request()
                .postDataJSON() as Schemas["OutageCandidateReject"];
            expect(body.reason).toBe("Checked meter logs");
            if (row.revision === 1) {
                expect(body.expected_revision).toBe(1);
                await waitForAnswer;
                row = { ...row, revision: 2, priority: "red", status: "stale" };
                await route.fulfill({
                    status: 409,
                    json: answer("OutageCandidateConflict", {
                        ...errorBody(
                            "outage_candidate_changed",
                            "This candidate changed.",
                        ),
                        current: row,
                    }),
                });
                return;
            }
            expect(body.expected_revision).toBe(2);
            row = {
                ...row,
                revision: 3,
                review_status: "rejected",
                decision_reason: body.reason ?? "",
                reviewed_at: now.toISOString(),
            };
            await route.fulfill({ json: answer("OutageCandidate", row) });
        },
    );
    await openPlant(page, "Outages");
    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await candidate.getByRole("button", { name: "Reject candidate" }).click();
    const form = candidate.getByRole("region", { name: "Reject candidate" });
    const reason = form.getByLabel("Reason (optional)");
    await reason.fill("Checked meter logs");
    await form.getByRole("button", { name: "Reject candidate" }).click();
    await expect(form.getByRole("button", { name: "Saving…" })).toBeDisabled();
    await expect(form.getByRole("button", { name: "Close" })).toBeDisabled();
    allowAnswer();
    await expect(
        candidate.getByText("Evidence out of date", { exact: true }),
    ).toBeVisible();
    await expect(
        form.getByText(/The evidence changed while you were reviewing/),
    ).toBeVisible();
    await expect(
        form.getByRole("button", { name: "Reject candidate" }),
    ).toHaveCount(0);
    await expect(reason).toHaveValue("Checked meter logs");
    await form.getByRole("button", { name: "Use updated evidence" }).click();
    await form.getByRole("button", { name: "Reject candidate" }).click();
    await expect(page.getByText("Candidate rejected.")).toBeFocused();
});

const vanished = {
    en: {
        tab: "Outages",
        panel: "Possible outages",
        candidate: "Possible short stop",
        review: "Review",
        reject: "Reject candidate",
        reason: "Reason (optional)",
        gone: "This possible outage is no longer listed.",
        checking: "Past days are being checked for possible outages.",
    },
    tr: {
        tab: "Kesintiler",
        panel: "Olası kesintiler",
        candidate: "Olası kısa süreli duruş",
        review: "İncele",
        reject: "Adayı reddet",
        reason: "Gerekçe (isteğe bağlı)",
        gone: "Bu olası kesinti artık listede yok.",
        checking: "Geçmiş günler olası kesintiler için kontrol ediliyor.",
    },
} as const;

for (const language of ["en", "tr"] as const) {
    const copy = vanished[language];
    for (const last of [false, true]) {
        test(`a decision on a possible outage that is no longer listed ends in a notice in ${language}${last ? " when it was the last one" : ""}`, async ({
            page,
        }) => {
            await signIn(page, { language });
            await page.clock.setFixedTime(now);
            await serveOutages(page, []);
            let rows = last ? [recovered] : [recovered, sustained];
            await serveCandidates(page, () => candidatePage(rows));
            let decisions = 0;
            await page.route(
                "**/plants/21/outage-candidates/1/reject/",
                async (route) => {
                    decisions++;
                    rows = rows.filter((row) => row.id !== recovered.id);
                    await route.fulfill({
                        status: 404,
                        json: errorBody("not_found", "Not found."),
                    });
                },
            );
            await openPlant(page, copy.tab);
            const candidate = article(page, copy.candidate);
            await candidate
                .getByRole("button", { name: copy.review, exact: true })
                .click();
            await candidate.getByRole("button", { name: copy.reject }).click();
            const form = candidate.getByRole("region", { name: copy.reject });
            await form.getByLabel(copy.reason).fill("Checked meter logs");
            await form.getByRole("button", { name: copy.reject }).click();
            await expect(page.getByText(copy.gone)).toBeFocused();
            await expect(candidate).toHaveCount(0);
            await expect(
                page.getByRole("region", { name: copy.reject }),
            ).toHaveCount(0);
            await expect(
                page.getByRole("region", { name: copy.panel }),
            ).toBeVisible();
            expect(decisions).toBe(1);
        });
    }

    test(`while past days are checked the cards stay listed without review in ${language}`, async ({
        page,
    }) => {
        await signIn(page, { language });
        await page.clock.setFixedTime(now);
        await serveOutages(page, []);
        await serveCandidates(page, () =>
            candidatePage([recovered], "pending"),
        );
        await openPlant(page, copy.tab);
        const panel = page.getByRole("region", { name: copy.panel });
        await expect(panel.getByText(copy.checking)).toBeVisible();
        await expect(article(page, copy.candidate)).toBeVisible();
        await expect(
            panel.getByRole("button", { name: copy.review, exact: true }),
        ).toHaveCount(0);
    });

    test(`a review open when past days start being checked closes in ${language}`, async ({
        page,
    }) => {
        await signIn(page, { language });
        await page.clock.setFixedTime(now);
        await serveOutages(page, []);
        let status: Schemas["OutageCandidatePage"]["data_status"] = "available";
        await serveCandidates(page, () => candidatePage([recovered], status));
        let decisions = 0;
        await page.route(
            "**/plants/21/outage-candidates/1/reject/",
            async (route) => {
                decisions++;
                status = "pending";
                await route.fulfill({
                    status: 409,
                    json: answer("OutageCandidateConflict", {
                        ...errorBody(
                            "outage_candidate_changed",
                            "This candidate changed.",
                        ),
                        current: recovered,
                    }),
                });
            },
        );
        await openPlant(page, copy.tab);
        const candidate = article(page, copy.candidate);
        await candidate
            .getByRole("button", { name: copy.review, exact: true })
            .click();
        await candidate.getByRole("button", { name: copy.reject }).click();
        const form = candidate.getByRole("region", { name: copy.reject });
        await form.getByLabel(copy.reason).fill("Checked meter logs");
        await form.getByRole("button", { name: copy.reject }).click();
        const panel = page.getByRole("region", { name: copy.panel });
        await expect(
            panel.getByRole("heading", { name: copy.panel }),
        ).toBeFocused();
        await expect(form).toHaveCount(0);
        await expect(panel.getByText(copy.checking)).toBeVisible();
        await expect(candidate).toBeVisible();
        await expect(
            panel.getByRole("button", { name: copy.review, exact: true }),
        ).toHaveCount(0);
        expect(decisions).toBe(1);
    });
}

test("a link refused for a cancelled outage keeps the form and refreshes the choices", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    const second = { ...activeOutage, id: 53, title: "Second outage" };
    const outages = [activeOutage, second];
    await serveOutages(page, outages);
    await serveCandidates(page, () => candidatePage([recovered]));
    let outageReads = 0;
    page.on("request", (request) => {
        if (
            request.method() === "GET" &&
            new URL(request.url()).pathname.endsWith("/plants/21/outages/")
        )
            outageReads++;
    });
    await page.route(
        "**/plants/21/outage-candidates/1/link/",
        async (route) => {
            outages[0] = { ...activeOutage, status: "cancelled" };
            await route.fulfill({
                status: 404,
                json: errorBody("not_found", "Not found."),
            });
        },
    );
    await openPlant(page, "Outages");
    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await candidate
        .getByRole("button", { name: "Link to recorded outage" })
        .click();
    const form = candidate.getByRole("region", {
        name: "Link to recorded outage",
    });
    const picker = form.getByLabel("Recorded outage", { exact: true });
    await picker.selectOption("51");
    const readsBefore = outageReads;
    await form
        .getByRole("button", { name: "Link outage", exact: true })
        .click();
    await expect.poll(() => outageReads).toBeGreaterThan(readsBefore);
    await expect(
        picker.getByRole("option", { name: /Inverter disconnected/ }),
    ).toHaveCount(0);
    await expect(
        picker.getByRole("option", { name: /Second outage/ }),
    ).toHaveCount(1);
    await expect(
        form.getByRole("button", { name: "Link outage", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("This possible outage is no longer listed."),
    ).toHaveCount(0);
});

test("a viewer reads Turkish candidate evidence on a narrow screen without decision controls", async ({
    page,
}) => {
    await page.setViewportSize({ width: 375, height: 812 });
    await signIn(page, { language: "tr", role: "viewer" });
    await page.clock.setFixedTime(now);
    await serveOutages(page, []);
    await serveCandidates(page, () =>
        candidatePage([sustained, recovered], "missing_production"),
    );
    await openPlant(page, "Kesintiler");
    const panel = page.getByRole("region", { name: "Olası kesintiler" });
    await expect(
        panel.getByText(
            "Otomatik kesinti tespiti için yakın tarihli üretim ölçümü gerekiyor.",
        ),
    ).toBeVisible();
    const candidate = article(page, "Olası uzun süreli üretim düşüşü");
    await expect(candidate.getByText("Yüksek öncelik")).toBeVisible();
    await expect(candidate.getByText("Geçici üretim verisi")).toBeVisible();
    await expect(candidate.getByText("Bitiş belirlenemedi")).toBeVisible();
    await expect(candidate.getByText(/28 saat karşılaştırıldı/)).toBeVisible();
    await candidate.getByText("Dayanak veriler", { exact: true }).click();
    await expect(candidate.getByText("Üretim verisinin kaynağı")).toBeVisible();
    await expect(
        candidate.getByText("Gerçek zamanlı üretim", { exact: false }),
    ).toBeVisible();
    await expect(candidate.getByText("Beklenen enerjinin kaynağı")).toHaveCount(
        0,
    );
    await expect(candidate).not.toHaveText(weatherName);
    await expect(panel.getByRole("button", { name: "İncele" })).toHaveCount(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(375);
    expect(await accessibilityViolations(page, ".outage-candidates")).toEqual(
        [],
    );
});

const referenceNotice = {
    en: {
        tab: "Outages",
        panel: "Possible outages",
        candidate: "Possible short stop",
        evidence: "Evidence",
        sourceLabel: "Expected energy source",
        reference_unverified:
            "Automatic outage detection is on hold until Pyracast has checked the expected energy for this plant.",
        missing_reference:
            "Expected energy could not be calculated for some recent hours.",
    },
    tr: {
        tab: "Kesintiler",
        panel: "Olası kesintiler",
        candidate: "Olası kısa süreli duruş",
        evidence: "Dayanak veriler",
        sourceLabel: "Beklenen enerjinin kaynağı",
        reference_unverified:
            "Pyracast bu santralin beklenen enerjisini kontrol edene kadar otomatik kesinti tespiti beklemede.",
        missing_reference:
            "Son saatlerin bazıları için beklenen enerji hesaplanamadı.",
    },
} as const;

for (const language of ["en", "tr"] as const) {
    const copy = referenceNotice[language];
    for (const status of [
        "reference_unverified",
        "missing_reference",
    ] as const) {
        test(`outage notice ${status} keeps earlier evidence visible in ${language}`, async ({
            page,
        }) => {
            await signIn(page, { language });
            await page.clock.setFixedTime(now);
            await serveOutages(page, []);
            await serveCandidates(page, () =>
                candidatePage([recovered], status),
            );

            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            await expect(panel.getByText(copy[status])).toBeVisible();
            const priorCandidate = article(page, copy.candidate);
            await expect(priorCandidate).toBeVisible();
            await priorCandidate
                .getByText(copy.evidence, { exact: true })
                .click();
            await expect(
                priorCandidate.getByText(copy.sourceLabel),
            ).toHaveCount(0);
            await expect(priorCandidate).not.toHaveText(weatherName);
        });
    }
}

test("a failed candidate read can be retried and a healthy empty result leaves the ordinary ledger", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await serveOutages(page, []);
    let reads = 0;
    await page.route("**/plants/21/outage-candidates/", (route) => {
        reads++;
        return reads === 1
            ? route.fulfill({
                  status: 503,
                  json: errorBody(
                      "busy",
                      "Outage detection is temporarily unavailable.",
                  ),
              })
            : route.fulfill({ json: candidatePage([]) });
    });
    await openPlant(page, "Outages");
    const panel = page.getByRole("region", { name: "Possible outages" });
    await expect(
        panel.getByText("Outage detection is temporarily unavailable."),
    ).toBeVisible();
    await panel.getByRole("button", { name: "Try again" }).click();
    await expect(panel).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Report outage" }),
    ).toBeEnabled();
    await expect(page.getByText("No outages recorded.")).toBeVisible();
});

const recordedOutage = {
    en: {
        forecastTab: "Forecast",
        status: "Automatic outage detection does not check recent hours covered by a recorded outage.",
        lastUsable: "Checked up to 9 Nov 2026, 13:00 (UTC+3).",
        loading: "Checking for possible outages…",
        noOutages: "No outages recorded.",
        endOutage: "End outage",
        retry: "Try again",
        refreshFailed: "Could not refresh",
        network:
            "Pyracast could not be reached. Check your connection and try again.",
    },
    tr: {
        forecastTab: "Tahmin",
        status: "Otomatik kesinti tespiti, kayıtlı bir kesintinin kapsadığı son saatleri kontrol etmiyor.",
        lastUsable:
            "9 Kasım 2026, 13:00 (UTC+3) tarihine kadar kontrol edildi.",
        loading: "Olası kesintiler kontrol ediliyor…",
        noOutages: "Kayıtlı kesinti yok.",
        endOutage: "Kesintiyi sonlandır",
        retry: "Tekrar dene",
        refreshFailed: "Yenilenemedi",
        network:
            "Pyracast'e ulaşılamadı. Bağlantınızı kontrol edip tekrar deneyin.",
    },
} as const;

function gate() {
    let open: () => void = () => {};
    const wait = new Promise<void>((resolve) => {
        open = resolve;
    });
    return { wait, open };
}

for (const language of ["en", "tr"] as const) {
    const copy = vanished[language];
    const outageCopy = recordedOutage[language];
    for (const width of [360, 1280]) {
        test(`a recorded outage that keeps recent hours from being checked is named in ${language} at ${width} px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 800 });
            await signIn(page, { language });
            await page.clock.setFixedTime(now);
            await serveOutages(page, []);
            let markRequested: () => void = () => {};
            const requested = new Promise<void>((resolve) => {
                markRequested = resolve;
            });
            let allowAnswer: () => void = () => {};
            const waitForAnswer = new Promise<void>((resolve) => {
                allowAnswer = resolve;
            });
            let reads = 0;
            await page.route(
                "**/plants/21/outage-candidates/",
                async (route) => {
                    reads++;
                    if (reads === 1) {
                        markRequested();
                        await waitForAnswer;
                    }
                    await route.fulfill({
                        json: candidatePage([recovered], "recorded_outage"),
                    });
                },
            );
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            await requested;
            await expect(page.getByText(outageCopy.noOutages)).toBeVisible();
            await expect(panel).toHaveCount(0);
            allowAnswer();
            await expect(panel.getByText(outageCopy.status)).toBeVisible();
            await expect(panel.getByText(outageCopy.lastUsable)).toBeVisible();
            await expect(article(page, copy.candidate)).toBeVisible();
            await expect(
                panel.getByRole("button", { name: copy.review, exact: true }),
            ).toBeVisible();
            expect(
                await accessibilityViolations(page, ".outage-candidates"),
            ).toEqual([]);
        });

        for (const { label, status } of [
            {
                label: "a recorded outage",
                status: "recorded_outage" as const,
            },
            {
                label: "an available check",
                status: "available" as const,
            },
        ]) {
            test(`${label} with nothing to review hides the possible outages panel in ${language} at ${width} px`, async ({
                page,
            }) => {
                await page.setViewportSize({ width, height: 800 });
                await signIn(page, { language });
                await serveOutages(page, [activeOutage]);
                let reads = 0;
                let markRequested: () => void = () => {};
                const requested = new Promise<void>((resolve) => {
                    markRequested = resolve;
                });
                let allowAnswer: () => void = () => {};
                const waitForAnswer = new Promise<void>((resolve) => {
                    allowAnswer = resolve;
                });
                await page.route(
                    "**/plants/21/outage-candidates/",
                    async (route) => {
                        reads++;
                        if (reads === 1) {
                            markRequested();
                            await waitForAnswer;
                        }
                        await route.fulfill({
                            json: candidatePage([], status),
                        });
                    },
                );
                await openPlant(page, copy.tab);
                const panel = page.getByRole("region", { name: copy.panel });
                const endOutage = page.getByRole("button", {
                    name: outageCopy.endOutage,
                    exact: true,
                });
                await requested;
                await expect(page.getByText(activeOutage.title)).toBeVisible();
                await expect(endOutage).toBeVisible();
                await expect(panel).toHaveCount(0);
                const before = await endOutage.boundingBox();
                expect(before).not.toBeNull();
                const firstResponse = page.waitForResponse(
                    "**/plants/21/outage-candidates/",
                );
                allowAnswer();
                await firstResponse;
                await page.clock.runFor(125_000);
                await expect.poll(() => reads).toBeGreaterThanOrEqual(2);
                await expect(panel).toHaveCount(0);
                await expect(page.getByText(activeOutage.title)).toBeVisible();
                await expect(endOutage).toBeVisible();
                expect(await endOutage.boundingBox()).toEqual(before);
            });
        }

        test(`a failed first candidate read shows the error and retry in ${language} at ${width} px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 800 });
            await signIn(page, { language });
            await page.clock.setFixedTime(now);
            await serveOutages(page, [activeOutage]);
            let reads = 0;
            let markRequested: () => void = () => {};
            const requested = new Promise<void>((resolve) => {
                markRequested = resolve;
            });
            let allowAnswer: () => void = () => {};
            const waitForAnswer = new Promise<void>((resolve) => {
                allowAnswer = resolve;
            });
            await page.route(
                "**/plants/21/outage-candidates/",
                async (route) => {
                    reads++;
                    if (reads === 1) {
                        markRequested();
                        await waitForAnswer;
                        await route.fulfill({
                            status: 503,
                            json: errorBody(
                                "busy",
                                "Outage detection is temporarily unavailable.",
                            ),
                        });
                        return;
                    }
                    await route.fulfill({
                        status: 503,
                        json: errorBody(
                            "busy",
                            "Outage detection is still unavailable.",
                        ),
                    });
                },
            );
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            await requested;
            await expect(page.getByText(activeOutage.title)).toBeVisible();
            await expect(panel).toHaveCount(0);
            allowAnswer();
            await expect(panel.getByRole("alert")).toContainText(
                "Outage detection is temporarily unavailable.",
            );
            const retry = panel.getByRole("button", {
                name: outageCopy.retry,
                exact: true,
            });
            await expect(retry).toBeVisible();
            expect(
                await accessibilityViolations(page, ".outage-candidates"),
            ).toEqual([]);
            await retry.click();
            await expect(panel.getByRole("alert")).toContainText(
                "Outage detection is still unavailable.",
            );
            await expect(retry).toBeVisible();
        });

        test(`a failed automatic refresh after an empty recorded outage read keeps the panel hidden in ${language} at ${width} px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 800 });
            await signIn(page, { language });
            await serveOutages(page, [activeOutage]);
            let reads = 0;
            await page.route("**/plants/21/outage-candidates/", (route) => {
                reads++;
                return reads === 1
                    ? route.fulfill({
                          json: candidatePage([], "recorded_outage"),
                      })
                    : route.abort("internetdisconnected");
            });
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            await expect(page.getByText(activeOutage.title)).toBeVisible();
            await expect.poll(() => reads).toBeGreaterThanOrEqual(1);
            await page.clock.runFor(125_000);
            await expect.poll(() => reads).toBeGreaterThanOrEqual(2);
            await page.clock.runFor(125_000);
            await expect.poll(() => reads).toBeGreaterThanOrEqual(3);
            await expect(panel).toHaveCount(0);
            await expect(page.getByText(activeOutage.title)).toBeVisible();
            await expect(
                page.getByRole("button", {
                    name: outageCopy.endOutage,
                    exact: true,
                }),
            ).toBeVisible();
        });

        test(`a failed automatic refresh after a listed candidate keeps the list with an alert in ${language} at ${width} px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 800 });
            await signIn(page, { language });
            await serveOutages(page, [activeOutage]);
            let reads = 0;
            await page.route("**/plants/21/outage-candidates/", (route) => {
                reads++;
                return reads === 1
                    ? route.fulfill({
                          json: candidatePage([recovered], "recorded_outage"),
                      })
                    : route.abort("internetdisconnected");
            });
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            const candidate = article(page, copy.candidate);
            await expect(candidate).toBeVisible();
            await expect(panel.getByText(outageCopy.status)).toBeVisible();
            await page.clock.runFor(125_000);
            const alert = panel.getByRole("alert");
            await expect(alert).toContainText(outageCopy.refreshFailed);
            await expect(alert).toContainText(outageCopy.network);
            await expect(
                alert.getByRole("button", {
                    name: outageCopy.retry,
                    exact: true,
                }),
            ).toBeVisible();
            await expect(candidate).toBeVisible();
            expect(
                await accessibilityViolations(page, ".outage-candidates"),
            ).toEqual([]);
        });

        test(`while past days are checked no review is offered in ${language} at ${width} px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 800 });
            await signIn(page, { language });
            await page.clock.setFixedTime(now);
            await serveOutages(page, []);
            await serveCandidates(page, () =>
                candidatePage([recovered], "pending"),
            );
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            await expect(panel.getByText(copy.checking)).toBeVisible();
            await expect(
                panel.getByRole("button", { name: copy.review, exact: true }),
            ).toHaveCount(0);
            expect(
                await accessibilityViolations(page, ".outage-candidates"),
            ).toEqual([]);
        });

        test(`a retry after a failed first candidate read keeps the panel present until a second failure in ${language} at ${width} px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 800 });
            await signIn(page, { language });
            await page.clock.setFixedTime(now);
            await serveOutages(page, [activeOutage]);
            const firstRequested = gate();
            const allowFirst = gate();
            const retryRequested = gate();
            const allowRetry = gate();
            let phase: "first" | "retry" | "done" = "first";
            await page.route(
                "**/plants/21/outage-candidates/",
                async (route) => {
                    if (phase === "first") {
                        firstRequested.open();
                        await allowFirst.wait;
                        await route.fulfill({
                            status: 503,
                            json: errorBody(
                                "busy",
                                "Outage detection is temporarily unavailable.",
                            ),
                        });
                        return;
                    }
                    if (phase === "retry") {
                        phase = "done";
                        retryRequested.open();
                        await allowRetry.wait;
                    }
                    await route.fulfill({
                        status: 503,
                        json: errorBody(
                            "busy",
                            "Outage detection is still unavailable.",
                        ),
                    });
                },
            );
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            const endOutage = page.getByRole("button", {
                name: outageCopy.endOutage,
                exact: true,
            });
            await firstRequested.wait;
            await expect(endOutage).toBeVisible();
            await expect(panel).toHaveCount(0);
            const whileHidden = await endOutage.boundingBox();
            expect(whileHidden).not.toBeNull();
            allowFirst.open();
            await expect(panel.getByRole("alert")).toContainText(
                "Outage detection is temporarily unavailable.",
            );
            const retry = panel.getByRole("button", {
                name: outageCopy.retry,
                exact: true,
            });
            await expect(retry).toBeVisible();
            phase = "retry";
            await retry.click();
            await retryRequested.wait;
            await expect(panel.getByRole("status")).toHaveText(
                outageCopy.loading,
            );
            await expect(panel).toBeVisible();
            const duringRetry = await endOutage.boundingBox();
            expect(duringRetry).not.toBeNull();
            expect(duringRetry!.y).toBeGreaterThan(whileHidden!.y);
            allowRetry.open();
            await expect(panel.getByRole("alert")).toContainText(
                "Outage detection is still unavailable.",
            );
            await expect(retry).toBeVisible();
        });

        test(`a retry after a failed first candidate read keeps the panel present until an empty hideable answer in ${language} at ${width} px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 800 });
            await signIn(page, { language });
            await page.clock.setFixedTime(now);
            await serveOutages(page, [activeOutage]);
            const firstRequested = gate();
            const allowFirst = gate();
            const retryRequested = gate();
            const allowRetry = gate();
            let phase: "first" | "retry" | "done" = "first";
            await page.route(
                "**/plants/21/outage-candidates/",
                async (route) => {
                    if (phase === "first") {
                        firstRequested.open();
                        await allowFirst.wait;
                        await route.fulfill({
                            status: 503,
                            json: errorBody(
                                "busy",
                                "Outage detection is temporarily unavailable.",
                            ),
                        });
                        return;
                    }
                    if (phase === "retry") {
                        phase = "done";
                        retryRequested.open();
                        await allowRetry.wait;
                    }
                    await route.fulfill({
                        json: candidatePage([], "recorded_outage"),
                    });
                },
            );
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            const endOutage = page.getByRole("button", {
                name: outageCopy.endOutage,
                exact: true,
            });
            await firstRequested.wait;
            await expect(endOutage).toBeVisible();
            await expect(panel).toHaveCount(0);
            const whileHidden = await endOutage.boundingBox();
            expect(whileHidden).not.toBeNull();
            allowFirst.open();
            await expect(panel.getByRole("alert")).toContainText(
                "Outage detection is temporarily unavailable.",
            );
            phase = "retry";
            await panel
                .getByRole("button", { name: outageCopy.retry, exact: true })
                .click();
            await retryRequested.wait;
            await expect(panel.getByRole("status")).toHaveText(
                outageCopy.loading,
            );
            await expect(panel).toBeVisible();
            const duringRetry = await endOutage.boundingBox();
            expect(duringRetry).not.toBeNull();
            expect(duringRetry!.y).toBeGreaterThan(whileHidden!.y);
            allowRetry.open();
            await expect(panel).toHaveCount(0);
            await expect(endOutage).toBeVisible();
            expect(await endOutage.boundingBox()).toEqual(whileHidden);
        });

        test(`a poll after a failed first candidate read keeps the panel present in ${language} at ${width} px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 800 });
            await signIn(page, { language });
            await serveOutages(page, [activeOutage]);
            const pollRequested = gate();
            const allowPoll = gate();
            let phase: "first" | "poll" | "done" = "first";
            await page.route(
                "**/plants/21/outage-candidates/",
                async (route) => {
                    if (phase === "first") {
                        await route.fulfill({
                            status: 503,
                            json: errorBody(
                                "busy",
                                "Outage detection is temporarily unavailable.",
                            ),
                        });
                        return;
                    }
                    if (phase === "poll") {
                        phase = "done";
                        pollRequested.open();
                        await allowPoll.wait;
                    }
                    await route.fulfill({
                        status: 503,
                        json: errorBody(
                            "busy",
                            "Outage detection is still unavailable.",
                        ),
                    });
                },
            );
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            await expect(panel.getByRole("alert")).toContainText(
                "Outage detection is temporarily unavailable.",
            );
            phase = "poll";
            await page.clock.runFor(125_000);
            await pollRequested.wait;
            await expect(panel.getByRole("status")).toHaveText(
                outageCopy.loading,
            );
            await expect(panel).toBeVisible();
            allowPoll.open();
            await expect(panel.getByRole("alert")).toContainText(
                "Outage detection is still unavailable.",
            );
            await expect(
                panel.getByRole("button", {
                    name: outageCopy.retry,
                    exact: true,
                }),
            ).toBeVisible();
        });

        test(`regaining window focus after a failed first candidate read keeps the panel present in ${language} at ${width} px`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 800 });
            await signIn(page, { language });
            await serveOutages(page, [activeOutage]);
            const focusRequested = gate();
            const allowFocus = gate();
            let phase: "first" | "focus" | "done" = "first";
            await page.route(
                "**/plants/21/outage-candidates/",
                async (route) => {
                    if (phase === "first") {
                        await route.fulfill({
                            status: 503,
                            json: errorBody(
                                "busy",
                                "Outage detection is temporarily unavailable.",
                            ),
                        });
                        return;
                    }
                    if (phase === "focus") {
                        phase = "done";
                        focusRequested.open();
                        await allowFocus.wait;
                    }
                    await route.fulfill({
                        status: 503,
                        json: errorBody(
                            "busy",
                            "Outage detection is still unavailable.",
                        ),
                    });
                },
            );
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            await expect(panel.getByRole("alert")).toContainText(
                "Outage detection is temporarily unavailable.",
            );
            phase = "focus";
            await page.clock.runFor(5_000);
            await focusWindow(page);
            await focusRequested.wait;
            await expect(panel.getByRole("status")).toHaveText(
                outageCopy.loading,
            );
            await expect(panel).toBeVisible();
            allowFocus.open();
            await expect(panel.getByRole("alert")).toContainText(
                "Outage detection is still unavailable.",
            );
            await expect(
                panel.getByRole("button", {
                    name: outageCopy.retry,
                    exact: true,
                }),
            ).toBeVisible();
        });
    }

    test(`returning to outages with a cached failure hides the panel until the new read answers in ${language}`, async ({
        page,
    }) => {
        await signIn(page, { language });
        await page.clock.setFixedTime(now);
        await serveOutages(page, [activeOutage]);
        const returnRequested = gate();
        const allowReturn = gate();
        let phase: "first" | "return" | "done" = "first";
        await page.route("**/plants/21/outage-candidates/", async (route) => {
            if (phase === "first") {
                await route.fulfill({
                    status: 503,
                    json: errorBody(
                        "busy",
                        "Outage detection is temporarily unavailable.",
                    ),
                });
                return;
            }
            if (phase === "return") {
                phase = "done";
                returnRequested.open();
                await allowReturn.wait;
            }
            await route.fulfill({
                status: 503,
                json: errorBody(
                    "busy",
                    "Outage detection is still unavailable.",
                ),
            });
        });
        await openPlant(page, copy.tab);
        const panel = page.getByRole("region", { name: copy.panel });
        await expect(panel.getByRole("alert")).toContainText(
            "Outage detection is temporarily unavailable.",
        );
        const forecastTab = page.getByRole("button", {
            name: outageCopy.forecastTab,
            exact: true,
        });
        await forecastTab.click();
        await expect(forecastTab).toHaveAttribute("aria-current", "page");
        await expect(panel).toHaveCount(0);
        phase = "return";
        await page.getByRole("button", { name: copy.tab, exact: true }).click();
        await returnRequested.wait;
        await expect(page.getByText(activeOutage.title)).toBeVisible();
        await expect(panel).toHaveCount(0);
        allowReturn.open();
        await expect(panel.getByRole("alert")).toContainText(
            "Outage detection is still unavailable.",
        );
    });
}

test("confirming an ongoing candidate as partial offers an optional expected return day and hides it when ended or full", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    const outages: Schemas["IncidentListOutput"][] = [];
    await serveOutages(page, outages);
    let rows = [sustained];
    const submitted: Schemas["OutageCandidateConfirm"][] = [];
    await serveCandidates(page, () => candidatePage(rows));
    await page.route(
        "**/plants/21/outage-candidates/2/confirm/",
        async (route) => {
            const values = route
                .request()
                .postDataJSON() as Schemas["OutageCandidateConfirm"];
            submitted.push(values);
            const openPartial =
                values.ends_at == null &&
                (values.effect === "reduced_capacity" ||
                    values.effect === "stations_out");
            outages.push({
                ...activeOutage,
                kind: values.kind,
                title: values.title,
                starts_at: values.starts_at,
                ends_at: values.ends_at ?? null,
                expected_return_on: values.expected_return_on ?? null,
                effect: values.effect,
                stations_out: values.stations_out ?? [],
                available_dc_mw: values.available_dc_mw ?? null,
                open_loss_question: openPartial ? "still_so" : null,
                open_loss_next_ask_on: null,
                open_loss_answer_id: null,
            });
            rows = [
                {
                    ...sustained,
                    revision: 2,
                    review_status: "confirmed",
                    incident_id: activeOutage.id,
                    reviewed_at: now.toISOString(),
                },
            ];
            await route.fulfill({ json: answer("OutageCandidate", rows[0]!) });
        },
    );
    await openPlant(page, "Outages");

    const candidate = article(page, "Possible sustained underproduction");
    await candidate
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await candidate
        .getByRole("button", { name: "Confirm as outage", exact: true })
        .click();
    const form = candidate.getByRole("region", { name: "Confirm as outage" });
    const effect = form.getByLabel("Effect");
    const expectedField = form.getByLabel("Expected back on (if known)", {
        exact: true,
    });
    // Wait for the candidate confirmation form and its effect field before checking absence.
    await expect(form).toBeVisible();
    await expect(effect).toHaveValue("unknown");
    await expect(expectedField).toHaveCount(0);

    // Shown for ongoing partial effect with its own help line; hides when end date is filled and restores draft when cleared.
    await effect.selectOption("reduced_capacity");
    await expect(expectedField).toBeVisible();
    await expect(expectedField).toHaveAttribute("min", "2026-07-14");
    await expect(expectedField).not.toHaveAttribute("max");
    await expect(expectedField).toHaveAccessibleDescription(
        "We ask on this day whether it is back. Forecasts count the loss until the return is recorded.",
    );
    await expectedField.fill("2026-12-20");

    const backField = form.getByLabel("First day back in service (optional)", {
        exact: true,
    });
    await backField.fill("2026-11-09");
    await expect(expectedField).toHaveCount(0);
    await backField.fill("");
    await expect(expectedField).toHaveValue("2026-12-20");

    await effect.selectOption("plant_stopped");
    await expect(expectedField).toHaveCount(0);
    await effect.selectOption("reduced_capacity");
    await expect(expectedField).toHaveValue("2026-12-20");

    await form.getByLabel("Panel capacity still in service (MWp)").fill("4");
    await form
        .getByRole("button", { name: "Record outage", exact: true })
        .click();
    await expect(
        page.getByText("Outage recorded from candidate."),
    ).toBeFocused();
    expect(submitted).toHaveLength(1);
    expect(submitted[0]).toMatchObject({
        effect: "reduced_capacity",
        ends_at: null,
        expected_return_on: "2026-12-20",
        available_dc_mw: 4,
    });
    const questionsRegion = page.getByRole("region", {
        name: "Open loss records",
        exact: true,
    });
    await expect(
        questionsRegion.getByText(
            "Panel capacity in service is recorded as 4 MWp since 13 Jul 2026. Still so?",
            { exact: true },
        ),
    ).toBeVisible();
    const recordCard = page
        .locator("article.provenance")
        .filter({ hasText: "Expected back on: 20 Dec 2026" });
    await expect(recordCard).toBeVisible();
    await expect(
        recordCard.getByRole("button", { name: "Edit outage", exact: true }),
    ).toBeVisible();
    await expect(
        recordCard.getByRole("button", {
            name: "Back in service",
            exact: true,
        }),
    ).toHaveCount(0);
    await expect(recordCard.getByText(/^Confirmed as still so\./)).toHaveCount(
        0,
    );
});
