import { isLanguage, type Language } from "@/i18n/language";

export const plantSections = [
    "forecast",
    "production",
    "outages",
    "settings",
] as const;
export type PlantSection = (typeof plantSections)[number];
export const plantViews = {
    production: ["actuals", "inverters", "comparison", "error-cost"],
    settings: ["reminders", "configuration", "sales"],
} as const;
type ViewSection = keyof typeof plantViews;
export type PlantView<S extends ViewSection> = (typeof plantViews)[S][number];
export type PlantAddress = {
    date?: string;
    view?: string;
    forecast?: number;
    start?: string;
    end?: string;
    whole?: boolean;
    gate?: "sale" | "intraday";
    day?: string;
    month?: string;
};
const datedSections: readonly PlantSection[] = ["forecast", "production"];

function viewsOf(section: PlantSection): readonly string[] {
    return section in plantViews ? plantViews[section as ViewSection] : [];
}

const workspace = (tenant: number) => `/app/w/${tenant}/`;

export const routes = {
    entry: () => "/app/",
    signIn: (language: string) => `/app/?language=${language}`,
    socialCallback: () => "/app/?social_callback=1",
    account: () => "/app/account/",
    invitation: () => "/app/invitation/",
    workspaces: () => "/app/w/",
    consoleWorkspace: (tenant: number) => `/admin/workspaces/${tenant}/`,
    portfolio: workspace,
    settings: (tenant: number, account?: number | "new") =>
        `${workspace(tenant)}settings/${account ? `?account=${account}` : ""}`,
    members: (tenant: number) => `${workspace(tenant)}members/`,
    inbox: (tenant: number, request?: number) =>
        `${workspace(tenant)}inbox/${request ? `?request=${request}` : ""}`,
    trash: (tenant: number) => `${workspace(tenant)}trash/`,
    plant(
        tenant: number,
        site: number,
        section: PlantSection = "forecast",
        {
            date,
            view,
            forecast,
            start,
            end,
            whole,
            gate,
            day,
            month,
        }: PlantAddress = {},
    ) {
        const query = new URLSearchParams();
        const comparison = section === "production" && view === "comparison";
        const errorCost = section === "production" && view === "error-cost";
        if (date && datedSections.includes(section) && isDay(date))
            query.set("date", date);
        const views = viewsOf(section);
        if (view && view !== views[0] && views.includes(view))
            query.set("view", view);
        if (section === "forecast" && isForecastChoice(forecast))
            query.set("forecast", String(forecast));
        if (
            comparison &&
            start &&
            end &&
            isDay(start) &&
            isDay(end) &&
            start <= end
        ) {
            query.set("start", start);
            query.set("end", end);
            if (whole) query.set("whole", "1");
        }
        if (comparison && gate) query.set("gate", gate);
        if ((comparison || errorCost) && day && isDay(day))
            query.set("day", day);
        if (errorCost && month && isMonth(month)) query.set("month", month);
        const search = query.toString();
        return `${workspace(tenant)}plants/${site}/${section}/${search ? `?${search}` : ""}`;
    },
    productionImport: (tenant: number, site: number): string =>
        `${routes.plant(tenant, site, "production")}#production-import`,
};

export type Screen =
    | "portfolio"
    | "plant"
    | "settings"
    | "members"
    | "inbox"
    | "trash"
    | "account"
    | "other";

export function screenOf(pathname: string): Screen {
    if (pathname === routes.account()) return "account";
    const match = pathname.match(/^\/app\/w\/\d+\/(?:([a-z]+)\/)?/);
    if (!match) return "other";
    const section = match[1];
    if (section === undefined) return "portfolio";
    if (section === "plants") return "plant";
    return section === "settings" ||
        section === "members" ||
        section === "inbox" ||
        section === "trash"
        ? section
        : "other";
}

export function plantSectionOf(pathname: string): PlantSection {
    const section = pathname.split("/")[6];
    return isPlantSection(section) ? section : "forecast";
}

