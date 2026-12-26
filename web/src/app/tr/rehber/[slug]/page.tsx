import { GuideRoute, guideMetadata } from "@/features/public-site/guide-route";

export const dynamic = "force-dynamic";

type Props = { params: Promise<{ slug: string }> };

export async function generateMetadata({ params }: Props) {
    return guideMetadata(`/tr/rehber/${(await params).slug}/`);
}

export default async function Page({ params }: Props) {
    return <GuideRoute path={`/tr/rehber/${(await params).slug}/`} />;
}
