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
next:
  question: "Plandan sapma tutarı (KÜPST) nasıl hesaplanır?"
  href: "/tr/hesapla/kupst/"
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

Gün öncesinde elektriği piyasa takas fiyatından (PTF) satarsınız. TEİAŞ'ın sistemi dengelemek için verdiği talimatlarla oluşan sistem marjinal fiyatı (SMF) ise saat geçtikten sonra belli olur. Sistem yönü o saatte Türkiye genelinde enerji açığı mı, fazlası mı olduğunu gösterir.

**Eksik üretimde** negatif dengesizlik oluşur. Eksiği PTF ile SMF'nin yüksek olanından geri alır, üstüne sistem yönüne göre ek bedel ödersiniz. **Fazla üretimde** pozitif dengesizlik oluşur. EPİAŞ iki fiyattan düşük olanına kesinti uygulayarak ödeme yapar.

2026'nın son iki ayında iki fiyat da {rule:imbalance.lowPriceThreshold@2026-12-31} altındaysa eksik üretimin hesabı bu eşikten başlar. Yüksek fiyat {rule:market.priceCeiling@2026-12-31} tavanına ulaşırsa önce {rule:imbalance.ceilingStep@2026-12-31} artar, ek bedel sonra uygulanır.

Aynı dönemde fiyatlardan biri bile eşiğin altına inerse fazla üretim alacak yerine borç yazılır. EPİAŞ {rule:imbalance.lowPriceBase@2026-12-31} üzerine kesinti oranını ekler. Fatura dönemindeki diğer pozitif dengesizlik alacaklarınız bu borcu karşılayabilir.

{% source doc="consolidatedDuy" article="madde 109, 110/1–2 ve 111/1–2" /%}
{% source doc="amendmentDecember2025" article="madde 17" /%}
{% source rule="imbalance.k.deficit" /%}
{% source doc="imbalanceThresholdDecision" article="karar metni" /%}
{% source rule="market.priceCeiling" /%}

## Dengesizlik ile KÜPST arasındaki fark nedir? {% #kupst-farki %}

**Dengesizlik satışa bakar.** Net satışınızla üretiminiz arasındaki farkın tamamı sayılır, tolerans yoktur. Öğleden sonraki fazla üretim öğle saatindeki açığı kapatmaz.

**KÜPST plana bakar.** Talimatlarla ve varsa frekans hizmetleriyle düzeltilen KGÜP'ten sapmanın, aşağı ya da yukarı, yalnız toleransı aşan kısmı sayılır. [Santral türüne göre oranları karşılaştırın.](/tr/hesapla/kupst/#oranlar)

Gün içi piyasasında (GİP) teslimden {rule:plan.intradayGateBeforeDelivery} öncesine kadar açığı kapatabilirsiniz. KGÜP için GİP kapandıktan sonra {rule:plan.updateAfterIntradayGate} daha var. Dengeleme güç piyasasında talimat gelirse veya teklif kısıt listesine alınırsa ilgili saatin planı o anda kilitlenebilir.

{% source doc="amendmentOctober2026" article="Yönetmelik 69/1 ve 71/3" /%}
{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="kupst.tolerance.licensed" /%}

## Dengesizlik faturasını kim taşır? {% #dsg-kim-tasir %}

**Kendiniz satıyorsanız** ve dengeden sorumlu taraf sizseniz fatura size gelir. Lisanslı YEKDEM santralinde yük atma talimatı gelirse veya sistem enerji fazlasındayken PTF ya da SMF eşiğin altına inerse düzeltilmiş planı aşan üretime dikkat edin. PTF, varsa yerli aksam desteği dâhil YEK fiyatının altındaysa bu üretimin desteği kesilebilir. Toplayıcıdaki lisanslı santraller de bu kapsamdadır.

**Dengeden sorumlu grupta (DSG)** üyelerin ters yönlü farkları birbirini kapatabilir. Alışı ve çekişi olmayan bir GES'te piyasa hacmi, üretim ile net satışın büyük olanıdır. Hacme uygulanan grup sınırını aşan kısım bireysel fiyattan grup sorumlusuna yazılır. Payınızı sözleşmeniz belirler. KÜPST grupta mahsuplaşmaz.

**Toplayıcıdaysanız** piyasaya karşı toplayıcı sorumludur. DSG'ye giremez. Payınızı sözleşmeniz belirler. Lisanssız GES doğrudan piyasada veya ikili anlaşmayla satış yapamaz.

{% source doc="consolidatedDuy" article="madde 20/4–5 ve 111/3–5" /%}
{% source rule="imbalance.groupLimit" /%}
{% source doc="yekdemRegulation" article="madde 23/6–7" /%}
{% source doc="aggregationRegulation" article="madde 5/8" /%}
{% source doc="unlicensedRegulation" article="madde 24/5" /%}

## 2026 ve 2027 kuralları arasındaki fark ne? {% #ne-degisiyor %}

| Kural | 2026 sonu | 2027 | Durum |
| --- | --- | --- | --- |
| Genel DSG sınırı | {rule:imbalance.groupLimit@2026-12-31} | {rule:imbalance.groupLimit@2027-01-01} | Kesinleşti (RG 33451) |
| Eksik üretim tabanı | {rule:imbalance.lowPriceThreshold@2026-12-31} | 2027 metninde yok | Kesinleşmedi (RG 32789) |
| Ucuz saatte fazla üretim | Borç | Borç yok | Kesinleşmedi (RG 32789) |
| Tavanda ek artış | {rule:imbalance.ceilingStep@2026-12-31} | 2027 metninde yok | Kesinleşmedi (RG 32789) |

2027 hesabı yayımlanan formülü kullanır. EPDK'nın daha sonraki kararında eşik hâlâ yer aldığı için uç fiyatlarda sonucu kesin kabul etmeyin. [GES'ler için diğer 2027 değişikliklerine bakın.](/tr/rehber/ges-2027-degisiklikleri/#dengesizlik-formulu)

{% source doc="groupLimit2026Decision" article="13869 sayılı karar" /%}
{% source doc="groupLimit2027Decision" article="15046 sayılı karar" /%}
{% source doc="amendment2025" article="madde 13 ve 20/b (Yönetmelik 110/1–2)" /%}
{% source doc="imbalanceThresholdDecision" article="14911 sayılı karar" /%}

---

Kesin tutar için EPİAŞ'ın nihai uzlaştırma bildirimine bakın.
