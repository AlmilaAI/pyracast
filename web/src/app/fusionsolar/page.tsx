import { NextIntlClientProvider } from "next-intl";
import { getMessages } from "next-intl/server";
import { PublicGuide } from "@/features/workspace/installer";

export default async function Page() {
    const { Connections } = await getMessages();
    return (
        <NextIntlClientProvider messages={{ Connections }}>
            <PublicGuide />
        </NextIntlClientProvider>
    );
}
