import { operatorDetails } from "./legal-copy";
import { languages } from "@/i18n/language";
import { contactEmail, siteName, siteOrigin } from "@/lib/public-metadata";
import { StructuredData } from "./structured-data";

const siteUrl = `${siteOrigin}/`;
const websiteId = `${siteOrigin}/#website`;
const organizationId = `${siteOrigin}/#organization`;

export function WebsiteData({ tr = false }: { tr?: boolean }) {
    return (
        <StructuredData
            data={{
                "@graph": [
                    {
                        "@type": "WebSite",
                        "@id": websiteId,
                        name: siteName,
                        url: siteUrl,
                        inLanguage: languages,
                        publisher: { "@id": organizationId },
                    },
                    {
                        "@type": "Organization",
                        "@id": organizationId,
                        name: siteName,
                        url: siteUrl,
                        logo: `${siteOrigin}/app/icons/any-512.png`,
                        email: contactEmail,
                        description: tr
                            ? "Pyracast güneş santralleri için saatlik veya 15 dakikalık üretim tahmini sunar."
                            : "Pyracast provides hourly and quarter-hourly forecasts of solar plant output.",
                        contactPoint: {
                            "@type": "ContactPoint",
                            contactType: "customer service",
                            telephone: operatorDetails.phone,
                            email: contactEmail,
                            availableLanguage: languages,
                        },
                    },
                    {
                        "@type": "SoftwareApplication",
                        "@id": `${siteOrigin}/#software`,
                        name: siteName,
                        url: tr ? `${siteOrigin}/tr/` : siteUrl,
                        inLanguage: tr ? "tr" : "en",
                        applicationCategory: "BusinessApplication",
                        operatingSystem: "Web",
                        description: tr
                            ? "Güneş santralleri için saatlik veya 15 dakikalık üretim tahmini, gerçekleşen üretimle karşılaştırma ve kesinti tespiti."
                            : "Hourly and quarter-hourly solar plant output forecasting, metered production comparison, and outage detection.",
                        publisher: { "@id": organizationId },
                    },
                ],
            }}
        />
    );
}
