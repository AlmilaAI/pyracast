---
title: "KÜPST nedir, nasıl hesaplanır?"
description: "Güneş santralinde plandan sapmanın bedeli: KÜPST formülü, taban fiyat, santral türüne göre tolerans ve katsayı, rakamlı örnek ve dayandığı maddeler."
market: TR
language: tr
published: "2026-12-25"
updated: "2026-12-25"
checked: "2026-12-25"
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
    href: "/tr/hesapla/kupst/"
  - question: "Planımı ne zamana kadar düzeltebilirim?"
    type: "Gün içi piyasası"
    anchor: "hangi-plan"
next:
  question: "Bir günün toplam KÜPST tutarını hesaplayın"
  href: "/tr/hesapla/kupst/"
examples:
  hour:
    kind: kupst
    plant: licensed
    plan: 10
    actual: 8
    ptf: 600
    smf: 400
---

Diyelim ki lisanslı bir güneş santralinde (GES) bir saat için {example:hour.plan} planladınız ama {example:hour.produced} ürettiniz. Nihai Piyasa Takas Fiyatı (PTF) {example:hour.dayAheadPrice}, Sistem Marjinal Fiyatı (SMF) {example:hour.systemMarginalPrice} olsun. O ay {rule:kupst.manyFaults} arıza kaydına ulaşmadıysanız KÜPST {example:hour.amount} olur.

{% chart name="kupst.hour" /%}

## Kendi saatinizi hesaplayın {% #hesapla role="exercise" %}

{% calc kind="kupst" title="Kendi saatinizi hesaplayın" plant="licensed" plan=10 actual=8 ptf=600 smf=400 /%}

## KÜPST nasıl hesaplanır? {% #nasil-hesaplanir %}

KÜPST, kesinleşmiş gün öncesi üretim/tüketim programından sapma tutarıdır. Gerçekleşen üretimle beklenen üretim arasındaki fark toleransı aşarsa, aşan kısım için kesilir. [Enerji dengesizliğinden](/tr/rehber/enerji-dengesizligi/) ayrıdır, aynı saatte ikisi birden çıkabilir. Dengeden sorumlu grup (DSG) içinde mahsuplaşmaz.

Her saat ayrı hesaplanır. Bir saatin fazlası başka saatin eksiğini kapatmaz, planı aşmak da sapma sayılır.

Lisanslı ve depolamalı santrallerde net üretim (veriş eksi çekiş), beklenen üretimle karşılaştırılır. Tolerans gerçekleşen üretimden değil, beklenen üretimden hesaplanır. Fark tolerans içinde kalırsa KÜPST çıkmaz.

{% chart name="kupst.floor" /%}

{rule:kupst.priceFloor} taban fiyatı atlamayın, yoksa {example:hour.amountWithoutFloor} bulursunuz ama {example:hour.amount} ödersiniz.

EPİAŞ'ın {obs:noonFloor.period} verilerinde, {obs:noonFloor.hour} arasında {obs:noonFloor.days} günden {obs:noonFloor.below} tanesinde hem nihai PTF hem SMF tabanın altında kaldı. İki fiyat da tabanı aşmazsa, sıfıra inse bile, KÜPST taban fiyattan hesaplanır.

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

{% calc kind="kupst" title="Depolamalı GES ile karşılaştırın" plant="storage" plan=10 actual=8 ptf=600 smf=400 folded=true /%}

Tablodaki {rule:kupst.manyFaults} arıza, o ay o birim için Piyasa Yönetim Sistemine (PYS) girilen bildirimlerdir.

Depolamalı GES oranları ({rule:kupst.tolerance.storage} tolerans, {rule:kupst.coefficient.storage} katsayı) depolama taahhüdüyle kurulan santraller içindir. Depolama şartıyla kapasite artışı yapıldıysa bu tolerans sadece yeni ünitelerde geçerlidir. Bütünleşik depolamada lisanslı GES toleransı ({rule:kupst.tolerance.licensed}) değişmez.

