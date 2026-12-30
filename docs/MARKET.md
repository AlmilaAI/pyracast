# Turkish solar market deadlines and error costs

Reviewed 30 December 2026. D = delivery day, H = hour start, Turkish time.
[PLANTS.md](PLANTS.md) covers earnings, users and terminology.

## Responsibilities
| Plant | Sells | Files plan and capacity | Corrections on D | Error risk |
|---|---|---|---|---|
| Licensed, sells directly | Desk, see clock | Plant, D-1 15:30 | Sales H−60 min, plan H−30 min | Plant, subject to balance-group netting |
| Licensed up to 100 MW through aggregator | Aggregator | Aggregator | Same hours. Report faults immediately | Aggregator, plant per contract |
| Unlicensed distribution, first ten years | Fixed-price surplus purchase, aggregation prohibited | Incumbent supplier, pooled | Nobody onsite | Supplier, possible owner deduction |
| Unlicensed distribution, later | No direct sale. An aggregator may take the surplus | Supplier or aggregator, pooled | Nobody onsite | As above or aggregator |
| Unlicensed transmission | Same ten-year rules | Owner, D-1 15:30 | Unclear, updates specify licence holders | Owner beyond deviation band |

YEKDEM and YEKA follow their row [DUY] 69, [AGG] 2, 5, 8, 9, [LÜY] 24(5).
Confirm unpublished aggregator deadlines before promising delivery.

