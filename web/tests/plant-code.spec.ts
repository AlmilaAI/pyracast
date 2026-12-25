import { cadence } from "../src/lib/api/query";
import { errorBody } from "./support/errors";
import { liveRegion, sessionAnswer } from "./support/session";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    adminUser,
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
    tenantRow,
} from "./support/workspace";

const CODE_A = "40W0000000000014";
const CODE_B = "40W000000000123R";
const NAME_A = "Alpha Solar GES";
const NAME_B = "Beta Solar GES";
const LONG_NAME =
    "Anatolian Photovoltaic Generation And Grid Integration Facility Incorporated Company Limited";
const CONTACT = "info@pyracast.app";
const SETTINGS_URL = "/app/w/1/plants/11/settings/?view=configuration";
const CODE_PATH = "/api/tenants/1/regions/11/plants/21/code/";

type MockConnection =
    | { state: "none" }
    | {
          state: "connected" | "held";
          code: string;
          registered_name: string;
          revision: number;
      };

type MockProposal =
    | { state: "none" }
    | {
          state: "checking" | "not_found" | "needs_review";
          id: number;
          code: string;
      }
    | { state: "found"; id: number; code: string; registered_name: string }
    | {
          state: "accepted";
          id: number;
          code: string;
          registered_name: string;
          awaits_approval: boolean;
      };

type MockCodeState = {
    version: string;
    connection: MockConnection;
    proposal: MockProposal;
};

const TEXT = {
    en: {
        panelHeading: "EIC code",
        eicLabel: "EIC code",
        saveDetails: "Save technical details",
        checkCode: "Check code",
        changeCode: "Change code",
        correctCode: "Correct code",
        removeCode: "Remove code",
        connect: "Confirm",
        withdraw: "Withdraw code",
        stopped: "Stopped by Pyracast.",
        staysOn: "The current connection stays on.",
        switchConnection: "Confirm switch",
        cancel: "Cancel",
        retry: "Try again",
        readOnlyLabel: "EIC code",
        connected: (name: string, code: string) =>
            `Registered plant: ${name} · ${code}`,
        firstFound: (name: string, code: string) =>
            `Registered plant found: ${name} · ${code}.`,
        checkingConnected: (code: string) =>
            `Checking the code: ${code}. The current connection stays on.`,
        checkingEmpty: (code: string) => `Checking the code: ${code}`,
        currentPlant: (name: string, code: string) =>
            `Current plant: ${name} · ${code}`,
        newPlant: (name: string, code: string) =>
            `New plant: ${name} · ${code}`,
        notFoundConnected: (code: string) =>
            `No registered plant has this code: ${code}. The current connection stays on.`,
        notFoundEmpty: (code: string) =>
            `No registered plant has this code: ${code}.`,
        needsReview: (code: string) =>
            `Pyracast is reviewing this code: ${code}. Check the code or write to us: ${CONTACT}`,
        acceptedPending: "You confirmed the code. Waiting for plant approval.",
        acceptedApproved: `Connection pending. If it takes long, check the code or write to us: ${CONTACT}`,
        held: `Pyracast stopped this code's connection. To connect it again, write to us: ${CONTACT}`,
        removeConfirm:
            "Removing the code stops production data from the meter. Meter readings collected so far also leave Production and Comparison.",
        removeConfirmTitle: (code: string) => `Remove EIC code ${code}?`,
        conflict: "The EIC code details changed. Check them before continuing.",
        confirmationConflict: "The code details changed.",
    },
    tr: {
        panelHeading: "EIC kodu",
        eicLabel: "EIC kodu",
        saveDetails: "Teknik bilgileri kaydet",
        checkCode: "Kodu kontrol et",
        changeCode: "Kodu değiştir",
        correctCode: "Kodu düzelt",
        removeCode: "Kodu sil",
        connect: "Onayla",
        withdraw: "Kodu geri çek",
        stopped: "Pyracast tarafından durduruldu.",
        staysOn: "Şimdiki bağlantı açık kalır.",
        switchConnection: "Değişikliği onayla",
        cancel: "Vazgeç",
        retry: "Tekrar dene",
        readOnlyLabel: "EIC kodu",
        connected: (name: string, code: string) =>
            `Kayıtlı santral: ${name} · ${code}`,
        firstFound: (name: string, code: string) =>
            `Kayıtlı santral bulundu: ${name} · ${code}.`,
        checkingConnected: (code: string) =>
            `Kod kontrol ediliyor: ${code}. Şimdiki bağlantı açık kalır.`,
        checkingEmpty: (code: string) => `Kod kontrol ediliyor: ${code}`,
        currentPlant: (name: string, code: string) =>
            `Şimdiki santral: ${name} · ${code}`,
        newPlant: (name: string, code: string) =>
            `Yeni santral: ${name} · ${code}`,
        notFoundConnected: (code: string) =>
            `Bu kodla kayıtlı santral bulunamadı: ${code}. Şimdiki bağlantı açık kalır.`,
        notFoundEmpty: (code: string) =>
            `Bu kodla kayıtlı santral bulunamadı: ${code}.`,
        needsReview: (code: string) =>
            `Pyracast bu kodu inceliyor: ${code}. Kodu kontrol edin veya bize yazın: ${CONTACT}`,
        acceptedPending: "Kodu onayladınız. Santral onayı bekleniyor.",
        acceptedApproved: `Bağlantı bekleniyor. Uzun sürerse kodu kontrol edin veya bize yazın: ${CONTACT}`,
        held: `Bu kodun bağlantısını Pyracast durdurdu. Yeniden bağlamak için bize yazın: ${CONTACT}`,
        removeConfirm:
            "Kod silinince sayaçtan üretim verisi gelmez. Şimdiye kadar gelen sayaç değerleri de Üretim ve Karşılaştırma ekranlarından kalkar.",
        removeConfirmTitle: (code: string) => `${code} EIC kodu silinsin mi?`,
        conflict:
            "EIC kodu bilgileri değişti. Devam etmeden önce kontrol edin.",
        confirmationConflict: "Kod bilgileri değişti.",
    },
} as const;

function codeState(
    version: string,
    connection: MockConnection = { state: "none" },
    proposal: MockProposal = { state: "none" },
): MockCodeState {
    return { version, connection, proposal };
}

function codeField(scope: Pick<Page, "getByRole">, label: string) {
    return scope.getByRole("textbox", { name: label, exact: true });
}

