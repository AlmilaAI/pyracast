---
title: "KGÜP nedir, saat kaça kadar bildirilir?"
heading: "KGÜP nedir,"
headingAccent: "saat kaça kadar düzeltilir?"
description: "KGÜP bir gün önce {rule:plan.firstNotice}'a kadar bildirilir, teslim saatine {rule:plan.frozenBeforeDelivery} kalana kadar güncellenir. Şu anda hangi saati düzeltebileceğinizi görün."
market: TR
language: tr
published: "2026-12-27"
updated: "2026-12-27"
checked: "2026-12-27"
sources:
  - consolidatedDuy
  - amendment2025
  - amendmentOctober2026
  - epiasDayAheadProcess
  - epiasIntradayProcess
  - epiasIntradayGate
  - aggregationRegulation
  - unlicensedRegulation
  - transparencyRegulation
  - transparencyEffectiveDate
  - dbpMinimumDataDecision
  - deviationDecision
  - imbalanceCoefficientsDecision
topic:
  id: "kgup"
  title: "KGÜP ve piyasa saatleri"
questions:
  - question: "Şu anda hangi saatin satışını ve planını düzeltebilirim?"
    type: "KGÜP saati"
  - question: "Santralimin KGÜP ve EAK bildirimini kim yapar?"
    type: "Bildirim"
    anchor: "kim-bildirir"
  - question: "Arızayı DBP'de ne zaman açıklamak gerekir?"
    type: "Arıza"
    anchor: "dbp"
---

KGÜP (kesinleşmiş gün öncesi üretim/tüketim programı), santralinizin yarın her saat ne kadar üreteceğini TEİAŞ'a bildirdiğiniz plandır. Bir gün önce **{rule:plan.firstNotice}**'a kadar verilir. Talimat veya kısıt yoksa teslim saatine **{rule:plan.frozenBeforeDelivery}** kalana kadar güncellenir. Satışınızı ise gün içi piyasasında **{rule:plan.intradayGateBeforeDelivery}** kalana kadar düzeltirsiniz.

## Hangi saat hâlâ açık? {% #hesapla role="exercise" %}

{% kgup-instrument /%}

## KGÜP'ü kim bildirir? {% #kim-bildirir %}

| Santral | KGÜP ve EAK bildirimi |
| --- | --- |
| Lisanslı | Kendiniz bildirirsiniz. |
| Toplayıcıya bağlı | Toplayıcınız bildirir. Tahmin değişince ona haber verin. |
| Lisanssız, dağıtıma bağlı | Görevli tedarik şirketi toplu bildirir. On yıllık alım süreniz bittikten sonra toplayıcıya katılırsanız bildirimi o yapar. |
| Lisanssız, iletime bağlı | Görevli tedarik şirketi veya toplayıcı size sistemde yetki verir. Bildirimi kendiniz yaparsınız. |

## GÖP'te teklif ne zaman kapanır? {% #gop %}

GÖP (Gün Öncesi Piyasası), yarının elektriğini bugünden alıp sattığınız piyasadır. Teklifleri {rule:market.dayAheadOfferClose}'a kadar verirsiniz. EPİAŞ kesin fiyatları ve eşleşmeleri {rule:market.dayAheadFinalPrices}'te açıklar.

## GÖP ertelenirse plan da ertelenir mi? {% #erteleme %}

Erteleme kuralı {from:market.dayAheadMaxDelay} tarihinden itibaren geçerlidir. TEİAŞ sistemleri nedeniyle frekans kontrol rezervi alımı 10:30'a kadar bitmezse GÖP en çok {rule:market.dayAheadMaxDelay@2027-01-01} ertelenebilir. Yeni saatleri Piyasa Yönetim Sistemi (PYS) duyurusundan izleyin.

Tam ertelemede fiyatlar 15:45'te kesinleşir. Yönetmeliğin 50/2 maddesi KGÜP ve EAK için {rule:plan.firstNotice} sınırını ötelemez. Bildirim için fiyatları beklemeyin.

## KGÜP ile satış neden farklı olabilir? {% #kgup %}

