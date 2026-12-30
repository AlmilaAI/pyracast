import { priceIssue } from "@/lib/content/price-message";
import { invalidPrice } from "@/lib/market-rules";
import { guideRules, marketFile, withRates } from "./market-file";
import { legacyKupstPath, kupstPath } from "./paths";
import {
    existsSync,
    lstatSync,
    readFileSync,
    realpathSync,
    statSync,
} from "node:fs";
import path from "node:path";
import {
    MIN_SCHEMA_VERSION,
    SCHEMA_VERSION,
    type Block,
    type ChartName,
    type ContentBundle,
    type GuideArticle,
    type PlainSection,
} from "@/lib/content/blocks";
import {
    articleLocalData,
    decimal,
    energy,
    energyPrice,
    findImbalanceExampleInput,
    findKupstExampleInput,
    inlineToPlain,
    MISSING_RULE_NOTICE,
    money,
    percent,
    withFigures,
    type LocalFigureData,
} from "@/lib/content/figures";
import {
    imbalanceExample,
    imbalanceOfHour,
    imbalanceRules,
} from "@/lib/imbalance";
import { kupstExample, kupstOfHour, kupstRules, planWindow } from "@/lib/kupst";
import type {
    ImbalanceExampleData,
    KupstExampleData,
    RuleData,
} from "@/lib/market-rules";

export function defaultContentRoot(): string {
    if (process.env.PYRACAST_CONTENT_DIR)
        return path.resolve(process.env.PYRACAST_CONTENT_DIR);
    const local = path.resolve(process.cwd(), "../content");
    return existsSync(local) ? local : path.resolve(process.cwd(), "content");
}

export function resolveReleaseDir(root: string): {
    dir: string;
    version: string;
} {
    const pointer = path.join(root, "current");
    let hasPointer = false;
    try {
        lstatSync(pointer);
        hasPointer = true;
    } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    }
    const dir = realpathSync(hasPointer ? pointer : root);
    return { dir, version: path.basename(dir) };
}

export function resolveCurrentDir(
    root: string = defaultContentRoot(),
): string | null {
    try {
        return resolveReleaseDir(root).dir;
    } catch {
        return null;
    }
}

function isCompleteBundle(value: unknown): value is ContentBundle {
    const b = value as Partial<ContentBundle> | null;
    return Boolean(
        b &&
        typeof b.schemaVersion === "number" &&
        b.schemaVersion >= MIN_SCHEMA_VERSION &&
        b.schemaVersion <= SCHEMA_VERSION &&
        typeof b.version === "string" &&
        b.ruleData?.rules &&
        b.ruleData?.sources &&
        Array.isArray(b.articles) &&
        (b.withdrawn === undefined ||
            (Array.isArray(b.withdrawn) &&
                b.withdrawn.every((item) => typeof item === "string"))),
    );
}

export const contentVersionHeader = "x-pyracast-content-version";
const validVersion = /^[A-Za-z0-9._-]+$/;
const maxRecentBundles = 4;

let lastGood: {
    root: string;
    file: string;
    stamp: string;
    bundle: ContentBundle;
} | null = null;

const recentBundles = new Map<
    string,
    { file: string; stamp: string; bundle: ContentBundle }
>();

function loadReleaseBundle(
    root: string,
    dir: string,
    version: string,
): ContentBundle {
    const file = path.join(dir, "bundle.json");
    const st = statSync(file);
    const stamp = `${st.mtimeMs}:${st.size}`;
    const key = `${root}\0${version}`;
    const cached = recentBundles.get(key);
    if (cached && cached.file === file && cached.stamp === stamp)
        return cached.bundle;
    const parsed: unknown = JSON.parse(readFileSync(file, "utf8"));
    if (!isCompleteBundle(parsed))
        throw new Error(`Incompatible or incomplete content bundle at ${file}`);
    const articles = parsed.articles.map((article) =>
        article.meta.path === legacyKupstPath
            ? { ...article, meta: { ...article.meta, path: kupstPath } }
            : article,
    );
    const bundle: ContentBundle = {
        ...parsed,
        ruleData: guideRules(parsed.ruleData),
        version,
        articles,
    };
    recentBundles.delete(key);
    recentBundles.set(key, { file, stamp, bundle });
    if (recentBundles.size > maxRecentBundles) {
        const oldest = recentBundles.keys().next().value;
        if (oldest !== undefined) recentBundles.delete(oldest);
    }
    return bundle;
}

function readGuides(root: string): ContentBundle {
    try {
        const { dir, version } = resolveReleaseDir(root);
        const file = path.join(dir, "bundle.json");
        const st = statSync(file);
        const stamp = `${st.mtimeMs}:${st.size}`;
        if (
            lastGood?.root === root &&
            lastGood.file === file &&
            lastGood.stamp === stamp
        )
            return lastGood.bundle;
        const bundle = loadReleaseBundle(root, dir, version);
        lastGood = { root, file, stamp, bundle };
        return bundle;
    } catch (error) {
        if (lastGood?.root === root) return lastGood.bundle;
        throw error;
    }
}

