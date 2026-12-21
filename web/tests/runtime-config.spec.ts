import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { expect, test } from "@playwright/test";
import {
    PHASE_DEVELOPMENT_SERVER,
    PHASE_PRODUCTION_BUILD,
    PHASE_PRODUCTION_SERVER,
} from "next/constants";
import config, { appBuildHash } from "../next.config";

test("only the development server proxies Django pages, assets and APIs", async () => {
    const development = config(PHASE_DEVELOPMENT_SERVER);

    expect(await development.rewrites?.()).toEqual([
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
    expect(development.skipTrailingSlashRedirect).toBe(true);
    for (const phase of [PHASE_PRODUCTION_BUILD, PHASE_PRODUCTION_SERVER]) {
        expect(await config(phase).rewrites?.()).toEqual([]);
    }
});

test("only a production test build can defer the type check to CI", () => {
    const original = process.env.CI_WEB_TEST_BUILD;
    try {
        for (const flag of [undefined, "0", "true", "1"]) {
            if (flag === undefined) delete process.env.CI_WEB_TEST_BUILD;
            else process.env.CI_WEB_TEST_BUILD = flag;

            expect(
                config(PHASE_PRODUCTION_BUILD).typescript?.ignoreBuildErrors ??
                    false,
                `production build with CI_WEB_TEST_BUILD=${flag}`,
            ).toBe(flag === "1");
            for (const phase of [
                PHASE_DEVELOPMENT_SERVER,
                PHASE_PRODUCTION_SERVER,
            ]) {
                expect(
                    config(phase).typescript?.ignoreBuildErrors ?? false,
                ).toBe(false);
            }
        }
    } finally {
        if (original === undefined) delete process.env.CI_WEB_TEST_BUILD;
        else process.env.CI_WEB_TEST_BUILD = original;
    }
});

test("build and development phases compute a deterministic web build hash", () => {
    const prodA = config(PHASE_PRODUCTION_BUILD).env?.NEXT_PUBLIC_APP_BUILD;
    const prodB = config(PHASE_PRODUCTION_BUILD).env?.NEXT_PUBLIC_APP_BUILD;
    const dev = config(PHASE_DEVELOPMENT_SERVER).env?.NEXT_PUBLIC_APP_BUILD;
    expect(prodA).toMatch(/^[0-9a-f]{16}$/);
    expect(prodB).toBe(prodA);
    expect(dev).toBe(prodA);
    expect(
        config(PHASE_PRODUCTION_SERVER).env?.NEXT_PUBLIC_APP_BUILD,
    ).toBeUndefined();
});

test("web build hash responds to runtime sources, messages and public assets while ignoring declaration files", () => {
    const root = mkdtempSync(path.join(os.tmpdir(), "pyracast-build-hash-"));
    try {
        const write = (relative: string, content: string) => {
            const target = path.join(root, relative);
            mkdirSync(path.dirname(target), { recursive: true });
            writeFileSync(target, content, "utf8");
        };
        write("package.json", '{"name":"sample"}\n');
        write("package-lock.json", '{"lockfileVersion":3}\n');
        write("next.config.ts", "export default {};\n");
        write("tsconfig.json", "{}\n");
        write("src/app.ts", "export const version = 1;\n");
        write("src/lib/schema.d.ts", "export type Api = { a: string };\n");
        write("src/types/extra.d.ts", "export type Extra = number;\n");
        write("messages/en/shell.json", '{"Bootstrap":{"title":"App"}}\n');
        write(
            "public/app/sw.js",
            "self.addEventListener('fetch', () => {});\n",
        );

        const base = appBuildHash(root);
        expect(base).toMatch(/^[0-9a-f]{16}$/);
        expect(appBuildHash(root)).toBe(base);
        expect(base).not.toBe(
            config(PHASE_PRODUCTION_BUILD).env?.NEXT_PUBLIC_APP_BUILD,
        );

        write(
            "src/lib/schema.d.ts",
            "export type Api = { a: string; b: number };\n",
        );
        write("src/types/extra.d.ts", "export type Extra = string;\n");
        expect(appBuildHash(root)).toBe(base);

        write("src/app.ts", "export const version = 2;\n");
        const afterSource = appBuildHash(root);
        expect(afterSource).not.toBe(base);

        write("messages/en/shell.json", '{"Bootstrap":{"title":"Updated"}}\n');
        const afterMessage = appBuildHash(root);
        expect(afterMessage).not.toBe(afterSource);

        write("public/app/sw.js", "self.addEventListener('fetch', () => 1);\n");
        const afterPublic = appBuildHash(root);
        expect(afterPublic).not.toBe(afterMessage);
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
});