KGÜP, her teslim saati için beklediğiniz üretimdir. Sattığınız miktar ise ticari taahhüdünüzdür. Bulutlar yaklaşıyorsa planı düşürmek satış açığını kapatmaz. [Dengesizlik tutarını hesaplayın](/tr/rehber/enerji-dengesizligi/).

## EAK hangi gücü gösterir? {% #eak %}

EAK (emre amade kapasite), arıza, bakım ve hava koşullarını hesaba kattığınızda kullanabileceğiniz güçtür. MW olarak bildirirsiniz. PYS'ye erişiminiz yoksa KGÜP ve EAK'yı bir gün önce {rule:plan.firstNoticeWithoutAccess}'a kadar Bölgesel Yük Tevzi Merkezine (BYTM) bildirin.

## DGP'de plan ne zaman kilitlenir? {% #dgp %}

DGP (Dengeleme Güç Piyasası), TEİAŞ'ın üretimle tüketimi gerçek zamanda dengelediği piyasadır. TEİAŞ, DGP teklifinize talimat verirse veya biriminizi kısıt listesine alırsa plan, teslime {rule:plan.frozenBeforeDelivery} kalmasını beklemeden kesinleşir.

## YAL ne demek? {% #yal %}

YAL (yük alma), üreticiye üretimini artırması için verilen talimattır.

## YAT ne demek? {% #yat %}

YAT (yük atma), üreticiye üretimini azaltması için verilen talimattır.

## GİP'te satışı nasıl düzeltirsiniz? {% #gip %}

GİP (Gün İçi Piyasası), teslim yaklaşırken elektrik alıp satabildiğiniz piyasadır. Ertesi gün için {rule:market.intradayOpen}'de açılır. Üretiminiz satışınızın altında kalacaksa eksik miktar için alış teklifi verebilirsiniz. İşlemin gerçekleşmesi için teklifin eşleşmesi gerekir.

## KUDÜP hangi plandır? {% #kudup %}

KUDÜP (kesinleşmiş uzlaştırma dönemi üretim/tüketim planı), güncelleme hakkınız bittiğinde geçerli olan plandır. [KÜPST hesabında](/tr/hesapla/kupst/) talimatlara göre düzeltilen plan ile gerçekleşen üretim karşılaştırılır.

## Arıza kaçta DBP'de olmalı? {% #dbp %}

EPİAŞ Dâhilî Bilgi Platformunda (DBP) açıklama yükümlülüğü {from:dbp.reportWindow} tarihinde başlar. Arıza veya bakım nedeniyle güç değişimini en geç {rule:dbp.reportWindow@2027-01-01} içinde açıklayın. Süre olay anında başlar. Değişiklikleri gecikmeden güncelleyin.

- Henüz kamuya açıklanmamış değişim tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} veya üzerindeyse açıklama gerekir.
- Daha küçük olayları da dâhilî bilgiyse açıklayın. Bu, henüz kamuya açıklanmamış ve fiyatları önemli ölçüde etkileyebilecek bilgidir.
- YEK-G kapsamındaki tesis arıza veya plansız bakım nedeniyle kullanılamıyorsa dâhilî bilgi için güç eşiği aranmaz.

Üretim tesisleri için üretim, OSB üretim ve toplayıcı lisansı sahipleri bildirim yapar. Depolamada üretim, tedarik ve toplayıcı lisansı sahipleri bildirir. Piyasa katılımcısı olmayan taraf için açıklamayı karşı taraf olan katılımcı yapar.

Santraliniz bir toplayıcının portföyündeyse bir saati beklemeyin: dâhilî bilgiyi derhâl toplayıcınıza bildirin. Açıklamayı toplayıcı yapar.

Dâhilî bilgiyi açıklamadan enerji veya çevre ürünlerinde işlem yapmayın, emir değiştirmeyin ya da iptal etmeyin.

---

**Kapılar kapanmadan tahmininiz hazır olsun**

Santralinizin yarınki üretimini saat saat görürsünüz. Bugünün tahmini, hava verisi geldikçe güncellenir.
