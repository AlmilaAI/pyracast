import { guidePublished } from "@/features/workspace/connections/fusionsolar";
import { deviationPath } from "@/lib/deviation-metadata";
import {
    instrumentSlugs,
    kupstPath,
    legacyKupstPath,
} from "@/lib/content/paths";
import { NextResponse, type NextRequest } from "next/server";
import { isLanguage, type Language } from "@/i18n/language";
import {
    defaultLanguage,
    languageCookie,
    languageCookieOptions,
    languageHeader,
    negotiatedLanguage,
    notFoundLocaleHeader,
} from "@/i18n/request-language";
import { contentVersionHeader, tryReadBundle } from "@/lib/content/store";
import { trialPaths } from "@/lib/trial-metadata";
import { clippingLabPath } from "@/lib/clipping-lab-metadata";
import { forecastFilePath } from "@/lib/forecast-file-metadata";
import { eu15Path } from "@/lib/eu15-metadata";
import {
    isKgupAccuracyPath,
    kgupAccuracyOpen,
    kgupAccuracyPath,
} from "@/lib/kgup-accuracy-metadata";
import {
    hasTurkishMethodologyGuide,
    methodologyPath,
    turkishMethodologyPath,
} from "@/lib/methodology-metadata";
import { proofRequestPath } from "@/lib/proof-request-metadata";
import { timestampAlignmentPath } from "@/lib/timestamp-alignment-metadata";
import { publicPath, publicRoute } from "@/lib/public-metadata";
import { legacyTurkishContactPath } from "@/lib/public-paths";

const languageInputs = "Accept-Language, Cookie";

const permanentAliases = new Map<string, string>([
    [legacyKupstPath, kupstPath],
    [legacyTurkishContactPath, publicPath("tr", "contact")],
    ["/en/", "/"],
]);

function contentSecurityPolicy(nonce: string, development: boolean) {
    return [
        "default-src 'self'",
        `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${development ? " 'unsafe-eval'" : ""}`,
        "style-src 'self'",
        `style-src-elem 'self' ${development ? "'unsafe-inline'" : `'nonce-${nonce}'`}`,
        "style-src-attr 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "font-src 'self'",
        `connect-src 'self'${development ? " ws:" : ""}`,
        "worker-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "report-uri /api/csp-reports/",
    ].join("; ");
}

function languageRedirect(request: NextRequest, path: string, search: string) {
    const response = NextResponse.redirect(
        new URL(`${path}${search}`, request.url),
        307,
    );
    response.headers.set("Cache-Control", "private, no-store");
    response.headers.set("Vary", languageInputs);
    return response;
}

function withoutChoice(search: string) {
    const query = new URLSearchParams(search);
    query.delete("language");
    return query.size ? `?${query}` : "";
}

type ResolvedPublic = {
    language: Language;
    canonical: string;
    isHome: boolean;
    noindex?: boolean;
    noReferrer?: boolean;
    targetFor: (choice: Language) => string;
};

function isContentBackedPath(pathname: string): boolean {
    return (
        pathname === "/tr/rehber" ||
        pathname.startsWith("/tr/rehber/") ||
        pathname === "/tr/hesapla/kupst" ||
        pathname.startsWith("/tr/hesapla/kupst/")
    );
}

function isTurkishPath(pathname: string): boolean {
    return pathname.split("/")[1] === "tr";
}

