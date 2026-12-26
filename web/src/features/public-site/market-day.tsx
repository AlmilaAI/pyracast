import styles from "./home.module.css";
import { clearDay as output } from "./example-day";
function Tomorrow({ tr }: { tr: boolean }) {
    const format = (n: number) => n.toFixed(2).replace(".", tr ? "," : ".");
    return (
        <>
            <div className="day-total">
                <span>{tr ? "Yarın" : "Tomorrow"}</span>
                <strong>
                    {format(output.reduce((sum, n) => sum + n, 0))}{" "}
                    <small>MWh</small>
                </strong>
            </div>
            <table className="forecast-interval-table">
                <thead>
                    <tr>
                        <th>{tr ? "Saat" : "Time"}</th>
                        <th>{tr ? "Tahmin" : "Forecast"} (MWh)</th>
                    </tr>
                </thead>
                <tbody>
                    {[11, 12, 13].map((h) => (
                        <tr key={h}>
                            <th scope="row">
                                {h}:00–{h + 1}:00
                            </th>
                            <td>{format(output[h - 6]!)}</td>
                        </tr>
                    ))}
                </tbody>
            </table>
            <div className="solar-answers">
                <span>
                    {tr ? "24 saati kopyala (MWh)" : "Copy 24 hours (MWh)"}
                </span>
            </div>
        </>
    );
}
function PlannedStop({ tr }: { tr: boolean }) {
    return (
        <>
            <strong>{tr ? "Saatlik üretim" : "Hourly production"} (MWh)</strong>
            <div className="chart-legend">
                <span>
                    <i className="affected" />
                    {tr
                        ? "Planlı tam kesinti dahil"
                        : "With planned full outage"}
                </span>
                <span>
                    <i className="normal" />
                    {tr ? "Tam kesinti olmadan" : "Without full outage"}
                </span>
            </div>
            <div
                role="img"
                aria-label={
                    tr
                        ? "12:00–14:00 arasında tahmin sıfıra iner."
                        : "Output drops to zero from 12:00 to 14:00."
                }
                className="chart"
            >
                {output.map((value, i) => (
                    <div className="chart-column" key={i}>
                        <div
                            style={{
                                height:
                                    (i === 6 || i === 7 ? 0 : value * 10) + "%",
                            }}
                        />
                        <div style={{ height: value * 10 + "%" }} />
                    </div>
                ))}
            </div>
            <div className="solar-axisLabels">
                {output.map((_, i) => (
                    <span key={i}>
                        {i % 2 ? "" : String(i + 6).padStart(2, "0")}
                    </span>
                ))}
            </div>
        </>
    );
}
function Breakdown({ tr }: { tr: boolean }) {
    return (
        <>
            <strong>{tr ? "Tam kesinti" : "Full outage"}</strong>
            <span>10:00–11:00</span>
            <div className="solar-revision">
                <span>
                    {tr ? "Önceki tahmin" : "Previous forecast"}{" "}
                    <strong>
                        {output[10 - 6]!.toFixed(2).replace(
                            ".",
                            tr ? "," : ".",
                        )}{" "}
                        MWh
                    </strong>
                </span>
                <span>
                    {tr ? "Yeni tahmin" : "Updated forecast"}{" "}
                    <strong>0 MWh</strong>
                </span>
            </div>
        </>
    );
}
function StopQuestion({ tr }: { tr: boolean }) {
    return (
        <>
            <strong>
                {tr
                    ? "14:00–16:00 arasında üretim yok. Kesinti miydi?"
                    : "No production from 14:00 to 16:00. Was it an outage?"}
            </strong>
            <div className="solar-answers">
                <span>{tr ? "Kesinti olarak kaydet" : "Record as outage"}</span>
                <span>
                    {tr ? "Santral çalışıyordu" : "The plant was running"}
                </span>
            </div>
        </>
    );
}
const views = [Tomorrow, PlannedStop, Breakdown, StopQuestion];
export function MarketDay({
    tr,
    steps,
    title,
}: {
    tr: boolean;
    steps: string[][];
    title: string;
}) {
    const times = [
        "12:30",
        "15:30",
        tr ? "Üretim günü" : "Delivery day",
        tr ? "Ertesi gün" : "Next day",
    ];
    return (
        <section className={styles.band} id="how">
            <div className={styles.wrap}>
                <div className={styles.tools}>
                    <h2>{title}</h2>
                    <strong data-nosnippet="">
                        {tr ? "Örnek santral" : "Example plant"}
                    </strong>
                </div>
                <div className="solar-timeline">
                    {views.map((View, i) => {
                        const [name, description] = steps[i]!;
                        return (
                            <article key={name}>
                                <b>{times[i]}</b>
                                <h3>{name}</h3>
                                <p>{description}</p>
                                <div
                                    className="solar-fragment"
                                    data-nosnippet=""
                                >
                                    <View tr={tr} />
                                </div>
                            </article>
                        );
                    })}
                </div>
            </div>
        </section>
    );
}
