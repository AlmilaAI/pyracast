---
title: "KÜPST hesaplama: formül, örnek ve oranlar"
heading: "KÜPST nedir,"
headingAccent: "nasıl hesaplanır?"
description: "KÜPST bir saatin plandan sapma bedelidir. Santral türünüzü seçin, bir saati veya 24 saati TL olarak hesaplayın. {rule:kupst.priceFloor} taban fiyat ve oranlar dahil."
market: TR
language: tr
published: "2026-12-25"
updated: "2026-12-30"
checked: "2026-12-30"
sources:
  - deviationDecision
  - amendmentMarch2015
  - epiasIntradayGate
  - amendment2024
  - amendment2025
  - amendmentOctober2026
  - amendmentDecember2026
cover:
  url: "/identity/kupst.png"
  alt: "KÜPST — Plandan sapmanın bedeli ne kadar? Güneş panellerinin ardında yükselen güneş."
topic:
  id: "plan"
  title: "Üretim planı ve KÜPST"
questions:
  - question: "Planladığımdan az veya fazla üretirsem ne öderim?"
    type: "KÜPST rehberi"
  - question: "Bir saatin veya günün KÜPST tutarı ne kadar?"
    type: "Hesaplayıcı"
    anchor: "hesapla"
  - question: "Planımı ne zamana kadar düzeltebilirim?"
    type: "Gün içi piyasası"
    anchor: "hangi-plan"
examples:
  hour:
    kind: kupst
    plant: licensed
    plan: 10
    actual: 8
    ptf: 2450
    smf: 3200
  floor:
    kind: kupst
    plant: licensed
    plan: 10
    actual: 8
    ptf: 610.11
    smf: 1.28
---

KÜPST (kesinleşmiş günlük üretim/tüketim programından sapma tutarı), bir saatteki üretiminiz plandan toleransı aşacak kadar saptığında ödediğiniz tutardır. 10 Aralık 2026'da 12:00–13:00 arasında PTF {example:hour.dayAheadPrice@2026-12-10}, SMF {example:hour.systemMarginalPrice@2026-12-10}'ti. Lisanslı bir GES bu saatte {example:hour.plan@2026-12-10} planlayıp {example:hour.produced@2026-12-10} ürettiyse **{example:hour.amountExact@2026-12-10}** öder. İki fiyat da {rule:kupst.priceFloor}'in altına inerse bu taban fiyat kullanılır. O zaman aynı sapma **{example:floor.amountExact}** tutar. Fiyat sıfıra inse de bu tutar düşmez.

## Bir saati veya günü hesaplayın {% #hesapla role="exercise" %}

{% kupst-instrument /%}

## KÜPST nasıl hesaplanır? {% #nasil-hesaplanir %}

**KÜPST = toleransı aşan fark × fiyat × katsayı**

Fiyat, nihai Piyasa Takas Fiyatı (PTF), Sistem Marjinal Fiyatı (SMF) ve {rule:kupst.priceFloor} tabanın en yükseğidir. Lisanslı ve depolamalıda net üretim (veriş − çekiş), lisanssızda üretim sayılır.

Plan, yük alma ve yük atma talimatları işlenmiş son KGÜP'ünüzdür. Varsa sekonder ve sınırlı frekans hizmetinin farkları da eklenir.

Bir saatin fazlası diğerinin eksiğini kapatmaz. KÜPST dengeden sorumlu grup içinde mahsuplaşmaz.

{% source doc="deviationDecision" article="madde 1" /%}
{% source rule="kupst.priceFloor" /%}
{% source doc="amendmentOctober2026" article="Yönetmelik 71/3" /%}

## Aynı fark, beş santral: tolerans ve katsayı {% #oranlar %}

Lisanslı santralleri tek dengeleme biriminde toplayan toplayıcıda tolerans, işletmedeki elektriksel kurulu güçle ağırlıklandırılır. Katsayı {rule:kupst.coefficient.aggregatorGroup}, arızalar artırmaz. Arıza kayıtlarınızı PYS'de görürsünüz.

**Depolamalı GES,** depolama taahhüdüyle kurulan santraldir. Mevcut santralde depolama şartıyla kapasite artırdıysanız yalnız yeni ünitelerin plan ve üretimini girin. **İletime bağlı lisanssız GES:** ürettiği elektriğin tamamını şebekeye vermeden aynı ölçüm noktasında kullanan (Lisanssız Elektrik Üretim Yönetmeliği madde 5/1 (ç)) ile aynı maddenin (d) ve (e) bentlerindeki tesisler muaftır.

{% source doc="deviationDecision" article="madde 1/3 ve 2-5, LÜY 5/1 (ç), (d), (e)" /%}

## Aynı eksik, iki kalem: KÜPST ve dengesizlik {% #iki-kalem %}

Dengesizlik satışınıza, KÜPST TEİAŞ'a bildirdiğiniz plana bakar. İkisi de EPİAŞ'ın aylık uzlaştırma bildiriminde ayrı satırdır.

## Planı ne zamana kadar düzeltebilirsiniz? {% #hangi-plan %}

Gün içi piyasasında (GİP) satış, teslimden {rule:plan.intradayGateBeforeDelivery} önce kapanır. Talimat veya kısıt yoksa planı bildiren lisans sahibi {rule:plan.updateAfterIntradayGate} daha güncelleyebilir. Sizin planınızı kimin bildirdiğine [KGÜP rehberinden](/tr/rehber/kgup/#kim-bildirir) bakın.

{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="plan.updateAfterIntradayGate" /%}

## {from:kupst.coefficient.consumption} düzenlemesi GES'leri etkiliyor mu? {% #ne-degisiyor %}

GES oranları ve taban fiyatı aynı. Tüketim birimlerinde tolerans, Yönetmelik madde 17/2 (a), (b), (c) ve (ç) için {rule:kupst.tolerance.consumptionOfCategories@2027-01-01}, diğerlerinde {rule:kupst.tolerance.otherConsumption@2027-01-01}. Katsayı {rule:kupst.coefficient.consumption@2027-01-01}.

{% source doc="deviationDecision" article="geçici madde 1" /%}

---

[1 Ocak 2027'deki diğer değişiklikler](/tr/rehber/ges-2027-degisiklikleri/)
