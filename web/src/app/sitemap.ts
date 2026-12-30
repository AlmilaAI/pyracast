import type { MetadataRoute } from "next";
import { deviationPath, deviationLanguages } from "@/lib/deviation-metadata";
import { languages } from "@/i18n/language";
import dataSources from "@/features/public-site/data-sources.json";
import { legalCopy } from "@/features/public-site/legal-copy";
import { latestGuideUpdate, tryReadBundle } from "@/lib/content/store";
import { trialPaths, trialUpdated } from "@/lib/trial-metadata";
import {
    clippingLabPath,
    clippingLabUpdated,
} from "@/lib/clipping-lab-metadata";
import { eu15Path, eu15Updated } from "@/lib/eu15-metadata";
import {
    forecastFilePath,
    forecastFileUpdated,
} from "@/lib/forecast-file-metadata";
import { kgupAccuracyFile } from "@/lib/kgup-accuracy-file";
import {
    kgupAccuracyAlternates,
    kgupAccuracyPath,
} from "@/lib/kgup-accuracy-metadata";
import {
    hasTurkishMethodologyGuide,
    methodologyPath,
    methodologyUpdated,
    turkishMethodologyPath,
} from "@/lib/methodology-metadata";
import {
    timestampAlignmentPath,
    timestampAlignmentUpdated,
} from "@/lib/timestamp-alignment-metadata";
import {
    guideListPath,
    marketPages,
    publicPages,
    publicPath,
    siteOrigin,
} from "@/lib/public-metadata";

export const dynamic = "force-dynamic";

export default function sitemap(): MetadataRoute.Sitemap {
    const bundle = tryReadBundle();
    const articles = bundle?.articles ?? [];
    const methodAlternates = hasTurkishMethodologyGuide(bundle)
        ? {
              alternates: {
                  languages: {
                      en: `${siteOrigin}${methodologyPath}`,
                      tr: `${siteOrigin}${turkishMethodologyPath}`,
                      "x-default": `${siteOrigin}${methodologyPath}`,
                  },
              },
          }
        : {};
    const indexUpdated = latestGuideUpdate(
        articles,
        marketPages.guideIndex.updated,
    );
    const pageUpdated = (
        language: (typeof languages)[number],
        page: Exclude<(typeof publicPages)[number], "home">,
    ) =>
        page === "data-sources"
            ? dataSources.updated
            : legalCopy(language, page).updated;
    const homeUpdated = (language: (typeof languages)[number]) =>
        publicPages
            .filter((page) => page !== "home")
            .map((page) => pageUpdated(language, page))
            .reduce(
                (latest, value) => (value > latest ? value : latest),
                language === "tr" ? indexUpdated : "",
            );
    const translated = publicPages.flatMap((page) =>
        languages.map((language) => ({
            url: `${siteOrigin}${publicPath(language, page)}`,
            ...(page === "home"
                ? { lastModified: homeUpdated(language) }
                : { lastModified: pageUpdated(language, page) }),
            alternates: {
                languages: {
                    en: `${siteOrigin}${publicPath("en", page)}`,
                    tr: `${siteOrigin}${publicPath("tr", page)}`,
                    "x-default": `${siteOrigin}${publicPath("en", page)}`,
                },
            },
        })),
    );
    const trial = languages.map((language) => ({
        url: `${siteOrigin}${trialPaths[language]}`,
        lastModified: trialUpdated,
        alternates: {
            languages: {
                en: `${siteOrigin}${trialPaths.en}`,
                tr: `${siteOrigin}${trialPaths.tr}`,
                "x-default": `${siteOrigin}${trialPaths.en}`,
            },
        },
    }));
    const market = [
        ...languages.map((language) => ({
            url: siteOrigin + deviationPath[language],
            alternates: { languages: deviationLanguages },
        })),
        ...Object.values(marketPages).map(({ path, updated }) => ({
            url: `${siteOrigin}${path}`,
            lastModified: path === guideListPath ? indexUpdated : updated,
        })),
        {
            url: `${siteOrigin}${clippingLabPath}`,
            lastModified: clippingLabUpdated,
        },
        {
            url: `${siteOrigin}${forecastFilePath}`,
            lastModified: forecastFileUpdated,
        },
    ];
    const guides = articles.map(({ meta }) => ({
        url: `${siteOrigin}${meta.path}`,
        lastModified: meta.updated,
        ...(meta.path === turkishMethodologyPath ? methodAlternates : {}),
    }));
    const english = [
        {
            url: `${siteOrigin}${eu15Path}`,
            lastModified: eu15Updated,
        },
        {
            url: `${siteOrigin}${methodologyPath}`,
            lastModified: methodologyUpdated,
            ...methodAlternates,
        },
        {
            url: `${siteOrigin}${timestampAlignmentPath}`,
            lastModified: timestampAlignmentUpdated,
        },
    ];
    const accuracyDate = kgupAccuracyFile?.calculated_on;
    const accuracy = accuracyDate
        ? languages.map((language) => ({
              url: `${siteOrigin}${kgupAccuracyPath(language)}`,
              lastModified: accuracyDate,
              alternates: {
                  languages: Object.fromEntries(
                      Object.entries(kgupAccuracyAlternates).map(
                          ([language, path]) => [
                              language,
                              `${siteOrigin}${path}`,
                          ],
                      ),
                  ),
              },
          }))
        : [];
    return [
        ...translated,
        ...trial,
        ...market,
        ...english,
        ...accuracy,
        ...guides,
    ];
}