function resolvePublicPath(
    pathname: string,
    bundle: ReturnType<typeof tryReadBundle>,
): ResolvedPublic | undefined {
    const staticRoute = publicRoute(pathname);
    if (staticRoute) {
        return {
            language: staticRoute.language,
            canonical: publicPath(staticRoute.language, staticRoute.page),
            isHome: staticRoute.page === "home",
            targetFor: (choice) => publicPath(choice, staticRoute.page),
        };
    }

    const withSlash = pathname.endsWith("/") ? pathname : `${pathname}/`;
    if (withSlash === trialPaths.en || withSlash === trialPaths.tr) {
        const language: Language = withSlash === trialPaths.tr ? "tr" : "en";
        return {
            language,
            canonical: trialPaths[language],
            isHome: false,
            targetFor: (choice) => trialPaths[choice],
        };
    }
    if (
        withSlash === proofRequestPath("en") ||
        withSlash === proofRequestPath("tr")
    ) {
        const language: Language =
            withSlash === proofRequestPath("tr") ? "tr" : "en";
        return {
            language,
            canonical: proofRequestPath(language),
            isHome: false,
            noindex: true,
            noReferrer: true,
            targetFor: (choice) => proofRequestPath(choice),
        };
    }
    if (withSlash === deviationPath.tr || withSlash === deviationPath.en) {
        return {
            language: withSlash === deviationPath.tr ? "tr" : "en",
            canonical: withSlash,
            isHome: false,
            targetFor: (choice) => deviationPath[choice],
        };
    }
    if (isKgupAccuracyPath(withSlash) && kgupAccuracyOpen()) {
        return {
            language: isTurkishPath(withSlash) ? "tr" : "en",
            canonical: withSlash,
            isHome: false,
            targetFor: kgupAccuracyPath,
        };
    }
    if (withSlash === clippingLabPath || withSlash === forecastFilePath) {
        return {
            language: "tr",
            canonical: withSlash,
            isHome: false,
            targetFor: (choice) =>
                choice === "tr" ? withSlash : publicPath(choice, "home"),
        };
    }
    if (withSlash === methodologyPath) {
        const hasTrGuide = hasTurkishMethodologyGuide(bundle);
        return {
            language: "en",
            canonical: withSlash,
            isHome: false,
            targetFor: (choice) =>
                choice === "en"
                    ? withSlash
                    : hasTrGuide
                      ? turkishMethodologyPath
                      : publicPath(choice, "home"),
        };
    }
    if (withSlash === eu15Path || withSlash === timestampAlignmentPath) {
        return {
            language: "en",
            canonical: withSlash,
            isHome: false,
            targetFor: (choice) =>
                choice === "en" ? withSlash : publicPath(choice, "home"),
        };
    }
    const article = bundle?.articles.find(
        (candidate) => candidate.meta.path === withSlash,
    );
    if (!article) return undefined;
    return {
        language: article.meta.language,
        canonical: article.meta.path,
        isHome: false,
        targetFor: (choice) =>
            choice === article.meta.language
                ? article.meta.path
                : article.meta.path === turkishMethodologyPath
                  ? methodologyPath
                  : publicPath(choice, "home"),
    };
}

function setPrivacyHeaders(
    response: NextResponse,
    options: { noindex?: boolean; noReferrer?: boolean; noStore?: boolean },
) {
    if (options.noStore)
        response.headers.set("Cache-Control", "private, no-store");
    if (options.noReferrer)
        response.headers.set("Referrer-Policy", "no-referrer");
    if (options.noindex)
        response.headers.set("X-Robots-Tag", "noindex, nofollow");
    return response;
}

function slashRedirect(
    request: NextRequest,
    destination: string,
    options: {
        policy?: string;
        noindex?: boolean;
        noReferrer?: boolean;
        noStore?: boolean;
    } = {},
) {
    const response = NextResponse.redirect(
        new URL(destination, request.url),
        308,
    );
    if (options.policy)
        response.headers.set("Content-Security-Policy", options.policy);
    return setPrivacyHeaders(response, options);
}

function contentAvailabilityResponse(
    pathname: string,
    withSlash: string,
    bundle: ReturnType<typeof tryReadBundle>,
): NextResponse | undefined {
    if (!isContentBackedPath(pathname)) return undefined;
    if (!bundle) {
        return new NextResponse("Content unavailable", {
            status: 503,
            headers: {
                "Content-Type": "text/plain; charset=utf-8",
                "Retry-After": "60",
                "Cache-Control": "no-store",
                "X-Robots-Tag": "noindex, nofollow",
            },
        });
    }
    const guideMatch = /^\/tr\/rehber\/([a-z0-9-]+)\/?$/.exec(pathname);
    const slug =
        withSlash === kupstPath
            ? instrumentSlugs["kupst-instrument"]
            : guideMatch?.[1];
    if (slug && bundle.withdrawn?.includes(slug)) {
        return new NextResponse("Withdrawn", {
            status: 410,
            headers: {
                "Content-Type": "text/plain; charset=utf-8",
                "Cache-Control": "private, no-store",
                "X-Robots-Tag": "noindex, nofollow",
            },
        });
    }
    return undefined;
}

function connectionClosed({ pathname, searchParams }: NextRequest["nextUrl"]) {
    const guide = /^\/fusionsolar\/?$/u.test(pathname);
    if (guide && !guidePublished) return true;
    return (
        process.env.PYRACAST_PLANT_LINKS !== "1" &&
        (guide ||
            /^\/installer\/?$/u.test(pathname) ||
            (/^\/app\/w\/[^/]+\/?$/u.test(pathname) &&
                searchParams.has("connection")) ||
            /^\/app\/w\/[^/]+\/settings(?:\/|$)/u.test(pathname))
    );
}

