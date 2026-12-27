---
title: "KÜPST hesaplama: formül, örnek ve oranlar"
heading: "KÜPST nedir,"
headingAccent: "nasıl hesaplanır?"
description: "KÜPST bir saatin plandan sapma bedelidir. Santral türünüzü seçin, bir saati veya 24 saati TL olarak hesaplayın. {rule:kupst.priceFloor} taban fiyat ve oranlar dahil."
market: TR
language: tr
published: "2026-12-25"
updated: "2026-12-27"
checked: "2026-12-27"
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
    ptf: 610.11
    smf: 1.28
---

KÜPST (kesinleşmiş günlük üretim/tüketim programından sapma tutarı), bir saatteki üretiminiz plandan toleransı aşacak kadar saptığında ödediğiniz tutardır. Lisanslı bir GES {example:hour.plan} planlayıp {example:hour.produced} üretirse, PTF ve SMF {rule:kupst.priceFloor}'in altındayken o saat için **{example:hour.amountExact}** öder. Fiyat sıfıra inse de tutar düşmez.

## Bir saati veya günü hesaplayın {% #hesapla role="exercise" %}

{% kupst-instrument /%}

## KÜPST nasıl hesaplanır? {% #nasil-hesaplanir %}

**KÜPST = toleransı aşan sapma × fiyat × katsayı**

1. Plandan farkın mutlak değerini alın. Lisanslı ve depolamalıda net üretimi (veriş − çekiş), lisanssızda üretimi kullanın.
2. Beklenen üretimi tolerans oranıyla çarpın. Fark tolerans içinde kalırsa KÜPST çıkmaz. Aşıyorsa toleransı çıkarın.
3. Nihai Piyasa Takas Fiyatı (PTF), Sistem Marjinal Fiyatı (SMF) ve {rule:kupst.priceFloor} arasından en yükseğini alın.
4. Kalan farkı fiyat ve katsayıyla çarpın.

({example:hour.deviation} − {example:hour.tolerance}) × {example:hour.price} × {rule:kupst.coefficient.licensed} = **{example:hour.amountExact}**.

Bir saatin fazlası diğerinin eksiğini kapatmaz. KÜPST dengeden sorumlu grup içinde mahsuplaşmaz.

{% source doc="deviationDecision" article="madde 1" /%}
{% source rule="kupst.priceFloor" /%}

## Santral türüne göre tolerans ve katsayı {% #oranlar %}

| Santral | Tolerans | Katsayı |
| --- | ---: | ---: |
| Lisanslı GES | {rule:kupst.tolerance.licensed} | {rule:kupst.coefficient.licensed} |
| Lisanslı GES, ayda en az {rule:kupst.manyFaults} arıza kaydı | {rule:kupst.tolerance.licensed} | {rule:kupst.coefficient.licensedManyFaults} |
| Depolamalı GES | {rule:kupst.tolerance.storage} | {rule:kupst.coefficient.storage} |
| Lisanssız GES, iletimden bağlı | {rule:kupst.tolerance.unlicensedTransmission} | {rule:kupst.coefficient.unlicensedTransmission} |
| Lisanssız GES, dağıtımdan bağlı | {rule:kupst.tolerance.unlicensedDistribution} | {rule:kupst.coefficient.unlicensedDistribution} |
| Toplayıcı topluluğu | Güce göre ağırlıklı | {rule:kupst.coefficient.aggregatorGroup} |

Arıza sayısını PYS’den alın.

Lisanslı santralleri tek dengeleme biriminde toplayan toplayıcıda tolerans, işletmedeki elektriksel kurulu güçle ağırlıklandırılır. Arızalar katsayıyı artırmaz.

{% source doc="deviationDecision" article="madde 1/3 ve 2-5, LÜY 5/1 (ç), (d), (e)" /%}

## Planı ne zamana kadar düzeltebilirsiniz? {% #hangi-plan %}

Gün İçi Piyasası teslimattan {rule:plan.intradayGateBeforeDelivery} önce kapanır. Talimat veya kısıt nedeniyle kilitlenmediyse kesinleşmiş gün öncesi üretim/tüketim programını (KGÜP) kapanıştan sonra {rule:plan.updateAfterIntradayGate} daha güncelleyebilirsiniz.

Beklenen üretim için son plana yük alma talimatını ekleyip yük atma talimatını çıkarın. Varsa sekonder frekans kontrolü ve sınırlı frekans hassasiyet modu farklarını ekleyin.

{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="plan.updateAfterIntradayGate" /%}
{% source doc="amendmentOctober2026" article="Yönetmelik 71/3" /%}

## {from:kupst.coefficient.consumption} düzenlemesi GES'leri etkiliyor mu? {% #ne-degisiyor %}

GES oranları ve taban fiyatı aynı. Tüketim birimlerinde tolerans, Yönetmelik madde 17/2 (a), (b), (c) ve (ç) için {rule:kupst.tolerance.consumptionOfCategories@2027-01-01}, diğerlerinde {rule:kupst.tolerance.otherConsumption@2027-01-01}. Katsayı {rule:kupst.coefficient.consumption@2027-01-01}.

{% source doc="deviationDecision" article="geçici madde 1" /%}

---

[1 Ocak 2027'deki diğer değişiklikler](/tr/rehber/ges-2027-degisiklikleri/)

[Başka bir saati hesaplayın](/tr/hesapla/kupst/#hesapla)
