# Solar plants on the Turkish power market: notices, clock, cost of error

Check the source before building on a rule, and correct the page when a rule changes.

Read 22 December 2026. D = delivery day; Turkish local time. (?) = secondary or old source.

## What is reported
| What | Who files | When | How | Source |
|---|---|---|---|---|
| Hourly production plan (KGÜP) | Licensed plant, or its aggregator | D-1 15:30; update until 30 min after that hour's intraday gate | TPYS | [DUY] 69 |
| Available capacity (EAK), MW, with faults, maintenance, climate | As KGÜP | D-1 15:30 | TPYS | [DUY] 69/A |
| Both, without system access | As KGÜP | D-1 14:30 | Regional dispatch centre | [DUY] 69 |
| Both, unlicensed on distribution | Incumbent supplier or aggregator, pooled | as above | TPYS | [DUY] 69(11) |
| Both, unlicensed on transmission | The plant | as above | TPYS | [DUY] 69(10) |
| Capacity lost to fault or maintenance: MW, start, expected end, cause, every change | Generation licensee; the aggregator for its portfolio, told at once by the plant | Within 1 hour, from 1 Jan 2027; due from 30 MW lost (portfolio 50 MW), below only if inside information | Inside-information platform (DBP), web form | [DBP] [GUIDE] |
| Capacity change during the day | Balancing units only (solar by choice) | At once | Phone, then TPYS | [DUY] 71/A |
| Short planned outage | Plants on transmission | 24 h ahead under 8 h; 7 days ahead for 8 to 48 h | In writing to TEİAŞ | [GRID] 53-57 |
| Maintenance calendar | Generation licensees | Yearly | TEİAŞ or distribution company | [LIC] 30 |
| YEKDEM application | Licensed plant | 30 November for the next year | EPDK, e-signature | [YEK] |
| Hourly gross output (YTBS), where TEİAŞ has no meter | Licensed plant | 02:00 D+1 (?) | YTBS form | [YTBS] |

No duty to send forecasts or weather was found for solar. Unlicensed owners on distribution have no standing filing duty; they answer requests [LÜY] 33.

## Clock of a day
| Time | Event | Source |
|---|---|---|
| D-1 12:30 | Day-ahead offers close | [EP] |
| 13:30 / 14:00 | Prices: first result / final | [EP] |
| 14:00-15:30 | KGÜP entry window; EAK from 09:00 (?) | [PRESS] |
| 15:30 | KGÜP and EAK due | [DUY] |
| 18:00 | Intraday market opens for D | [EP] |
| Hour − 60 min | Intraday gate | [EP] |
| Hour − 30 min | Last KGÜP update; not for hours the operator has frozen (71(3)) | [DUY] |
| Next month, 11th / 15th | Preliminary / final settlement | [DUY] 132/A |

From 1 January 2027 day-ahead steps may slip by up to 1 h 45 min [DUY] 50(2). All money stays hourly; 15-minute settlement is for the balancing market only, not before 1 January 2028 [DEC5].

## What software can read
| Data | Route | Delay | Limits |
|---|---|---|---|
| First and final KGÜP, EAK, plan after intraday (KUDÜP), per settlement unit | EPİAŞ Transparency REST: `dpp-first-version`, `dpp`, `aic`, `sbfgp` | D-1; KUDÜP D | Own account; ticket lasts 2 h [API] |
| Output per plant | `realtime-generation` | Previous day at the latest | Licensed list only |
| Settled injection per plant | `injection-quantity` | Next month | Licensed only |
| Prices, system direction | `mcp`, `system-marginal-price`, `system-direction` | `mcp` D-1 | Public |
| Fault and maintenance notices | `market-message-system` | As filed | Not on the 2027 list |
| Unlicensed plant's hourly injection and use | Owner asks network operator | 5 working days | No interface found [NET] |

A new publication list applies from 1 January 2027 [LIST]: it names output per plant for day D, and KGÜP and EAK without saying "per plant".

## What software can file
Nothing by a published interface: none was found for TPYS, DBP or YTBS. TPYS sign-in has an SMS step. Whether an outside firm may hold a user: no rule found.

## What error costs from 2027
Per hour, on net injection A. B = KUDÜP corrected for operator instructions.

**Deviation (KÜPST)** = max(0, |A − B| − m × B) × max(750 TL, PTF, SMF) × n [DEV] [DUY] 110. PTF: day-ahead price; SMF: system marginal price.

| Plant | m | n |
|---|---|---|
| Licensed solar | 0.08 | 0.05; 0.08 with 30 or more fault entries in the month |
| Unlicensed, transmission | 0.20 | 0.02 |
| Unlicensed, distribution, pooled | 0.25 | 0.01 |

A balance group does not reduce it. The public pages take these figures from `content/rules/TR/rules.json` (also read by `web/content-tools/market-register.ts`): change both.

**Imbalance**, on the traded position:

| | Rule since 1 Jan 2026 [IMB] | Text dated 1 Jan 2027 [IMB27] |
|---|---|---|
| Short pays | max(V, PTF, SMF) × (1+k); at the price cap, cap × 1.05 × (1+k) | max(PTF, SMF) × (1+k) |
| Surplus earns | min(PTF, SMF) × (1−l); below V it pays B₀ × (1+l) | min(PTF, SMF) × (1−l) |

Which applies in 2027 is **open**. V = 100, B₀ = 100 TL/MWh. System short: k 0.06, l 0.03; long: k 0.03, l 0.06. Price limits 0 to 4,500 TL/MWh [CAP]. From 2027 a member's imbalance up to 4.9 % of its market volume stays inside its balance group [GRP].

**YEKDEM plants**: with the system long, and a reduction instruction or PTF or SMF below V, output above the plan loses the YEK price when PTF is below it [YEK] 23(6).

## Sources
RG = resmigazete.gov.tr/eskiler/; M = mevzuat.gov.tr consolidated text, by number.
- [DUY] M 12985, to 5 Dec 2026. [LÜY] M 31502. [LIC] M 18985. [YEK] M 18907, to 19 Oct 2026. [GRID] M 19722, to 29 Dec 2025
- [DBP] RG 2026/10/20261020-11.pdf; start date RG 2026/05/20260523-1.htm. [LIST] RG 2026/10/20261020-12.pdf
- [GUIDE] epias.com.tr, Piyasa Bozucu Davranışlar Rehberi, 15 Oct 2026
- [DEV] RG 2026/10/20261019-9.pdf, also V. [IMB] RG 2025/12/20251229-1.htm; k, l 20251229-19.pdf. [IMB27] RG 2025/01/20250121-3.htm
- [CAP] RG 2026/04/20260403-12.pdf. [GRP] RG 2026/12/20261205-12.pdf. [DEC5] RG 2026/12/20261205-10.htm
- [NET] RG 2026/05/20260505-6.pdf
- [EP] epias.com.tr, gun-oncesi-piyasasi/surecler, gun-ici-piyasasi/surecler
- [API] seffaflik.epias.com.tr/electricity-service/technical/tr
- [YTBS] ytbsbilgi.teias.gov.tr FAQ; hour from EPİAŞ notice, 23 Oct 2018
- Pages without a date: read 22 Dec 2026
- [PRESS] enerjigunlugu.net, 21 Feb 2025