async function setupAdminSettings(
    page: Page,
    {
        language = "en",
        role = "admin",
        marketCode = null,
        licenceKind,
        licencePlanned = false,
        initialState = codeState("v0"),
        onPost,
        onGet,
    }: {
        language?: "en" | "tr";
        role?: "admin" | "viewer";
        marketCode?: { code: string; registered_name: string } | null;
        licenceKind?: "licensed" | "unlicensed";
        licencePlanned?: boolean;
        initialState?: MockCodeState;
        onPost?: (body: Record<string, unknown>) => {
            status: number;
            json: unknown;
        };
        onGet?: (count: number) => { status: number; json: unknown } | null;
    } = {},
) {
    await mockApi(page);
    let current = initialState;
    let getCount = 0;
    const posts: Record<string, unknown>[] = [];
    const puts: Record<string, unknown>[] = [];

    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionAnswer(firstAccount, null), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    const mockPlant = {
        ...plant,
        market_code: marketCode,
        regime: licenceKind && {
            revision: 1,
            rows: [
                {
                    entry: 1,
                    first_day: "2026-01-01",
                    state: "current",
                    licence_kind: licenceKind,
                },
                ...(licencePlanned
                    ? [
                          {
                              entry: 2,
                              first_day: "2027-01-01",
                              state: "planned",
                              licence_kind: "licensed",
                          },
                      ]
                    : []),
            ],
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({ json: paged([{ ...region, plant: mockPlant }]) }),
    );
    await page.route("**/api/tenants/1/regions/11/plants/21/", (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        const body = route.request().postDataJSON() as Record<string, unknown>;
        puts.push(body);
        return route.fulfill({
            json: {
                ...mockPlant,
                name:
                    typeof body.name === "string" ? body.name : mockPlant.name,
                parameters_revision: 2,
            },
        });
    });
    await page.route(`**${CODE_PATH}`, async (route) => {
        if (route.request().method() === "GET") {
            getCount += 1;
            const custom = onGet?.(getCount);
            if (custom) {
                await route.fulfill(custom);
                return;
            }
            await route.fulfill({ json: current });
            return;
        }
        if (route.request().method() === "POST") {
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            posts.push(body);
            if (onPost) {
                const reply = onPost(body);
                if (reply.status === 200) current = reply.json as MockCodeState;
                await route.fulfill(reply);
                return;
            }
            await route.fulfill({ json: current });
            return;
        }
        await route.fallback();
    });

    return {
        setState(next: MockCodeState) {
            current = next;
        },
        getCount: () => getCount,
        posts,
        puts,
    };
}

for (const role of ["admin", "viewer"] as const)
    for (const [licenceKind, code, shown] of [
        ["licensed", null, true],
        [undefined, null, true],
        ["unlicensed", null, false],
        ["unlicensed", { code: CODE_A, registered_name: NAME_A }, true],
    ] as const)
        test(`the EIC code of ${licenceKind ?? "an undeclared"} plant ${code ? "with" : "without"} a code is ${shown ? "shown to" : "hidden from"} ${role}`, async ({
            page,
        }) => {
            await setupAdminSettings(page, {
                role,
                licenceKind,
                marketCode: code,
                initialState: code
                    ? codeState("v1", {
                          state: "connected",
                          revision: 1,
                          ...code,
                      })
                    : codeState("v0"),
            });
            const read =
                role === "admin"
                    ? page.waitForResponse(`**${CODE_PATH}`)
                    : null;
            await page.goto(SETTINGS_URL);
            await read;
            await expect(
                page.getByRole("button", {
                    name: "Download technical details (Excel)",
                }),
            ).toBeVisible();
            const label =
                role === "admin"
                    ? page.getByRole("heading", { name: "EIC code" })
                    : page.locator("dt", { hasText: "EIC code" });
            await expect(label).toHaveCount(shown ? 1 : 0);
        });

test("an unlicensed plant with a planned licence can enter its EIC code beforehand", async ({
    page,
}) => {
    await setupAdminSettings(page, {
        licenceKind: "unlicensed",
        licencePlanned: true,
    });
    await page.goto(SETTINGS_URL);
    await expect(codeField(page, TEXT.en.eicLabel)).toBeVisible();
});

test("an unlicensed plant keeps the EIC code in sight while a proposal is open and after it is withdrawn", async ({
    page,
}) => {
    await setupAdminSettings(page, {
        licenceKind: "unlicensed",
        initialState: codeState(
            "v1",
            { state: "none" },
            { state: "not_found", id: 7, code: CODE_B },
        ),
        onPost: () => ({ status: 200, json: codeState("v2") }),
    });
    await page.goto(SETTINGS_URL);
    const heading = page.getByRole("heading", { name: "EIC code" });
    await expect(heading).toBeVisible();
    await page.getByRole("button", { name: TEXT.en.withdraw }).click();
    await expect(codeField(page, TEXT.en.eicLabel)).toBeVisible();
    await expect(heading).toBeVisible();
});

test("a plant found by its name is proposed by its code and confirmed by its name", async ({
    page,
}) => {
    const found = codeState("v2", undefined, {
        state: "found",
        id: 10,
        code: CODE_A,
        registered_name: NAME_A,
    });
    const mock = await setupAdminSettings(page, {
        initialState: codeState("v1"),
        onPost: () => ({ status: 200, json: found }),
    });
    await page.route("**/api/tenants/1/registered-plants/?*", (route) =>
        route.fulfill({
            json: {
                plants: [{ name: NAME_A, code: CODE_A }],
                more: false,
                list_held: true,
            },
        }),
    );
    await page.goto(SETTINGS_URL);
    await page
        .getByRole("searchbox", { name: "Find your plant by name" })
        .fill("alpha");
    await page
        .getByRole("button", { name: `${NAME_A} ${CODE_A}`, exact: true })
        .click();
    await expect(codeField(page, TEXT.en.eicLabel)).toHaveValue(CODE_A);
    expect(mock.posts).toEqual([]);
    await page.getByRole("button", { name: TEXT.en.checkCode }).click();
    await expect(
        page.getByText(TEXT.en.firstFound(NAME_A, CODE_A)),
    ).toBeVisible();
    await page
        .getByRole("button", { name: TEXT.en.connect, exact: true })
        .click();
    await expect
        .poll(() => mock.posts)
        .toEqual([
            { operation: "propose", expected_version: "v1", code: CODE_A },
            { operation: "connect", expected_version: "v2", proposal_id: 10 },
        ]);
});

test("technical details carry no EIC code field and save in one tap", async ({
    page,
}) => {
    const mock = await setupAdminSettings(page, {
        initialState: codeState("v1", {
            state: "connected",
            code: CODE_A,
            registered_name: NAME_A,
            revision: 1,
        }),
        marketCode: { code: CODE_A, registered_name: NAME_A },
    });

    await page.goto(SETTINGS_URL);
    const saveButton = page.getByRole("button", {
        name: TEXT.en.saveDetails,
        exact: true,
    });
    await expect(saveButton).toBeVisible();
    const detailsForm = page.locator("form").filter({ has: saveButton });
    await expect(detailsForm.getByLabel(/EIC/)).toHaveCount(0);

    await detailsForm
        .getByLabel("Plant name", { exact: true })
        .fill("Renamed array");
    await saveButton.click();
    await expect.poll(() => mock.puts.length).toBe(1);
    expect(mock.puts[0]).not.toHaveProperty("eic");
});

for (const language of ["en", "tr"] as const) {
    test(`empty to first found, confirmation, collapsed connected state and E1 payload (${language})`, async ({
        page,
    }) => {
        const t = TEXT[language];
        const checkingState = codeState(
            "v2",
            { state: "none" },
            {
                state: "checking",
                id: 10,
                code: CODE_A,
            },
        );
        const match = { id: 10, code: CODE_A, registered_name: NAME_A };
        const foundState = codeState("v3", undefined, {
            ...match,
            state: "found",
        });
        const acceptedState = codeState("confirmed", undefined, {
            ...match,
            state: "accepted",
            awaits_approval: false,
        });
        const connectedState = codeState("v4", {
            state: "connected",
            code: CODE_A,
            registered_name: NAME_A,
            revision: 1,
        });

        let pollTick = 0;
        const mock = await setupAdminSettings(page, {
            language,
            initialState: codeState("v1"),
            onGet: () => {
                pollTick += 1;
                if (pollTick === 2) return { status: 200, json: foundState };
                return null;
            },
            onPost: (body) => {
                if (body.operation === "propose") {
                    return { status: 200, json: checkingState };
                }
                if (body.operation === "connect") {
                    return { status: 200, json: acceptedState };
                }
                return {
                    status: 400,
                    json: errorBody("invalid_request", "Unexpected"),
                };
            },
        });

        await page.goto(SETTINGS_URL);
        const panel = page.locator("section").filter({
            has: page.getByRole("heading", {
                name: t.panelHeading,
                exact: true,
            }),
        });
        await expect(panel).toBeVisible();

        const input = codeField(panel, t.eicLabel);
        await expect(input).toBeVisible();
        await input.fill(CODE_A);
        await panel
            .getByRole("button", { name: t.checkCode, exact: true })
            .click();

        await expect(
            panel.getByText(t.checkingEmpty(CODE_A), { exact: true }),
        ).toBeVisible();
        await expect(liveRegion(page)).toHaveText(t.checkingEmpty(CODE_A));
        await expect(
            panel.getByRole("button", { name: t.withdraw, exact: true }),
        ).toBeVisible();
        await expect(input).toHaveCount(0);

        mock.setState(foundState);
        await page.clock.fastForward(cadence.live);
        await expect(
            panel.getByText(t.firstFound(NAME_A, CODE_A), { exact: true }),
        ).toBeVisible();
        await expect(input).toHaveCount(0);

        await panel
            .getByRole("button", { name: t.connect, exact: true })
            .click();
        await expect(panel).toContainText(t.acceptedApproved);
        await expect(liveRegion(page)).toHaveText(t.acceptedApproved);
        mock.setState(connectedState);
        await page.clock.fastForward(cadence.live);
        await expect(
            panel.getByText(t.connected(NAME_A, CODE_A), { exact: true }),
        ).toBeVisible();
        await expect(
            panel.getByRole("button", { name: t.changeCode, exact: true }),
        ).toBeVisible();
        await expect(
            panel.getByRole("button", { name: t.removeCode, exact: true }),
        ).toBeVisible();
        await expect(input).toHaveCount(0);
        await expect(panel.getByText(t.checkingConnected(CODE_A))).toHaveCount(
            0,
        );
        await expect(panel.getByRole("button", { name: t.cancel })).toHaveCount(
            0,
        );
        await expect(
            panel.getByRole("button", { name: t.withdraw }),
        ).toHaveCount(0);
        await expect(
            panel.getByRole("button", { name: t.switchConnection }),
        ).toHaveCount(0);

        // E1 invariant: connected with proposal=none does not poll.
        const readsBefore = mock.getCount();
        await page.clock.fastForward(cadence.live * 2);
        expect(mock.getCount()).toBe(readsBefore);

        // Change code reveals input; Cancel collapses without POST.
        const postsBefore = mock.posts.length;
        await panel
            .getByRole("button", { name: t.changeCode, exact: true })
            .click();
        await expect(input).toBeVisible();
        await panel
            .getByRole("button", { name: t.cancel, exact: true })
            .click();
        await expect(input).toHaveCount(0);
        expect(mock.posts.length).toBe(postsBefore);
    });

    test(`replacement, withdrawal, needs review, accepted polling and held states (${language})`, async ({
        page,
    }) => {
        const t = TEXT[language];
        const connectedA = codeState("v1", {
            state: "connected",
            code: CODE_A,
            registered_name: NAME_A,
            revision: 1,
        });
        const checkingB = codeState("v2", connectedA.connection, {
            state: "checking",
            id: 20,
            code: CODE_B,
        });
        const notFoundConnected = codeState("v3", connectedA.connection, {
            state: "not_found",
            id: 20,
            code: CODE_B,
        });
        const match = { id: 21, code: CODE_B, registered_name: NAME_B };
        const foundB = codeState("v4", connectedA.connection, {
            ...match,
            state: "found",
        });
        const acceptedB = codeState("confirmed", connectedA.connection, {
            ...match,
            state: "accepted",
            awaits_approval: false,
        });
        const connectedB = codeState("v5", {
            state: "connected",
            code: CODE_B,
            registered_name: NAME_B,
            revision: 2,
        });

        let proposeCount = 0;
        const mock = await setupAdminSettings(page, {
            language,
            initialState: connectedA,
            onPost: (body) => {
                if (body.operation === "propose") {
                    proposeCount += 1;
                    return {
                        status: 200,
                        json: proposeCount === 1 ? checkingB : foundB,
                    };
                }
                if (body.operation === "withdraw") {
                    return { status: 200, json: connectedA };
                }
                if (body.operation === "connect") {
                    return { status: 200, json: acceptedB };
                }
                return {
                    status: 400,
                    json: errorBody("invalid_request", "Bad"),
                };
            },
        });

        await page.goto(SETTINGS_URL);
        const panel = page.locator("section").filter({
            has: page.getByRole("heading", {
                name: t.panelHeading,
                exact: true,
            }),
        });

        const input = codeField(panel, t.eicLabel);

        await panel
            .getByRole("button", { name: t.changeCode, exact: true })
            .click();
        await expect(
            panel.getByText(t.connected(NAME_A, CODE_A), { exact: true }),
        ).toBeVisible();
        await input.fill(CODE_B);
        await panel
            .getByRole("button", { name: t.checkCode, exact: true })
            .click();
        await expect(
            panel.getByText(t.connected(NAME_A, CODE_A), { exact: true }),
        ).toBeVisible();
        await expect(
            panel.getByText(t.checkingConnected(CODE_B), { exact: true }),
        ).toBeVisible();
        await expect(input).toHaveCount(0);

        mock.setState(notFoundConnected);
        await page.clock.fastForward(cadence.live);
        await expect(
            panel.getByText(t.connected(NAME_A, CODE_A), { exact: true }),
        ).toBeVisible();
        await expect(
            panel.getByText(t.notFoundConnected(CODE_B), { exact: true }),
        ).toBeVisible();
        await expect(input).toHaveCount(0);
        const correctBtnConnected = panel.getByRole("button", {
            name: t.correctCode,
            exact: true,
        });
        await expect(correctBtnConnected).toBeVisible();
        await expect(correctBtnConnected).toHaveClass("button");
        await expect(
            panel.getByRole("link", { name: CONTACT }),
        ).toHaveAttribute("href", `mailto:${CONTACT}`);
        await correctBtnConnected.click();
        await expect(
            panel.getByText(t.connected(NAME_A, CODE_A), { exact: true }),
        ).toBeVisible();
        await expect(input).toHaveValue(CODE_B);
        await expect(input).toBeFocused();
        const postsBeforeCancelCorrect = mock.posts.length;
        await panel
            .getByRole("button", { name: t.cancel, exact: true })
            .click();
        expect(mock.posts.length).toBe(postsBeforeCancelCorrect);
        await expect(correctBtnConnected).toBeFocused();
        await panel
            .getByRole("button", { name: t.withdraw, exact: true })
            .click();
        await expect(
            panel.getByText(t.connected(NAME_A, CODE_A), { exact: true }),
        ).toBeVisible();

        await panel
            .getByRole("button", { name: t.changeCode, exact: true })
            .click();
        await input.fill(CODE_B);
        await panel
            .getByRole("button", { name: t.checkCode, exact: true })
            .click();
        await expect(
            panel.getByText(t.currentPlant(NAME_A, CODE_A), { exact: true }),
        ).toBeVisible();
        await expect(
            panel.getByText(t.newPlant(NAME_B, CODE_B), { exact: true }),
        ).toBeVisible();
        await expect(input).toHaveCount(0);
        await panel
            .getByRole("button", { name: t.switchConnection, exact: true })
            .click();
        await expect(panel.getByText(t.staysOn, { exact: true })).toBeVisible();
        await expect(panel).toContainText(t.acceptedApproved);
        mock.setState(connectedB);
        await page.clock.fastForward(cadence.live);
        await expect(liveRegion(page)).toHaveText(t.connected(NAME_B, CODE_B));
        await expect(
            panel.getByText(t.connected(NAME_B, CODE_B), { exact: true }),
        ).toBeVisible();

        // Needs review while connected: keeps registered plant line visible and names tried code.
        mock.setState(
            codeState("v5b", connectedB.connection, {
                state: "needs_review",
                id: 29,
                code: CODE_A,
            }),
        );
        await page.reload();
        await expect(
            panel.getByText(t.connected(NAME_B, CODE_B), { exact: true }),
        ).toBeVisible();
        await expect(
            panel.locator("p").filter({ hasText: t.needsReview(CODE_A) }),
        ).toBeVisible();
        await expect(
            panel.locator("p").filter({ hasText: t.needsReview(CODE_A) }),
        ).toHaveText(t.needsReview(CODE_A));
        await expect(
            panel.getByRole("button", { name: t.withdraw, exact: true }),
        ).toBeVisible();

        // Not-found without connection -> names tried code, Correct code reopens with tried code and submits replacement.
        mock.setState(
            codeState(
                "v6",
                { state: "none" },
                {
                    state: "not_found",
                    id: 30,
                    code: CODE_A,
                },
            ),
        );
        await page.reload();
        await expect(
            panel.getByText(t.notFoundEmpty(CODE_A), { exact: true }),
        ).toBeVisible();
        await expect(
            panel.getByRole("link", { name: CONTACT }),
        ).toHaveAttribute("href", `mailto:${CONTACT}`);
        await expect(
            panel.getByRole("button", { name: t.correctCode, exact: true }),
        ).toBeVisible();
        await expect(
            panel.getByRole("button", { name: t.withdraw, exact: true }),
        ).toBeVisible();
        await panel
            .getByRole("button", { name: t.correctCode, exact: true })
            .click();
        await expect(input).toHaveValue(CODE_A);
        await input.fill(CODE_B);
        await panel
            .getByRole("button", { name: t.checkCode, exact: true })
            .click();
        expect(mock.posts.at(-1)).toMatchObject({
            operation: "propose",
            expected_version: "v6",
            code: CODE_B,
        });

        // Needs review without connection: plain wording naming the code and differing from checking.
        mock.setState(
            codeState(
                "v7",
                { state: "none" },
                {
                    state: "needs_review",
                    id: 31,
                    code: CODE_A,
                },
            ),
        );
        await page.reload();
        await expect(
            panel.locator("p").filter({ hasText: t.needsReview(CODE_A) }),
        ).toBeVisible();
        await expect(
            panel.locator("p").filter({ hasText: t.needsReview(CODE_A) }),
        ).toHaveText(t.needsReview(CODE_A));
        expect(t.needsReview(CODE_A)).not.toBe(t.checkingEmpty(CODE_A));
        await expect(
            panel.getByRole("button", { name: t.withdraw, exact: true }),
        ).toBeVisible();

        // Accepted before approval.
        mock.setState(
            codeState(
                "v8",
                { state: "none" },
                {
                    state: "accepted",
                    id: 32,
                    code: CODE_A,
                    registered_name: NAME_A,
                    awaits_approval: true,
                },
            ),
        );
        await page.reload();
        await expect(
            panel.getByText(t.acceptedPending, { exact: true }),
        ).toBeVisible();
        await expect(
            panel.getByRole("button", { name: t.withdraw, exact: true }),
        ).toBeVisible();

        // Accepted on approved plant (restored) -> polls into connected line.
        mock.setState(
            codeState(
                "v9",
                { state: "none" },
                {
                    state: "accepted",
                    id: 33,
                    code: CODE_A,
                    registered_name: NAME_A,
                    awaits_approval: false,
                },
            ),
        );
        await page.reload();
        const waiting = panel
            .locator("p")
            .filter({ hasText: t.acceptedApproved });
        await expect(waiting).toBeVisible();
        await expect(waiting).toHaveText(t.acceptedApproved);
        await expect(liveRegion(page)).toBeEmpty();
        mock.setState(connectedA);
        await page.clock.fastForward(cadence.live);
        await expect(
            panel.getByText(t.connected(NAME_A, CODE_A), { exact: true }),
        ).toBeVisible();

        // Held state: held notice, no Remove, input ready for replacement.
        mock.setState(
            codeState("v10", {
                state: "held",
                code: CODE_A,
                registered_name: NAME_A,
                revision: 1,
            }),
        );
        await page.reload();
        await expect(
            panel.locator("p").filter({ hasText: t.held }),
        ).toBeVisible();
        await expect(panel.locator("p").filter({ hasText: t.held })).toHaveText(
            t.held,
        );
        await expect(
            panel.getByRole("button", { name: t.removeCode }),
        ).toHaveCount(0);
        await expect(input).toBeVisible();
    });
}

test("remove confirmation returns focus, 409 shows fresh state, failed write keeps code, read failure retries", async ({
    page,
}) => {
    const t = TEXT.en;
    const connectedA = codeState("v1", {
        state: "connected",
        code: CODE_A,
        registered_name: NAME_A,
        revision: 1,
    });
    const foundB = codeState("v2", connectedA.connection, {
        state: "found",
        id: 40,
        code: CODE_B,
        registered_name: NAME_B,
    });
    const freshAfterConflict = codeState("v3", {
        state: "held",
        code: CODE_A,
        registered_name: NAME_A,
        revision: 1,
    });

    let failFirstGet = true;
    let failPropose = true;
    const mock = await setupAdminSettings(page, {
        initialState: connectedA,
        onGet: () => {
            if (failFirstGet) {
                failFirstGet = false;
                return {
                    status: 503,
                    json: errorBody("busy", "Code service unavailable."),
                };
            }
            return null;
        },
        onPost: (body) => {
            if (body.operation === "remove") {
                return { status: 200, json: codeState("v4") };
            }
            if (body.operation === "propose" && failPropose) {
                failPropose = false;
                return {
                    status: 503,
                    json: errorBody("busy", "Could not check code right now."),
                };
            }
            if (body.operation === "connect") {
                return {
                    status: 409,
                    json: {
                        code: "plant_code_changed",
                        message: t.conflict,
                        current: freshAfterConflict,
                    },
                };
            }
            return { status: 200, json: connectedA };
        },
    });

    await page.goto(SETTINGS_URL);
    const panel = page.locator("section").filter({
        has: page.getByRole("heading", { name: t.panelHeading, exact: true }),
    });

    // Read failure offers Retry.
    await expect(panel.getByText("Code service unavailable.")).toBeVisible();
    await panel.getByRole("button", { name: t.retry, exact: true }).click();
    await expect(
        panel.getByText(t.connected(NAME_A, CODE_A), { exact: true }),
    ).toBeVisible();

    // Remove confirmation returns focus on Cancel, then removes on confirm.
    const removeBtn = panel.getByRole("button", {
        name: t.removeCode,
        exact: true,
    });
    const removeConfirm = panel.getByRole("region", {
        name: t.removeConfirmTitle(CODE_A),
        exact: true,
    });
    const input = codeField(panel, t.eicLabel);
    await removeBtn.click();
    await expect(removeConfirm).toBeVisible();
    await expect(
        removeConfirm.getByText(t.removeConfirm, { exact: true }),
    ).toBeVisible();
    await expect(input).toHaveCount(0);
    await removeConfirm
        .getByRole("button", { name: t.cancel, exact: true })
        .click();
    await expect(removeConfirm).toBeHidden();
    await expect(removeBtn).toBeFocused();
    await removeBtn.click();
    await expect(removeConfirm).toBeVisible();
    await removeConfirm
        .getByRole("button", { name: t.removeCode, exact: true })
        .click();
    await expect(removeConfirm).toBeHidden();
    await expect(input).toBeVisible();

    // Failed write keeps typed code.
    await input.fill(CODE_B);
    await panel.getByRole("button", { name: t.checkCode, exact: true }).click();
    await expect(
        panel.getByText("Could not check code right now."),
    ).toBeVisible();
    await expect(input).toHaveValue(CODE_B);

    // 409 conflict displays conflict text and fresh state from response.
    mock.setState(foundB);
    await page.reload();
    await panel
        .getByRole("button", { name: t.switchConnection, exact: true })
        .click();
    await expect(
        panel.getByText(t.confirmationConflict, { exact: true }),
    ).toBeVisible();
    await expect(panel.locator("p").filter({ hasText: t.held })).toBeVisible();
    await expect(panel.locator("p").filter({ hasText: t.held })).toHaveText(
        t.held,
    );
});

for (const width of [320, 390, 1280] as const) {
    test(`long registered name wraps without sideways scrolling at ${width}px and 200% text with keyboard reach`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height: 844 });
        await setupAdminSettings(page, {
            initialState: codeState("v1", {
                state: "connected",
                code: CODE_A,
                registered_name: LONG_NAME,
                revision: 1,
            }),
        });
        await page.goto(SETTINGS_URL);
        const panel = page.locator("section").filter({
            has: page.getByRole("heading", {
                name: TEXT.en.panelHeading,
                exact: true,
            }),
        });
        await expect(
            panel.getByText(TEXT.en.connected(LONG_NAME, CODE_A), {
                exact: true,
            }),
        ).toBeVisible();

        const overflow = await page.evaluate(
            () => document.documentElement.scrollWidth > window.innerWidth,
        );
        expect(overflow).toBe(false);

        if (width === 320) {
            await page.evaluate(() => {
                document.documentElement.style.fontSize = "200%";
            });
            const panelOverflow = await panel.evaluate(
                (element) => element.scrollWidth > element.clientWidth,
            );
            expect(panelOverflow).toBe(false);
        }

        const changeBtn = panel.getByRole("button", {
            name: TEXT.en.changeCode,
            exact: true,
        });
        await changeBtn.focus();
        await expect(changeBtn).toBeFocused();
        await page.keyboard.press("Enter");
        await expect(codeField(panel, TEXT.en.eicLabel)).toBeVisible();
    });
}