export function proxy(request: NextRequest) {
    const nonce = Buffer.from(crypto.randomUUID()).toString("base64");
    const development = process.env.NODE_ENV === "development";
    const policy = contentSecurityPolicy(nonce, development);
    const pathname = request.nextUrl.pathname;
    if (connectionClosed(request.nextUrl))
        return new NextResponse(null, { status: 404 });
    const withSlash = pathname.endsWith("/") ? pathname : `${pathname}/`;
    const aliasTarget = permanentAliases.get(withSlash);
    if (aliasTarget)
        return NextResponse.redirect(
            new URL(`${aliasTarget}${request.nextUrl.search}`, request.url),
            308,
        );

    const bundle = tryReadBundle();
    const unavailable = contentAvailabilityResponse(
        pathname,
        withSlash,
        bundle,
    );
    if (unavailable) return unavailable;
    const route = resolvePublicPath(pathname, bundle);
    // Read the slash from the raw URL: nextUrl may normalize it under trailingSlash.
    const requested = new URL(request.url);
    if (requested.pathname === "/app/proof")
        return slashRedirect(request, `/app/proof/${requested.search}`, {
            policy,
            noStore: true,
            noReferrer: true,
            noindex: true,
        });
    if (route && !requested.pathname.endsWith("/"))
        return slashRedirect(request, `${route.canonical}${requested.search}`, {
            noStore: route.noReferrer,
            noReferrer: route.noReferrer,
            noindex: route.noindex,
        });
    const choice = requested.searchParams.get("language");
    if (route && isLanguage(choice)) {
        const response = setPrivacyHeaders(
            languageRedirect(
                request,
                route.targetFor(choice),
                withoutChoice(requested.search),
            ),
            route,
        );
        response.cookies.set(
            languageCookie,
            choice,
            languageCookieOptions(!development),
        );
        return response;
    }
    const cookieLanguage = request.cookies.get(languageCookie)?.value;
    const acceptLanguage = request.headers.get("accept-language") ?? "";
    const explicitLanguage = negotiatedLanguage(
        cookieLanguage,
        acceptLanguage,
        undefined,
    );
    const language = negotiatedLanguage(
        cookieLanguage,
        acceptLanguage,
        request.headers.get("cf-ipcountry"),
    );
    if (
        route?.isHome &&
        route.language === defaultLanguage &&
        explicitLanguage !== defaultLanguage
    )
        return languageRedirect(
            request,
            route.targetFor(explicitLanguage),
            requested.search,
        );
    const turkishPath = isTurkishPath(pathname);
    const appPath = /^\/(?:app(?:\/|$)|(?:installer|fusionsolar)\/?$)/u.test(
        pathname,
    );
    const headers = new Headers(request.headers);
    headers.set(
        languageHeader,
        route ? route.language : appPath ? language : turkishPath ? "tr" : "en",
    );
    headers.set(notFoundLocaleHeader, turkishPath ? "tr" : "en");
    headers.delete(contentVersionHeader);
    if (bundle) headers.set(contentVersionHeader, bundle.version);
    headers.set("Content-Security-Policy", policy);
    headers.set("x-nonce", nonce);
    // Missing content-backed paths and the closed accuracy page match routes whose in-render notFound()
    // falls back to client hydration; rewriting to an unmatched path renders full SSR 404 HTML.
    const response =
        !route &&
        (isContentBackedPath(pathname) || isKgupAccuracyPath(withSlash))
            ? NextResponse.rewrite(
                  new URL(
                      turkishPath ? "/tr/__not-found__" : "/__not-found__",
                      request.url,
                  ),
                  { request: { headers } },
              )
            : NextResponse.next({ request: { headers } });
    response.headers.set("Content-Security-Policy", policy);
    return setPrivacyHeaders(response, {
        noStore: true,
        noindex: !route || route.noindex,
        noReferrer:
            route?.noReferrer ||
            ["/app/proof/", "/installer/"].includes(withSlash),
    });
}

export const config = {
    matcher: [
        "/((?!api/|admin(?:/|$)|static/|solar/|guides/|samples/|content-media/|_next/static|_next/image|favicon.ico|robots\\.txt$|sitemap\\.xml$|indexnow-key\\.txt$|\\.well-known/security\\.txt$|tr/rehber/feed\\.xml$|icon\\.svg$|(?:tr/)?opengraph-image|identity/|app/(?:manifest\\.webmanifest|sw\\.js|icons/(?:(?:any|maskable)-(?:192|512)|apple-touch-icon)\\.png)$).*)",
    ],
};
