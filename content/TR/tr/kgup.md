---
title: "KGÜP nedir, saat kaça kadar bildirilir?"
heading: "KGÜP nedir,"
headingAccent: "saat kaça kadar düzeltilir?"
description: "KGÜP bir gün önce {rule:plan.firstNotice}'a kadar bildirilir, teslim saatine {rule:plan.frozenBeforeDelivery} kalana kadar güncellenir. Şu anda hangi saati düzeltebileceğinizi görün."
market: TR
language: tr
published: "2026-12-27"
updated: "2026-12-30"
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
cover:
  url: "/guides/kgup-kapak-1344.jpg"
  alt: "KGÜP ve gün öncesi üretim planı: saatlik güneş enerjisi planlama hassasiyeti."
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

## Yarın için bugün: GÖP, KGÜP ve EAK saatleri {% #yarin %}

GÖP (Gün Öncesi Piyasası), yarının elektriğini bugünden alıp sattığınız piyasadır. EAK (emre amade kapasite); arıza, bakım ve havayı hesaba kattığınızda kullanabileceğiniz güçtür, MW olarak bildirilir. PYS (Piyasa Yönetim Sistemi) erişiminiz yoksa ikisini de Bölgesel Yük Tevzi Merkezine (BYTM) bildirin.

İkili anlaşmayla satıyorsanız iki taraf da saatlik miktarları bildirir; miktarlar tutmazsa bildirim geçersiz olur. Anlaşmanın teslim gününden önceki son iş günü saat {rule:market.bilateralNoticeClose} itibarıyla sistemde onaylı göründüğünü kontrol edin. Resmî tatiller bu günü öne çekebilir.

TEİAŞ sistemleri nedeniyle frekans rezervi alımı 10:30'a kadar bitmezse GÖP ertelenebilir. Bu kural {from:market.dayAheadMaxDelay} tarihinde yürürlüğe girdi. Yeni saatler PYS'de duyurulur, plan sınırı değişmez.

24 saatlik tahmin sütununu ve örnek Excel dosyasını kendi şablonunuzda test etmek için [tahmin dosyası aracını](/tr/hesapla/tahmin-dosyasi/) açabilirsiniz.

## KGÜP'ü kim bildirir? {% #kim-bildirir %}

- **Lisanslı:** Kendiniz bildirirsiniz.
- **Toplayıcıya bağlı:** Toplayıcınız bildirir. Tahmin değişince ona haber verin.
- **Lisanssız, dağıtıma bağlı:** Görevli tedarik şirketi toplu bildirir. On yıllık alım süresi bitince katıldığınız toplayıcı bildirir.
- **Lisanssız, iletime bağlı:** Görevli tedarik şirketi veya toplayıcı size sistemde yetki verir. Bildirimi kendiniz yaparsınız. Yönetmelik sonradan güncellemeyi lisans sahiplerine tanıyor. Siz de güncelleyebilir misiniz, TEİAŞ'a sorun.

## Satış ve plan sonradan nasıl düzeltilir? {% #gip %}

GİP (Gün İçi Piyasası), teslim yaklaşırken elektrik alıp satabildiğiniz piyasadır. Üretiminiz satışınızın altında kalacaksa eksik miktarı buradan alabilirsiniz. Düşüş arıza gibi dâhilî bilgi kaynaklıysa kamuya açıklanmadan işlem yapmayın. İşlem, teklifiniz eşleşirse gerçekleşir.

KGÜP beklediğiniz üretim, satış ise taahhüdünüzdür. Planı düşürmek satış açığını kapatmaz.

KUDÜP (kesinleşmiş uzlaştırma dönemi üretim/tüketim planı), güncelleme hakkınız bittiğinde geçerli olan plandır. [KÜPST hesabında](/tr/hesapla/kupst/) bu plan talimatlara göre düzeltilir ve gerçekleşen üretimle karşılaştırılır.

## TEİAŞ talimatı planı ne zaman kilitler? {% #dgp %}

DGP (Dengeleme Güç Piyasası), TEİAŞ'ın üretimle tüketimi gerçek zamanda dengelediği piyasadır. TEİAŞ teklifinize talimat verirse veya biriminizi kısıt listesine alırsa plan o anda kesinleşir. Teslime {rule:plan.frozenBeforeDelivery} kalması beklenmez.

- **↑ YAL (yük alma):** Üretimi artırma talimatıdır.
- **↓ YAT (yük atma):** Üretimi azaltma talimatıdır.

## Arıza kaçta DBP'de olmalı? {% #dbp %}

EPİAŞ Dâhilî Bilgi Platformunda (DBP) açıklama yükümlülüğü {from:dbp.reportWindow} tarihinde başladı. Arıza veya bakımla emre amade güç değişirse gecikmeden, kural olarak en geç {rule:dbp.reportWindow@2027-01-01} içinde açıklayın. Süre arızada olay anında, planlı bakımda karar kesinleşince başlar. **Arıza 10:15'teyse en geç 11:15.** Sonradan olan değişiklikleri de gecikmeden güncelleyin.

- Emre amade güç tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} veya daha fazla değişiyorsa ve bunu henüz açıklamadıysanız bildirin.
- Fiyatları önemli ölçüde etkileyebilecekse daha küçük değişimi de açıklayın.
- YEK-G kapsamındaki tesiste arıza ve plansız bakım için de güç eşiği aranmaz.

Üretimde üretim, OSB üretim ve toplayıcı lisansı; depolamada üretim, tedarik ve toplayıcı lisansı sahipleri bildirir. Piyasa katılımcısı olmayan tarafın bilgisini karşı taraf açıklar.

Santraliniz bir toplayıcının portföyündeyse bir saati beklemeyin: dâhilî bilgiyi derhâl toplayıcınıza bildirin. Açıklamayı toplayıcı yapar.

Dâhilî bilgiyi açıklamadan enerji veya çevre ürünlerinde işlem yapmayın, emir değiştirmeyin ya da iptal etmeyin.

{% source rule="dbp.reportWindow" /%}
{% source rule="dbp.plantThreshold" /%}

---

Kapılar kapanmadan santralinizin yarınki üretimini saat saat görün.