test("viewer sees read-only market code, read-only visit triggers support strip 403, editing visit acts as admin", async ({
    page,
}) => {
    // 1. Viewer: read-only row label and value from market_code in EN and TR, zero requests to /code/.
    for (const language of ["en", "tr"] as const) {
        const viewerMock = await setupAdminSettings(page, {
            language,
            role: "viewer",
            marketCode: { code: CODE_A, registered_name: NAME_A },
        });
        await page.goto(SETTINGS_URL);
        const row = page.locator("dl div").filter({
            has: page.locator("dt", { hasText: TEXT[language].readOnlyLabel }),
        });
        await expect(row.locator("dt")).toHaveText(
            TEXT[language].readOnlyLabel,
        );
        await expect(row.locator("dd")).toHaveText(`${NAME_A} · ${CODE_A}`);
        await expect(
            page.getByRole("button", { name: TEXT[language].checkCode }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: TEXT[language].changeCode }),
        ).toHaveCount(0);
        expect(viewerMock.getCount()).toBe(0);
    }

    // 2. Support visit (read-only then editing).
    const account = accountWith({ ...adminUser, id: 71 });
    await mockApi(page, { account: { current: account } });
    let editing = false;
    const visit = {
        visit_id: 71,
        tenant_id: 1,
        workspace: "Sunfield Energy",
        ends_at: "2026-11-10T12:30:00Z",
    };
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionAnswer(account, null),
                language: "en",
                support: { ...visit, editing },
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
            ]),
        }),
    );
    const connectedA = codeState("v1", {
        state: "connected",
        code: CODE_A,
        registered_name: NAME_A,
        revision: 1,
    });
    const checkingB = codeState("v2", connectedA.connection, {
        state: "checking",
        id: 50,
        code: CODE_B,
    });
    await page.route(`**${CODE_PATH}`, async (route) => {
        if (route.request().method() === "GET") {
            await route.fulfill({ json: connectedA });
            return;
        }
        if (!editing) {
            await route.fulfill({
                status: 403,
                json: errorBody(
                    "support_read_only",
                    "Turn on editing to change this workspace.",
                ),
            });
            return;
        }
        await route.fulfill({ json: checkingB });
    });

    await page.goto(SETTINGS_URL);
    const panel = page.locator("section").filter({
        has: page.getByRole("heading", {
            name: TEXT.en.panelHeading,
            exact: true,
        }),
    });
    await expect(
        panel.getByText(TEXT.en.connected(NAME_A, CODE_A), { exact: true }),
    ).toBeVisible();
    await panel
        .getByRole("button", { name: TEXT.en.changeCode, exact: true })
        .click();
    await codeField(panel, TEXT.en.eicLabel).fill(CODE_B);
    await panel
        .getByRole("button", { name: TEXT.en.checkCode, exact: true })
        .click();
    await expect(
        page.getByText("Turn on editing to change this workspace."),
    ).toBeVisible();

    editing = true;
    await page.reload();
    await panel
        .getByRole("button", { name: TEXT.en.changeCode, exact: true })
        .click();
    await codeField(panel, TEXT.en.eicLabel).fill(CODE_B);
    await panel
        .getByRole("button", { name: TEXT.en.checkCode, exact: true })
        .click();
    await expect(
        panel.getByText(TEXT.en.connected(NAME_A, CODE_A), { exact: true }),
    ).toBeVisible();
    await expect(
        panel.getByText(TEXT.en.checkingConnected(CODE_B), { exact: true }),
    ).toBeVisible();
});

