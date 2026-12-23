import {
    comparisonHour,
    hourlyComparison,
    mockHourlyComparison,
} from "./support/forecast-series";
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
import { readsApplied, trackReads } from "./support/session";
import { answer, paged, plant, region } from "./support/workspace";
import type { components } from "../src/lib/schema";

type Schemas = components["schemas"];
type Candidate = Schemas["OutageCandidate"];
const candidatesPath = "/api/tenants/1/regions/11/plants/21/outage-candidates/";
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
    actual_mwh: 0.12,
    expected_mwh: 2.2,
    severity: 0.945,
    evidence_start: "2026-11-09T07:00:00Z",
    evidence_end: "2026-11-09T11:00:00Z",
    incident_id: null,
    reviewed_at: null,
    decision_reason: "",
};

const ongoing: Candidate = {
    ...recovered,
    id: 2,
    kind: "short_stop",
    status: "ongoing",
    priority: "red",
    starts_at: "2026-07-13T07:00:00Z",
    ends_at: null,
    observed_through: "2026-11-09T12:00:00Z",
    evidence_start: "2026-07-13T07:00:00Z",
    evidence_end: "2026-11-09T12:00:00Z",
    actual_mwh: 22.57,
    expected_mwh: 38.18,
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
        evaluated_at: "2026-11-10T11:00:00Z",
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

    const reject = candidate.getByRole("button", {
        name: "Not an outage",
        exact: true,
    });
    await reject.click();
    const duringReview = reads;
    await page.clock.runFor(125_000);
    await focusWindow(page);
    await page.clock.runFor(100);
    expect(reads).toBe(duringReview);
    await candidate.getByRole("button", { name: "Back", exact: true }).click();

    unavailable = true;
    await page.clock.runFor(125_000);
    await expect(refreshError).toContainText("Pyracast could not be reached.");
    await reject.click();
    unavailable = false;
    await refreshError.getByRole("button", { name: "Try again" }).click();
    await expect(refreshError).toHaveCount(0);
    await expect(
        candidate.getByRole("heading", { name: "Not an outage" }),
    ).toBeVisible();
});

