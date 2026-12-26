---
title: "GES'ler için 1 Ocak 2027 değişiklikleri"
description: "1 Ocak 2027 itibarıyla güneş santralleri için DBP arıza bildirimi, idari para cezaları, DSG sınırı, dengesizlik formülü ve lisanssız kuralları."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-26"
checked: "2026-12-26"
sources:
  - fines2027Notice
  - transparencyRegulation
  - transparencyEffectiveDate
  - dbpMinimumDataDecision
  - amendmentDecember2026
  - groupLimit2027Decision
  - amendment2025
  - amendmentDecember2025
  - imbalanceCoefficientsDecision
  - priceLimitsDecision
  - groupLimit2026Decision
  - deviationDecision
  - scadaPenaltyDecision
  - imbalanceThresholdDecision
  - sktt2026Decision
  - sktt2027Decision
  - unlicensedAfterTenYearsDecree
  - unlicensed2026SaleDecision
  - nettingAmendmentDecember2026
  - meterInspectionAmendment
  - unlicensedAmendmentOctober2026
  - consolidatedDuy
  - unlicensedRegulation
  - yekdemRegulation
cover:
  url: "/content-media/2027-degisiklikleri-kapak.png"
  alt: "1 Ocak 2027 — Güneş santralleri için yeni piyasa kuralları. Güneş panellerinin üzerinde yükselen güneş ve yeni kural eşiği."
topic:
  id: "mevzuat"
  title: "Piyasa kuralları ve takvim"
questions:
  - question: "1 Ocak 2027 itibarıyla güneş santralleri için hangi kurallar değişti?"
    type: "2027 özeti"
  - question: "Arıza bildiriminde yeni DBP süresi ve ceza sınırı nedir?"
    type: "DBP ve cezalar"
    anchor: "ariza-bildirimi"
  - question: "Lisanssız santrallerde 2027 takvimi ve SCADA cezası ne zaman?"
    type: "Lisanssız GES"
    anchor: "lisanssiz-santraller"
next:
  question: "Enerji dengesizliği saatlik olarak nasıl hesaplanır?"
  href: "/tr/rehber/enerji-dengesizligi/"
---

Lisanslı güneş enerjisi santralinizde (GES) {rule:dbp.plantThreshold@2027-01-01} ve üzeri güç kaybını kural olarak {rule:dbp.reportWindow@2027-01-01} içinde açıklamanız gerekir. {from:dbp.reportWindow@2027-01-01} itibarıyla bu açıklama yeni platformda yapılır. Yetkili kullanıcınızın tanımlı olduğundan emin olun. Dengeden sorumlu grupta sınır {rule:imbalance.groupLimit@2027-01-01} olur. Dengesizlik formülü için 26 Aralık 2026 sonrası Resmî Gazete düzeltmelerini de kontrol edin.

