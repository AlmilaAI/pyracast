---
title: "Enerji dengesizliği maliyeti hesaplama"
heading: "Enerji dengesizliği"
headingAccent: "o saat size neye mal olur?"
description: "Sattığınızdan az ya da fazla üretirseniz o saat ne kaybedersiniz? PTF, SMF ve sistem yönüyle dengesizliği ve aynı saatin KÜPST'sini hesaplayın."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-27"
checked: "2026-12-27"
sources:
    - consolidatedDuy
    - amendmentDecember2025
    - amendment2025
    - amendmentOctober2026
    - imbalanceCoefficientsDecision
    - imbalanceThresholdDecision
    - priceLimitsDecision
    - groupLimit2026Decision
    - groupLimit2027Decision
    - deviationDecision
    - epiasIntradayGate
    - unlicensedRegulation
    - aggregationRegulation
    - yekdemRegulation
cover:
    url: "/content-media/dengesizlik-kapak.png"
    alt: "Enerji dengesizliği: eksik veya fazla üretimin saatlik bedeli. Güneş panellerinin üzerinde eğilmiş denge çizgisi."
topic:
    id: "dengesizlik"
    title: "Enerji dengesizliği ve uzlaştırma"
questions:
    - question: "Sattığımdan az ya da fazla üretirsem dengesizlik ne tutar?"
      type: "Dengesizlik rehberi"
    - question: "Dengesizlik ile KÜPST arasındaki fark nedir?"
      type: "Karşılaştırma"
      anchor: "kupst-farki"
    - question: "Dengeden sorumlu grupta dengesizliği kim taşır?"
      type: "DSG ve toplayıcı"
      anchor: "dsg-kim-tasir"
examples:
    hour:
        kind: imbalance
        sold: 10
        actual: 8
        ptf: 2450
        smf: 3200
        direction: deficit
        group: none
    plan:
        kind: kupst
        plant: licensed
        plan: 10
        actual: 8
        ptf: 2450
        smf: 3200
---

Enerji dengesizliği, bir saatteki net üretiminiz ile net satışınız arasındaki farktır. 10 Aralık 2026'da 12:00–13:00 için {example:hour.sold@2026-12-10} satıp {example:hour.produced@2026-12-10} üreten lisanslı bir GES'in net kaybı {example:hour.netLoss@2026-12-10}'dir. KGÜP'te de {example:plan.plan@2026-12-10} yazıyorsa aynı saate ayrıca {example:plan.amount@2026-12-10} KÜPST çıkar.

## Kendi saatinizi hesaplayın {% #hesapla role="exercise" %}

{% imbalance-instrument /%}

## Eksik ve fazla üretim hangi fiyattan uzlaşır? {% #nasil-hesaplanir %}

**Eksik üretimi** piyasa takas fiyatı (PTF) ile sistem marjinal fiyatının (SMF) yüksek olanından geri alır, üstüne ek bedel ödersiniz. **Fazla üretime** EPİAŞ düşük olanı kesintiyle öder. Oranı sistem yönü belirler.

2026'nın son iki ayında iki fiyat da {rule:imbalance.lowPriceThreshold@2026-12-31} altındaysa eksiğin hesabı bu eşikten başlar. Yüksek fiyat {rule:market.priceCeiling@2026-12-31} tavanına ulaşırsa önce {rule:imbalance.ceilingStep@2026-12-31} artar. Fiyatlardan biri bile eşiğin altındaysa fazlaya borç yazılır: {rule:imbalance.lowPriceBase@2026-12-31} ve kesinti oranı. Aynı fatura dönemindeki dengesizlik alacaklarınız bu borcu karşılayabilir.

{% source doc="consolidatedDuy" article="madde 109, 110/1–2 ve 111/1–2" /%}
{% source doc="amendmentDecember2025" article="madde 17" /%}
{% source rule="imbalance.k.deficit" /%}
{% source doc="imbalanceThresholdDecision" article="karar metni" /%}
{% source rule="market.priceCeiling" /%}