## Clock
| Time | Event | Source |
|---|---|---|
| Business days, 11:00 / 17:00 | Collateral check: both markets 11:00, intraday 17:00; before weekends/holidays, the last business day’s 17:00 check covers both. Letters due 10:30 / 16:30. Trading deadlines apply daily | [EPİAŞ collateral process](https://www.epias.com.tr/teminat/teminat-usul-ve-esaslari-kapsamindaki-teminatlar/teminat-usul-ve-esaslari-kapsamindaki-surecler/) |
| **D-1 12:30** | Day-ahead offers close | [EP] [2016] |
| 13:30 / 14:00 | Prices: first / final | [EP] |
| 14:30 | Plan and capacity to regional dispatch (no system access) | [DUY] 69 |
| **15:30** | Production plan (KGÜP) and available capacity (EAK) due on TPYS | [DUY] 69, 69/A |
| **17:00** | Matching bilateral notices approved by the last working day before delivery (31 December for 4 January 2027) | [2016] [EP] |
| **18:00** | Intraday market opens for D | [DUY] 66/B |
| **H − 60 min** | Intraday gate: the sold position is final | [2018] [EP] |
| **H − 30 min** | Last KGÜP update, trade or not; an instruction or constraint listing freezes it earlier | [DUY] 69(1), 71(3) |
| Next month, 11th / 15th | Preliminary / final settlement (15th moves if weekend/holiday) | [DUY] 132/A |

Printed 11:30, 16:00 and two-hour deadlines are superseded.
From 2027, TEİAŞ reserve delays past 10:30 may defer offers/prices to 14:15/15:45. KGÜP stays 15:30 [DUY] 50(2).

Trade and money are hourly. Only the balancing market turns to 15 minutes, not before 1 January 2028 [DEC5].

## A temporary export limit
Sites record the confirmed maximum AC MW at the connection. YAT instructions can specify an
output change ([DUY 73](https://www.epias.com.tr/wp-content/uploads/2026/02/Electricity-Market-Balancing-and-Settlement-Regulation-29.12.2025.pdf#page=74));
percentage control can refer to available power ([Grid annex E.18.3](https://www.epias.com.tr/wp-content/uploads/2017/05/TE%C4%B0A%C5%9E_duyuru.pdf#page=10)).
Reductions, percentages, notices and meter readings do not establish that maximum, nor does it
establish instructed energy or revised EAK.

Fault/maintenance notices count the lower of otherwise available AC and technical ceiling,
excluding dispatch instructions even during faults; filers still assess disclosure, changes and
cancellations ([DBP] §§3–4, annex 1; [EPDK guide, example 20](https://www.epias.com.tr/wp-content/uploads/2026/12/Piyasa-Bozucu-Davranislar-Rehberi.pdf)).

## When capacity is lost
1. Report every loss immediately to the aggregator for portfolio filing [TR] 7(6). Transmission plants
   report forced losses to TEİAŞ [GRID] 56; balancing units (optional for solar) phone the operator
   and log it on TPYS [DUY] 71/A.
2. From 1 January 2027 file on DBP (web form) **within one hour**, including nights/holidays: MW,
   start, expected end, cause and changes; planned maintenance once confirmed. Thresholds: 30 MW per
   plant or 50 MW per portfolio; below them, still report inside information. No trade on undisclosed
   news, not even buying back lost output ([DBP], [TR] 7, 8,
   [guide, example 28](https://www.epias.com.tr/wp-content/uploads/2026/12/Piyasa-Bozucu-Davranislar-Rehberi.pdf)).
3. Once disclosed, only intraday buybacks before gate closure reduce oversold imbalance.
4. Check TPYS before revising KGÜP; instructions or constraint listings can freeze it early
   ([DUY 69, 69/A, 71(3)](https://www.resmigazete.gov.tr/eskiler/2025/12/20251229-1.htm)).
5. Reflect the loss in tomorrow's offers, EAK and KGÜP.

## Other filings
| What | Who | When | Source |
|---|---|---|---|
| Short planned outage, in writing to TEİAŞ | Plants on transmission | 24 h ahead under 8 h; 7 days ahead for 8 to 48 h | [GRID] 53-57 |
| Maintenance calendar | Generation licensees | Yearly | [LIC] 30 |
| YEKDEM choice | Licensed plant | 30 November for the next year | [YEK] 5 |
| Progress (also auxiliary units pending acceptance) | Generators awaiting full commissioning | End of January and July for the preceding half-year | [FIL] |
| Electricity prices | Aggregators and suppliers | Same | [FIL] |
| Independent audit | Generation licensees with any facility above 100 mechanical MW | 15 May for previous year | [FIL] |
| Hourly gross output (YTBS), where TEİAŞ has no meter | Licensed plant | 02:00 on D+1, by a secondary source | [YTBS] |

No known forecast or weather filing duty. Systematic balance breaches [DUY] 6(4)-(5) and untrue KGÜP or EAK [DUY] 69/A(3) go to EPDK. Never bias figures toward lower costs.

## What software can read and file
| Data | Route | Delay | Limits |
|---|---|---|---|
| First and final KGÜP, EAK, plan after intraday (KUDÜP), per settlement unit | EPİAŞ Transparency REST: `dpp-first-version`, `dpp`, `aic`, `sbfgp` | D-1; KUDÜP D | Own account; ticket lasts 2 h [API] |
| Output per plant | `realtime-generation` | Latest eligible date: yesterday (today returns HTTP 400, [single-plant API](https://seffaflik.epias.com.tr/electricity-service/technical/en/index.html) §5.80; no yesterday guarantee; bulk §5.81 unspecified) | Licensed list only |
| Settled injection per plant | `injection-quantity` | Next month | Licensed only |
| Prices, system direction | `mcp`, `system-marginal-price`, `system-direction` | `mcp` D-1 | Public |
| Fault and maintenance notices | `market-message-system` | As filed | Not on the 2027 list |
| Unlicensed plant's hourly injection and use | Owner asks network operator | 5 working days | No interface found [NET] |

The 2027 [LIST] specifies “per plant” only for D output, leaving KGÜP/EAK granularity open. No published TPYS/DBP filing API. TPYS requires SMS.

## What an error costs
Per hour. A = injection less offtake since 1 November 2026; before, and for unlicensed plants always, injection alone. B = final plan corrected for operator instructions and reserves.

**Deviation (KÜPST)**, output against the **plan** = max(0, |A − B| − m × B) × max(750 TL, PTF, SMF) × n [DEV] [DUY] 110

| Plant | m | n |
|---|---|---|
| Licensed solar | 0.08 | 0.05; 0.08 with 30 or more fault entries in the month |
| Solar committed to storage | 0.05 | 0.10 |
| Licensed, pooled by an aggregator for the balancing market | Average by MW | 0.05 |
| Unlicensed, transmission; [LÜY] 5(1)(ç)-(e) sites there pay none | 0.20 | 0.02 |
| Unlicensed, distribution, pooled | 0.25 | 0.01 |

Distribution pooling and exemptions began 1 November 2026, other rows 1 January. Group membership gives no discount. Register in [Piyasa oranları](flows/publishing.md#market-rates).

**Imbalance**, output against what was **sold**:

| | 2026 [IMB] | 2027 gazetted, **unconfirmed** [IMB27] |
|---|---|---|
| Short pays | max(V, PTF, SMF) × (1+k); at the price cap, cap × 1.05 × (1+k) | max(PTF, SMF) × (1+k) |
| Surplus earns | min(PTF, SMF) × (1−l); below V it pays B₀ × (1+l) | min(PTF, SMF) × (1−l) |

Keep 2027 steps provisional (“kesinleşmedi”): the public imbalance page shows both texts where their money differs. [DUY] 110(1)–(2), footnote 22 and [IMB27] print the plain formula. [EPİAŞ’s English text](https://www.epias.com.tr/wp-content/uploads/2026/02/Electricity-Market-Balancing-and-Settlement-Regulation-29.12.2025.pdf#page=102) retains the steps. [DEC5] 5 postpones balancing only. Verify January extremes. V = 100 (150 until 31 October 2026), B₀ = 100 TL/MWh. Short k/l 0.06/0.03, long 0.03/0.06. Offer limits by delivery day, TL/MWh [CAP]. Floor 0. Common ceiling 3,000 from 2024-07-01, 3,400 from 2025-04-05, 4,500 from 2026-04-04. From 2027-01-01 [15201 art. 1](https://www.epias.com.tr/tum-duyurular/piyasa-duyurulari/elektrik/dgp/azami-fiyat-limitinin-gun-oncesi-piyasasi-icin-7-500-tl-mwh-ve-dengeleme-guc-piyasasi-icin-6-000-tl-mwh-olarak-belirlenmesine-iliskin-kurul-karari/) sets PTF 7,500 and balancing offers 6,000. Balanced SMF equals final PTF [DUY] 109(1)(c), even above 6,000.

[IMB] 17 formula (17) tests max(PTF,SMF) = AFL. No market specified. With distinct ceilings withhold stepped shortages at exact equality to either. RG 2026/10/20261019-2.pdf art. 22 changes totals, leaves AFL unresolved.

Balance groups net opposite hourly errors up to 5% of each member’s volume (4.9% from 2027 [GRP]; without purchases/withdrawals, max of output and sales). Responsible parties settle remainders individually [DUY] 111(3)-(5). Aggregators cannot join.

**YEKDEM and YEKA** since 19 October 2026 [YEK] 23(6)-(7). Output above the 15:30 plan (zero if missing), adjusted for instructions and reserves, loses support when both conditions hold.
- PTF is below the YEK price plus any domestic-part price.
- A reduction instruction applies, or the system is long with PTF or SMF below V.

Updates may not save support. Recheck V under the plain formula. Verify a price switch on its own contract or issuer record—an [issuer’s explicit start date](https://kap.org.tr/tr/api/file/download/4028328d9e2771a0019e5b04c87023c0#page=107) can differ by a day from a tender-calculated date—and do not copy it across sites.

## Sources
RG = resmigazete.gov.tr/eskiler/; M = mevzuat.gov.tr consolidated text, by number.
- [DUY] M 12985, to 5 Dec 2026. [LÜY] M 31502. [LIC] M 18985. [YEK] M 18907, to 19 Oct 2026. [GRID] M 19722, to 29 Dec 2025
- [AGG] RG 2024/12/20241217-27.htm. [TR] RG 2026/02/20260214-5.htm; start date RG 2026/05/20260523-1.htm. [DBP] RG 2026/10/20261020-11.pdf. [LIST] RG 2026/10/20261020-12.pdf
- [DEV] RG 2026/10/20261019-9.pdf, also V; until 31 October 2026: 2025/12/20251229-18.pdf. [IMB] RG 2025/12/20251229-1.htm; k, l 20251229-19.pdf. [IMB27] RG 2025/01/20250121-3.htm, also the slip
- [CAP] RG 2024/06/20240629-6.pdf p.26, [13423](https://www.epdk.gov.tr/Detay/Icerik/4-15982/gun-oncesi-piyasasinda-ve-dengeleme-guc-piyasasin), RG 2026/04/20260403-12.pdf. [GRP] RG 2026/12/20261205-12.pdf. [DEC5] RG 2026/12/20261205-10.htm. [NET] RG 2026/05/20260505-6.pdf
- [EP] epias.com.tr, gun-oncesi-piyasasi/surecler, gun-ici-piyasasi/surecler, uzlastirma/ikili-anlasmalar. [2016] its notice of 30 Oct 2016, under [DUY] prov. 36. [2018] its notice on 60 minutes from 1 Oct 2018, under [DUY] 66/A(1)(f)
- [FIL] RG 2026/12/20261227-4.pdf, 15182 annex 1 pp. 27–28
- [API] seffaflik.epias.com.tr/electricity-service/technical/tr. [YTBS] ytbsbilgi.teias.gov.tr FAQ; hour from EPİAŞ notice, 23 Oct 2018