let combined:
    { guides: ContentBundle; stamp: string; bundle: ContentBundle } | undefined;

function applyMarketRates(guides: ContentBundle): ContentBundle {
    const file = marketFile();
    if (!file) return guides;
    if (combined?.guides === guides && combined.stamp === file.stamp)
        return combined.bundle;
    const bundle = {
        ...guides,
        ruleData: withRates(guides.ruleData, file.rates),
    };
    combined = { guides, stamp: file.stamp, bundle };
    return bundle;
}

export function readBundle(root: string = defaultContentRoot()): ContentBundle {
    return applyMarketRates(readGuides(root));
}

export function readBundleVersion(
    version: string,
    root: string = defaultContentRoot(),
): ContentBundle {
    if (validVersion.test(version) && version !== "." && version !== "..") {
        const releasesDir = path.join(root, "releases");
        const candidate = path.join(releasesDir, version);
        try {
            const realReleases = realpathSync(releasesDir);
            const realCandidate = realpathSync(candidate);
            if (
                realCandidate.startsWith(`${realReleases}${path.sep}`) &&
                existsSync(path.join(realCandidate, "bundle.json"))
            )
                return applyMarketRates(
                    loadReleaseBundle(root, realCandidate, version),
                );
        } catch {
            // Fall through to in-memory cache or current release.
        }
        const cached = recentBundles.get(`${root}\0${version}`);
        if (cached) return applyMarketRates(cached.bundle);
    }
    return readBundle(root);
}

export function tryReadBundle(
    root: string = defaultContentRoot(),
): ContentBundle | null {
    try {
        return readBundle(root);
    } catch {
        return null;
    }
}

export function latestGuideUpdate(
    articles: readonly GuideArticle[],
    fallback: string,
): string {
    return (
        articles.reduce(
            (latest, a) => (a.meta.updated > latest ? a.meta.updated : latest),
            "",
        ) || fallback
    );
}

function chartToPlain(
    name: ChartName,
    ruleData: RuleData,
    day: string,
    kupstInput?: KupstExampleData,
    imbalanceInput?: ImbalanceExampleData,
): string {
    if (name === "plan.window") {
        const win = planWindow(ruleData.rules, day);
        return win
            ? `Saat ${win.deliveryAt} üretimi için GİP kapanışı ${win.closeAt}, son KGÜP güncellemesi ${win.deadlineAt} olur.`
            : MISSING_RULE_NOTICE;
    }
    if (name === "imbalance.hour") {
        const computed = imbalanceExample(
            ruleData.rules,
            day,
            imbalanceInput
                ? {
                      soldMwh: imbalanceInput.sold,
                      producedMwh: imbalanceInput.actual,
                      dayAheadPrice: imbalanceInput.ptf,
                      systemMarginalPrice: imbalanceInput.smf,
                      direction: imbalanceInput.direction,
                      inGroup: imbalanceInput.group === "member",
                  }
                : undefined,
        );
        if (!computed) return MISSING_RULE_NOTICE;
        const { settlement: s } = computed;
        const action =
            s.epiasDirection === "pays"
                ? `EPİAŞ ${money(s.epiasAmount)} öder`
                : `EPİAŞ ${money(s.epiasAmount)} keser`;
        return `${energy(s.soldMwh)} satış ve ${energy(s.producedMwh)} üretimde ${action}. Gün öncesi karşılığı ${money(s.dayAheadAmount)}, net kayıp ${money(s.netLoss)}.`;
    }
    const computed = kupstExample(
        ruleData.rules,
        day,
        kupstInput
            ? {
                  plant: kupstInput.plant,
                  hour: {
                      planMwh: kupstInput.plan,
                      producedMwh: kupstInput.actual,
                      dayAheadPrice: kupstInput.ptf,
                      systemMarginalPrice: kupstInput.smf,
                  },
              }
            : undefined,
    );
    if (!computed) return MISSING_RULE_NOTICE;
    const { charge, withoutFloor, rules } = computed;
    if (name === "kupst.hour") {
        const range = `${decimal(charge.planMwh - charge.toleranceMwh)}–${energy(charge.planMwh + charge.toleranceMwh)}`;
        return `Beklenen üretim ${energy(charge.planMwh)}. ${percent(rules.tolerance.value)} toleransla ${range} arasında KÜPST çıkmaz. ${energy(charge.producedMwh)} ürettiniz, sınırın altında kalan ${energy(charge.beyondToleranceMwh)} için ${money(charge.amount)} ödersiniz.`;
    }
    return `Taban fiyatı atlarsanız ${energyPrice(withoutFloor.price)} üzerinden ${money(withoutFloor.amount)} bulursunuz. ${energyPrice(charge.price)} taban fiyatla ${money(charge.amount)} ödersiniz. Aradaki fark ${money(charge.amount - withoutFloor.amount)}.`;
}

