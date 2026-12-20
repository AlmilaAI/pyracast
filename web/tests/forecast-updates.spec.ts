import { readFile } from "node:fs/promises";
import { expect, test } from "./support/test";

test.describe("Forecast update copy and offline contracts", () => {
    test("message catalogs replace false cutoff copy and carry forecast update EN/TR wording", async () => {
        const [enForecast, trForecast, enWorkspace, trWorkspace] =
            await Promise.all([
                readFile("messages/en/forecast.json", "utf8").then(JSON.parse),
                readFile("messages/tr/forecast.json", "utf8").then(JSON.parse),
                readFile("messages/en/workspace.json", "utf8").then(JSON.parse),
                readFile("messages/tr/workspace.json", "utf8").then(JSON.parse),
            ]);

        expect(enForecast.Forecast.showAsIssued).toBe(
            "Show the forecast as of {when}",
        );
        expect(trForecast.Forecast.showAsIssued).toBe(
            "{when} itibarıyla tahmini göster",
        );
        expect(enForecast.Forecast.showCurrent).toBe("Show current forecast");
        expect(trForecast.Forecast.showCurrent).toBe("Güncel tahmini göster");
        expect(enForecast.Forecast.updatedAt).toBe("Updated {when}");
        expect(trForecast.Forecast.updatedAt).toBe("Güncellendi {when}");
        expect(enForecast.Forecast.updating).toBe("Updating");
        expect(trForecast.Forecast.updating).toBe("Güncelleniyor");
        expect(enForecast.Forecast.updateFailed).toBe(
            "Could not update. Showing the forecast as of {when}.",
        );
        expect(trForecast.Forecast.updateFailed).toBe(
            "Güncellenemedi. {when} itibarıyla tahmin gösteriliyor.",
        );
        expect(enForecast.ForecastPerformance.reasons.outage_impact_unknown).toBe(
            "Outage impact is unknown",
        );
        expect(trForecast.ForecastPerformance.reasons.outage_impact_unknown).toBe(
            "Kesintinin üretime etkisi bilinmiyor",
        );
        expect(enWorkspace.Outages.largeUpdateConfirm).toBe(
            "This change updates the forecasts of {count, number} days from {first} to {last}.",
        );
        expect(trWorkspace.Outages.largeUpdateConfirm).toBe(
            "Bu değişiklik {first}–{last} arasında {count, number} günün tahminini değiştirecek.",
        );
        expect(enWorkspace.Outages.forecastsUpdatingRange).toBe(
            "Forecasts for {first}–{last} are updating.",
        );
        expect(trWorkspace.Outages.forecastsUpdatingRange).toBe(
            "{first}–{last} tahminleri güncelleniyor.",
        );
        expect(enWorkspace.Outages.forecastUpdatingDay).toBe(
            "The forecast for {day} is updating.",
        );
        expect(trWorkspace.Outages.forecastUpdatingDay).toBe(
            "{day} tahmini güncelleniyor.",
        );
        expect(enWorkspace.OpenLosses.backInServiceOn).toBe(
            "First day back in service",
        );
        expect(trWorkspace.OpenLosses.backInServiceOn).toBe(
            "Yeniden devrede olduğu ilk gün",
        );
        expect(enWorkspace.Outages.backInService).toBe(
            "First day back in service",
        );
        expect(trWorkspace.Outages.backInService).toBe(
            "Yeniden devrede olduğu ilk gün",
        );
        expect(enWorkspace.OutageTiming?.cutoffHelp).toBeUndefined();
        expect(trWorkspace.OutageTiming?.cutoffHelp).toBeUndefined();
        expect(enWorkspace.ChangeRequests.partialImpact).toBe(
            "Approving this outage updates the forecasts for the days it covers.",
        );
        expect(trWorkspace.ChangeRequests.partialImpact).toBe(
            "Bu kesintiyi onaylarsanız kapsadığı günlerin tahminleri güncellenir.",
        );
        expect(enForecast.Forecast.outageHelp).toBe(
            "Enter the stations out or the panel capacity still in service in the outage record to update the forecast.",
        );
        expect(trForecast.Forecast.outageHelp).toBe(
            "Tahmini güncellemek için kesinti kaydına devre dışı istasyonları veya devrede kalan panel gücünü girin.",
        );
    });
});
