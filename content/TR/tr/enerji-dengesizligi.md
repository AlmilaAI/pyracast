---
title: "Enerji dengesizliği maliyeti hesaplama"
heading: "Enerji dengesizliği"
headingAccent: "o saat size neye mal olur?"
description: "Sattığınızdan az ya da fazla üretirseniz o saat ne kaybedersiniz? PTF, SMF ve sistem yönüyle dengesizliği ve aynı saatin KÜPST'sini hesaplayın."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-30"
checked: "2026-12-30"
sources:
    - consolidatedDuy
    - amendmentDecember2025
    - amendment2024
    - amendment2025
    - amendmentOctober2026
    - imbalanceCoefficientsDecision
    - imbalanceThresholdDecision
    - priceLimitsDecision
    - priceLimits2027Decision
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

Enerji dengesizliği, bir saatteki net üretiminiz ile net satışınız arasındaki farktır. 10 Aralık 2026'da 12:00–13:00 arasında sistem enerji açığındaydı. Bu saat için {example:hour.sold@2026-12-10} satıp {example:hour.produced@2026-12-10} üreten lisanslı bir GES'in net kaybı {example:hour.netLoss@2026-12-10}'dir. KGÜP'te de {example:plan.plan@2026-12-10} yazıyorsa aynı saate ayrıca {example:plan.amount@2026-12-10} KÜPST çıkar.

## Kendi saatinizi hesaplayın {% #hesapla role="exercise" %}

{% imbalance-instrument /%}

## Eksik ve fazla üretim hangi fiyattan uzlaşır? {% #nasil-hesaplanir %}

**Eksik üretimi** piyasa takas fiyatı (PTF) ile sistem marjinal fiyatının (SMF) yüksek olanından geri alırsınız. Üstüne sistem yönüne göre ek bedel ödersiniz. **Fazla üretimde** plana göre değil, net satışa göre oluşan fazla sayılır. Normal fiyatlarda EPİAŞ iki fiyattan düşük olanını kesintiyle öder. Çok düşük fiyatlı saatlerde fazlanın borç doğurup doğurmayacağı 2027 için henüz kesinleşmedi. Hesap, satışı PTF'den yaptığınızı varsayar.