test("background refresh from code A to code B closes remove confirmation and requires reopening", async ({
    page,
}) => {
    const t = TEXT.en;
    const connectedA = codeState("v1", {
        state: "connected",
        code: CODE_A,
        registered_name: NAME_A,
        revision: 1,
    });
    const connectedB = codeState("v2", {
        state: "connected",
        code: CODE_B,
        registered_name: NAME_B,
        revision: 2,
    });
    const connectedBV3 = codeState("v3", {
        state: "connected",
        code: CODE_B,
        registered_name: NAME_B,
        revision: 2,
    });

    const mock = await setupAdminSettings(page, {
        initialState: connectedA,
        onPost: (body) => {
            if (body.operation === "remove") {
                return { status: 200, json: codeState("v4") };
            }
            return {
                status: 400,
                json: errorBody("invalid_request", "Unexpected"),
            };
        },
    });

    await page.goto(SETTINGS_URL);
    const panel = page.locator("section").filter({
        has: page.getByRole("heading", { name: t.panelHeading, exact: true }),
    });
    await expect(
        panel.getByText(t.connected(NAME_A, CODE_A), { exact: true }),
    ).toBeVisible();

    const removeButton = panel.getByRole("button", {
        name: t.removeCode,
        exact: true,
    });
    const confirmRegionA = panel.getByRole("region", {
        name: t.removeConfirmTitle(CODE_A),
        exact: true,
    });
    const confirmRegionB = panel.getByRole("region", {
        name: t.removeConfirmTitle(CODE_B),
        exact: true,
    });
    const confirmText = panel.getByText(t.removeConfirm, { exact: true });
    // TanStack Query refetches stale queries on window visibilitychange.
    async function refresh() {
        const before = mock.getCount();
        await page.clock.fastForward(3_000);
        await page.evaluate(() =>
            window.dispatchEvent(new Event("visibilitychange")),
        );
        await expect.poll(() => mock.getCount()).toBeGreaterThan(before);
    }

    await removeButton.click();
    await expect(confirmRegionA).toBeVisible();
    await expect(confirmText).toBeVisible();
    await expect(panel.locator('[data-focus="confirm"]')).toBeFocused();

    await refresh();
    await expect(confirmRegionA).toBeVisible();
    await expect(confirmText).toBeVisible();
    await expect(panel.locator('[data-focus="confirm"]')).toBeFocused();

    mock.setState(connectedB);
    await refresh();
    await expect(
        panel.getByText(t.connected(NAME_B, CODE_B), { exact: true }),
    ).toBeVisible();
    await expect(confirmRegionA).toBeHidden();
    await expect(confirmText).toHaveCount(0);
    await expect(removeButton).toBeFocused();
    expect(mock.posts).toHaveLength(0);

    await removeButton.click();
    await expect(confirmRegionB).toBeVisible();
    await expect(confirmText).toBeVisible();
    const cancelButton = confirmRegionB.getByRole("button", {
        name: t.cancel,
        exact: true,
    });
    await cancelButton.focus();
    await expect(cancelButton).toBeFocused();
    mock.setState(connectedBV3);
    await refresh();
    await expect(confirmRegionB).toBeHidden();
    await expect(confirmText).toHaveCount(0);
    await expect(removeButton).toBeFocused();
    expect(mock.posts).toHaveLength(0);

    await removeButton.click();
    await expect(confirmRegionB).toBeVisible();
    await expect(confirmText).toBeVisible();
    await confirmRegionB
        .getByRole("button", { name: t.removeCode, exact: true })
        .click();
    await expect(confirmRegionB).toBeHidden();
    await expect(codeField(panel, t.eicLabel)).toBeVisible();
    expect(mock.posts).toEqual([
        { operation: "remove", code: CODE_B, expected_version: "v3" },
    ]);
});

