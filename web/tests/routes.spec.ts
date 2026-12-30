import { expect, test } from "@playwright/test";
import {
    addressWithout,
    appQuery,
    callbackParams,
    isPlantSection,
    plantAddress,
    plantView,
    routeId,
    routes,
    screenOf,
} from "../src/lib/routes";

test("every application screen has one address built in one place", () => {
    expect(routes.entry()).toBe("/app/");
    expect(routes.signIn("tr")).toBe("/app/?language=tr");
    expect(routes.socialCallback()).toBe("/app/?social_callback=1");
    expect(routes.account()).toBe("/app/account/");
    expect(routes.invitation()).toBe("/app/invitation/");
    expect(routes.workspaces()).toBe("/app/w/");
    expect(routes.portfolio(5)).toBe("/app/w/5/");
    expect(routes.members(5)).toBe("/app/w/5/members/");
    expect(routes.inbox(5)).toBe("/app/w/5/inbox/");
    expect(routes.inbox(5, 7)).toBe("/app/w/5/inbox/?request=7");
    expect(routes.trash(5)).toBe("/app/w/5/trash/");
    expect(routes.plant(5, 11)).toBe("/app/w/5/plants/11/forecast/");
    expect(routes.plant(5, 11, "settings")).toBe(
        "/app/w/5/plants/11/settings/",
    );
    expect(
        routes.plant(5, 11, "forecast", {
            date: "2026-11-20",
            view: "irradiance",
        }),
    ).toBe("/app/w/5/plants/11/forecast/?date=2026-11-20");
    expect(routes.plant(5, 11, "forecast", { view: "generation" })).toBe(
        "/app/w/5/plants/11/forecast/",
    );
    expect(
        routes.plant(5, 11, "production", {
            date: "2026-11-18",
            view: "comparison",
        }),
    ).toBe("/app/w/5/plants/11/production/?date=2026-11-18&view=comparison");
    expect(routes.plant(5, 11, "production", { view: "actuals" })).toBe(
        "/app/w/5/plants/11/production/",
    );
    expect(
        routes.plant(5, 11, "settings", {
            date: "2026-11-18",
            view: "reminders",
        }),
    ).toBe("/app/w/5/plants/11/settings/");
    expect(
        routes.plant(5, 11, "settings", {
            date: "2026-11-18",
            view: "configuration",
        }),
    ).toBe("/app/w/5/plants/11/settings/?view=configuration");
    expect(
        routes.plant(5, 11, "settings", {
            view: "location",
        }),
    ).toBe("/app/w/5/plants/11/settings/");
    expect(
        routes.plant(5, 11, "settings", {
            view: "sales",
        }),
    ).toBe("/app/w/5/plants/11/settings/?view=sales");
});

test("the screen of an address names the active navigation entry", () => {
    expect(screenOf("/app/account/")).toBe("account");
    expect(screenOf("/app/w/5/")).toBe("portfolio");
    expect(screenOf("/app/w/5/plants/11/forecast/")).toBe("plant");
    expect(screenOf("/app/w/5/members/")).toBe("members");
    expect(screenOf("/app/w/5/inbox/")).toBe("inbox");
    expect(screenOf("/app/w/5/trash/")).toBe("trash");
    expect(screenOf("/app/w/")).toBe("other");
    expect(screenOf("/app/w/5/unknown/")).toBe("other");
});

test("route segments accept only positive ids and known plant sections", () => {
    expect(routeId("12")).toBe(12);
    for (const value of ["0", "-1", "1e3", "12a", "", " 12", "01", undefined])
        expect(routeId(value), String(value)).toBeUndefined();
    for (const section of ["forecast", "production", "outages", "settings"])
        expect(isPlantSection(section)).toBe(true);
    for (const section of ["members", "calibration", "Forecast", "", undefined])
        expect(isPlantSection(section)).toBe(false);
});

test("a plant address keeps only a valid date and a view of its section", () => {
    const query = (value: string) => new URLSearchParams(value);
    expect(
        plantAddress(
            "forecast",
            query("date=2026-11-20&view=irradiance&extra=1"),
        ),
    ).toEqual({ date: "2026-11-20" });
    expect(
        plantAddress("forecast", query("date=2026-13-40&view=chart")),
    ).toEqual({});
    expect(plantAddress("forecast", query("date=20261120"))).toEqual({});
    expect(
        plantAddress("production", query("date=2026-11-18&view=comparison")),
    ).toEqual({ date: "2026-11-18", view: "comparison" });
    expect(plantAddress("production", query("view=irradiance"))).toEqual({});
    expect(
        plantAddress("settings", query("date=2026-11-18&view=reminders")),
    ).toEqual({ view: "reminders" });
    expect(plantAddress("settings", query("view=configuration"))).toEqual({
        view: "configuration",
    });
    expect(plantAddress("settings", query("view=location"))).toEqual({});
    expect(plantAddress("settings", query("view=sales"))).toEqual({
        view: "sales",
    });
    expect(plantAddress("settings", query("view=collection"))).toEqual({});
    expect(plantView("settings", {})).toBe("reminders");
});