2027 için iki resmî metin uç fiyatlarda ayrışıyor: [iki yılın farkı](#ne-degisiyor).

Kasım–Aralık 2026'da iki fiyat da {rule:imbalance.lowPriceThreshold@2026-12-31} altındaysa eksiğin hesabı bu eşikten başlıyordu. Yüksek fiyat {rule:market.priceCeiling@2026-12-31} tavanına ulaşınca önce {rule:imbalance.ceilingStep@2026-12-31} artıyor, ek bedel sonra ekleniyordu. Fiyatlardan biri bile eşiğin altındaysa fazlaya borç yazılıyordu: {rule:imbalance.lowPriceBase@2026-12-31} ve kesinti oranı. Bu borç ve diğer saatlerdeki alacaklarınız ayrı hesaplanıyordu.

{% source doc="consolidatedDuy" article="madde 109, 110/1–2 ve 111/1–2" /%}
{% source doc="amendmentDecember2025" article="madde 17" /%}
{% source doc="amendmentOctober2026" article="madde 22 (Yönetmelik 110/1)" /%}
{% source rule="imbalance.k.deficit" /%}
{% source doc="imbalanceThresholdDecision" article="karar metni" /%}
{% source doc="priceLimitsDecision" article="madde 1 (geçici madde 1/5)" /%}

## Eksik mi pahalı, fazla mı? {% #eksik-fazla %}

## Dengesizlik ile KÜPST arasındaki fark nedir? {% #kupst-farki %}

**Dengesizlik satışa bakar.** Net satışınızla üretiminiz arasındaki farkın tamamı sayılır, tolerans yoktur. **KÜPST plana bakar.** Talimatlarla ve varsa frekans hizmetleriyle düzeltilen KGÜP'ten sapmanın, aşağı ya da yukarı, yalnız toleransı aşan kısmı sayılır. [Türe göre oranlar](/tr/hesapla/kupst/#oranlar)

Kesin tutarları EPİAŞ'ın aylık uzlaştırma bildiriminde ayrı ayrı görürsünüz. Bir saatin fazlası başka saatin eksiğini kapatmaz.

Satışı gün içi piyasasında (GİP) teslimden {rule:plan.intradayGateBeforeDelivery} öncesine kadar, planı ondan sonra {rule:plan.updateAfterIntradayGate} daha düzeltebilirsiniz. Arıza gibi dâhilî bilgi varsa [kamuya açıklanmadan](/tr/rehber/kgup/#dbp) işlem yapmayın. TEİAŞ'ın talimatı veya kısıt listesi planı o anda kilitleyebilir.

Düşük fiyatlı saatlerde KÜPST {rule:kupst.priceFloor} tabanından hesaplandığı için eksik üretimde dengesizliği geçebilir. Bulutun sayaçtaki etkisini [kırpma hesabında](/tr/hesapla/kirpma/) görebilirsiniz.

{% source doc="amendmentOctober2026" article="Yönetmelik 69/1 ve 71/3" /%}
{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="kupst.tolerance.licensed" /%}

## Dengesizliğin bedelini kim taşır? {% #dsg-kim-tasir %}

**EPİAŞ → siz.** Dengeden sorumlu taraf sizseniz bedel size yazılır.

**EPİAŞ → grup sorumlusu → siz.** Dengeden sorumlu grupta (DSG) üyelerin ters yönlü farkları birbirini kapatabilir. Alışı ve çekişi olmayan bir GES'te piyasa hacmi, üretim ile net satışın büyük olanıdır. Bu hacme uygulanan grup sınırını aşan kısım bireysel fiyattan grup sorumlusuna yazılır. KÜPST mahsuplaşmaz.

**EPİAŞ → toplayıcı → siz.** Piyasaya karşı toplayıcı sorumludur, DSG'ye giremez. Lisanssız GES kendisi satış yapamaz. Grupta da toplayıcıda da payınızı sözleşmeniz belirler.

**Lisanslı YEKDEM santralinde** yük atma talimatı gelir veya sistem enerji fazlasındayken PTF ya da SMF eşiğin altına inerse düzeltilmiş planı aşan üretime dikkat edin. PTF, varsa yerli aksam desteği dâhil YEK fiyatının altındaysa bu üretimin desteği kesilebilir. Toplayıcıdaki lisanslı santraller de kapsamdadır.

{% source doc="consolidatedDuy" article="madde 20/4–5 ve 111/3–5" /%}
{% source doc="amendment2024" article="madde 24 (Yönetmelik 111/3-5)" /%}
{% source rule="imbalance.groupLimit" /%}
{% source doc="yekdemRegulation" article="madde 23/6–7" /%}
{% source doc="aggregationRegulation" article="madde 5/8" /%}
{% source doc="unlicensedRegulation" article="madde 24/5" /%}

## 2026 ve 2027 kuralları {% #ne-degisiyor %}

| Kural               | Kasım–Aralık 2026                             | 2027                                   |
| ------------------- | --------------------------------------------- | -------------------------------------- |
| Genel DSG sınırı    | {rule:imbalance.groupLimit@2026-12-31}        | {rule:imbalance.groupLimit@2027-01-01} |
| Gün öncesi tavanı   | {rule:market.priceCeiling@2026-12-31}         | 7.500 TL                               |
| Dengeleme tavanı    | {rule:market.priceCeiling@2026-12-31}         | 6.000 TL                               |
| Eksik üretim tabanı | {rule:imbalance.lowPriceThreshold@2026-12-31} | İki metin ayrışıyor                    |
| Ucuz saatte fazlaya | Borç                                          | İki metin ayrışıyor                    |
| Tavanda ek artış    | {rule:imbalance.ceilingStep@2026-12-31}       | İki metin ayrışıyor                    |

DSG sınırı ve fiyat tavanları kesinleşti. 1 Ocak 2027 için yayımlanan formülde {rule:imbalance.lowPriceThreshold@2026-12-31} tabanı ve tavandaki {rule:imbalance.ceilingStep@2026-12-31} artışı yok. Ucuz saatteki fazla üretim borcu da yok. Üçü de 29 Aralık 2025'te yayımlanan değişiklikte var. **Ocakta bu üç kademenin uygulanıp uygulanmayacağı kesinleşmedi.** Artışta [iki tavandan](/tr/rehber/ges-2027-degisiklikleri/#fiyat-tavani) hangisinin esas alınacağı da açık değil. Hesaplayıcı şimdilik 2026'daki kademeleri kullanıyor. Şubatta yayımlanacak ocak ayı nihai uzlaştırma bildiriminde düşük ve tavan fiyatlı saatlerin borç ve alacaklarını kontrol edin. Toplayıcıyla çalışıyorsanız dökümü ondan isteyin. [Diğer 2027 değişiklikleri](/tr/rehber/ges-2027-degisiklikleri/#dengesizlik-formulu)

{% source doc="groupLimit2026Decision" article="13869 sayılı karar" /%}
{% source doc="groupLimit2027Decision" article="15046 sayılı karar" /%}
{% source doc="priceLimits2027Decision" article="15201 sayılı karar" /%}
{% source doc="consolidatedDuy" article="madde 110/1–2 ve 132/A" /%}
{% source doc="amendment2025" article="madde 13 ve 20/b (Yönetmelik 110/1–2)" /%}
{% source doc="amendmentDecember2025" article="madde 17" /%}
{% source doc="imbalanceThresholdDecision" article="14911 sayılı karar" /%}