test("an administrator checks evidence and records an edited, open outage", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    const outages: Schemas["IncidentListOutput"][] = [];
    await serveOutages(page, outages);
    let rows = [ongoing, recovered];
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
                ...ongoing,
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

    const candidate = article(page).filter({ hasText: "High priority" });
    await expect(candidate.getByText("End", { exact: true })).toHaveCount(0);
    await expect(candidate.getByText("End undetermined")).toHaveCount(0);
    await expect(candidate.getByText("High priority")).toBeVisible();
    await expect(candidate.getByText("Ongoing", { exact: true })).toBeVisible();
    await expect(candidate.getByText("Provisional production")).toHaveCount(0);
    await expect(
        candidate.getByText("Production 41% below expected.", { exact: true }),
    ).toBeVisible();
    await expect(candidate.getByText(/22\.57|38\.18|UTC\+3/)).toHaveCount(0);
    await expect(candidate.getByText("Evidence", { exact: true })).toHaveCount(
        0,
    );
    await candidate
        .getByRole("button", { name: "Record as outage", exact: true })
        .click();
    await expect(
        candidate.getByRole("heading", { name: "Record as outage" }),
    ).toBeFocused();
    await expect(
        page.getByRole("button", { name: "Report outage" }),
    ).toBeDisabled();
    const form = candidate.getByRole("region", { name: "Record as outage" });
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
    await form.getByRole("button", { name: "Save" }).click();
    await expect(page.getByText("Outage recorded.")).toBeFocused();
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
    let row = ongoing;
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

    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Record as outage", exact: true })
        .click();
    const form = candidate.getByRole("region", { name: "Record as outage" });
    const type = form.getByLabel("Type");
    await expect.soft(type).toHaveValue("other");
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
    await form.getByRole("button", { name: "Save" }).click();
    const request = await sent;
    expect(request.method()).toBe("POST");
    expect.soft(request.postDataJSON()).toEqual({
        expected_revision: 1,
        kind: "other",
        title: "Short stop",
        notes: "",
        starts_at: "2026-07-13T07:00:00.000Z",
        ends_at: null,
        expected_return_on: null,
        effect: "unknown",
        stations_out: [],
        available_dc_mw: null,
    });
    await expect(page.getByText("Outage recorded.")).toBeFocused();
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
        .getByRole("button", { name: "Record as outage", exact: true })
        .click();
    const form = candidate.getByRole("region", { name: "Record as outage" });
    await expect(form.getByLabel("Start", { exact: true })).toHaveValue(
        "2026-10-25T02:00",
    );

    const sent = page.waitForRequest(
        "**/plants/21/outage-candidates/1/confirm/",
    );
    await form.getByRole("button", { name: "Save" }).click();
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
        await expect(
            candidate.getByRole("button", { name: "Record as outage" }),
        ).toBeVisible();
        await expect(
            candidate.getByRole("button", { name: "Not an outage" }),
        ).toBeVisible();
        await expect
            .soft(
                candidate.getByRole("button", {
                    name: "Already recorded",
                }),
            )
            .toHaveCount(0);
        await expect(
            candidate.getByText("No recorded outage covers this time."),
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
    await expect(
        candidate.getByText("Recorded outages are currently unavailable."),
    ).toBeVisible();
    await expect(
        candidate.getByRole("button", { name: "Already recorded" }),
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
    await expect(
        candidate.getByRole("button", { name: "Kesinti olarak kaydet" }),
    ).toBeVisible();
    await expect(
        candidate.getByRole("button", { name: "Kesinti değil" }),
    ).toBeVisible();
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(375);
    await expect(
        candidate.getByRole("button", { name: "Zaten kayıtlı" }),
    ).toHaveCount(0);
    await expect(
        candidate.getByText("Bu zamana denk gelen kesinti kaydı yok."),
    ).toHaveCount(0);

    await candidate
        .getByRole("button", { name: "Kesinti olarak kaydet" })
        .click();
    const form = candidate.getByRole("region", {
        name: "Kesinti olarak kaydet",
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
    await expect(
        form.getByRole("button", { name: "Geri", exact: true }),
    ).toBeVisible();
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
        .getByRole("button", { name: "Already recorded", exact: true })
        .click();
    await candidate.getByRole("button", { name: "Back", exact: true }).click();
    await expect(
        candidate.getByRole("button", {
            name: "Already recorded",
            exact: true,
        }),
    ).toBeFocused();
    await candidate
        .getByRole("button", { name: "Already recorded", exact: true })
        .click();
    const picker = candidate.getByLabel("Recorded outage", { exact: true });
    await expect(
        picker.getByRole("option", { name: /Later outage/ }),
    ).toHaveCount(0);
    await expect(picker).toHaveValue("51");
    await candidate
        .getByRole("button", { name: "Add to recorded outage", exact: true })
        .click();
    await expect(page.getByText("Added to the recorded outage.")).toBeFocused();
    await expect(
        page.getByRole("heading", { name: activeOutage.title }),
    ).toBeVisible();
});

test("focus returns to the candidate heading only when a disappearing decision owned focus", async ({
    page,
}) => {
    await signIn(page);
    const outages = [activeOutage];
    await serveOutages(page, outages);
    await serveCandidates(page, () => candidatePage([recovered]));
    await openPlant(page, "Outages");

    const candidate = article(page);
    const heading = candidate.getByRole("heading", {
        name: "Possible short stop",
    });
    const record = candidate.getByRole("button", {
        name: "Record as outage",
        exact: true,
    });
    const link = candidate.getByRole("button", {
        name: "Already recorded",
        exact: true,
    });
    await expect(link).toBeEnabled();

    // Unfocused refresh (activeElement is document.body): removing the sole overlapping outage must not steal focus.
    await page.evaluate(() =>
        (document.activeElement as HTMLElement | null)?.blur(),
    );
    expect(
        await page.evaluate(() => document.activeElement === document.body),
    ).toBe(true);
    outages.length = 0;
    await page.clock.runFor(5_000);
    await focusWindow(page);
    await expect(page.getByText("No outages recorded.")).toBeVisible();
    await expect(link).toHaveCount(0);
    await expect(heading).not.toBeFocused();

    // Restore the overlapping outage, Tab from the first decision to Already recorded, then lose it.
    outages.push(activeOutage);
    await page.clock.runFor(5_000);
    await focusWindow(page);
    await expect(link).toBeEnabled();
    await record.focus();
    await page.keyboard.press("Tab");
    await expect(link).toBeFocused();

    outages.length = 0;
    await page.clock.runFor(5_000);
    await focusWindow(page);
    await expect(page.getByText("No outages recorded.")).toBeVisible();
    await expect.soft(link).toHaveCount(0);
    await expect(heading).toBeFocused();
});

test("focus returns to the candidate heading when permission is lost while a decision button owns focus", async ({
    page,
}) => {
    const session = await signIn(page);
    await serveOutages(page, [activeOutage]);
    await serveCandidates(page, () => candidatePage([recovered]));
    await openPlant(page, "Outages");

    const candidate = article(page);
    const heading = candidate.getByRole("heading", {
        name: "Possible short stop",
    });
    const record = candidate.getByRole("button", {
        name: "Record as outage",
        exact: true,
    });
    const link = candidate.getByRole("button", {
        name: "Already recorded",
        exact: true,
    });
    await expect(link).toBeEnabled();
    await record.focus();
    await page.keyboard.press("Tab");
    await expect(link).toBeFocused();

    session.changeRole("viewer");
    await page.clock.runFor(120_001);
    await expect(link).toHaveCount(0);
    await expect(record).toHaveCount(0);
    await expect(
        candidate.getByRole("button", { name: "Not an outage", exact: true }),
    ).toHaveCount(0);
    await expect(heading).toBeFocused();
});

test("focus moves to Back when a refresh empties the open Link form", async ({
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
        .getByRole("button", { name: "Already recorded", exact: true })
        .click();
    const submit = candidate.getByRole("button", {
        name: "Add to recorded outage",
        exact: true,
    });
    await submit.focus();
    await expect(submit).toBeFocused();

    outages.length = 0;
    await page.clock.runFor(5_000);
    await focusWindow(page);
    await expect(
        candidate.getByText("No recorded outage covers this time."),
    ).toBeVisible();
    await expect(submit).toHaveCount(0);
    await expect
        .soft(candidate.getByRole("button", { name: "Back", exact: true }))
        .toBeFocused();
    expect(linkRequests).toEqual([]);
});

test("focus goes to Back when the reviewer loses permission while reviewing", async ({
    page,
}) => {
    const session = await signIn(page);
    await serveOutages(page, [activeOutage]);
    await serveCandidates(page, () => candidatePage([recovered]));
    await openPlant(page, "Outages");

    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Already recorded", exact: true })
        .click();
    await expect(
        candidate.getByRole("heading", { name: "Already recorded" }),
    ).toBeFocused();

    session.changeRole("viewer");
    await page.clock.runFor(120_001);
    await expect(
        candidate.getByText("A workspace administrator can review this."),
    ).toBeVisible();
    await expect(
        candidate.getByRole("button", { name: "Back", exact: true }),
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
            expect(body).not.toHaveProperty("reason");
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
                reviewed_at: now.toISOString(),
            };
            await route.fulfill({ json: answer("OutageCandidate", row) });
        },
    );
    await openPlant(page, "Outages");
    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Not an outage", exact: true })
        .click();
    const form = candidate.getByRole("region", { name: "Not an outage" });
    await expect(form.getByRole("textbox")).toHaveCount(0);
    await form.getByRole("button", { name: "Mark as not an outage" }).click();
    await expect(form.getByRole("button", { name: "Saving…" })).toBeDisabled();
    await expect(form.getByRole("button", { name: "Back" })).toBeDisabled();
    allowAnswer();
    await expect(
        candidate.getByText("Evidence out of date", { exact: true }),
    ).toBeVisible();
    await expect(
        form.getByText(/The evidence changed while you were reviewing/),
    ).toBeVisible();
    await expect(
        form.getByRole("button", { name: "Mark as not an outage" }),
    ).toHaveCount(0);
    await form.getByRole("button", { name: "Use updated evidence" }).click();
    await form.getByRole("button", { name: "Mark as not an outage" }).click();
    await expect(page.getByText("Marked as not an outage.")).toBeFocused();
});

const vanished = {
    en: {
        tab: "Outages",
        panel: "Possible outages",
        candidate: "Possible short stop",
        record: "Record as outage",
        link: "Already recorded",
        reject: "Not an outage",
        submitReject: "Mark as not an outage",
        gone: "This possible outage is no longer listed.",
    },
    tr: {
        tab: "Kesintiler",
        panel: "Olası kesintiler",
        candidate: "Olası kısa süreli duruş",
        record: "Kesinti olarak kaydet",
        link: "Zaten kayıtlı",
        reject: "Kesinti değil",
        submitReject: "Kesinti değil olarak işaretle",
        gone: "Bu olası kesinti artık listede yok.",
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
            let rows = last ? [recovered] : [recovered, stopped];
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
                .getByRole("button", { name: copy.reject, exact: true })
                .click();
            const form = candidate.getByRole("region", { name: copy.reject });
            await form
                .getByRole("button", { name: copy.submitReject, exact: true })
                .click();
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
        await serveOutages(page, [activeOutage]);
        await serveCandidates(page, () =>
            candidatePage([recovered], "pending"),
        );
        await openPlant(page, copy.tab);
        const panel = page.getByRole("region", { name: copy.panel });
        await expect(article(page, copy.candidate)).toBeVisible();
        await expect(
            panel.getByRole("button", { name: copy.record, exact: true }),
        ).toHaveCount(0);
        await expect(
            panel.getByRole("button", { name: copy.link, exact: true }),
        ).toHaveCount(0);
        await expect(
            panel.getByRole("button", { name: copy.reject, exact: true }),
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
            .getByRole("button", { name: copy.reject, exact: true })
            .click();
        const form = candidate.getByRole("region", { name: copy.reject });
        await form
            .getByRole("button", { name: copy.submitReject, exact: true })
            .click();
        const panel = page.getByRole("region", { name: copy.panel });
        await expect(
            candidate.getByRole("heading", { name: copy.candidate }),
        ).toBeFocused();
        await expect(form).toHaveCount(0);
        await expect(candidate).toBeVisible();
        await expect(
            panel.getByRole("button", { name: copy.record, exact: true }),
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
        .getByRole("button", { name: "Already recorded", exact: true })
        .click();
    const form = candidate.getByRole("region", {
        name: "Already recorded",
    });
    const picker = form.getByLabel("Recorded outage", { exact: true });
    await picker.selectOption("51");
    const readsBefore = outageReads;
    await form
        .getByRole("button", { name: "Add to recorded outage", exact: true })
        .click();
    await expect.poll(() => outageReads).toBeGreaterThan(readsBefore);
    await expect(
        picker.getByRole("option", { name: /Inverter disconnected/ }),
    ).toHaveCount(0);
    await expect(
        picker.getByRole("option", { name: /Second outage/ }),
    ).toHaveCount(1);
    await expect(
        form.getByRole("button", {
            name: "Add to recorded outage",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByText("This possible outage is no longer listed."),
    ).toHaveCount(0);
});

test("a viewer reads Turkish candidate facts on a narrow screen without decision controls", async ({
    page,
}) => {
    await page.setViewportSize({ width: 375, height: 812 });
    await signIn(page, { language: "tr", role: "viewer" });
    await page.clock.setFixedTime(now);
    await serveOutages(page, [activeOutage]);
    await serveCandidates(page, () =>
        candidatePage([ongoing, recovered], "missing_production"),
    );
    await openPlant(page, "Kesintiler");
    const panel = page.getByRole("region", { name: "Olası kesintiler" });
    await expect(
        panel.getByText(
            "Olası kesintileri bulabilmemiz için güncel üretim verisi gerekiyor.",
        ),
    ).toBeVisible();
    await expect(
        panel.getByRole("link", { name: "Üretim verisi ekle", exact: true }),
    ).toHaveAttribute("href", "/app/w/1/plants/11/production/");
    await expect(
        panel.getByText("Bunu çalışma alanı yöneticisi yanıtlar.", {
            exact: true,
        }),
    ).toHaveCount(1);
    await expect(
        page.getByRole("heading", { name: "Kayıtlı kesintiler", exact: true }),
    ).toBeVisible();
    const candidate = article(page, "Olası kısa süreli duruş").filter({
        hasText: "Devam ediyor",
    });
    await expect(candidate.getByText("Yüksek öncelik")).toBeVisible();
    await expect(
        candidate.getByText("Devam ediyor", { exact: true }),
    ).toBeVisible();
    await expect(candidate.getByText("Geçici üretim verisi")).toHaveCount(0);
    await expect(candidate.getByText("Bitiş", { exact: true })).toHaveCount(0);
    await expect(candidate.getByText("Bitiş belirlenemedi")).toHaveCount(0);
    await expect(
        candidate.getByText("Üretim beklenenin %41 altında.", { exact: true }),
    ).toBeVisible();
    await expect(candidate.getByText("Gerçekleşen üretim")).toHaveCount(0);
    await expect(candidate.getByText("Beklenen üretim")).toHaveCount(0);
    await expect(candidate.getByText(/UTC\+3/)).toHaveCount(0);
    await expect(candidate.getByText("Dayanak veriler")).toHaveCount(0);
    await expect(candidate).not.toHaveText(weatherName);
    await expect(
        panel.getByRole("button", {
            name: "Kesinti olarak kaydet",
            exact: true,
        }),
    ).toHaveCount(0);
    await expect(
        panel.getByRole("button", { name: "Zaten kayıtlı", exact: true }),
    ).toHaveCount(0);
    await expect(
        panel.getByRole("button", { name: "Kesinti değil", exact: true }),
    ).toHaveCount(0);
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
    },
    tr: {
        tab: "Kesintiler",
        panel: "Olası kesintiler",
        candidate: "Olası kısa süreli duruş",
    },
} as const;

for (const language of ["en", "tr"] as const) {
    const copy = referenceNotice[language];
    for (const status of [
        "reference_unverified",
        "missing_reference",
    ] as const) {
        test(`outage status ${status} keeps earlier candidate visible without internal status line in ${language}`, async ({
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
            await expect(panel).toBeVisible();
            const priorCandidate = article(page, copy.candidate);
            await expect(priorCandidate).toBeVisible();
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
    let failing = true;
    await page.route("**/plants/21/outage-candidates/", (route) =>
        failing
            ? route.fulfill({
                  status: 503,
                  json: errorBody(
                      "busy",
                      "Outage detection is temporarily unavailable.",
                  ),
              })
            : route.fulfill({ json: candidatePage([]) }),
    );
    await openPlant(page, "Outages");
    const panel = page.getByRole("region", { name: "Possible outages" });
    await expect(
        panel.getByText("Outage detection is temporarily unavailable."),
    ).toBeVisible();
    failing = false;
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
            await expect(article(page, copy.candidate)).toBeVisible();
            await expect(
                panel.getByRole("button", { name: copy.record, exact: true }),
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
                await trackReads(page, candidatesPath);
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
                allowAnswer();
                await readsApplied(page, candidatesPath);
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
            await trackReads(page, candidatesPath);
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
            await readsApplied(page, candidatesPath);
            await page.clock.runFor(125_000);
            await expect.poll(() => reads).toBeGreaterThanOrEqual(2);
            await readsApplied(page, candidatesPath);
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
            await serveOutages(page, [activeOutage]);
            await serveCandidates(page, () =>
                candidatePage([recovered], "pending"),
            );
            await openPlant(page, copy.tab);
            const panel = page.getByRole("region", { name: copy.panel });
            await expect(article(page, copy.candidate)).toBeVisible();
            await expect(
                panel.getByRole("button", { name: copy.record, exact: true }),
            ).toHaveCount(0);
            await expect(
                panel.getByRole("button", { name: copy.link, exact: true }),
            ).toHaveCount(0);
            await expect(
                panel.getByRole("button", { name: copy.reject, exact: true }),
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

test("an ongoing candidate confirmed as partial asks for its expected return only once it is a record", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    const outages: Schemas["IncidentListOutput"][] = [];
    await serveOutages(page, outages);
    let rows = [ongoing];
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
                    ...ongoing,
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

    const candidate = article(page);
    await candidate
        .getByRole("button", { name: "Record as outage", exact: true })
        .click();
    const form = candidate.getByRole("region", { name: "Record as outage" });
    const effect = form.getByLabel("Effect");
    await expect(effect).toHaveValue("unknown");
    await effect.selectOption("reduced_capacity");
    await form.getByLabel("Panel capacity still in service (MWp)").fill("4");
    await expect(form.getByLabel(/^Expected return/)).toHaveCount(0);
    await form.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Outage recorded.")).toBeFocused();
    expect(submitted).toHaveLength(1);
    expect(submitted[0]).toMatchObject({
        effect: "reduced_capacity",
        ends_at: null,
        expected_return_on: null,
        available_dc_mw: 4,
    });
    await expect(
        page.getByRole("region", {
            name: "Ongoing outages",
            exact: true,
        }),
    ).toHaveCount(0);
    const recordCard = page.locator("article.provenance").filter({
        has: page.getByRole("heading", { name: "Short stop", exact: true }),
    });
    await expect(recordCard).toBeVisible();
    await expect(
        recordCard.getByText("Still so?", { exact: true }),
    ).toBeVisible();
    await expect(
        recordCard.getByRole("button", { name: "Edit outage", exact: true }),
    ).toBeVisible();
    await expect(
        recordCard.getByRole("button", {
            name: "Back in service",
            exact: true,
        }),
    ).toHaveCount(1);
    await expect(recordCard.getByText(/^Confirmed as/)).toHaveCount(0);
});

test("candidate cards offer plain direct decisions without evidence details and hide non-production empty statuses", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await serveOutages(page, [activeOutage]);
    let status: Schemas["OutageCandidatePage"]["data_status"] = "available";
    let rows: Candidate[] = [ongoing];
    let reads = 0;
    await page.route("**/plants/21/outage-candidates/", (route) => {
        reads++;
        return route.fulfill({ json: candidatePage(rows, status) });
    });
    await openPlant(page, "Outages");

    const panel = page.getByRole("region", { name: "Possible outages" });
    const candidate = article(page);
    await expect(
        candidate.getByRole("button", {
            name: "Record as outage",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        candidate.getByRole("button", {
            name: "Already recorded",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        candidate.getByRole("button", { name: "Not an outage", exact: true }),
    ).toBeVisible();
    await expect(
        candidate.getByRole("button", { name: "Review", exact: true }),
    ).toHaveCount(0);
    await expect(candidate.getByText("Evidence", { exact: true })).toHaveCount(
        0,
    );
    await expect(
        candidate.getByText("Provisional production", { exact: true }),
    ).toHaveCount(0);
    await expect(
        candidate.getByText("Production 41% below expected.", { exact: true }),
    ).toBeVisible();
    await expect(
        candidate.getByText("Actual production", { exact: true }),
    ).toHaveCount(0);
    await expect(
        candidate.getByText("Expected production", { exact: true }),
    ).toHaveCount(0);
    await expect(candidate.getByText("End", { exact: true })).toHaveCount(0);
    await expect(candidate.getByText(/UTC\+3/)).toHaveCount(0);
    await expect(candidate.getByText("Ongoing", { exact: true })).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Recorded outages", exact: true }),
    ).toBeVisible();

    // Controlled refresh from visible candidate panel to empty missing_weather hides the panel and Recorded outages heading.
    const beforeMissingWeather = reads;
    rows = [];
    status = "missing_weather";
    await page.clock.runFor(125_000);
    await expect.poll(() => reads).toBeGreaterThan(beforeMissingWeather);
    await expect(panel).toHaveCount(0);
    await expect(
        page.getByRole("heading", { name: "Recorded outages", exact: true }),
    ).toHaveCount(0);

    // Controlled refresh to missing_production shows the Add production data link.
    const beforeMissingProduction = reads;
    status = "missing_production";
    await page.clock.runFor(125_000);
    await expect.poll(() => reads).toBeGreaterThan(beforeMissingProduction);
    await expect(
        panel.getByText(
            "We need recent production data to find possible outages.",
        ),
    ).toBeVisible();
    await expect(
        panel.getByRole("link", { name: "Add production data", exact: true }),
    ).toHaveAttribute("href", "/app/w/1/plants/11/production/");

    // The scan's new status is announced once; a refresh that changes nothing stays silent.
    const announced = page.locator("[data-live-region] span");
    await expect(announced).toHaveText(
        "We need recent production data to find possible outages.",
    );
    await announced.evaluate((node) => node.setAttribute("data-heard", ""));
    const beforeUnchanged = reads;
    await page.clock.runFor(125_000);
    await expect.poll(() => reads).toBeGreaterThan(beforeUnchanged);
    await expect(announced).toHaveAttribute("data-heard");
});

test("suggestions of partial losses are not shown, not even from a saved page", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await serveOutages(page, []);
    const suggested: Candidate = {
        ...ongoing,
        id: 4,
        kind: "persistent_derating",
    };
    await serveCandidates(page, () => candidatePage([suggested, recovered]));
    await openPlant(page, "Outages");
    const panel = page.getByRole("region", { name: "Possible outages" });
    await expect(article(page)).toBeVisible();
    await expect(panel.getByRole("article")).toHaveCount(1);
});

const stopped: Candidate = {
    ...recovered,
    id: 3,
    kind: "full_stop",
    status: "ongoing",
    priority: "red",
    starts_at: "2026-11-09T11:00:00Z",
    ends_at: null,
    observed_through: "2026-11-09T14:00:00Z",
    actual_mwh: 0,
    expected_mwh: 40,
    severity: 1,
};

test("a proven stop leads from the forecast to a question with its hours filled in", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await serveOutages(page, []);
    // The detector of partial losses is still catching up; the stop does not wait for it.
    await serveCandidates(page, () => candidatePage([stopped], "pending"));
    let sent: Schemas["OutageCandidateConfirm"] | undefined;
    await page.route("**/plants/21/outage-candidates/3/confirm/", (route) => {
        sent = route
            .request()
            .postDataJSON() as Schemas["OutageCandidateConfirm"];
        return route.fulfill({
            json: answer("OutageCandidate", {
                ...stopped,
                revision: 2,
                review_status: "confirmed",
                incident_id: activeOutage.id,
                reviewed_at: now.toISOString(),
            }),
        });
    });
    await openPlant(page);
    await expect(page.getByText(/^No production since/)).toBeVisible();
    await page.getByRole("link", { name: "Answer in Outages" }).click();

    const card = article(page, "The plant produced nothing");
    await expect(
        card.getByText("No production was measured in daylight."),
    ).toBeVisible();
    await expect(card.getByText("At least until")).toBeVisible();
    await expect(card.getByText(/priority|below expected|Ongoing/)).toHaveCount(
        0,
    );
    await card
        .getByRole("button", { name: "Record as outage", exact: true })
        .click();
    const form = card.getByRole("region", { name: "Record as outage" });
    await expect(
        form.getByText("Leave the end empty if the plant is still down."),
    ).toBeVisible();
    await form.getByRole("button", { name: "Save" }).click();
    await expect
        .poll(() => sent)
        .toMatchObject({
            effect: "plant_stopped",
            starts_at: "2026-11-09T11:00:00.000Z",
            ends_at: "2026-11-09T14:00:00.000Z",
        });
});

for (const [language, words] of [
    [
        "en",
        {
            outages: "Outages",
            stop: "No production on 9 Nov 2026, 14:00–17:00. Was it an outage?",
            report: "Report outage",
            title: "Title (optional)",
            effect: "Effect",
            start: "Start",
            end: "End (optional)",
            send: "Send for approval",
            close: "Close",
            sent: "Sent for approval.",
            kindTitle: "Plant stop",
        },
    ],
    [
        "tr",
        {
            outages: "Kesintiler",
            stop: "9 Kasım 2026, 14:00–17:00 arasında üretim yok. Kesinti miydi?",
            report: "Kesinti bildir",
            title: "Başlık (isteğe bağlı)",
            effect: "Etki",
            start: "Başlangıç",
            end: "Bitiş (isteğe bağlı)",
            send: "Onaya gönder",
            close: "Vazgeç",
            sent: "Onaya gönderildi.",
            kindTitle: "Santral duruşu",
        },
    ],
] as const)
    test(`a member reports a found stop from its card with everything filled in, in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await signIn(page, { language, role: "viewer" });
        await page.clock.setFixedTime(now);
        await page.route("**/plants/21/outages/", (route) =>
            route.fulfill({
                json: answer("IncidentPage", {
                    ...paged([]),
                    can_propose: true,
                    proposal_unavailable_reason: null,
                }),
            }),
        );
        const ended: Candidate = {
            ...stopped,
            status: "recovered",
            ends_at: stopped.observed_through,
        };
        await serveCandidates(page, () => candidatePage([ended]));
        let sent: unknown;
        await page.route("**/change-requests/incidents/", (route) => {
            sent = route.request().postDataJSON();
            return route.fulfill({
                status: 201,
                json: { id: 90, status: "pending" },
            });
        });
        await openPlant(page, words.outages);
        const card = article(page, words.stop);
        await expect(card.locator("dl")).toHaveCount(0);
        await expect(
            page.getByText(/administrator answers|yöneticisi yanıtlar/),
        ).toHaveCount(0);
        const report = card.getByRole("button", { name: words.report });
        await report.click();

        const form = page.getByRole("region", { name: words.report });
        await expect(
            form.getByRole("heading", { name: words.report }),
        ).toBeFocused();
        await expect(card).toBeHidden();
        await expect(form.getByLabel(words.effect)).toHaveValue(
            "plant_stopped",
        );
        await expect(form.getByLabel(words.start, { exact: true })).toHaveValue(
            "2026-11-09T14:00",
        );
        await expect(form.getByLabel(words.end)).toHaveValue(
            "2026-11-09T17:00",
        );
        await expect(form.getByLabel(words.title)).toHaveValue(words.kindTitle);
        await form
            .getByRole("button", { name: words.close, exact: true })
            .click();
        await expect(report).toBeFocused();

        await report.click();
        await form
            .getByRole("button", { name: words.send, exact: true })
            .click();
        await expect(page.getByText(words.sent)).toBeVisible();
        await expect(form).toHaveCount(0);
        expect(sent).toMatchObject({
            action: "create",
            values: {
                effect: "plant_stopped",
                starts_at: "2026-11-09T11:00:00.000Z",
                ends_at: "2026-11-09T14:00:00.000Z",
            },
        });
        expect(sent).not.toHaveProperty("reason");
    });

test("recording a stop that changes many forecasts asks once more", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await serveOutages(page, []);
    await serveCandidates(page, () => candidatePage([stopped]));
    const sent: Schemas["OutageCandidateConfirm"][] = [];
    await page.route("**/plants/21/outage-candidates/3/confirm/", (route) => {
        const body = route
            .request()
            .postDataJSON() as Schemas["OutageCandidateConfirm"];
        sent.push(body);
        return body.confirm_large_update
            ? route.fulfill({
                  json: answer("OutageCandidate", {
                      ...stopped,
                      revision: 2,
                      review_status: "confirmed",
                      incident_id: activeOutage.id,
                      reviewed_at: now.toISOString(),
                  }),
              })
            : route.fulfill({
                  status: 409,
                  json: {
                      code: "outage_update_confirmation_required",
                      message: "Confirmation required.",
                      changed_days: 40,
                      first_date: "2026-10-01",
                      last_date: "2026-11-09",
                  },
              });
    });
    await openPlant(page, "Outages");
    const card = article(page, "The plant produced nothing");
    await card
        .getByRole("button", { name: "Record as outage", exact: true })
        .click();
    const form = card.getByRole("region", { name: "Record as outage" });
    const send = form.getByRole("button", { name: "Save" });
    await send.click();
    const notice = form.getByText(/updates the forecasts of 40 days/);
    await expect(notice).toBeVisible();
    await form.getByRole("button", { name: "Edit date" }).click();
    await expect(form.getByLabel("Start", { exact: true })).toBeFocused();
    await expect(notice).toHaveCount(0);

    await send.click();
    await expect(notice).toBeVisible();
    await send.first().click();
    await expect(
        page.getByText("Outage recorded.", { exact: true }),
    ).toBeVisible();
    expect(sent.map((body) => body.confirm_large_update ?? false)).toEqual([
        false,
        false,
        true,
    ]);
});

test("a viewer reads on the forecast when the plant stood still and who answers", async ({
    page,
}) => {
    await signIn(page, { role: "viewer" });
    await page.clock.setFixedTime(now);
    const ended: Candidate = {
        ...stopped,
        status: "recovered",
        ends_at: stopped.observed_through,
    };
    await serveCandidates(page, () => candidatePage([ended]));
    await openPlant(page);
    await expect(
        page.getByText(
            "No production on 9 Nov 2026, 14:00–17:00. Was it an outage?",
        ),
    ).toBeVisible();
    await expect(
        page.getByRole("link", { name: "View in Outages" }),
    ).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Answer in Outages" }),
    ).toHaveCount(0);
});

test("the forecast keeps quiet about an older stop", async ({ page }) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    const older = {
        ...stopped,
        starts_at: "2026-10-20T08:00:00Z",
        observed_through: "2026-10-20T14:00:00Z",
    };
    const answered = page.waitForResponse("**/plants/21/outage-candidates/");
    await serveCandidates(page, () => candidatePage([older]));
    await openPlant(page);
    await answered;
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
    await expect(page.getByText(/^No production since/)).toHaveCount(0);
});

for (const language of ["en", "tr"] as const) {
    test(`an opened day of the comparison asks about the stop in its hours, however old, in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        const [stoppedDay, nextDay] = ["2026-10-20", "2026-10-21"] as const;
        await mockHourlyComparison(page, language, "admin", () => {
            const data = hourlyComparison();
            const day = data.days.at(-1)!;
            return {
                ...data,
                start_date: stoppedDay,
                end_date: nextDay,
                requested_days: 2,
                compared_days: 2,
                compared_intervals: 2,
                days: [stoppedDay, nextDay].map((date) => ({
                    ...day,
                    date,
                    provisional_production: "none" as const,
                    compared_intervals: 1,
                    hours: [comparisonHour(date, 11, 12, 0)],
                })),
            };
        });
        await serveCandidates(page, () =>
            candidatePage([
                {
                    ...stopped,
                    status: "recovered",
                    starts_at: "2026-10-20T07:00:00Z",
                    ends_at: "2026-10-20T11:00:00Z",
                    observed_through: "2026-10-20T11:00:00Z",
                },
            ]),
        );
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(
            `/app/w/1/plants/11/production/?view=comparison&start=${stoppedDay}&end=${nextDay}`,
        );
        await expect(page.locator(".comparison-list")).toBeVisible();
        const notice = page.locator(".notice.warning");
        await expect(notice).toHaveCount(0);

        await page.locator(".comparison-date-button").last().click();
        await expect(notice).toHaveText(
            tr
                ? "20 Ekim 2026, 10:00–14:00 arasında üretim yok. Kesinti miydi? Kesinti olarak kaydedilirse bu saatler hataya sayılmaz. Kesintilerde yanıtla"
                : "No production on 20 Oct 2026, 10:00–14:00. Was it an outage? If recorded as an outage, these hours do not count as error. Answer in Outages",
        );
        await page
            .getByRole("button", { name: tr ? "Sonraki gün" : "Next day" })
            .click();
        await expect(page.locator(".comparison-hours")).toBeVisible();
        await expect(notice).toHaveCount(0);
    });
}

for (const [language, words] of [
    [
        "en",
        {
            title: "The plant produced nothing",
            running: "The plant was running",
            effect: "The forecast ignores these zero readings until production is measured again.",
            save: "Save",
            answered: "Answer: the plant was running.",
            takeBack: "Take back the answer",
        },
    ],
    [
        "tr",
        {
            title: "Santral üretim yapmadı",
            running: "Santral çalışıyordu",
            effect: "Üretim yeniden ölçülene kadar tahmin bu sıfır değerleri dikkate almaz.",
            save: "Kaydet",
            answered: "Yanıt: Santral çalışıyordu.",
            takeBack: "Yanıtı geri al",
        },
    ],
] as const) {
    test(`an administrator says that the plant was running and takes it back in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await signIn(page, { language });
        await page.clock.setFixedTime(now);
        await serveOutages(page, []);
        let current = stopped;
        await serveCandidates(page, () => candidatePage([current]));
        const revisions: number[] = [];
        for (const [action, review_status] of [
            ["reject", "rejected"],
            ["take-back", "pending"],
        ] as const)
            await page.route(
                `**/plants/21/outage-candidates/3/${action}/`,
                (route) => {
                    const sent = route
                        .request()
                        .postDataJSON() as Schemas["RevisionInput"];
                    revisions.push(sent.expected_revision);
                    current = {
                        ...stopped,
                        revision: current.revision + 1,
                        review_status,
                        reviewed_at:
                            review_status === "rejected"
                                ? now.toISOString()
                                : null,
                    };
                    return route.fulfill({
                        json: answer("OutageCandidate", current),
                    });
                },
            );
        await openPlant(page, language === "en" ? "Outages" : "Kesintiler");
        const card = article(page, words.title);
        await card
            .getByRole("button", { name: words.running, exact: true })
            .click();
        await expect(card.getByText(words.effect)).toBeVisible();
        await card
            .getByRole("button", { name: words.save, exact: true })
            .click();
        await expect(card.getByText(words.answered)).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
        await card.getByRole("button", { name: words.takeBack }).click();
        await expect(
            card.getByRole("button", { name: words.running, exact: true }),
        ).toBeVisible();
        expect(revisions).toEqual([1, 2]);
    });
}

test("an answer about a stop leaves the list after a week", async ({
    page,
}) => {
    await signIn(page);
    await page.clock.setFixedTime(now);
    await serveOutages(page, []);
    await serveCandidates(page, () =>
        candidatePage([
            {
                ...stopped,
                review_status: "rejected",
                reviewed_at: "2026-11-02T08:00:00Z",
            },
        ]),
    );
    await trackReads(page, candidatesPath);
    await openPlant(page, "Outages");
    await readsApplied(page, candidatesPath);
    await expect(article(page, "The plant produced nothing")).toHaveCount(0);
});

for (const [name, entered, starts_at] of [
    ["the start and end that nobody edited", null, "2026-11-09T12:00:00.000Z"],
    [
        "the end but not the start a person entered",
        "2026-11-09T13:00",
        "2026-11-09T10:00:00.000Z",
    ],
] as const)
    test(`updated evidence moves ${name}`, async ({ page }) => {
        await signIn(page);
        await page.clock.setFixedTime(now);
        await serveOutages(page, []);
        let row = stopped;
        await serveCandidates(page, () => candidatePage([row]));
        const sent: Schemas["OutageCandidateConfirm"][] = [];
        await page.route(
            "**/plants/21/outage-candidates/3/confirm/",
            (route) => {
                const body = route
                    .request()
                    .postDataJSON() as Schemas["OutageCandidateConfirm"];
                sent.push(body);
                if (body.expected_revision === 1) {
                    // The judgement of later readings moved the stop and found its end.
                    row = {
                        ...stopped,
                        revision: 2,
                        status: "recovered",
                        starts_at: "2026-11-09T12:00:00Z",
                        ends_at: "2026-11-09T17:00:00Z",
                        observed_through: "2026-11-09T17:00:00Z",
                    };
                    return route.fulfill({
                        status: 409,
                        json: answer("OutageCandidateConflict", {
                            ...errorBody(
                                "outage_candidate_changed",
                                "This candidate changed.",
                            ),
                            current: row,
                        }),
                    });
                }
                return route.fulfill({
                    json: answer("OutageCandidate", {
                        ...row,
                        revision: 3,
                        review_status: "confirmed",
                        incident_id: activeOutage.id,
                        reviewed_at: now.toISOString(),
                    }),
                });
            },
        );
        await openPlant(page, "Outages");
        const card = article(page, "The plant produced nothing");
        await card
            .getByRole("button", { name: "Record as outage", exact: true })
            .click();
        const form = page.getByRole("region", { name: "Record as outage" });
        if (entered)
            await form.getByLabel("Start", { exact: true }).fill(entered);
        await form.getByRole("button", { name: "Save" }).click();
        await form
            .getByRole("button", { name: "Use updated evidence" })
            .click();
        await form.getByRole("button", { name: "Save" }).click();
        await expect.poll(() => sent.length).toBe(2);
        expect(sent[1]).toMatchObject({
            expected_revision: 2,
            starts_at,
            ends_at: "2026-11-09T17:00:00.000Z",
        });
    });