test("background refresh restores panel focus only when dismissed remove confirmation held focus", async ({
    page,
}) => {
    const t = TEXT.en;
    const connectedA = codeState("v1", {
        state: "connected",
        code: CODE_A,
        registered_name: NAME_A,
        revision: 1,
    });
    const connectedB = codeState("v2", {
        state: "connected",
        code: CODE_B,
        registered_name: NAME_B,
        revision: 2,
    });
    const mock = await setupAdminSettings(page, {
        initialState: connectedA,
    });

    await page.goto(SETTINGS_URL);
    const panel = page.locator("section").filter({
        has: page.getByRole("heading", { name: t.panelHeading, exact: true }),
    });
    const removeButton = panel.getByRole("button", {
        name: t.removeCode,
        exact: true,
    });
    const confirmRegionA = panel.getByRole("region", {
        name: t.removeConfirmTitle(CODE_A),
        exact: true,
    });
    const confirmRegionB = panel.getByRole("region", {
        name: t.removeConfirmTitle(CODE_B),
        exact: true,
    });
    const confirmText = panel.getByText(t.removeConfirm, { exact: true });
    const outsideButton = page.getByRole("button", {
        name: t.saveDetails,
        exact: true,
    });
    await expect(removeButton).toBeVisible();
    // TanStack Query refetches stale queries on window visibilitychange.
    async function refresh() {
        const before = mock.getCount();
        await page.clock.fastForward(3_000);
        await page.evaluate(() =>
            window.dispatchEvent(new Event("visibilitychange")),
        );
        await expect.poll(() => mock.getCount()).toBeGreaterThan(before);
    }

    await removeButton.click();
    await expect(confirmRegionA).toBeVisible();
    await expect(confirmText).toBeVisible();
    await expect(panel.locator('[data-focus="confirm"]')).toBeFocused();
    await outsideButton.focus();
    await expect(outsideButton).toBeFocused();

    mock.setState(connectedB);
    await refresh();
    await expect(confirmRegionA).toBeHidden();
    await expect(confirmText).toHaveCount(0);
    await expect(outsideButton).toBeFocused();

    await removeButton.click();
    await expect(confirmRegionB).toBeVisible();
    await expect(confirmText).toBeVisible();
    await expect(panel.locator('[data-focus="confirm"]')).toBeFocused();
    mock.setState(codeState("v3"));
    await refresh();
    await expect(confirmRegionB).toBeHidden();
    await expect(confirmText).toHaveCount(0);
    await expect(codeField(panel, t.eicLabel)).toBeFocused();
});