function blockToPlain(
    block: Block,
    ruleData: RuleData,
    day: string,
    local?: LocalFigureData,
    kupstInput?: KupstExampleData,
    imbalanceInput?: ImbalanceExampleData,
): string {
    const text = (s: string) => withFigures(s, ruleData, day, local);
    const inline = (runs: Parameters<typeof inlineToPlain>[0], href = true) =>
        inlineToPlain(runs, ruleData, day, local, href);
    switch (block.tag) {
        case "text":
            return inline(block.content);
        case "note":
            return text(block.text);
        case "list":
            return block.items
                .map(
                    (it, i) =>
                        `${block.ordered ? `${i + 1}.` : "-"} ${inline(it)}`,
                )
                .join("\n");
        case "image":
            return block.caption
                ? `${text(block.alt)} — ${text(block.caption)}`
                : text(block.alt);
        case "calc": {
            const title = text(block.title);
            if (block.inputs.kind === "imbalance") {
                const { sold, actual, ptf, smf, direction, group } =
                    block.inputs;
                const rules = imbalanceRules(ruleData.rules, direction, day);
                if (!rules) return `${title}: ${MISSING_RULE_NOTICE}`;
                const s = imbalanceOfHour(
                    {
                        soldMwh: sold,
                        producedMwh: actual,
                        dayAheadPrice: ptf,
                        systemMarginalPrice: smf,
                        direction,
                        inGroup: group === "member",
                    },
                    rules,
                );
                if (s.netLoss === null)
                    return `${title}: ${priceIssue[s.pricingCase]}`;
                return `${title}: ${energy(sold)} satış, ${energy(actual)} üretim, net kayıp ${money(s.netLoss)}${s.open ? " (kesinleşmedi)" : ""}.`;
            }
            const rules = kupstRules(
                ruleData.rules,
                block.inputs.plant,
                false,
                day,
            );
            if (!rules) return `${title}: ${MISSING_RULE_NOTICE}`;
            const { plan, actual, ptf, smf } = block.inputs;
            if (
                invalidPrice(
                    { dayAheadPrice: ptf, systemMarginalPrice: smf },
                    rules.limits,
                )
            )
                return `${title}: ${priceIssue.price_out_of_range}`;
            const { amount } = kupstOfHour(
                {
                    planMwh: plan,
                    producedMwh: actual,
                    dayAheadPrice: ptf,
                    systemMarginalPrice: smf,
                },
                rules,
            );
            return `${title}: ${energy(plan)} plan, ${energy(actual)} üretim, sonuç ${money(amount)}.`;
        }
        case "table": {
            const headers = block.headers.map((c) => inline(c, false));
            return block.rows
                .map((row) => {
                    const [first = "", ...rest] = row.map((c) => inline(c));
                    const details = rest
                        .map((v, i) =>
                            headers[i + 1] ? `${headers[i + 1]}: ${v}` : v,
                        )
                        .join("; ");
                    return details ? `${first} — ${details}` : first;
                })
                .join("\n");
        }
        case "chart":
            return chartToPlain(
                block.name,
                ruleData,
                day,
                kupstInput,
                imbalanceInput,
            );
        case "sources":
        case "instrument":
            return "";
    }
}

export function plainSectionsOf(
    article: GuideArticle,
    ruleData: RuleData,
    day: string,
): PlainSection[] {
    const { path: url, market, language, updated, checked } = article.meta;
    const local = articleLocalData(article.meta);
    const kupstInput = findKupstExampleInput(article.meta, ruleData);
    const imbalanceInput = findImbalanceExampleInput(article.meta, ruleData);
    const resolve = (s: string) => withFigures(s, ruleData, day, local);
    const base = {
        articleTitle: resolve(article.meta.title),
        market,
        language,
        updated,
        checked,
    };
    const join = (blocks: Block[]) =>
        blocks
            .map((b) =>
                blockToPlain(
                    b,
                    ruleData,
                    day,
                    local,
                    kupstInput,
                    imbalanceInput,
                ),
            )
            .filter(Boolean)
            .join("\n\n");
    const out: PlainSection[] = [
        {
            ...base,
            id: "ozet",
            url,
            title: base.articleTitle,
            text: join(article.answer),
        },
        ...[
            ...(article.exercise ? [article.exercise] : []),
            ...article.sections,
        ].map((s) => ({
            ...base,
            id: s.id,
            url: `${url}#${s.id}`,
            title: resolve(s.title),
            text: join(s.blocks),
        })),
    ];
    const closingText = join(article.closing);
    if (closingText)
        out.push({
            ...base,
            id: "notlar",
            url,
            title: "Notlar",
            text: closingText,
        });
    return out;
}
