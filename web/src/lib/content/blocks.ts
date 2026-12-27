import type { InstrumentName } from "./paths";
import type { GroupMode, SystemDirection } from "@/lib/imbalance";
import type { PlantKind } from "@/lib/kupst";
import type {
    ExampleEntry,
    MarketCode,
    ObservationEntry,
    RuleData,
} from "@/lib/market-rules";

export const MIN_SCHEMA_VERSION = 1 as const;
export const SCHEMA_VERSION = 2 as const;

// Computed drawings only; static illustrations use pictures in content/media/.
export const chartNames = [
    "kupst.hour",
    "kupst.floor",
    "plan.window",
    "imbalance.hour",
] as const;

export type ChartName = (typeof chartNames)[number];

export type SourceRef = { rule: string } | { doc: string; article: string };

export type Inline =
    | string
    | { strong: Inline[] }
    | { em: Inline[] }
    | { link: { href: string; children: Inline[] } };

export type TableAlign = "left" | "center" | "right";

export type KupstInputs = {
    kind: "kupst";
    plant: PlantKind;
    plan: number;
    actual: number;
    ptf: number;
    smf: number;
};

export type ImbalanceInputs = {
    kind: "imbalance";
    sold: number;
    actual: number;
    ptf: number;
    smf: number;
    direction: SystemDirection;
    group: GroupMode;
};

type CalcInputs = KupstInputs | ImbalanceInputs;

export type Block =
    | { tag: "text"; content: Inline[] }
    | { tag: "note"; text: string }
    | { tag: "list"; ordered: boolean; items: Inline[][] }
    | {
          tag: "table";
          headers: Inline[][];
          rows: Inline[][][];
          align?: (TableAlign | null)[];
      }
    | { tag: "chart"; name: ChartName }
    | { tag: "instrument"; name: InstrumentName }
    | {
          tag: "image";
          src: string;
          alt: string;
          width: number;
          height: number;
          caption?: string;
      }
    | { tag: "calc"; title: string; inputs: CalcInputs; folded?: boolean }
    | { tag: "sources"; refs: SourceRef[] };

export type GuideSection = {
    id: string;
    title: string;
    blocks: Block[];
};

type GuideQuestion = {
    question: string;
    type: string;
    anchor?: string;
    href?: string;
};

export type GuideMeta = {
    slug: string;
    path: string;
    market: MarketCode;
    language: "tr";
    title: string;
    heading?: string;
    headingAccent?: string;
    description: string;
    published: string;
    updated: string;
    checked: string;
    sources: string[];
    cover?: { url: string; alt: string };
    topic?: { id: string; title: string };
    questions?: GuideQuestion[];
    next?: { question: string; href: string };
    examples?: Record<string, ExampleEntry>;
    observations?: Record<string, ObservationEntry>;
};

export type GuideArticle = {
    meta: GuideMeta;
    answer: Block[];
    exercise?: GuideSection;
    sections: GuideSection[];
    closing: Block[];
};

export type PlainSection = {
    id: string;
    url: string;
    title: string;
    articleTitle: string;
    market: MarketCode;
    language: "tr";
    updated: string;
    checked: string;
    text: string;
};

export type ContentIssue = {
    file: string;
    line: number;
    code: string;
    message: string;
};

export type ContentBundle = {
    schemaVersion: number;
    version: string;
    ruleData: RuleData;
    articles: GuideArticle[];
    withdrawn?: string[];
};