test("accepting a pending code refreshes Forecast before polling", async ({
    page,
}) => {
    let accepted = false;
    let refreshed = false;
    const proposal = { id: 44, code: CODE_A, registered_name: NAME_A };
    await setupAdminSettings(page, {
        initialState: codeState(
            "found",
            { state: "none" },
            { ...proposal, state: "found" },
        ),
        onPost: () => {
            accepted = true;
            return {
                status: 200,
                json: codeState(
                    "accepted",
                    { state: "none" },
                    { ...proposal, state: "accepted", awaits_approval: true },
                ),
            };
        },
    });
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (accepted) refreshed = true;
        const review = { code: "in_review", actor: "platform_admin" };
        const reasons = accepted
            ? [review]
            : [
                  {
                      code: "no_production_data",
                      actor: "workspace_admin",
                      remedy: "market_code_connect",
                  },
                  review,
              ];
        return route.fulfill({
            json: paged([
                {
                    ...region,
                    status: "pending",
                    plant: {
                        ...plant,
                        current_configuration: null,
                        parameters: {
                            ...plant.parameters,
                            forecast_reasons: reasons,
                        },
                    },
                },
            ]),
        });
    });
    await page.goto(SETTINGS_URL);
    await page
        .getByRole("button", { name: TEXT.en.connect, exact: true })
        .click();
    await expect(
        page.locator("section").getByText(TEXT.en.acceptedPending),
    ).toBeVisible();
    await expect.poll(() => refreshed).toBe(true);
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    await expect(
        page.getByText(
            "The first forecast needs at least 7 days of market meter readings; past days count too.",
        ),
    ).toBeVisible();
    await expect(
        page.getByText(/(?:Connect|Confirm) it in Settings/),
    ).toHaveCount(0);
});

