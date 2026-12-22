"use client";
import { recovery } from "@/lib/on-demand";
import { RouteError } from "@/ui/route-error";

export default function AppError({
    error,
    retry,
}: {
    error: unknown;
    retry: () => void;
}) {
    return (
        <main className="auth-page">
            <RouteError retry={recovery(error, retry)} startLink />
        </main>
    );
}
