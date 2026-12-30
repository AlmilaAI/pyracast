import { createHash } from "node:crypto";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import type { NextConfig } from "next";
import {
    PHASE_DEVELOPMENT_SERVER,
    PHASE_PRODUCTION_BUILD,
} from "next/constants";
import createNextIntlPlugin from "next-intl/plugin";

const coverageBuild = process.env.PLAYWRIGHT_COVERAGE === "1";
const shippedFiles = [
    "package.json",
    "package-lock.json",
    "next.config.ts",
    "tsconfig.json",
];
const shippedDirectories = ["src", "messages", "public"];
const declarationFile = /\.d\.[cm]?ts$/i;

function collectShippedFiles(root: string, directory: string, files: string[]) {
    const absolute = path.join(root, directory);
    if (!existsSync(absolute)) return;
    const entries = readdirSync(absolute, { withFileTypes: true }).sort(
        (a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0),
    );
    for (const entry of entries) {
        const relative = `${directory}/${entry.name}`;
        if (entry.isDirectory()) collectShippedFiles(root, relative, files);
        else if (entry.isFile() && !declarationFile.test(entry.name))
            files.push(relative);
    }
}

function webRoot(): string {
    const cwd = path.resolve();
    return existsSync(path.join(cwd, "next.config.ts"))
        ? cwd
        : path.join(cwd, "web");
}

export function appBuildHash(root = webRoot()): string {
    const files: string[] = [];
    for (const file of shippedFiles)
        if (existsSync(path.join(root, file))) files.push(file);
    for (const directory of shippedDirectories)
        collectShippedFiles(root, directory, files);
    const hash = createHash("sha256");
    for (const file of files) {
        const content = readFileSync(path.join(root, file));
        hash.update(`${file}\0${content.length}\0`);
        hash.update(content);
    }
    return hash.digest("hex").slice(0, 16);
}

const config = (phase: string): NextConfig => {
    const buildHash =
        phase === PHASE_PRODUCTION_BUILD || phase === PHASE_DEVELOPMENT_SERVER
            ? appBuildHash()
            : undefined;
    return {
        output: "standalone",
        distDir: process.env.NEXT_DIST_DIR ?? ".next",
        ...(buildHash ? { env: { NEXT_PUBLIC_APP_BUILD: buildHash } } : {}),
        productionBrowserSourceMaps: coverageBuild,
        typescript: {
            ignoreBuildErrors:
                phase === PHASE_PRODUCTION_BUILD &&
                process.env.CI_WEB_TEST_BUILD === "1",
        },
        experimental: {
            // The default request cost merges the guide instruments' styles into the home page.
            cssChunking: process.env.TURBOPACK
                ? { type: "graph", requestCost: 5000 }
                : true,
            // The minifier shapes one source differently per chunk, so the measured branches would follow unrelated changes.
            ...(coverageBuild && { turbopackMinify: false }),
        },
        // The server reads it by the path in PYRACAST_KGUP_ACCURACY. Until the page opens it does not exist.
        outputFileTracingIncludes: {
            "/kgup-forecast-accuracy": [
                "./src/features/public-site/kgup-accuracy.json",
            ],
        },
        poweredByHeader: false,
        trailingSlash: true,
        skipTrailingSlashRedirect: true,
        headers() {
            return Promise.resolve([
                {
                    source: "/:path*",
                    // The gateway sets nosniff, HSTS and the permissions and opener policies.
                    headers: [
                        { key: "Referrer-Policy", value: "same-origin" },
                        { key: "X-Frame-Options", value: "DENY" },
                    ],
                },
                ...[
                    "/app/proof",
                    "/app/proof/",
                    "/proof-request",
                    "/proof-request/",
                    "/tr/proof-request",
                    "/tr/proof-request/",
                ].map((source) => ({
                    source,
                    headers: [
                        { key: "Referrer-Policy", value: "no-referrer" },
                        { key: "X-Robots-Tag", value: "noindex, nofollow" },
                        { key: "Cache-Control", value: "private, no-store" },
                    ],
                })),
                ...(phase !== PHASE_DEVELOPMENT_SERVER
                    ? [
                          {
                              source: "/solar/:file([^/]+\\.css)",
                              has: [
                                  {
                                      type: "query" as const,
                                      key: "v",
                                      value: buildHash ?? appBuildHash(),
                                  },
                              ],
                              headers: [
                                  {
                                      key: "Cache-Control",
                                      value: "public, max-age=31536000, immutable",
                                  },
                              ],
                          },
                          {
                              source: "/solar/:file([^/]+\\.woff2)",
                              headers: [
                                  {
                                      key: "Cache-Control",
                                      value: "public, max-age=604800, stale-while-revalidate=86400",
                                  },
                              ],
                          },
                          {
                              source: "/solar/:file([^/]+\\.(?:avif|jpg|png|webp))",
                              headers: [
                                  {
                                      key: "Cache-Control",
                                      value: "public, max-age=3600",
                                  },
                              ],
                          },
                      ]
                    : []),
                {
                    source: "/app/:file([^/]+\\.webmanifest)",
                    headers: [{ key: "Cache-Control", value: "no-cache" }],
                },
                {
                    source: "/app/icons/:file([^/]+\\.png)",
                    headers: [{ key: "Cache-Control", value: "no-cache" }],
                },
                {
                    source: "/app/sw.js",
                    headers: [
                        { key: "Content-Type", value: "text/javascript" },
                        { key: "Cache-Control", value: "no-store" },
                        {
                            key: "Content-Security-Policy",
                            value: "default-src 'none'; connect-src 'self'",
                        },
                    ],
                },
                {
                    source: "/.well-known/security.txt",
                    headers: [
                        {
                            key: "Content-Type",
                            value: "text/plain; charset=utf-8",
                        },
                        {
                            key: "Cache-Control",
                            value: "public, max-age=0, must-revalidate",
                        },
                    ],
                },
            ]);
        },
        redirects() {
            return Promise.resolve([
                {
                    source: "/app/:file(manifest\\.webmanifest|sw\\.js|icons/(?:any|maskable)-(?:192|512)\\.png|icons/apple-touch-icon\\.png)/",
                    destination: "/app/:file",
                    permanent: true,
                },
                {
                    source: "/.well-known/security.txt/",
                    destination: "/.well-known/security.txt",
                    permanent: true,
                },
            ]);
        },
        rewrites() {
            if (phase !== PHASE_DEVELOPMENT_SERVER) return Promise.resolve([]);
            return Promise.resolve([
                {
                    source: "/admin/:path*/",
                    destination: `${process.env.DJANGO_API_ORIGIN ?? "http://127.0.0.1:8000"}/admin/:path*/`,
                },
                {
                    source: "/static/:path*",
                    destination: `${process.env.DJANGO_API_ORIGIN ?? "http://127.0.0.1:8000"}/static/:path*`,
                },
                {
                    source: "/api/auth/:path*",
                    destination: `${process.env.DJANGO_API_ORIGIN ?? "http://127.0.0.1:8000"}/api/auth/:path*`,
                },
                {
                    source: "/api/:path*/",
                    destination: `${process.env.DJANGO_API_ORIGIN ?? "http://127.0.0.1:8000"}/api/:path*/`,
                },
            ]);
        },
    };
};
const withNextIntl = createNextIntlPlugin({
    experimental: {
        messages: {
            path: "./messages",
            format: "json",
            locales: "infer",
            precompile: true,
        },
    },
});
export default (phase: string) => withNextIntl(config(phase));
