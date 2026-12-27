import assert from "node:assert/strict";
import {
    mkdirSync,
    mkdtempSync,
    readFileSync,
    rmSync,
    writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { test, type TestContext } from "node:test";
import { loadMarketRegister } from "./market-register";
import { scanMediaDir } from "./media";
import { loadRuleDataFrom } from "./package";

function temporaryDirectory(t: TestContext) {
    const dir = mkdtempSync(path.join(os.tmpdir(), "content-input-"));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    return dir;
}

await test("the watcher reads the published rule register and names unknown citations", (t) => {
    const dir = temporaryDirectory(t);
    assert.deepEqual(loadMarketRegister(dir), {});
    const content = path.join(dir, "content");
    const file = path.join(content, "rules/TR/rules.json");
    mkdirSync(path.dirname(file), { recursive: true });
    const repoFile = path.resolve(
        import.meta.dirname,
        "../../content/rules/TR/rules.json",
    );
    const data = JSON.parse(readFileSync(repoFile, "utf8"));
    writeFileSync(file, JSON.stringify(data));
    assert.deepEqual(
        loadMarketRegister(dir),
        loadRuleDataFrom(content, {}).rules,
    );
    const subdir = path.join(dir, "web");
    mkdirSync(subdir);
    assert.deepEqual(loadMarketRegister(subdir), loadMarketRegister(dir));
    const floor = data.rules["plan.firstNotice"][0];
    const primary = floor.source;
    floor.source = "missingPrimary";
    writeFileSync(file, JSON.stringify(data));
    assert.throws(
        () => loadMarketRegister(dir),
        /plan.firstNotice references unknown source missingPrimary/,
    );
    floor.source = primary;
    floor.also = [{ source: "missingCitation", article: "madde 1" }];
    writeFileSync(file, JSON.stringify(data));
    assert.throws(
        () => loadMarketRegister(dir),
        /plan.firstNotice citation references unknown source missingCitation/,
    );
});

await test("a long invalid SVG length falls back to viewBox dimensions", (t) => {
    const dir = temporaryDirectory(t);
    writeFileSync(
        path.join(dir, "chart.svg"),
        '<svg width="12' +
            " ".repeat(3500) +
            'x" height=" 8 PX " viewBox="0 0 5 3"></svg>' +
            " ".repeat(50_000),
    );
    const start = performance.now();
    assert.deepEqual(scanMediaDir(dir).get("chart.svg"), {
        width: 5,
        height: 3,
    });
    assert.ok(performance.now() - start < 2_000);
});

await test("uploaded image headers provide intrinsic dimensions and unusable files remain unidentified", (t) => {
    const dir = temporaryDirectory(t);
    const files = {
        "map.svg": '<svg width="18px" height="24" viewBox="0 0 80 90"></svg>',
        "empty.svg": '<svg width="0" height="20" viewBox="0 0 0 90"></svg>',
        "chart.png": Buffer.from(
            "89504e470d0a1a0a0000000d494844520000000500000003",
            "hex",
        ),
        "photo.jpg": Buffer.from(
            "ffd8ffe000040000ffc00011080003000503011100021100031100",
            "hex",
        ),
        "lossy.webp": Buffer.from(
            "524946461600000057454250565038200a0000000000009d012a05000300",
            "hex",
        ),
        "lossless.webp": Buffer.from(
            "5249464616000000574542505650384c0a0000002f048000000000000000",
            "hex",
        ),
        "extended.webp": Buffer.from(
            "524946461600000057454250565038580a00000000000000040000020000",
            "hex",
        ),
        "broken.jpg": Buffer.from("ffd8ffe00025", "hex"),
        "broken.png": "unreadable",
        "broken.webp": Buffer.from(
            "524946461600000057454250565038200a00000000000000000000000000",
            "hex",
        ),
        "not-image.txt": "unreadable",
    };
    mkdirSync(path.join(dir, "directory.svg"));
    for (const [filename, body] of Object.entries(files))
        writeFileSync(path.join(dir, filename), body);
    assert.deepEqual(
        scanMediaDir(dir),
        new Map<string, { width: number; height: number } | null>([
            ["map.svg", { width: 18, height: 24 }],
            ["empty.svg", null],
            ...[
                "chart.png",
                "photo.jpg",
                "lossy.webp",
                "lossless.webp",
                "extended.webp",
            ].map((name) => [name, { width: 5, height: 3 }] as const),
            ...["broken.jpg", "broken.png", "broken.webp", "not-image.txt"].map(
                (name) => [name, null] as const,
            ),
        ]),
    );
});