Lisanssız santrallerde çekiş düşülmez, sadece üretime bakılır. Dağıtımdan bağlı lisanssızlarda KÜPST tek tesis için hesaplanmaz. Görevli tedarik şirketi ya da toplayıcı, portföyündeki bu tesislerin toplam plan ve üretimi üzerinden öder. İletimden bağlı lisanssız bir GES, ürettiği elektriğin tamamını şebekeye vermeden aynı ölçüm noktasında kullanıyorsa KÜPST çıkmaz.

Toplayıcı, dengeleme birimi olmayan lisanslı santralleri tek dengeleme birimi altında topladıysa KÜPST bu topluluk için hesaplanır. Tolerans, işletmedeki elektriksel kurulu güce göre ağırlıklı ortalamayla bulunur. Katsayı {rule:kupst.coefficient.aggregatorGroup} uygulanır; arıza sayısı katsayıyı artırmaz.

{% source doc="deviationDecision" article="madde 1/3 ve 2-5, LÜY 5/1 (ç), (d), (e)" /%}

## Planı ne zamana kadar düzeltebilirsiniz? {% #hangi-plan %}

Hesapta o saat için geçerli son Kesinleşmiş gün öncesi üretim/tüketim programı (KGÜP) esas alınır. Tahmininiz değişirse, KGÜP kilitlenmediyse, Gün İçi Piyasası (GİP) kapandıktan sonraki {rule:plan.updateAfterIntradayGate} içinde güncelleyebilirsiniz. Talimat veya kısıt yoksa saat {example:hour.deliveryHour} için GİP kapanışı {example:hour.intradayClose}, son KGÜP güncellemesi {example:hour.lastPlanUpdate} olur.

{% chart name="plan.window" /%}

Saate yarım saat kalana kadar Dengeleme Güç Piyasası (DGP) teklifinize talimat geldiyse KGÜP kilitlenir. Santral kısıt listesine alındıysa da kayıtlı KGÜP geçerli olur. Beklenen üretim, güncel KGÜP'e yük alma talimatı (YAL) eklenip yük atma talimatı (YAT) çıkarılarak bulunur. Sekonder frekans kontrolü (SRDM) ya da sınırlı frekans hassasiyet moduna (SFHM) katılan santrallerde bu farklar da eklenir.

{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="plan.updateAfterIntradayGate" /%}
{% source doc="amendmentOctober2026" article="Yönetmelik 71/3" /%}

## {from:kupst.coefficient.consumption} düzenlemesi GES'leri etkiliyor mu? {% #ne-degisiyor %}

{% note text="Güneş santrallerinde taban fiyat, tolerans ve katsayılar değişmiyor." /%}

Yeni uygulama sadece tüketim birimlerini ilgilendiriyor. Düzenlemeye tabi tüketim gruplarında (Yönetmelik madde 17/2 (a), (b), (c) ve (ç)) tolerans {rule:kupst.tolerance.consumptionOfCategories@2027-01-01}, diğerlerinde {rule:kupst.tolerance.otherConsumption@2027-01-01}, katsayı {rule:kupst.coefficient.consumption@2027-01-01} olacak.

Dengeleme Güç Piyasasında uzlaştırma süresi {from:balancing.quarterHour} gününe kadar saatlik kalacak, {rule:balancing.quarterHour@2028-01-01} dönemi bundan önce başlamayacak. Diğer 2027 değişiklikleri için [1 Ocak 2027 rehberine](/tr/rehber/ges-2027-degisiklikleri/) bakın.

{% source doc="deviationDecision" article="geçici madde 1" /%}
{% source rule="balancing.quarterHour" /%}

---

EPİAŞ nihai uzlaştırma bildirimini izleyen ayın on beşinde, hafta sonu veya resmî tatilse sonraki iş günü duyurur. Dayanak, Dengeleme ve Uzlaştırma Yönetmeliği ile 14907 sayılı EPDK Kurul Kararıdır.

[Pyracast, güneş santralleri için saatlik üretim tahmini hazırlar ve her sabah e-postayla gönderir.](/tr/)
