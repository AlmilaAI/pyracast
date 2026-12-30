# Solar plants as their people see them

Read before designing a screen, a record or a mail. Hours, duties and the cost of an error: [MARKET.md](MARKET.md). Read 31 December 2026. (?) = common practice, not surveyed.

## What one more MWh earns
Stopping incentives need meter evidence.

| Way of selling | One more MWh earns | Incentive to stop |
|---|---|---|
| Market, also after support ends | PTF if sold, imbalance price otherwise, less variable grid fee | Below the fee even if sold, after checking buyback and KÜPST |
| YEKDEM, chosen by 30 November for a whole year; check participation in the [final list for that year](https://epdk.gov.tr/Detay/Icerik/4-16511/2027-yili-nihai-yek-listesi-yayinlanmistir) | The fixed YEK price + 2 % of PTF: it sells at PTF, pays 0.98 × PTF back and gets the YEK price, except above the plan in some hours: [MARKET.md](MARKET.md) [YEK] 4, 5, 18, 23, [7667] | No |
| YEKA tender | GES-4: PTF without a floor in a chosen market window, then the bid price, indexed quarterly, for 23 GWh per MW; since 2024 PTF with a floor for 60 months, then the bid price for 20 years [YEKA] | Only in a GES-4 window, as Market |
| Private contract | By contract; hourly amounts are notified | If tied to PTF |
| Through an aggregator | As its own scheme; how they share it is private | As its scheme |
| Unlicensed, first ten years | Saved purchase, then a set price for the surplus, up to a yearly limit; a zero-export site earns nothing for exports [LÜY] 5, 23, 26 | No |
| Unlicensed, after ten years | Own use saves purchases. Since 13 June 2026 eligible exports after hourly netting earn min(PTF, 90% YEK rounded to two decimals) less applicable fee [11415] art. 2, [14681]. Behind a separate meter EPDK sets the saleable share each year: all of it in 2026 and 2027 [15199] | Exports below fee |

- Licensed transmission costs per MWh injected (use + operation): 2026 109.68 + 60.71 = 170.39 TL [14204]; 2027 176.13 + 97.49 = 273.62 TL [15223], besides a yearly charge per MW by region. Expect market-paid plants to stop at higher prices from January; the learned limit follows only their own stops.
- Unlicensed plants in operation pay a yearly fee, half-yearly by the last working day of July and December, for the months in operation [LÜY] 36(2). 2027, network operator + incumbent supplier [15217-6, 7]: up to 50 kW none; 250 kW 12,039 + 8,610 TL; 5 MW 24,077 + 17,220 TL; above 48,151 + 34,438 TL.
- When a plant paid a fixed price stands at a price of zero, look for an instruction or a fault first: stopping for the price would cost it money. Where support is on no public record, ask the office: "Piyasa fiyatı sıfırken santrali durdurursanız gelir kaybeder misiniz?"
- A blank support end is unknown and counts as supported. EPİAŞ's hourly supported solar total (service 5.245) shows a plant's first month, for GES-4 often months before the tender estimate.
- Show the cost of an error as the plant's own only where the plant carries it. Promise an unlicensed owner neither market savings nor that an error is free.
- For 2027 distinguish the 300 kWh supplier-choice limit (RG 2026/12/20261227-4.pdf, 15162 arts. 1–2) from last-resort supply thresholds (RG 2026/10/20261031-9.pdf, 15005 art. 1). In an industrial zone check its own distribution table (RG 2026/12/20261227-3.pdf, 15143).
- For unlicensed netting ask which consumption sites are grouped. Standalone consumption can count alongside 5(1)(ç) and (h). Cogeneration surplus normally stays onsite. Check call-letter eligibility before 2 April 2026 for the exception (RG 2026/12/20261223-12.pdf, 15129 arts. 1–3).

## Who uses the forecast, by when (?)
| Person | Decides | Needs |
|---|---|---|
| Trader or market operations, at the owner or an aggregator | Offers, plan, bilateral notices, intraday trades | 24 hourly MWh well before 12:30, again before 15:30, the rest of today as it changes; to paste or pull |
| Operations engineer, site manager | What stops when; who is told | An outage entered in a minute that lowers the forecast at once; expected against actual output |
| Technical manager of the owner | Repairs, contracts, monthly | Output against expectation, in money |
| Energy manager or maintenance chief of an unlicensed site | Which loads run in tomorrow's sun | Tomorrow's hourly kWh on a phone by mid-afternoon; a plain alert when something is broken |

The person who enters an outage is often not the one who files the plan: name what each must do, and by when.

## Asking for the facts of a plant
| Fact | Ask | Often unknown |
|---|---|---|
| Location | Array centre on a map, not address, gate or substation | - |
| DC and AC power | Apart, each with its unit and paper (panel list; licence or acceptance). Never a bare "kurulu güç" | Mixed up with each other |
| Capacity over time | Dated steps from the acceptance minutes, not one number | Often one year is given |
| Agreement power, export limiter (unlicensed) | kW from the connection agreement; kW setting | Whether a limiter exists |
| Stations | Count of "trafo köşkü"; "inverter sayısı" may mean hundreds of string inverters | - |
| Tilt, direction | Per roof face; compass word, or degrees with the convention stated (reports: south 0, west +90) | Often |
| Panel care | Usual washing by robot, tractor, crew or rain and what the plant does after snow | A washing robot does not establish snow clearing practice |
| Single-axis tracker | Horizontal axis, row pitch in metres | Limit angle, backtracking |
| Dual-axis tracker | Mount only | [Assumed travel and operation](FORECAST_METHOD.md#dual-axis-tracking) |
| Module | Brand, watt class, bifacial | Temperature coefficient |
| A production file | Meter point (settlement meter or inverter portal), unit, missing-value marker, time zone, and one example interval showing start or end | Often |
| Scheme and its dates; aggregator | Look them up first: YEK list, EPİAŞ unit register. A plant missing from the YEK list may be YEKA, and one behind an aggregator may have support | The engineer often |
| Who carries the error; who changes the plan after 15:30 | In conversation; never price or amount | Often |

- "Not known" is an answer of its own, apart from zero and "no".
- Do not ask what is on no paper they hold (ground cover ratio, albedo, losses): assume it and show it.
- Ask only what the kind of plant needs. Commercial facts form a step the engineer can leave to the office.
- An outage names its cause from a choice, counts affected stations and records an expected end, which the fault notice needs. For a partial return, ask site operations to check station or inverter records for what returned and give the expected return of the rest.
- A peak alone cannot settle panel MW or meter scale: below clipping, twice the DC and half the fitted factor yield the same output. Check whether storage or another generator shares the meter before attributing readings to panels.
- A zero-MWe ministry acceptance can accompany another inverter or a panel change; require the [signed equipment schedule](https://birlesimgrupenerji.com/files/yatirimci_iliskileri/halka_arz/izahname_ekleri/ek_8_glbahar_ges_deerleme_raporu_2022_zel_439.pdf#page=43) before assigning the event type. An [EPDK project return](https://www.epdk.gov.tr/Detay/Icerik/3-0-86/elektriklisans-islemleri) records status at reporting time and cannot date first delivery.

## Limits and units
- The site engineer confirms the maximum left at the connection and the lifting time, and informs
  the aggregator immediately where one files. Zero export can leave generation for own use.
  The licensed desk or aggregator uses deliverable MWh for the D−1 12:30 offer and 15:30 KGÜP
  and EAK filings. It checks TPYS for a freeze and assesses disclosure under
  [the market rules](MARKET.md#a-temporary-export-limit). Sales and the adjusted plan carry
  separate imbalance and KÜPST risks.
- A licensed plant may not feed more than the AC power of its accepted units [LIC] 30(3); an unlicensed one may not run above its agreement power [LÜY] 22(1). No forecast stands above that.
- Energy per hour is MWh, kWh for small plants, never mixed with MW.
- A plant of panels alone produces nothing at night: a night reading of either sign is read as zero, until the plant has storage or another source.

## Words
| Turkish | English | Meaning |
|---|---|---|
| GÖP / GİP | Day-ahead / intraday market | Lots of 0.1 MWh |
| PTF / SMF | Day-ahead / system marginal price | TL/MWh |
| KGÜP | Production plan | MWh per hour |
| EAK | Available capacity | MW, with its reasons |
| Sapma, KÜPST | Deviation and its charge | Output against the plan |
| Dengesizlik | Imbalance | Output against what was sold |
| DSG | Balance group | Nets its members' opposite errors up to a limit |
| Toplayıcı | Aggregator | Trades and files for the plants of others |
| Görevli tedarik şirketi | Incumbent supplier | Buys and files for unlicensed plants of its region |
| YAT / YAL talimatı | Instruction to lower / raise output | From the system operator |
| Kesinti | Outage | Ambiguous: plant fault, grid outage or instruction |

## Sources
M = mevzuat.gov.tr consolidated text, by number; RG = resmigazete.gov.tr/eskiler/.
- [YEK] M 18907. [LÜY] M 31502. [LIC] M 18985. [7667] RG 2018/02/20180206-7.pdf. [11415] RG 2026/06/20260613-3.pdf. [14681] RG 2026/06/20260620-22.pdf p.6 LÜ-2. [14204] RG 2025/12/20251231M6-13.pdf p.16. [15199], [15217], [15223] RG 2026/12/20261231-25.pdf pp. 1, 13–14, 24
- [YEKA] M 22923, 14(2); tender papers on enerji.gov.tr

## Dual-axis declarations

Assume one freestanding ground array with standard tracker modules. Administrators can enter mixed shares and thermal properties. Re-save incomplete legacy layouts through the editor. Mechanical travel stays outside stored geometry.

[AllEarth S20/S24, p. 2](https://www.allearthrenewables.com/wp-content/uploads/2021/01/AllEarth_Solar_Tracker_Technical_Spec_Sheet_S20_S24.pdf) and [M18KD](https://mechatron-trackers.com/products/m18kd) support the [assumed travel](FORECAST_METHOD.md#dual-axis-tracking). Stow thresholds vary from 30 mph on the AllEarth sheet to a configurable 40 mph on the [M18KD-20](https://mechatron-solar.com/wp-content/uploads/2024/07/M18KD-20-data-sheet.pdf). Hour-end and synthetic quarter wind cannot identify gusts or restart times. A single row coverage ratio cannot describe [field spacing and shape](https://www.pvsyst.com/help/project-design/orientations-in-v8/orientations-procedure.html).
