import { kupstPath } from "@/lib/content/paths";
import { tryRequestBundle } from "@/lib/content/request";
import type { PublicLanguage } from "../home-copy";
import { pricedDay } from "../hour-cost";
import { Bill } from "./bill";
import { Chart } from "./chart";
import { storyCopy } from "./copy";
import { Stage } from "./sky";
import "./story.css";

export async function HomeStory({ language }: { language: PublicLanguage }) {
    const bundle = await tryRequestBundle();
    const day = pricedDay(bundle?.ruleData.rules ?? {});
    if (!day) return null;
    const href = bundle?.articles.some(({ meta }) => meta.path === kupstPath)
        ? kupstPath
        : undefined;
    const copy = storyCopy[language];
    const date = new Date(day.date).toLocaleDateString(
        language === "tr" ? "tr-TR" : "en-GB",
        { dateStyle: "long", timeZone: "Europe/Istanbul" },
    );
    return (
        <>
            <section
                id="home-story"
                className="day-story"
                aria-label={copy.title}
                data-nosnippet=""
            >
                <Stage date={day.date}>
                    {(["forecast", "plan", "weather"] as const).map(
                        (chapter) => (
                            <div
                                key={chapter}
                                className="day-chapter"
                                data-chapter={chapter}
                            >
                                <div className="day-lead">
                                    <h2>
                                        {copy[chapter][0]}{" "}
                                        <em>{copy[chapter][1]}</em>
                                    </h2>
                                    <p>
                                        {chapter === "forecast" ? (
                                            <>
                                                {copy.example} ·{" "}
                                                <time>{date}</time>
                                            </>
                                        ) : chapter === "plan" ? (
                                            copy.equal
                                        ) : (
                                            copy.cloudy
                                        )}
                                    </p>
                                </div>
                                <div className="day-sky">
                                    {chapter === "plan" && (
                                        <div className="day-gates">
                                            <strong>{copy.today}</strong>
                                            <span>12:30 {copy.offer}</span>
                                            <span>15:30 KGÜP</span>
                                        </div>
                                    )}
                                    {chapter === "weather" && (
                                        <svg
                                            aria-hidden="true"
                                            viewBox="0 0 300 70"
                                            preserveAspectRatio="none"
                                        >
                                            <path
                                                fill="var(--white)"
                                                d="M0 70Q2 51 18 54Q25 40 43 42Q46 28 63 32Q70 12 93 17Q111 7 125 23Q148 -16 176 17Q201 9 207 31Q231 13 245 38Q260 35 267 49Q289 48 300 70Z"
                                            />
                                            <path
                                                fill="var(--green-163)"
                                                d="M1 70Q5 56 22 58Q35 45 51 47Q55 33 71 35Q87 11 109 28Q118 22 127 32Q148 -2 174 25Q194 16 208 42Q231 23 245 45Q262 44 265 55Q286 55 299 70Z"
                                            />
                                            <path
                                                fill="var(--green-247)"
                                                d="M1 70Q28 56 64 59T124 56Q146 52 174 59T241 59Q271 57 300 70Z"
                                            />
                                        </svg>
                                    )}
                                </div>
                                <Chart
                                    copy={copy}
                                    chapter={chapter}
                                    day={day}
                                    language={language}
                                />
                            </div>
                        ),
                    )}
                    <Bill
                        copy={copy}
                        language={language}
                        day={day}
                        href={href}
                    />
                </Stage>
            </section>
            <div className="day-next">
                <a href="#plant">{copy.find} ↑</a>
                <a href="#comparison">{copy.compare} ↓</a>
            </div>
        </>
    );
}
