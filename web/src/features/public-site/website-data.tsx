import { languages } from "@/i18n/language";
import { contactEmail, siteName, siteOrigin } from "@/lib/public-metadata";
import { StructuredData } from "./structured-data";

const siteUrl = `${siteOrigin}/`;
const websiteId = `${siteOrigin}/#website`;
const organizationId = `${siteOrigin}/#organization`;

export function WebsiteData() {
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
                    },
                ],
            }}
        />
    );
}
