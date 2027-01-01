# Turkish solar market deadlines and error costs

Reviewed 2027-01-01. D=delivery day, H=hour start (Türkiye).
[PLANTS.md](PLANTS.md) covers earnings and terminology.

## Responsibilities
| Plant | Sells | Files plan and capacity | Corrections on D | Error risk |
|---|---|---|---|---|
| Licensed, sells directly | Desk, see clock | Plant, D-1 15:30 | Sales H−60 min, plan H−30 min | Plant, subject to balance-group netting |
| Licensed up to 100 MW via aggregator | Aggregator | Aggregator | Same hours. Report every fault immediately | Aggregator, plant per contract |
| Unlicensed distribution, first ten years | Fixed-price surplus purchase, aggregation prohibited | Incumbent supplier, pooled [DUY] 69(11) | Nobody onsite | Supplier, possible owner deduction |
| Unlicensed distribution, later | No direct sale; aggregator allowed (OSB-owned excluded) | Supplier or aggregator, pooled | Nobody onsite | As above or aggregator |
| Unlicensed transmission | Same ten-year rules | Owner, D-1 15:30 [DUY] 69(8),(10) | Unclear, updates specify licence holders | Owner beyond deviation band |

YEKDEM and YEKA follow their row [DUY] 69, [AGG] 2, 5, 8, 9, [LÜY] 24(5).
Confirm aggregator deadlines before committing.

