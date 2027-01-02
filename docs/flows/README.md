# Area guides

One guide per area: entry points, behaviour and invariants. Cross-area rules live in
[ARCHITECTURE.md](../ARCHITECTURE.md); doc standards live in [docs/README.md](../README.md).

| Area | Question | Guide |
| --- | --- | --- |
| Access | How must account changes and step-up behave? | [accounts-and-sign-in](accounts-and-sign-in.md) |
| | How may support visits read and edit workspaces? | [support-visit](support-visit.md) |
| | What must admin bootstrap, passkeys and erasure keep? | [platform-admin-access](platform-admin-access.md) |
| | What may the console show and change? | [platform-console](platform-console.md) |
| | What must writes and security events record? | [audit-trail](audit-trail.md) |
| Web | What does `/app/` keep in browser storage and SW? | [browser-app](browser-app.md) |
| | How do public routes, SEO and rule checks work? | [public-site](public-site.md) |
| | How are the public KGÜP accuracy figures made and opened? | [kgup-accuracy](kgup-accuracy.md) |
| | How do guides and console market rates publish? | [publishing](publishing.md) |
| | How does the public month calculator get its prices? | [month-calculator](month-calculator.md) |
| | How do language negotiation and `.po` catalogs work? | [i18n-and-language](i18n-and-language.md) |
| | How do screens fetch, cache, poll and export data? | [frontend-data-layer](frontend-data-layer.md) |
| Workspaces & plants | Who may open, join, lead or leave a workspace? | [workspace-membership](workspace-membership.md) |
| | How do viewer proposals become approved edits? | [change-requests](change-requests.md) |
| | How are plants registered and approved? | [plant-onboarding-and-approval](plant-onboarding-and-approval.md) |
| | How do plant configuration, capacity and units evolve? | [plant-details](plant-details.md) |
| | How do plant trash, restore, purge and reset work? | [plant-trash-and-restore](plant-trash-and-restore.md) |
| | How do operators delete plants and workspaces? | [console-deletion](console-deletion.md) |
| | How are outages recorded, reconciled and acknowledged? | [outage-management](outage-management.md) |
| | How are unrecorded full stops detected and handled? | [full-stops](full-stops.md) |
| | When does the system enter a stop at low prices? | [low-price-stops](low-price-stops.md) |
| Measurements | How are meter readings entered, imported and exported? | [production-values](production-values.md) |
| | How are maker readings collected and separated? | [plant-links](plant-links.md) |
| | How are EPİAŞ meters, plans and prices collected? | [epias-collection](epias-collection.md) |
| Forecasts | How and when are forecasts issued and refreshed? | [forecast-issuance](forecast-issuance.md) |
| | How does kept-past caching work and validate? | [kept-past](kept-past.md) |
| | How does one job calculate many past days? | [past-days-pass](past-days-pass.md) |
| | When are live readings learnt in settled terms? | [settled-terms](settled-terms.md) |
| | How is Open-Meteo weather bought, stored and rotated? | [hosted-weather](hosted-weather.md) |
| | How are weather-centre public runs collected? | [weather-centres](weather-centres.md) |
| | Where do a new plant's older ECMWF runs come from? | [country-weather](country-weather.md) |
| | How do points extend earlier weather and retry bad replies? | [weather-extensions](weather-extensions.md) |
| | How are past days estimated retrospectively? | [retrospective-values](retrospective-values.md) |
| | How are forecasts of past days deleted? | [deleted-days](deleted-days.md) |
| | Which forecast shows and what moved since the mail or the plan? | [forecast-and-comparison](forecast-and-comparison.md) |
| | How are comparisons scored? | [comparison-scores](comparison-scores.md) |
| | How are monthly imbalance and KÜPST error costs computed? | [error-cost](error-cost.md) |
| | How are daily and updated forecast emails sent and stopped? | [forecast-email](forecast-email.md) |
| | What happens when a forecast email comes back? | [returned-email](returned-email.md) |
| Operations | How does background dispatch and contention retry work? | [background-processing](background-processing.md) |
| | How do transactional and company outreach mails send? | [email-transport](email-transport.md) |
| | How is a refused company address kept and entered in İYS? | [commercial-message-register](commercial-message-register.md) |
| | How do numbered company offers, trials and invoices work? | [company-offers](company-offers.md) |
| | What defines delivery health and operator alarms? | [delivery-health-check](delivery-health-check.md) |
| | How do standing faults become start/end emails? | [fault-mails](fault-mails.md) |
| | How do watchdog healing, log alerts and backups work? | [host-supervision-and-alerting](host-supervision-and-alerting.md) |
| | What do Cloudflare and Traefik guarantee at the edge? | [edge-gateway-and-tls](edge-gateway-and-tls.md) |
| | How does a `main` commit reach production? | [release-pipeline](release-pipeline.md) |
| Development | How are changes checked and landed via merge queue? | [developer-quality-gate](developer-quality-gate.md) |
| | How do vulnerability, Sonar and CodeQL scans work? | [dependency-and-code-scanning](dependency-and-code-scanning.md) |
| | How is the local dev stack started and seeded? | [local-dev-stack](local-dev-stack.md) |
