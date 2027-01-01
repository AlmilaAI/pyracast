# Solar plants as their people see them

Read before designing screens, records or mails. Hours, duties and the cost of an error: [MARKET.md](MARKET.md). Read 1 January 2027. (?) = common practice, not surveyed.

## What one more MWh earns
| Way of selling | One more MWh earns | Incentive to stop |
|---|---|---|
| Market, also after support ends | PTF if sold, imbalance price otherwise, less variable grid fee | Below the fee, even if sold |
| YEKDEM, chosen by 30 November for a whole year; see that year's [final list](https://epdk.gov.tr/Detay/Icerik/4-16511/2027-yili-nihai-yek-listesi-yayinlanmistir) | The YEK price in US cents (at that day's central bank buying rate [YEK] 3) + 2 % of PTF: it sells at PTF, pays 0.98 × PTF back and gets the YEK price, except above the plan in some hours: [MARKET.md](MARKET.md) [YEK] 4, 5, 18, 23, [7667] | No |
| YEKA tender | GES-4: PTF without a floor in a chosen market window, then the bid price, indexed quarterly, for 23 GWh per MW; since 2024 PTF with a floor for 60 months, then the bid price for 20 years [YEKA] | Only in a GES-4 window, as Market |
| Private contract | By contract; hourly amounts are notified | If tied to PTF |
| Through an aggregator | As its own scheme; how they share it is private | As its scheme |
| Unlicensed, first ten years | Saved purchase, then a set price for the surplus, up to a yearly limit; a zero-export site earns nothing for exports [LÜY] 5, 23, 26 | No |
| Unlicensed, after ten years | Own use saves purchases. Since 13 June 2026 eligible exports after hourly netting earn min(PTF, 90% YEK rounded to two decimals) less applicable fee [11415] art. 2, [14681]. Behind a separate meter EPDK sets the saleable share yearly: all of it in 2026 and 2027 [15199] | Exports below fee |

- Transmission costs a licensed plant 273.62 TL per MWh injected in 2027 [15223], 170.39 in 2026 [14204]. Below it a market-paid plant loses on every MWh: plan zero and stand, even if it usually runs. A zero plan while running costs most. An unlicensed one on TEİAŞ's grid pays only the use part, 176.13, on its surplus if behind one meter with consumption.
- Unlicensed plants above 50 kW pay the network operator and the incumbent supplier a yearly fee, by the last working day of July and December [LÜY] 36(2). 2027, together [15217]: 20,649 TL up to 250 kW, 41,297 TL up to 5 MW, 82,589 TL above.
- When a fixed-price plant stands at zero price, look for its firm's word, an instruction or a fault: stopping costs it money. Where support is on no public record, ask the office: "Piyasa fiyatı sıfırken santrali durdurursanız gelir kaybeder misiniz?"
- A blank support end is unknown and counts as supported. EPİAŞ's hourly supported solar total (service 5.245) shows a plant's first month, for GES-4 often months before the tender estimate.
- Show an error's cost as the plant's own only where it carries it. Promise an unlicensed owner neither market savings nor free errors.
- For unlicensed netting ask which consumption sites are grouped. Standalone consumption can count alongside 5(1)(ç) and (h) (RG 2026/12/20261223-12.pdf, 15129).

## Who uses the forecast, by when (?)
| Person | Decides | Needs |
|---|---|---|
| Trader or market operations, at the owner or an aggregator | Offers, plan, bilateral notices, intraday trades | 24 hourly MWh well before 12:30, again before 15:30, the rest of today as it changes; to paste or pull |
| Operations engineer, site manager | What stops when; who is told | An outage entered in a minute that lowers the forecast at once; expected against actual output |
| Owner's technical manager | Repairs, contracts, monthly | Output against expectation, in money |
| Energy manager or maintenance chief of an unlicensed site | Which loads run in tomorrow's sun | Tomorrow's hourly kWh on a phone by mid-afternoon; a plain alert when something breaks |

Who enters an outage is often not who files the plan: name what each must do, and by when.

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

- Distinguish unknown, zero and no. Show assumptions for undocumented ground cover ratio, albedo and losses.
- Ask only relevant questions. Leave commercial details to the office.
- Record outage cause, affected station count and expected end for the fault notice. On partial return, verify station or inverter records and update the remaining repair time.
- Peaks cannot establish DC or meter scale. Below clipping, doubling DC and halving the fitted factor gives identical output. Check for storage and other generators sharing the meter.
- A zero-MWe ministry acceptance can accompany another inverter or a panel change; require the [signed equipment schedule](https://birlesimgrupenerji.com/files/yatirimci_iliskileri/halka_arz/izahname_ekleri/ek_8_glbahar_ges_deerleme_raporu_2022_zel_439.pdf#page=43) before assigning the event type. An [EPDK project return](https://www.epdk.gov.tr/Detay/Icerik/3-0-86/elektriklisans-islemleri) records status at reporting time and cannot date first delivery.

## Maker accounts

A dedicated [read account](flows/plant-links.md) can serve several workspaces. Multiple stations can feed one plant. Ask the installer for a FusionSolar Northbound user and system code. Another login displaces the reader. Never accept portal passwords.

## Limits and units
- The site engineer confirms the maximum left at the connection and the lifting time, and tells
  the aggregator at once where one files. Zero export can leave generation for own use. Offers,
  KGÜP, EAK and disclosure follow [the market rules](MARKET.md#a-temporary-export-limit).
- A licensed plant may not feed more than the AC power of its accepted units [LIC] 30(3); an unlicensed one may not run above its agreement power [LÜY] 22(1). No forecast stands above that.
- Licensed plants could apply to exceed it from 13 May 2022 to 30 September 2023 [10971] and from 1 December 2025 to 28 February 2026 [13922]: higher readings then may be right.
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
- [YEK] M 18907. [LÜY] M 31502. [LIC] M 18985. [7667] RG 2018/02/20180206-7.pdf. [11415] RG 2026/06/20260613-3.pdf. [14681] RG 2026/06/20260620-22.pdf p.6 LÜ-2. [14204] RG 2025/12/20251231M6-13.pdf p.16. [15199], [15217], [15223] RG 2026/12/20261231-25.pdf pp. 1, 13–14, 24. [13922] RG 2025/11/20251111-2.pdf. [10971] RG 2022/05/20220513-24.pdf, extended by 11254 and 11773
- [YEKA] M 22923, 14(2); tender papers on enerji.gov.tr

## Dual-axis declarations

Assume one freestanding ground array with standard tracker modules. Administrators can enter mixed shares and thermal properties.

[AllEarth S20/S24, p. 2](https://www.allearthrenewables.com/wp-content/uploads/2021/01/AllEarth_Solar_Tracker_Technical_Spec_Sheet_S20_S24.pdf) and [M18KD](https://mechatron-trackers.com/products/m18kd) support the [assumed travel](FORECAST_METHOD.md#dual-axis-tracking). Hourly wind cannot show when a tracker stows.