## Clock
| Time | Event | Source |
|---|---|---|
| Business days, 11:00 / 17:00 | Collateral check: both 11:00, intraday 17:00 (last working day’s 17:00 covers weekends/holidays); letters 10:30 / 16:30. Trading deadlines apply daily | [EPİAŞ collateral](https://www.epias.com.tr/teminat/teminat-usul-ve-esaslari-kapsamindaki-teminatlar/teminat-usul-ve-esaslari-kapsamindaki-surecler/) |
| **D-1 12:30** | Day-ahead offers close | [EP] [2016] |
| 13:30 / 14:00 | Prices: first / final, unless postponed | [EP] [DUY] 50(1), 68(1) |
| 14:30 | Plan and capacity to regional dispatch (no system access) | [DUY] 69 |
| **15:30** | KGÜP and available capacity (EAK) due on TPYS | [DUY] 69, 69/A |
| **17:00** | Matching bilateral notices approved by last working day before delivery (31 Dec for 4 Jan 2027) | [2016] [EP] |
| **18:00** | Intraday opens for D | [DUY] 66/B |
| **H − 60 min** | Intraday gate: sold position final | [2018] [EP] |
| **H − 30 min** | Last KGÜP update, trade or not; an instruction or constraint listing freezes it earlier | [DUY] 69(1), 71(3) |
| Next month, 11th / 15th | Preliminary / final settlement (15th shifts on weekends/holidays) | [DUY] 132/A |

11:30, 16:00 and H−120 superseded.
TEİAŞ reserves after 10:30 may delay offers until 14:15, final prices until 15:45 (interim ~15:15 inferred). KGÜP unchanged [DUY] 50(2).

Hourly trading/settlement. 15-minute balancing from 2028-01-01 earliest [DEC5].

## Hourly offers

[EPİAŞ](https://www.epias.com.tr/gun-oncesi-piyasasi/teklifler/) interpolates linearly. Up to 32 ascending sale levels including [CAP] bounds, 0.01 TL/MWh ticks, negative whole lots (0.1 MWh). Excess supply can [reduce floor fills](https://www.epias.com.tr/wp-content/uploads/2025/03/Gun-Oncesi-Elektrik-Piyasasi-PTF-Belirleme-Yontemi.pdf#page=4).

[Guide p. 30](https://www.epias.com.tr/wp-content/uploads/2020/01/G%C3%96P-KULLANICI-KILAVUZU-KOP%C4%B0-1.pdf#page=31): importing automatically replaces the company’s entire hourly offer for that day and region. Latest version wins. Pasting checks column count only. Verify prices before saving.

## A temporary export limit
Record confirmed connection limits in AC MW. YAT instructions can specify an
output change ([DUY 73](https://www.epias.com.tr/wp-content/uploads/2026/02/Electricity-Market-Balancing-and-Settlement-Regulation-29.12.2025.pdf#page=74));
percentage control can refer to available power ([Grid annex E.18.3](https://www.epias.com.tr/wp-content/uploads/2017/05/TE%C4%B0A%C5%9E_duyuru.pdf#page=10)).
Reductions, percentages, notices and meter readings do not establish that maximum, nor does it
establish instructed energy or revised EAK.

Fault/maintenance notices count the lower of available AC and technical ceiling, excluding dispatch
instructions even during faults; filers still assess disclosure, changes and cancellations
([DBP] §§3–4, annex 1; [EPDK guide, ex. 20](https://www.epias.com.tr/wp-content/uploads/2026/12/Piyasa-Bozucu-Davranislar-Rehberi.pdf)).

## When capacity is lost
1. Report every loss immediately to the aggregator [TR] 7(6). For supplier-sold unlicensed
   distribution sites, share plant, MW, dated start/return, cause and changes with the incumbent
   supplier (no statutory deadline or channel identified; OSB-owned unlicensed sites excluded from
   aggregation [AGG] 2(2), 9(1), [LÜY] add. 2). Transmission sites report forced losses to TEİAŞ
   [GRID] 56; balancing units contact MYTM, then PYS [GRID] 51, 56(2)–(3), [DUY] 71/A(2).
2. Until 31 December 2026 generation licensees ≥10 MW installed reported faults at once ([10711] row 24, ended by [LIST]). Now file on DBP
   ([live](https://www.epias.com.tr/tum-duyurular/dahili-bilgi-platformunun-canli-ortama-alinmasi-hk/),
   EKYS sign-in) **within one hour** (nights/holidays) of a fault, or of confirming planned
   maintenance: MW, start, expected end, cause, changes. Thresholds: ≥30 MW plant, ≥50 MW
   portfolio, smaller inside info, or YEK-G faults/unplanned maintenance (no MW threshold)
   ([DBP] §§3–4, 6, annex 1, 17; [LIST] §§2–3; [TR] 7, 8;
   [guide, ex. 16, 28](https://www.epias.com.tr/wp-content/uploads/2026/12/Piyasa-Bozucu-Davranislar-Rehberi.pdf)).
   Reassess ongoing outages on 1 Jan without backdating. No trading on undisclosed news,
   including buybacks.
3. Once disclosed, only intraday buybacks before gate closure cut imbalance; check TPYS before
   revising KGÜP (instructions or constraint listings can freeze it early,
   [DUY 69, 69/A, 71(3)](https://www.resmigazete.gov.tr/eskiler/2025/12/20251229-1.htm)),
   and update tomorrow's offers, EAK and KGÜP.

## Other filings
| What | Who | When | Source |
|---|---|---|---|
| Short planned outage (written to TEİAŞ) | Transmission plants | 24 h (<8 h); 7 d (8–48 h) | [GRID] 53-57 |
| Maintenance calendar | Generation licensees | Yearly | [LIC] 30 |
| YEKDEM choice | Licensed plant | 30 Nov (next year) | [YEK] 5 |
| Progress (incl. auxiliary units pending acceptance) | Awaiting full commissioning | End Jan/Jul (prior half-year) | [FIL] |
| Electricity prices | Aggregators and suppliers | Same | [FIL] |
| Independent audit | Licensees with any facility >100 mechanical MW | 15 May (prior year) | [FIL] |
| Hourly gross output (YTBS), without TEİAŞ meter | Licensed plant | 02:00 on D+1, via secondary source | [YTBS] |

No known forecast or weather filing duty. Systematic balance breaches [DUY] 6(4)-(5) and untrue KGÜP or EAK [DUY] 69/A(3) go to EPDK. Never bias figures toward lower costs.

## What software can read and file
| Data | Route | Delay | Limits |
|---|---|---|---|
| First and final KGÜP, EAK, plan after intraday (KUDÜP), hourly | EPİAŞ Transparency REST: `dpp-first-version`, `dpp`/`dpp-bulk`, `aic`, `sbfgp` | D-1; changes in `dpp` within the hour, in KUDÜP after it | Own account; ticket lasts 2 h [API]. Plant's sum unless asked by unit |
| Output per plant | `realtime-generation` | Latest eligible date: yesterday (today returns HTTP 400, [single-plant API](https://seffaflik.epias.com.tr/electricity-service/technical/en/index.html) §5.80; no yesterday guarantee; bulk §5.81 unspecified) | Licensed list only |
| Settled injection per plant | `injection-quantity` | Next month | Licensed only |
| Prices, system direction | `mcp`, `system-marginal-price`, `system-direction` | `mcp` D-1 | Public |
| Fault and maintenance notices | DBP, `iip-service/v1/message/list` ([API](https://dahilibilgi.epias.com.tr/iip-service/technical/tr/index.html)) | As filed | Own account; lost MW per plant. Replaces the Transparency service |
| Unlicensed plant's hourly injection and use | Owner asks network operator | 5 working days | No interface found [NET] |

The 2027 [LIST] specifies “per plant” only for D output. No published TPYS/DBP filing API. TPYS requires SMS.

## What an error costs
Hourly. A = injection. Only licensed plants subtract offtake from 1 Nov 2026. B = final plan adjusted for instructions/reserves.

**Deviation (KÜPST)**, output against the **plan** = max(0, |A − B| − m × B) × max(750 TL, PTF, SMF) × n [DEV] [DUY] 110

| Plant | m | n |
|---|---|---|
| Licensed solar | 0.08 | 0.05; 0.08 with ≥30 monthly fault entries |
| Solar committed to storage | 0.05 | 0.10 |
| Licensed, aggregator-pooled for balancing | Average by MW | 0.05 |
| Unlicensed, transmission; [LÜY] 5(1)(ç)-(e) sites there pay none | 0.20 | 0.02 |
| Unlicensed, distribution, pooled | 0.25 | 0.01 |

Distribution pooling and exemptions began 1 Nov 2026, others 1 Jan. Groups give no discount. Enter rates, start and article in [Piyasa oranları](flows/publishing.md#market-rates).

**Imbalance** [IMB], output against what was **sold**:
- Short pays max(V, PTF, SMF) × (1+k); at the day-ahead cap, cap × 1.05 × (1+k).
- Surplus earns min(PTF, SMF) × (1−l); below V it pays B₀ × (1+l).

Since 2027-01-01 only capped final PTF triggers 5%, never capped SMF [DUY31].

V = 100 (150 until 31 October 2026), B₀ = 100 TL/MWh. Short k/l 0.06/0.03, long 0.03/0.06, balanced 0.03/0.03. Delivery limits (TL/MWh) [CAP]. Floor 0, ceilings PTF 7,500, balancing 6,000 since 2027-01-01 [15201] (earlier: 4,500 from 2026-04-04; 3,400 from 2025-04-05; 3,000 from 2024-07-01). Balanced SMF=min(final PTF, balancing ceiling) (109(1)(c)). Intraday ceiling=max(ceilings) × (1+min(k,l))=7,725 (66/C(6)) [DUY31].

Balance groups net opposite hourly errors up to 4.9% of each member’s volume [GRP] (5% through 2026; max of output/sales excluding purchases/withdrawals); parties settle remainders individually [DUY] 111(3)-(5). Aggregators excluded.

**YEKDEM and YEKA** since 19 Oct 2026 [YEK] 23(6)-(7). Per UEVÇB, output above final KGÜP (zero if unfiled), adjusted for instructions/reserves, loses support when both hold:
- PTF < YEK price + domestic-part price.
- A reduction instruction applies, or system long with PTF or SMF < V.

[YEK] 3(1)(ğ) defines KGÜP at balancing start. [DUY] 69(1) allows updates through H−30. EPİAŞ’s published November 2026 settlement shows cuts from 13 November, including YEKA. Across 14 hours with PTF ≤1,000 TL/MWh, hourly solar support loss RMSE was 0.26 MWh with the final plan versus 26.10 with the first.
Verify each price switch by contract or [issuer record](https://kap.org.tr/tr/api/file/download/4028328d9e2771a0019e5b04c87023c0#page=107). Tender-based dates can differ a day.

## Sources
RG = resmigazete.gov.tr/eskiler/; M = mevzuat.gov.tr consolidated text, by number.
- [DUY] M 12985, to 5 Dec 2026. [DUY26] RG 2026/10/20261019-2.pdf#page=2. [LÜY] M 31502. [LIC] M 18985. [YEK] M 18907, to 19 Oct 2026. [GRID] M 19722, to 29 Dec 2025
- [AGG] RG 2024/12/20241217-27.htm. [TR] RG 2026/02/20260214-5.htm; start date RG 2026/05/20260523-1.htm. [DBP] RG 2026/10/20261020-11.pdf. [LIST] RG 2026/10/20261020-12.pdf. [10711] [EPDK 10711 data list](https://www.epias.com.tr/wp-content/uploads/2023/05/seffaflik-platformunda-yayimlanacak-veri-listesi.pdf#page=4)
- [DEV] RG 2026/10/20261019-9.pdf, also V; until 31 October 2026: 2025/12/20251229-18.pdf. [IMB] RG 2025/12/20251229-1.htm; k, l 20251229-19.pdf. [DUY31] RG 2026/12/20261231M5-5.pdf.
- [CAP] RG 2024/06/20240629-6.pdf p.26, [13423](https://www.epdk.gov.tr/Detay/Icerik/4-15982/gun-oncesi-piyasasinda-ve-dengeleme-guc-piyasasin), RG 2026/04/20260403-12.pdf. [15201] RG 2026/12/20261231-25.pdf p.1. [GRP] RG 2026/12/20261205-12.pdf. [DEC5] RG 2026/12/20261205-10.htm. [NET] RG 2026/05/20260505-6.pdf
- [EP] epias.com.tr, gun-oncesi-piyasasi/surecler, gun-ici-piyasasi/surecler, uzlastirma/ikili-anlasmalar. [2016] its notice of 30 Oct 2016, under [DUY] prov. 36. [2018] its 60-minute notice from 1 Oct 2018, under [DUY] 66/A(1)(f)
- [FIL] RG 2026/12/20261227-4.pdf, 15182 annex 1 pp. 27–28
- [API] seffaflik.epias.com.tr/electricity-service/technical/tr. [YTBS] ytbsbilgi.teias.gov.tr FAQ; hour from EPİAŞ notice, 23 Oct 2018