## Eksik mi pahalı, fazla mı? {% #eksik-fazla %}

## Dengesizlik ile KÜPST arasındaki fark nedir? {% #kupst-farki %}

**Dengesizlik satışa bakar.** Net satışınızla üretiminiz arasındaki farkın tamamı sayılır, tolerans yoktur. **KÜPST plana bakar.** Talimatlarla düzeltilen KGÜP'ten sapmanın yalnız toleransı aşan kısmı sayılır. [Santral türüne göre oranlar](/tr/hesapla/kupst/#oranlar)

Kesin tutarları EPİAŞ'ın aylık uzlaştırma bildiriminde ayrı ayrı görürsünüz. Bir saatin fazlası başka saatin eksiğini kapatmaz.

Satışı gün içi piyasasında (GİP) teslimden {rule:plan.intradayGateBeforeDelivery} öncesine kadar, planı ondan sonra {rule:plan.updateAfterIntradayGate} daha düzeltebilirsiniz. TEİAŞ'ın talimatı veya kısıt listesi planı o anda kilitleyebilir.

{% source doc="amendmentOctober2026" article="Yönetmelik 69/1 ve 71/3" /%}
{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="kupst.tolerance.licensed" /%}

## Dengesizliğin bedelini kim taşır? {% #dsg-kim-tasir %}

**EPİAŞ → siz.** Dengeden sorumlu taraf sizseniz bedel size yazılır.

**EPİAŞ → grup sorumlusu → siz.** Dengeden sorumlu grupta (DSG) üyelerin ters yönlü farkları birbirini kapatabilir. Sınırı aşan kısım bireysel fiyattan grup sorumlusuna yazılır. KÜPST grupta mahsuplaşmaz.

**EPİAŞ → toplayıcı → siz.** Piyasaya karşı toplayıcı sorumludur, DSG'ye giremez. Lisanssız GES kendisi satış yapamaz. Grupta da toplayıcıda da payınızı sözleşmeniz belirler.

**Lisanslı YEKDEM santralinde** planı aşan üretimin desteği kesilebilir: yük atma talimatı gelince veya sistem enerji fazlasındayken fiyat eşiğin altına inince.

{% source doc="consolidatedDuy" article="madde 20/4–5 ve 111/3–5" /%}
{% source rule="imbalance.groupLimit" /%}
{% source doc="yekdemRegulation" article="madde 23/6–7" /%}
{% source doc="aggregationRegulation" article="madde 5/8" /%}
{% source doc="unlicensedRegulation" article="madde 24/5" /%}

## 2026 ve 2027 kuralları {% #ne-degisiyor %}

| Kural               | 2026                                          | 2027                                   |
| ------------------- | --------------------------------------------- | -------------------------------------- |
| Genel DSG sınırı    | {rule:imbalance.groupLimit@2026-12-31}        | {rule:imbalance.groupLimit@2027-01-01} |
| Eksik üretim tabanı | {rule:imbalance.lowPriceThreshold@2026-12-31} | Yok                                    |
| Ucuz saatte fazlaya | Borç                                          | Yok                                    |
| Tavanda ek artış    | {rule:imbalance.ceilingStep@2026-12-31}       | Yok                                    |

DSG sınırı kesinleşti (RG 33451). Diğer satırlar yayımlanan 2027 metnindendir (RG 32789). EPDK'nın sonraki kararı eşiği hâlâ andığı için uç fiyatlarda sonuç değişebilir. [Diğer 2027 değişiklikleri](/tr/rehber/ges-2027-degisiklikleri/#dengesizlik-formulu)

{% source doc="groupLimit2026Decision" article="13869 sayılı karar" /%}
{% source doc="groupLimit2027Decision" article="15046 sayılı karar" /%}
{% source doc="amendment2025" article="madde 13 ve 20/b (Yönetmelik 110/1–2)" /%}
{% source doc="imbalanceThresholdDecision" article="14911 sayılı karar" /%}