| Konu | 2026 (31 Aralık'a kadar) | 1 Ocak 2027 itibarıyla |
| --- | --- | --- |
| Arıza açıklaması | Piyasa Mesaj Sistemi | Yeni platform, {rule:dbp.reportWindow@2027-01-01} |
| Açıklamama cezası, en çok | {rule:dbp.fine.disclosure@2026-12-31} | {rule:dbp.fine.disclosure@2027-01-01} |
| Şirkete suistimal cezası | {rule:dbp.fine.abuseCompany@2026-12-31} | {rule:dbp.fine.abuseCompany@2027-01-01} |
| Dengesizlikte {rule:imbalance.lowPriceThreshold} taban | Var | Yazılı metinde yok |
| Tavan fiyatta {rule:imbalance.ceilingStep} ek | Var | Yazılı metinde yok |
| Grup sınırı | {rule:imbalance.groupLimit@2026-12-31} | {rule:imbalance.groupLimit@2027-01-01} |
| Lisanslı GES toleransı | {rule:kupst.tolerance.licensed} | {rule:kupst.tolerance.licensed} |
| {rule:balancing.quarterHour@2028-01-01} uzlaştırma | Yok | {from:balancing.quarterHour} tarihine ertelendi |
| 10 yılı dolan lisanssız, ayrı sayaç noktası | Fazlanın tamamı satılır | 26 Aralık 2026 itibarıyla limit belli değil |

## Arızayı {rule:dbp.reportWindow@2027-01-01} içinde açıklayın {% #ariza-bildirimi %}

Yeni adres, Enerji Piyasaları İşletme A.Ş.'nin (EPİAŞ) Dâhilî Bilgi Platformu (DBP). Arıza veya bakımda tesiste {rule:dbp.plantThreshold@2027-01-01} güç değişirse süre en geç {rule:dbp.reportWindow@2027-01-01}. Toplayıcı portföyünde bu eşik {rule:dbp.portfolioThreshold@2027-01-01}. Ölçü kurulu gücünüz değil, değişen güçtür. Daha küçük olaylar ve YEK-G santrallerindeki arızalar, "dâhilî bilgi" sayılıyorsa açıklanır. Bu, duyulursa fiyatı önemli ölçüde etkileyebilecek, henüz açıklanmamış bilgidir.

Tesisiniz bir toplayıcıdaysa açıklamayı o yapar, siz de arızayı ona hemen bildirirsiniz. Lisanssız santral sahibiyseniz platforma kendiniz girmezsiniz. Açıklanacak bir bilgi varsa bunu muhatabınız olan piyasa katılımcısı, örneğin toplayıcınız, açıklar.

Örnek: 50 MW'lık lisanslı santralinizde saat 10:15'te 35 MW devreden çıktı. En geç 11:15'te açıklamanız gerekir. Geciktirme ancak sıkı şartlarla mümkündür. Bilgiyi gizli tutar, ona göre işlem yapmaz, kamuyu yanıltmaz ve gerekçenizi hemen EPİAŞ'a bildirirsiniz. Böyle bir gerekçe yoksa EPİAŞ ihlali EPDK'ya raporlar. Ceza {rule:dbp.fine.disclosure@2027-01-01} tutarına kadar çıkar.

Daha ağır olanı, açıklanmamış arıza bilgisini kullanıp gün içi piyasasında açığınızı kapatmaktır. Bu, dâhilî bilgi suistimalidir ve şirket için üst sınır {rule:dbp.fine.abuseCompany@2027-01-01} olur. İşlemi yapan kişiler de {rule:dbp.fine.disclosure@2027-01-01} tutarına kadar ceza alabilir. İhlalden kazanç sağlanmış veya zarar doğmuşsa ceza bunun iki katından az olamaz.

{% source rule="dbp.reportWindow" /%}
{% source rule="dbp.plantThreshold" /%}
{% source rule="dbp.fine.disclosure" /%}
{% source rule="dbp.fine.abuseCompany" /%}
{% source doc="transparencyRegulation" article="madde 7, 8 ve 13" /%}

## Dengesizlik formülü 26 Aralık 2026 itibarıyla açık {% #dengesizlik-formulu %}

Dengeleme ve Uzlaştırma Yönetmeliğinde (DUY) 2025 Ocak ayında yayımlanan bir değişiklik, {from:imbalance.groupLimit@2027-01-01} için yeni formül getirdi. Aynı değişiklikteki {rule:balancing.quarterHour@2028-01-01} dengeleme {from:balancing.quarterHour} tarihine ertelendi, formülün tarihi ise yerinde kaldı. Yeni metinde {rule:imbalance.lowPriceThreshold} tabanı, ucuz saatte fazla üretene yazılan borç ve tavan fiyattaki {rule:imbalance.ceilingStep} ek yok.

Para farkı belirli saatlerde çıkar. Eksik ürettiğiniz saatte PTF ile SMF'nin büyüğü {rule:imbalance.lowPriceThreshold} altında ya da {rule:market.priceCeiling} tavanda olmalıdır. Fazla ürettiğiniz saatte ise küçüğünün {rule:imbalance.lowPriceThreshold} altında olması yeter. Ayrıntılı hesap ve saatlik hesaplayıcı [enerji dengesizliği rehberinde](/tr/rehber/enerji-dengesizligi/#nasil-hesaplanir) yer alır.

İlk örnekte bir öğle saati düşünün: sistemde fazla var, PTF {rule:market.priceFloor} ve SMF {rule:market.priceFloor}. 15 MWh sattınız, 17 MWh ürettiniz. 2026 kuralına göre 2 MWh fazla için para almaz, üstüne **212 TL** ödersiniz. Yeni metin uygulanırsa borç çıkmaz.

İkincisinde sistem açık, iki fiyat da {rule:market.priceCeiling} ve siz 2 MWh eksiksiniz. 2026 kuralında açığı PTF'den almaya göre **1.017 TL** fazla ödersiniz. Yeni metinde bu fark 540 TL'ye iner.

2025'te DUY değişikliği 29 Aralık'ta çıkmıştı. 26 Aralık 2026 itibarıyla yıl bitmeden yeni bir düzeltme yayımlanması olasılığı sürüyordu. Netleşene kadar bütçenizi 2026 kuralına göre yapın; uygulanan hesabı Ocak 2027 nihai uzlaştırma bildiriminde görürsünüz.

Yenilenebilir Enerji Kaynakları Destekleme Mekanizması (YEKDEM) yönetmeliğinin 23/6 maddesi de bu {rule:imbalance.lowPriceThreshold} değerine dayanıyor. O madde yerinde dururken dayandığı değer yeni formülde bulunmuyor. Dengesizlik katsayıları ({rule:imbalance.k.deficit} ve {rule:imbalance.k.surplus}) ile {rule:market.priceFloor} ve {rule:market.priceCeiling} fiyat sınırları değişmiyor.

{% source doc="amendment2025" article="madde 13 ve 20/b (Yönetmelik 110/1-2)" /%}
{% source doc="amendmentDecember2025" article="madde 17" /%}
{% source rule="imbalance.lowPriceThreshold" /%}
{% source rule="imbalance.k.deficit" /%}
{% source rule="market.priceCeiling" /%}
{% source doc="yekdemRegulation" article="madde 23/6" /%}

## Grup sınırı {rule:imbalance.groupLimit@2027-01-01} düzeyine iniyor {% #grup-siniri %}

Dengeden sorumlu gruptaysanız (DSG) 2026'da saatlik piyasa hacminizin {rule:imbalance.groupLimit@2026-12-31} kadarı grup içinde değerlendiriliyordu. Bu hacim, o saatteki üretim, alış ve satışlarınızdan hesaplanır. {from:imbalance.groupLimit@2027-01-01} itibarıyla yeni sınır {rule:imbalance.groupLimit@2027-01-01}. Aşan kısmın tutarı bireysel dengesizliğiniz olarak hesaplanır ve grubun sorumlusuna ayrıca yazılır; kuralın ayrıntısı [DSG bölümünde](/tr/rehber/enerji-dengesizligi/#dsg-kim-tasir) anlatılır.

Örnek: hacminiz 50 MWh, eksiğiniz 4 MWh. PTF 2.700 TL/MWh, SMF 3.800 TL/MWh ve sistem açık. {rule:imbalance.groupLimit@2026-12-31} sınırında 1,50 MWh dışarıda kalır ve PTF'ye göre ek maliyeti 1.992 TL olur. {rule:imbalance.groupLimit@2027-01-01} sınırında aşan miktar 1,55 MWh, ek maliyet **2.058,40 TL**. Fark saatte 66,40 TL, ama sık saparsanız birikir.

{% source rule="imbalance.groupLimit" /%}
{% source doc="consolidatedDuy" article="madde 111/3-5" /%}

## Lisanssız santraller {% #lisanssiz-santraller %}

Güneş için üretim planından sapma (KÜPST) toleransı iletime bağlıysanız {rule:kupst.tolerance.unlicensedTransmission}, dağıtıma bağlıysanız {rule:kupst.tolerance.unlicensedDistribution} olarak kalıyor. İletime bağlı bazı tesisler bu kuralın dışındadır; tam tablo [KÜPST oranları](/tr/rehber/kupst-nedir/#oranlar) bölümünde yer alır. Mahsuplaşmadaki son değişiklik 23 Aralık 2026'da yürürlüğe girdi, 1 Ocak 2027 için yenisi yok.

Konutlarda Son Kaynak Tedarik Tarifesi yıllık sınırı {rule:sktt.residentialLimit@2026-12-31} yerine {rule:sktt.residentialLimit@2027-01-01} olur. Çatısında GES olan evler de bu sınıra tabidir. Sınırı aşan abone o tarifeye geçer. Ticarethane ve sanayide sınır {rule:sktt.otherLimit@2027-01-01} olarak kalıyor.

On yılı dolan santraliniz tüketim tesisinizden farklı ölçüm noktasındaysa Resmî Gazete'yi izleyin. 2026'da ihtiyaç fazlasının tamamı satılabiliyordu. 26 Aralık 2026 itibarıyla 2027 için bir limit yayımlanmadı. Limit gelirse aşan üretim YEKDEM'e bedelsiz katkı sayılır.

Dağıtıma bağlı, elektriksel kurulu gücü {rule:unlicensed.scadaThreshold} ve üzeri GES'lerde SCADA cezası {from:unlicensed.scadaPenaltyStart} tarihinde başlar. Bağlantı kurulmayan her ay için bir aylık sistem kullanım bedeli ödenir. Anlaşmayı yenileme başvurusunun süresi 18 Aralık 2026'da doldu. Başvurmadıysanız da onaylı güncel anlaşma hükümleri uygulanır.

{% source rule="kupst.tolerance.unlicensedTransmission" /%}
{% source rule="sktt.residentialLimit" /%}
{% source rule="unlicensed.scadaThreshold" /%}
{% source rule="unlicensed.scadaPenaltyStart" /%}
{% source doc="unlicensedAfterTenYearsDecree" article="madde 2/1 (b)" /%}
{% source doc="unlicensed2026SaleDecision" article="karar metni" /%}
{% source doc="nettingAmendmentDecember2026" article="madde 1–3" /%}

## Diğer tarihler {% #diger-tarihler %}

24 Aralık 2026'da kullanımda olan sayacınız 2016 çıkışlıysa süre 31 Aralık 2027'de biter. Son muayenesi 2016'da yapılan sayaçları da o güne kadar muayene ettirin ya da değiştirin.

Gün öncesi piyasasında işlem yapıyorsanız Piyasa Yönetim Sistemi (PYS) duyurularını izleyin. TEİAŞ kaynaklı sorunla frekans rezervi alımı 10:30'da bitmezse piyasa en çok {rule:market.dayAheadMaxDelay@2027-01-01} ertelenir.

2027 iletim, dağıtım ve perakende tarifeleri 26 Aralık 2026 itibarıyla açıklanmadı. Piyasa işletim ücreti ile lisans bedelleri de henüz yayımlanmadı.

{% source doc="meterInspectionAmendment" article="madde 1 (geçici madde 3)" /%}
{% source rule="market.dayAheadMaxDelay" /%}
{% source rule="balancing.quarterHour" /%}

## Yapılacaklar {% #yapilacaklar %}

- Lisanslı santral: EPİAŞ'ın kullanıcı yönetim sisteminde (EKYS) DBP kullanıcınızı tanımlayın. Girişi [deneme ortamında](https://dahilibilgi-prp.epias.com.tr/homepage) sınayın.
- Toplayıcıdaki santral: arızayı kimin, kime, kaç dakikada haber vereceğini yazılı belirleyin.
- DSG üyesi: aşan kısmın size nasıl yansıtıldığını sözleşmenizden kontrol edin.
- {rule:unlicensed.scadaThreshold} ve üzeri lisanssız GES: SCADA bağlantısını {before:unlicensed.scadaPenaltyStart} tarihine kadar tamamlayın.
- Herkes: Resmî Gazete'de dengesizlik formülü düzeltmesini, 2027 tarifelerini ve lisanssız satış limitini izleyin.

---

Bu metin 26 Aralık 2026 tarihli Resmî Gazete ve EPDK kararlarıyla karşılaştırılmıştır. Resmî yükümlülük ve uyuşmazlıklarda güncel mevzuat metinlerini esas alın.

[Pyracast, güneş santralleri için saatlik üretim tahmini hazırlar ve her sabah gün öncesi tekliflerinden önce e-postayla gönderir.](/tr/)