test("forecast choices belong to Forecast and accept a positive id", () => {
    const chosen = new URLSearchParams({ forecast: "42" });
    expect(plantAddress("forecast", chosen)).toEqual({ forecast: 42 });
    expect(plantAddress("production", chosen)).toEqual({});
    expect(routes.plant(5, 11, "forecast", { forecast: 42 })).toBe(
        "/app/w/5/plants/11/forecast/?forecast=42",
    );
    for (const forecast of [
        "",
        "best",
        "0",
        "-1",
        "01",
        "1.5",
        "9007199254740992",
    ]) {
        expect(
            plantAddress("forecast", new URLSearchParams({ forecast })),
        ).toEqual({});
    }
    expect(routes.plant(5, 11, "forecast", { forecast: -1 })).toBe(
        "/app/w/5/plants/11/forecast/",
    );
});

test("Comparison keeps its market choice over every period and ignores an update time", () => {
    const view = "comparison";
    const parse = (query: Record<string, string | undefined>) =>
        plantAddress(
            "production",
            new URLSearchParams(JSON.parse(JSON.stringify(query))),
        );
    for (const gate of ["sale", "intraday"] as const) {
        const address = {
            view,
            start: "2026-11-10",
            end: "2026-11-11",
            gate,
        };
        expect(parse(address)).toEqual(address);
        expect(parse({ ...address, view: "actuals" })).toEqual({
            view: "actuals",
        });
        expect(routes.plant(5, 11, "production", address)).toMatch(
            new RegExp(
                `\\?view=comparison&start=2026-11-10&end=2026-11-11&gate=${gate}$`,
            ),
        );
        for (const range of [
            {},
            { end: address.end },
            { start: address.end, end: address.start },
            { start: "2026-11-31", end: "2026-12-01" },
        ]) {
            expect(parse({ ...range, view, gate })).toEqual({ view, gate });
            expect(
                routes.plant(5, 11, "production", { ...range, view, gate }),
            ).toMatch(new RegExp(`\\?view=comparison&gate=${gate}$`));
        }
    }
    for (const old of [{ time: "08:50" }, { gate: "plan" }, { gate: "best" }])
        expect(parse({ view, ...old })).toEqual({
            view,
        });
});

test("Comparison keeps the choice of the whole record with its dates", () => {
    const address = {
        view: "comparison",
        start: "2026-04-04",
        end: "2026-11-11",
        whole: true,
    };
    const href = routes.plant(5, 11, "production", address);
    expect(href).toMatch(/&start=2026-04-04&end=2026-11-11&whole=1$/);
    expect(
        plantAddress(
            "production",
            new URL(href, "https://example.test").searchParams,
        ),
    ).toEqual(address);
    expect(
        plantAddress(
            "production",
            new URLSearchParams("view=comparison&whole=1"),
        ),
    ).toEqual({ view: "comparison" });
});

test("only Comparison keeps a valid hourly day in its address", () => {
    const day = "2026-11-18";
    const start = "2026-11-16";
    const end = "2026-11-20";
    const gate = "sale";
    const address = { view: "comparison", start, end, gate, day } as const;
    const href = routes.plant(5, 11, "production", address);
    expect(href).toBe(
        "/app/w/5/plants/11/production/?view=comparison&start=2026-11-16&end=2026-11-20&gate=sale&day=2026-11-18",
    );
    expect(
        plantAddress(
            "production",
            new URL(href, "https://example.test").searchParams,
        ),
    ).toEqual(address);
    expect(
        plantAddress(
            "production",
            new URLSearchParams("view=comparison&day=2026-02-30"),
        ),
    ).toEqual({ view: "comparison" });
    expect(
        plantAddress(
            "production",
            new URLSearchParams(`view=comparison&day=${day}`),
        ),
    ).toEqual({ view: "comparison", day });
    expect(
        plantAddress(
            "production",
            new URLSearchParams(`view=actuals&day=${day}`),
        ),
    ).toEqual({ view: "actuals" });
    expect(routes.plant(5, 11, "forecast", { day })).toBe(
        "/app/w/5/plants/11/forecast/",
    );
});

test("a plant view falls back to the first view of its section", () => {
    expect(plantView("production", { view: "comparison" })).toBe("comparison");
    expect(plantView("settings", {})).toBe("reminders");
    expect(plantView("settings", { view: "configuration" })).toBe(
        "configuration",
    );
});

test("one parser reads the entry query and the social callback", () => {
    const query = (value: string) => appQuery(new URLSearchParams(value));
    expect(query("")).toEqual({ signup: false, socialCallback: "none" });
    expect(query("signup=1&language=tr")).toEqual({
        signup: true,
        language: "tr",
        socialCallback: "none",
    });
    expect(query("signup=yes&language=de")).toEqual({
        signup: false,
        socialCallback: "none",
    });
    expect(query("social_callback=1")).toEqual({
        signup: false,
        socialCallback: "succeeded",
    });
    expect(
        query("social_callback=1&error=cancelled&error_process=connect"),
    ).toEqual({ signup: false, socialCallback: "failed" });
    expect(query("error=cancelled")).toEqual({
        signup: false,
        socialCallback: "none",
    });
});

test("consumed parameters leave the address and keep the rest", () => {
    expect(
        addressWithout(
            new URL(
                "https://pyracast.test/app/account/?social_callback=1&error=x&error_process=connect&keep=1#part",
            ),
            callbackParams,
        ),
    ).toBe("/app/account/?keep=1#part");
    expect(
        addressWithout(
            new URL("https://pyracast.test/app/?language=tr&signup=1"),
            ["language"],
        ),
    ).toBe("/app/?signup=1");
    expect(
        addressWithout(new URL("https://pyracast.test/app/?language=tr"), [
            "language",
        ]),
    ).toBe("/app/");
});
