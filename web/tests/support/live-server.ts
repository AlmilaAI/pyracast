import { spawn } from "node:child_process";
import { once } from "node:events";
import {
    cpSync,
    existsSync,
    mkdirSync,
    mkdtempSync,
    readFileSync,
    rmSync,
    symlinkSync,
    writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { writeContentBundle } from "../../content-tools/package";
import { defaultContentRoot } from "../../src/lib/content/store";
import {
    ingestServerSnapshot,
    runSnapshot,
} from "../../testing/server-coverage";
import { coverageRun } from "./server";
import { expect } from "./test";

const repoContentDir = defaultContentRoot();
export const checkDay = "2026-12-27";

export function makeTempReleaseRoot(articles?: Record<string, string>): string {
    const root = mkdtempSync(path.join(os.tmpdir(), "pyracast-content-"));
    const v1 = path.join(root, "releases", "v1");
    cpSync(repoContentDir, v1, { recursive: true });
    if (articles) {
        const guides = path.join(v1, "TR", "tr");
        rmSync(guides, { recursive: true });
        mkdirSync(guides, { recursive: true });
        for (const [slug, markdown] of Object.entries(articles)) {
            writeFileSync(path.join(guides, slug + ".md"), markdown);
        }
    }
    expect(writeContentBundle(v1, checkDay).bundle).not.toBeNull();
    symlinkSync("releases/v1", path.join(root, "current"));
    return root;
}

/** Runs the production build with `root` as its content; removes `root` afterwards. */
export async function withLiveServer(
    root: string,
    fn: (origin: string, printed: () => string) => Promise<void>,
    settings: Record<string, string> = {},
) {
    const snapshots = coverageRun() ? path.join(root, "coverage") : undefined;
    const child = spawn(
        process.execPath,
        [
            "node_modules/next/dist/bin/next",
            "start",
            "--hostname",
            "127.0.0.1",
            "--port",
            "0",
        ],
        {
            env: {
                ...process.env,
                ...settings,
                PYRACAST_CONTENT_DIR: root,
                PYRACAST_MARKET_RULES_DIR: existsSync(path.join(root, "rates"))
                    ? path.join(root, "rates")
                    : process.env.PYRACAST_MARKET_RULES_DIR,
                NODE_ENV: "production",
                ...(snapshots ? { NODE_V8_COVERAGE: snapshots } : {}),
            },
            stdio: ["ignore", "pipe", "pipe"],
        },
    );
    let output = "";
    child.stdout.on("data", (chunk: Buffer) => {
        output += chunk.toString();
    });
    child.stderr.on("data", (chunk: Buffer) => {
        output += chunk.toString();
    });
    const exited = once(child, "close");
    let origin: string | undefined;
    try {
        await expect
            .poll(
                async () => {
                    if (child.exitCode !== null) throw new Error(output);
                    origin = output.match(
                        /Local:\s+(http:\/\/127\.0\.0\.1:\d+)/,
                    )?.[1];
                    if (!origin) return false;
                    try {
                        return (await fetch(origin + "/identity/microsoft.svg"))
                            .ok;
                    } catch {
                        return false;
                    }
                },
                { timeout: 15_000 },
            )
            .toBe(true);
        await fn(origin!, () => output);
    } finally {
        try {
            child.kill("SIGTERM");
            await exited;
            if (snapshots && child.pid && origin)
                await ingestServerSnapshot(
                    runSnapshot(snapshots, { pid: child.pid, threadId: 0 }),
                );
        } finally {
            rmSync(root, { recursive: true, force: true });
        }
    }
}

const turkishMethodGuide = `---
title: "Güneş üretim tahminini nasıl ölçüyoruz?"
heading: "Tahmin doğruluğunu"
headingAccent: "nasıl ölçüyoruz?"
description: "Yayımlanan sabah kesim puanı, otomatik Karşılaştırma seçimi ve sonradan hesaplanan günler."
market: TR
language: tr
published: "2026-12-24"
updated: "2026-12-26"
checked: "2026-12-26"
sources:
  - deviationDecision
topic:
  id: "tahmin-dogrulugu"
  title: "Tahmin doğruluğu ve yöntem"
questions:
  - question: "Güneş üretim tahminini nasıl ölçüyoruz?"
    type: "Yöntem"
---

Yayımlanan ve satış doğruluğunda her teslim günü için sabah kesim saatinde sabitlenen tek tahmini puanlarız.

## Yayımlanan puan ve Karşılaştırma {% #gecmis-gunler %}

Aynı sabahtan birden fazla uygun tahmin varsa ekran toplam mutlak hatası en düşük olanı seçebilir.

{% source doc="deviationDecision" article="madde 2" /%}
`;

/** The Turkish method guide, which only the published content holds, beside the guide it needs. */
export function turkishMethodArticles(): Record<string, string> {
    return {
        "kupst-nedir": readFileSync(
            path.join(repoContentDir, "TR/tr/kupst-nedir.md"),
            "utf8",
        ).replace(
            "[1 Ocak 2027'deki diğer değişiklikler](/tr/rehber/ges-2027-degisiklikleri/)",
            "",
        ),
        "gecmis-gunleri-nasil-hesapliyoruz": turkishMethodGuide,
    };
}
