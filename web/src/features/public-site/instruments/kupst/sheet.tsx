import { energy, money } from "@/lib/content/figures";
import type { Charge, KupstRules } from "@/lib/kupst";
import { hourName } from "@/features/public-site/kupst-input";
import { csv } from "./model";
import { Steps } from "./steps";
import styles from "./page.module.css";

export function Sheet({
    rows,
    total,
    rules,
    day,
}: {
    rows: Charge[];
    total: number;
    rules: KupstRules;
    day: string;
}) {
    const billed = rows.filter((c) => c.amount > 0);
    return (
        <div className={styles.sheet}>
            <div className={styles.bill}>
                <div>
                    {rows.length === 24
                        ? "Günlük toplam KÜPST"
                        : `Ara toplam (${rows.length} saat)`}{" "}
                    <output aria-label="Yapıştırılan saatlerin toplamı">
                        {money(total)}
                    </output>
                </div>
                <a href="#sahne">Grafiğe git ↑</a>
            </div>
            <div className={styles.scale}>
                <strong>
                    Bedel çıkan saatler ({billed.length}/{rows.length})
                </strong>
                <a
                    download={`kupst-${day}.csv`}
                    href={
                        "data:text/csv;charset=utf-8," +
                        encodeURIComponent(csv(rows))
                    }
                >
                    CSV indir
                </a>
            </div>
            {rows.map(
                (c, i) =>
                    c.amount > 0 && (
                        <details key={i}>
                            <summary>
                                {hourName(i, rows.length)} ·{" "}
                                {energy(c.deviationMwh)}{" "}
                                {c.planMwh > c.producedMwh ? "eksik" : "fazla"}{" "}
                                <strong>{money(c.amount)}</strong>
                            </summary>
                            <Steps c={c} rules={rules} />
                        </details>
                    ),
            )}
        </div>
    );
}
