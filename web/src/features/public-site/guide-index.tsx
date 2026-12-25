import { marketPages, publicPath } from "@/lib/public-metadata";
import { SiteShell } from "./site-shell";
import { GuideTopics, type Topic } from "./guide-topics";
import styles from "./guide-index.module.css";

const guide = publicPath("tr", "kupstGuide");
const topics: Topic[] = [
    {
        id: "plan",
        title: "Üretim planı ve KÜPST",
        entries: [
            {
                question: "Planladığımdan az veya fazla üretirsem ne öderim?",
                type: "KÜPST rehberi",
                href: guide,
            },
            {
                question: "Bir saatin veya günün KÜPST tutarı ne kadar?",
                type: "Hesaplayıcı",
                href: publicPath("tr", "kupstCalculator"),
            },
            {
                question: "Planımı ne zamana kadar düzeltebilirim?",
                type: "Gün içi piyasası",
                href: `${guide}#hangi-plan`,
            },
        ],
    },
];

export function GuideIndex({ groups = topics }: { groups?: Topic[] }) {
    return (
        <SiteShell language="tr" page="guideIndex">
            <main id="main-content" tabIndex={-1} className={styles.index}>
                <header>
                    <div>
                        <p>Güneş santralleri için</p>
                        <h1>{marketPages.guideIndex.title}</h1>
                    </div>
                    <svg
                        width="180"
                        height="108"
                        viewBox="0 0 180 108"
                        aria-hidden="true"
                    >
                        <path
                            d="M50 55a42 42 0 0 1 84 0Z"
                            fill="var(--amber)"
                        />
                        <path
                            d="M7 55H173"
                            stroke="currentColor"
                            strokeDasharray="3 4"
                        />
                        <path d="M34 61H171L147 99H10Z" fill="currentColor" />
                        <path
                            d="M68 61 44 99M102 61 78 99M136 61 112 99M20 80H160"
                            stroke="var(--paper)"
                            strokeWidth="2"
                        />
                    </svg>
                </header>
                <GuideTopics topics={groups} />
            </main>
        </SiteShell>
    );
}