for (const language of ["en", "tr"] as const) {
    for (const width of [390, 1280]) {
        test(`confirmation progress and code correction in Settings (${language}, ${width}px)`, async ({
            page,
        }) => {
            const t = TEXT[language];
            const tr = language === "tr";
            const pending = t.acceptedPending;
            const found = {
                id: 12,
                state: "found",
                code: CODE_B,
                registered_name: NAME_B,
            } as const;
            const accepted = {
                ...found,
                state: "accepted",
                awaits_approval: true,
            } as const;
            const current = {
                state: "connected",
                code: CODE_A,
                registered_name: NAME_A,
                revision: 1,
            } as const;
            await page.setViewportSize({ width, height: 844 });
            const mock = await setupAdminSettings(page, {
                language,
                initialState: codeState("match", undefined, found),
                onPost: (body) => ({
                    status: 200,
                    json:
                        body.operation === "connect"
                            ? codeState("confirmed", undefined, accepted)
                            : codeState("corrected", undefined, {
                                  state: "checking",
                                  code: CODE_A,
                                  id: 13,
                              }),
                }),
            });
            await page.goto(SETTINGS_URL);
            const panel = page.locator("section").filter({
                has: page.getByRole("heading", {
                    name: t.panelHeading,
                    exact: true,
                }),
            });
            const button = (name: string) =>
                panel.getByRole("button", { name, exact: true });
            const contact = panel.getByRole("link", { name: CONTACT });
            const correct = button(t.correctCode);
            const input = codeField(panel, t.eicLabel);
            const fits = async () =>
                expect(
                    await page.evaluate(
                        () =>
                            document.documentElement.scrollWidth <=
                            window.innerWidth,
                    ),
                ).toBe(true);
            await expect(button(t.connect)).toBeVisible();
            expect(await panel.innerText()).toContain(
                `${tr ? "Kayıtlı santral bulundu" : "Registered plant found"}: ${NAME_B} · ${CODE_B}.`,
            );
            expect(await panel.innerText()).not.toMatch(
                /Connect to start|Üretim verisi için/,
            );
            await fits();
            await button(t.connect).click();
            await expect(
                panel.getByText(pending, { exact: true }),
            ).toBeVisible();
            await expect(liveRegion(page)).toHaveText(pending);
            await expect(panel.getByRole("heading")).toBeFocused();
            await page.keyboard.press("Enter");
            await expect(input).toHaveCount(0);
            await expect(correct).toHaveClass("button secondary");
            await expect(button(t.withdraw)).toBeVisible();
            await expect(panel.locator("p").first()).toHaveText(pending);
            await correct.click();
            await expect(input).toHaveValue(CODE_B);
            await expect(input).toBeFocused();
            await button(t.cancel).click();
            await expect(correct).toBeFocused();
            await fits();
            mock.setState(
                codeState("approved", undefined, {
                    ...accepted,
                    awaits_approval: false,
                }),
            );
            await page.clock.fastForward(cadence.live);
            await expect(panel.locator("p").first()).toHaveText(
                t.acceptedApproved,
            );
            await expect(liveRegion(page)).toHaveText(t.acceptedApproved);
            await expect(correct).toHaveClass("button secondary");
            await expect(contact).toHaveAttribute("href", `mailto:${CONTACT}`);
            await fits();
            await correct.click();
            await expect(input).toHaveValue(CODE_B);
            mock.setState(
                codeState("updated", undefined, {
                    ...accepted,
                    awaits_approval: false,
                }),
            );
            await page.clock.fastForward(cadence.live);
            await expect(input).toHaveCount(0);
            await expect(correct).toBeVisible();
            mock.setState(
                codeState("live", {
                    ...current,
                    code: CODE_B,
                    registered_name: NAME_B,
                }),
            );
            await page.clock.fastForward(cadence.live);
            await expect(
                panel.getByText(t.connected(NAME_B, CODE_B), { exact: true }),
            ).toBeVisible();
            await expect(liveRegion(page)).toHaveText(
                t.connected(NAME_B, CODE_B),
            );
            await expect(button(t.changeCode)).toBeFocused();
            for (const state of ["connected", "held"] as const) {
                mock.setState(
                    codeState(
                        "switch",
                        { ...current, state },
                        { ...accepted, awaits_approval: false },
                    ),
                );
                await page.reload();
                await expect(
                    panel.getByText(t.currentPlant(NAME_A, CODE_A), {
                        exact: true,
                    }),
                ).toBeVisible();
                await expect(
                    panel.getByText(t.newPlant(NAME_B, CODE_B), {
                        exact: true,
                    }),
                ).toBeVisible();
                await expect(
                    panel.getByText(
                        state === "connected" ? t.staysOn : t.stopped,
                        { exact: true },
                    ),
                ).toBeVisible();
                await expect(contact).toHaveCount(1);
                await expect(contact).toHaveAttribute(
                    "href",
                    `mailto:${CONTACT}`,
                );
                await fits();
            }
            mock.setState(
                codeState("review", undefined, {
                    state: "needs_review",
                    code: CODE_B,
                    id: 12,
                }),
            );
            await page.reload();
            await expect(panel).toContainText(
                tr
                    ? "Pyracast bu kodu inceliyor"
                    : "Pyracast is reviewing this code",
            );
            await expect(contact).toHaveAttribute("href", `mailto:${CONTACT}`);
            await expect(button(t.withdraw)).toBeVisible();
            await expect(correct).toHaveClass("button secondary");
            await fits();
            await correct.click();
            await expect(input).toHaveValue(CODE_B);
            await input.fill(CODE_A);
            await button(t.checkCode).click();
            await expect(
                panel.getByText(t.checkingEmpty(CODE_A), { exact: true }),
            ).toBeVisible();
            expect(mock.posts).toEqual([
                {
                    operation: "connect",
                    expected_version: "match",
                    proposal_id: 12,
                },
                {
                    operation: "propose",
                    expected_version: "review",
                    code: CODE_A,
                },
            ]);
        });
    }
}

