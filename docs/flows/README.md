# Area guides

One page per area: the rules a change there must keep. Rules that span areas are in
[ARCHITECTURE.md](../ARCHITECTURE.md); what belongs on a page is in [docs/README.md](../README.md).

| Area | Need | Page |
| --- | --- | --- |
| Access | How must an account change behave? | [accounts-and-sign-in](accounts-and-sign-in.md) |
| | How may support read and change a workspace? | [support-visit](support-visit.md) |
| | What must administrator access and erasure respect? | [platform-admin-access](platform-admin-access.md) |
| | What may the console show and change? | [platform-console](platform-console.md) |
| | What must my write record? | [audit-trail](audit-trail.md) |
| Web | What does the browser keep and decide? | [browser-app](browser-app.md) |
| | What must a public page keep? | [public-site](public-site.md) |
| | How do guides and market rules publish? | [publishing](publishing.md) |
| | Where does language come from? | [i18n-and-language](i18n-and-language.md) |
| | How does a screen talk to the API? | [frontend-data-layer](frontend-data-layer.md) |
| Workspaces and plants | Who may join, leave or lead a workspace? | [workspace-membership](workspace-membership.md) |
| | How does a proposal become a change? | [change-requests](change-requests.md) |
| | How does a plant get approved? | [plant-onboarding-and-approval](plant-onboarding-and-approval.md) |
| | How do plant facts change over time? | [plant-details](plant-details.md) |
| | What happens when a plant is deleted? | [plant-trash-and-restore](plant-trash-and-restore.md) |
| | How are outages recorded and reviewed? | [outage-management](outage-management.md) |
| | How is a stop of the whole plant found and asked about? | [full-stops](full-stops.md) |
| | When is a plant asked about zero-price hours? | [zero-price-hours](zero-price-hours.md) |
| Measurements | How are measured values written and exported? | [production-values](production-values.md) |
| | How does meter data arrive? | [epias-collection](epias-collection.md) |
| Forecasts | When and from what is a forecast issued? | [forecast-issuance](forecast-issuance.md) |
| | What lets an issue skip the work on a plant's past? | [kept-past](kept-past.md) |
| | How is weather bought and stored? | [hosted-weather](hosted-weather.md) |
| | Which weather is collected before a forecast uses it? | [weather-centres](weather-centres.md) |
| | When can a point collect earlier days? | [weather-extensions](weather-extensions.md) |
| | How are past days estimated? | [retrospective-values](retrospective-values.md) |
| | Which forecast does a customer see and score? | [forecast-and-comparison](forecast-and-comparison.md) |
| | How are monthly imbalance and KÜPST error costs calculated? | [error-cost](error-cost.md) |
| | Who gets which email, and when? | [forecast-email](forecast-email.md) |
| Running the system | How does background work run safely? | [background-processing](background-processing.md) |
| | How does mail leave the system? | [email-transport](email-transport.md) |
| | What holds for an offer sent to a company? | [company-offers](company-offers.md) |
| | When is delivery healthy? | [delivery-health-check](delivery-health-check.md) |
| | When is the operator mailed of a fault and of its end? | [fault-mails](fault-mails.md) |
| | What watches the host? | [host-supervision-and-alerting](host-supervision-and-alerting.md) |
| | What does the edge guarantee? | [edge-gateway-and-tls](edge-gateway-and-tls.md) |
| | How does a commit reach production? | [release-pipeline](release-pipeline.md) |
| Development | How do I check and land a change? | [developer-quality-gate](developer-quality-gate.md) |
| | What do I do with a red scan? | [dependency-and-code-scanning](dependency-and-code-scanning.md) |
| | How do I run it locally? | [local-dev-stack](local-dev-stack.md) |
