import { headers } from "next/headers";
import { languages } from "@/i18n/language";
import { contactEmail, siteName, siteOrigin } from "@/lib/public-metadata";

const siteUrl = `${siteOrigin}/`;
const websiteId = `${siteOrigin}/#website`;
const organizationId = `${siteOrigin}/#organization`;

export async function WebsiteData() {
    const nonce = (await headers()).get("x-nonce") ?? undefined;
    return (
        <script type="application/ld+json" nonce={nonce}>
            {JSON.stringify({
                "@context": "https://schema.org",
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
            })}
        </script>
    );
}