// A plant's layout draws its sections, views and days from the address alone.
export function samePlant(pathname: string, href: string) {
    const plant = /^\/app\/w\/\d+\/plants\/\d+\//.exec(pathname)?.[0];
    return plant !== undefined && href.startsWith(plant);
}

export function isWorkspaceAddress(tenant: number, pathname: string) {
    const prefix = workspace(tenant);
    return pathname === prefix.slice(0, -1) || pathname.startsWith(prefix);
}

export function routeId(value: string | undefined) {
    return value && /^[1-9]\d*$/.test(value) ? Number(value) : undefined;
}

export function isPlantSection(value: unknown): value is PlantSection {
    return plantSections.includes(value as PlantSection);
}

function isDay(value: string) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
    const day = new Date(`${value}T00:00:00Z`);
    return !Number.isNaN(day.getTime()) && day.toISOString().startsWith(value);
}

function isMonth(value: string) {
    return /^\d{4}-(0[1-9]|1[0-2])$/.test(value);
}

function isForecastChoice(value: PlantAddress["forecast"]): value is number {
    return value !== undefined && Number.isSafeInteger(value) && value > 0;
}

export function plantAddress(
    section: PlantSection,
    params: URLSearchParams,
): PlantAddress {
    const requestedDay = params.get("date");
    const date =
        requestedDay && isDay(requestedDay) && datedSections.includes(section)
            ? { date: requestedDay }
            : {};
    const view = params.get("view");
    if (section === "production" && view === "comparison") {
        const start = params.get("start");
        const end = params.get("end");
        const day = params.get("day");
        const gate = params.get("gate");
        const comparison: PlantAddress = {
            ...date,
            view,
            ...(gate === "sale" || gate === "intraday" ? { gate } : {}),
            ...(day && isDay(day) ? { day } : {}),
        };
        if (!start || !end || !isDay(start) || !isDay(end) || start > end)
            return comparison;
        return {
            ...comparison,
            start,
            end,
            ...(params.has("whole") ? { whole: true } : {}),
        };
    }
    if (section === "production" && view === "error-cost") {
        const month = params.get("month");
        const day = params.get("day");
        return {
            ...date,
            view,
            ...(month && isMonth(month) ? { month } : {}),
            ...(day && isDay(day) ? { day } : {}),
        };
    }
    const forecast = routeId(params.get("forecast") ?? undefined);
    return {
        ...date,
        ...(view && viewsOf(section).includes(view) ? { view } : {}),
        ...(section === "forecast" && isForecastChoice(forecast)
            ? { forecast }
            : {}),
    };
}

export type SocialCallback = "none" | "succeeded" | "failed";
export const callbackParams = [
    "social_callback",
    "error",
    "error_process",
] as const;

export function appQuery(search: URLSearchParams): {
    signup: boolean;
    language?: Language;
    socialCallback: SocialCallback;
} {
    const language = search.get("language");
    return {
        signup: search.get("signup") === "1",
        ...(isLanguage(language) ? { language } : {}),
        socialCallback: !search.has("social_callback")
            ? "none"
            : search.has("error")
              ? "failed"
              : "succeeded",
    };
}

const unprintable = /\\|(?! )[\p{C}\p{Z}]/u;

// Compared after the browser normalised the address, so a crafted value cannot leave the origin or the prefix.
export function localPath(value: string, prefix: string, origin: string) {
    if (
        value !== value.trim() ||
        unprintable.test(value) ||
        !URL.canParse(value, origin)
    )
        return undefined;
    const target = new URL(value, origin);
    return target.origin === origin && target.pathname.startsWith(prefix)
        ? `${target.pathname}${target.search}${target.hash}`
        : undefined;
}

export function addressWithout(url: URL, names: readonly string[]) {
    const address = new URL(url);
    for (const name of names) address.searchParams.delete(name);
    return `${address.pathname}${address.search}${address.hash}`;
}

export function plantView<S extends ViewSection>(
    section: S,
    { view }: PlantAddress,
): PlantView<S> {
    const views: readonly string[] = plantViews[section];
    return (view && views.includes(view) ? view : views[0]) as PlantView<S>;
}
