import type { Metadata, Viewport } from "next";
import { NextIntlClientProvider } from "next-intl";
import { connection } from "next/server";
import { Suspense, type ReactNode } from "react";
import { AppRoot } from "@/features/session/app-root";
import { WorkerRegistration } from "@/lib/worker-registration";
import { appWindowColour } from "@/styles/tokens";

const appName = "Pyracast";

// Next streams page metadata into a new boundary on every client navigation, which leaves the document untitled until it arrives; the layout keeps one title mounted instead.
export const metadata: Metadata = {
    title: null,
    robots: { index: false, follow: false },
};

export const viewport: Viewport = { themeColor: appWindowColour };

export default async function AppLayout({
    children,
}: Readonly<{ children: ReactNode }>) {
    await connection();
    return (
        <NextIntlClientProvider messages={null}>
            <link
                rel="preload"
                href="/solar/dm.woff2"
                as="font"
                type="font/woff2"
                crossOrigin="anonymous"
            />
            <title>{appName}</title>
            <WorkerRegistration />
            <Suspense>
                <AppRoot>{children}</AppRoot>
            </Suspense>
        </NextIntlClientProvider>
    );
}