test("a refused switch identifies the new code and keeps the current connection", async ({
    page,
}) => {
    const current = {
        state: "connected",
        code: CODE_A,
        registered_name: NAME_A,
        revision: 1,
    } as const;
    const match = {
        state: "found",
        code: CODE_B,
        registered_name: NAME_B,
        id: 9,
    } as const;
    await setupAdminSettings(page, {
        initialState: codeState("match", current, match),
        onPost: () => ({
            status: 409,
            json: {
                code: "plant_code_changed",
                message: TEXT.en.conflict,
                current: codeState("review", current, {
                    state: "needs_review",
                    code: CODE_B,
                    id: 9,
                }),
            },
        }),
    });
    await page.goto(SETTINGS_URL);
    await page.getByRole("button", { name: TEXT.en.switchConnection }).click();
    await expect(
        page.getByText(TEXT.en.confirmationConflict, { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("The code was not confirmed.", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText(TEXT.en.connected(NAME_A, CODE_A), { exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: TEXT.en.correctCode }).click();
    await expect(codeField(page, TEXT.en.eicLabel)).toHaveValue(CODE_B);
});

test("a completed switch is announced without taking focus from outside text", async ({
    page,
}) => {
    const t = TEXT.en;
    const current = {
        state: "connected",
        code: CODE_A,
        registered_name: NAME_A,
        revision: 1,
    } as const;
    const mock = await setupAdminSettings(page, {
        initialState: codeState("waiting", current, {
            state: "accepted",
            id: 20,
            code: CODE_B,
            registered_name: NAME_B,
            awaits_approval: false,
        }),
    });
    await page.goto(SETTINGS_URL);
    const correct = page.getByRole("button", {
        name: t.correctCode,
        exact: true,
    });
    await correct.focus();
    await expect(correct).toBeFocused();
    await page.locator(".workspace-label").click();
    await expect(page.locator("body")).toBeFocused();
    mock.setState(
        codeState("connected", {
            ...current,
            code: CODE_B,
            registered_name: NAME_B,
            revision: 2,
        }),
    );
    await page.clock.fastForward(cadence.live);
    await expect(
        page.getByRole("button", { name: t.changeCode, exact: true }),
    ).toBeVisible();
    await expect(page.locator("body")).toBeFocused();
    await expect(liveRegion(page)).toHaveText(t.connected(NAME_B, CODE_B));
    await page.reload();
    await expect(
        page.getByText(t.connected(NAME_B, CODE_B), { exact: true }),
    ).toBeVisible();
    await expect(liveRegion(page)).toBeEmpty();
    await expect(
        page.getByRole("status").filter({ hasText: NAME_B }),
    ).toHaveCount(0);
});

test("only Withdraw code gives up a confirmed match", async ({ page }) => {
    const t = TEXT.en;
    const mock = await setupAdminSettings(page, {
        initialState: codeState("confirmed", undefined, {
            state: "accepted",
            id: 37,
            code: CODE_B,
            registered_name: NAME_B,
            awaits_approval: false,
        }),
        onPost: () => ({ status: 200, json: codeState("withdrawn") }),
    });
    await page.goto(SETTINGS_URL);
    const panel = page.locator("section").filter({
        has: page.getByRole("heading", { name: t.panelHeading, exact: true }),
    });
    const button = (name: string) =>
        panel.getByRole("button", { name, exact: true });
    await expect(button(t.correctCode)).toBeVisible();
    await expect(panel.getByRole("button")).toHaveText([
        t.correctCode,
        t.withdraw,
    ]);
    await button(t.correctCode).click();
    await expect(button(t.withdraw)).toHaveCount(0);
    await button(t.cancel).click();
    await expect(button(t.correctCode)).toBeFocused();
    expect(mock.posts).toEqual([]);
    await button(t.withdraw).click();
    await expect(codeField(panel, t.eicLabel)).toHaveValue("");
    expect(mock.posts).toEqual([
        {
            operation: "withdraw",
            expected_version: "confirmed",
            proposal_id: 37,
        },
    ]);
});

for (const language of ["en", "tr"] as const) {
    test(`Settings names the code field beside the name search and keeps it compact (${language})`, async ({
        page,
    }) => {
        const t = TEXT[language];
        await setupAdminSettings(page, { language });
        await page.goto(SETTINGS_URL);
        const input = codeField(page, t.eicLabel);
        await expect(input).toBeVisible();
        await expect(
            page.getByRole("heading", { name: t.panelHeading, exact: true }),
        ).toHaveAttribute("tabindex", "-1");
        for (const width of [1280, 390]) {
            await page.setViewportSize({ width, height: 844 });
            const field = await input.evaluate((element) => ({
                label: (
                    element as HTMLInputElement
                ).labels?.[0]?.getBoundingClientRect().width,
                font: getComputedStyle(element).fontFamily,
                width: element.getBoundingClientRect().width,
                pageWidth: document.documentElement.scrollWidth,
            }));
            expect(field.label).toBeGreaterThan(1);
            expect(field.font).toContain("monospace");
            expect(field.width).toBeLessThan(300);
            expect(field.pageWidth).toBeLessThanOrEqual(width);
        }
    });

    test(`Settings reports a refused confirmation and focuses the notice (${language})`, async ({
        page,
    }) => {
        const t = TEXT[language];
        await setupAdminSettings(page, {
            language,
            initialState: codeState("match", undefined, {
                id: 10,
                code: CODE_A,
                registered_name: LONG_NAME,
                state: "found",
            }),
            onPost: () => ({
                status: 409,
                json: {
                    code: "plant_code_changed",
                    message: t.conflict,
                    current: codeState("next", undefined, {
                        state: "needs_review",
                        id: 11,
                        code: CODE_A,
                    }),
                },
            }),
        });
        await page.goto(SETTINGS_URL);
        await page
            .getByRole("button", { name: t.connect, exact: true })
            .click();
        await expect(
            page.getByText(t.confirmationConflict, { exact: true }),
        ).toBeVisible();
        await expect(page.getByText(t.conflict, { exact: true })).toHaveCount(
            0,
        );
        await expect(page.getByText(t.needsReview(CODE_A))).toBeVisible();
        const notice = page
            .getByText(t.confirmationConflict, { exact: true })
            .locator("..");
        await expect(notice).toContainText(
            language === "en"
                ? "The code was not confirmed."
                : "Kod onaylanmadı.",
        );
        await expect(notice).toBeFocused();
        await page.getByRole("button", { name: t.correctCode }).click();
        await expect(codeField(page, t.eicLabel)).toBeFocused();
    });
}

test("removal names the workspace plant and code before confirmation", async ({
    page,
}) => {
    for (const language of ["en", "tr"] as const) {
        const t = TEXT[language];
        await setupAdminSettings(page, {
            language,
            initialState: codeState("v1", {
                state: "connected",
                code: CODE_A,
                registered_name: NAME_A,
                revision: 1,
            }),
        });
        await page.goto(SETTINGS_URL);
        const opener = page.getByRole("button", {
            name: t.removeCode,
            exact: true,
        });
        await opener.press("Enter");
        const confirm = page.getByRole("region", {
            name: t.removeConfirmTitle(CODE_A),
            exact: true,
        });
        await expect(confirm).toContainText(t.removeConfirm);
        await expect(confirm).toContainText("Sunfield Energy (#1)");
        await expect(confirm).toContainText("East array (#11)");
        await expect(confirm.locator('[data-focus="confirm"]')).toContainText(
            CODE_A,
        );
        await expect(confirm.locator('[data-focus="confirm"]')).toBeFocused();
        await expect(
            confirm.getByRole("button", { name: t.removeCode, exact: true }),
        ).toHaveAccessibleDescription(/Sunfield Energy.*East array/);
        await expect(codeField(page, t.eicLabel)).toHaveCount(0);
        await confirm
            .getByRole("button", { name: t.cancel, exact: true })
            .press("Enter");
        await expect(confirm).toBeHidden();
        await expect(opener).toBeFocused();
    }
});

test("Add EIC code link from forecast and direct mail anchor land on the EIC input field", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const t = TEXT.tr;
    const mock = await setupAdminSettings(page, {
        language: "tr",
        initialState: codeState("v1"),
    });
    await page.route("**/api/**/forecast/**", (route) =>
        route.fulfill({
            json: {
                plant_id: 21,
                date: "2026-01-02",
                timezone: "Europe/Istanbul",
                freshness: "current",
                result: null,
                outage_scenario: null,
                assumed_state: null,
                provisional_record_days: null,
                production_by_upload: false,
                has_confirmed_file: false,
                old_production_day: null,
                forecasts_off_since: null,
                last_mail: null,
                readings_unavailable: false,
                forecast_update: {
                    state: "none",
                    updated_at: null,
                    as_issued_available: false,
                    showing_as_issued: false,
                },
                forecast_reasons: [
                    {
                        code: "no_production_data",
                        actor: "workspace_admin",
                        first_day: null,
                        remedy: "market_code",
                        after_approval: false,
                        progress: null,
                        missing_field: null,
                        mount_kind: null,
                    },
                ],
            },
        }),
    );

    // From Forecast page link:
    await page.goto("/app/w/1/plants/11/forecast/");
    const addLink = page.getByRole("link", {
        name: "EIC kodunu ekle",
        exact: true,
    });
    await expect(addLink).toHaveAttribute("href", `${SETTINGS_URL}#plant-code`);
    await addLink.click();
    const field = codeField(page, t.eicLabel);
    await expect(field).toBeFocused();
    await expect(field).toBeInViewport();

    // Direct open from email link:
    await page.goto("about:blank");
    await page.goto(`${SETTINGS_URL}#plant-code`);
    await expect(field).toBeFocused();
    await expect(field).toBeInViewport();

    // When a found code is awaiting confirmation (no text input), #plant-code focuses the confirm action.
    mock.setState(
        codeState("v2", undefined, {
            state: "found",
            id: 1,
            code: CODE_A,
            registered_name: NAME_A,
        }),
    );
    await page.goto("about:blank");
    await page.goto(`${SETTINGS_URL}#plant-code`);
    const connect = page.getByRole("button", { name: t.connect, exact: true });
    await expect(connect).toBeFocused();
    await expect(connect).toBeInViewport();
});
