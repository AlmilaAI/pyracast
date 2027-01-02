import { headers } from "next/headers";
import { kupstPath } from "@/lib/content/paths";
import { tryRequestBundle } from "@/lib/content/request";
import { kgupAccuracyFile } from "@/lib/kgup-accuracy-file";
import {
    hasTurkishMethodologyGuide,
    methodologyPath,
    turkishMethodologyPath,
} from "@/lib/methodology-metadata";
import { homeCopy, type PublicLanguage } from "./home-copy";
import { ChosenPlantProvider } from "./home/chosen-plant";
import { accuracyClaims } from "./home/claims";
import { AccuracyProof, AccuracyScore, Comparison } from "./home/comparison";
import { Cost } from "./home/cost";
import { ExampleProvider } from "./home/example";
import { momentAt } from "./home/example-day";
import { Forecast } from "./home/forecast";
import { HomeFooter } from "./home/home-footer";
import { HomeHeader } from "./home/home-header";
import styles from "./home/home.module.css";
import { Icon } from "./home/icon";
import { Opening } from "./home/opening";
import { PlantEntry } from "./home/plant-entry";
import { Plants } from "./home/plants";
import { shortfallDay } from "./home/shortfall-cost";
import { gatesOf } from "./instruments/gates";
import { SiteFrame } from "./site-frame";

// Without the published comparison the field is a picture and counts nothing.
const unnamedPlants = { plants: 49, closer: 49 };

export async function HomePage({ language }: { language: PublicLanguage }) {
    const { opening, finder, clock, table } = homeCopy[language].home;
    const nonce = (await headers()).get("x-nonce") ?? undefined;
    const bundle = await tryRequestBundle();
    const claims =
        kgupAccuracyFile && accuracyClaims(kgupAccuracyFile, language);
    const cost = bundle && shortfallDay(bundle.ruleData.rules);
    const moment = momentAt(new Date());
    const gates = bundle && gatesOf(bundle.ruleData.rules, moment.day);
    const sections = { comparison: claims !== null, cost: cost !== null };
    const methodPath =
        language === "en"
            ? methodologyPath
            : hasTurkishMethodologyGuide(bundle)
              ? turkishMethodologyPath
              : null;
    return (
        <ChosenPlantProvider>
            <SiteFrame
                language={language}
                page="home"
                className={styles.page}
                skipClassName={styles.skip}
                header={
                    <HomeHeader
                        language={language}
                        sections={sections}
                        methodPath={methodPath}
                        nonce={nonce}
                    />
                }
                footer={
                    <HomeFooter
                        language={language}
                        sections={sections}
                        methodPath={methodPath}
                        kupstGuide={Boolean(
                            bundle?.articles.some(
                                ({ meta }) => meta.path === kupstPath,
                            ),
                        )}
                    />
                }
            >
                <main id="main-content" tabIndex={-1}>
                    <ExampleProvider initial={moment}>
                        <Opening
                            language={language}
                            copy={{ ...clock, outage: table.outage }}
                            field={
                                claims
                                    ? {
                                          plants: claims.plants,
                                          closer: claims.closer,
                                          ...claims.field,
                                      }
                                    : unnamedPlants
                            }
                            intro={
                                <div className={styles.intro}>
                                    <h1>
                                        {opening.title.map((line) => (
                                            <span key={line}>{line} </span>
                                        ))}
                                    </h1>
                                    <p>{opening.intro}</p>
                                    <div className={styles.finder}>
                                        <PlantEntry
                                            language={language}
                                            copy={finder}
                                        />
                                        <a
                                            className={styles.quiet}
                                            href="#plants-info"
                                        >
                                            {opening.elsewhere}
                                            <Icon name="arrow" />
                                        </a>
                                    </div>
                                </div>
                            }
                        >
                            {claims && (
                                <>
                                    <AccuracyScore claims={claims} />
                                    <AccuracyProof
                                        language={language}
                                        claims={claims}
                                    />
                                </>
                            )}
                        </Opening>
                        {claims && (
                            <Comparison
                                language={language}
                                claims={claims}
                                methodPath={methodPath}
                            />
                        )}
                        <Forecast language={language} gates={gates} />
                    </ExampleProvider>
                    {cost && <Cost language={language} example={cost} />}
                    <Plants language={language} />
                </main>
            </SiteFrame>
        </ChosenPlantProvider>
    );
}
