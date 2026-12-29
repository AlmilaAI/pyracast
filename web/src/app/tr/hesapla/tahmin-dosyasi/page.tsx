import { ForecastFilePage } from "@/features/public-site/forecast-file-page";
import { forecastFileMetadata } from "@/lib/forecast-file-metadata";

export const metadata = forecastFileMetadata();

export default function Page() {
    return <ForecastFilePage />;
}
