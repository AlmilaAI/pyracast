---
title: "GES'ler için 1 Ocak 2027'de ne değişti?"
description: "1 Ocak 2027'de GES'ler için değişenler: gün öncesinde 7.500, dengelemede 6.000 TL fiyat tavanı, DBP arıza bildirimi, cezalar, DSG sınırı, lisanssız takvimi."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-31"
checked: "2026-12-31"
sources:
  - fines2027Notice
  - transparencyRegulation
  - transparencyEffectiveDate
  - dbpMinimumDataDecision
  - marketAbuseGuide
  - amendmentOctober2026
  - amendmentDecember2026
  - groupLimit2027Decision
  - amendment2024
  - amendment2025
  - amendmentDecember2025
  - imbalanceCoefficientsDecision
  - priceLimitsDecision
  - priceLimits2027Decision
  - groupLimit2026Decision
  - deviationDecision
  - scadaPenaltyDecision
  - imbalanceThresholdDecision
  - sktt2026Decision
  - sktt2027Decision
  - unlicensedAfterTenYearsDecree
  - unlicensed2026SaleDecision
  - unlicensed2027SaleDecision
  - unlicensedFees2027Decision
  - transmissionTariff2026Decision
  - transmissionTariff2027Decision
  - transmissionSurcharge2027Decision
  - nettingDecision
  - nettingAmendmentDecember2026
  - meterInspectionAmendment
  - unlicensedAmendmentOctober2026
  - consolidatedDuy
  - regionalDistribution2027
  - boardDecember2026
  - finalYek2027
  - unlicensedRegulation
  - distributionSystemRegulation
  - yekdemRegulation
  - consumerRegulation
  - licenceRegulation
cover:
  url: "/content-media/2027-degisiklikleri-kapak.png"
  alt: "1 Ocak 2027, güneş santralleri için yeni piyasa kuralları. Güneş panellerinin üzerinde yükselen güneş ve yeni kural eşiği."
topic:
  id: "mevzuat"
  title: "Piyasa kuralları ve takvim"
questions:
  - question: "1 Ocak 2027'de güneş santralleri için hangi kurallar değişti?"
    type: "2027 özeti"
  - question: "Arıza bildiriminde yeni DBP süresi ve ceza sınırı nedir?"
    type: "DBP ve cezalar"
    anchor: "ariza-bildirimi"
  - question: "TEİAŞ iletim bedeli 2027'de MWh başına kaç TL?"
    type: "İletim bedeli"
    anchor: "iletim-bedeli"
  - question: "2027'de gün öncesi ve dengeleme fiyat tavanı kaç TL?"
    type: "Fiyat tavanı"
    anchor: "fiyat-tavani"
  - question: "Lisanssız santrallerde 2027 takvimi ve SCADA cezası ne zaman?"
    type: "Lisanssız GES"
    anchor: "lisanssiz-santraller"
next:
  question: "Enerji dengesizliği saatlik olarak nasıl hesaplanır?"
  href: "/tr/rehber/enerji-dengesizligi/"
---

1 Ocak 2027'de yeni bir yükümlülük başladı: arıza ve bakımı EPİAŞ'ın Dâhilî Bilgi Platformunda (DBP) [en geç {rule:dbp.reportWindow@2027-01-01} içinde](#ariza-bildirimi) açıklarsınız. Eşik tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} güç değişimidir.

TEİAŞ şebekesine bağlı lisanslı santralin [iletim bedeli](#iletim-bedeli) {rule:licensed.transmissionExport@2026-12-31} yerine {rule:licensed.transmissionExport@2027-01-01} oldu. Fiyat tavanı gün öncesinde 7.500, dengelemede 6.000 TL oldu; [önceden girilen teklifler silindi](#fiyat-tavani). Dengeden sorumlu grupta sınır {rule:imbalance.groupLimit@2026-12-31} yerine {rule:imbalance.groupLimit@2027-01-01} oldu. Dengesizlikte uç fiyatlı saatlerin 2027 tutarı [henüz kesinleşmedi](#dengesizlik-formulu).

| Konu | 31 Aralık 2026'ya kadar | 1 Ocak 2027'den itibaren |
| --- | --- | --- |
| Arıza açıklaması | Piyasa Mesaj Sistemi | DBP, {rule:dbp.reportWindow@2027-01-01} |
| Açıklamama cezası | DBP yükümlülüğü henüz yürürlükte değildi | {rule:dbp.fine.disclosure@2027-01-01} tutarına kadar |
| Şirkete suistimal cezası | Yeni yönetmelik hükümleri henüz yürürlükte değildi | {rule:dbp.fine.abuseCompany@2027-01-01} tutarına kadar |
| İletime bağlı lisanslı santralin iletim bedeli | {rule:licensed.transmissionExport@2026-12-31} | {rule:licensed.transmissionExport@2027-01-01} |
| Fiyat tavanı | Gün öncesi ve dengeleme güç piyasasında {rule:market.priceCeiling@2026-12-31} | Gün öncesinde 7.500 TL, dengeleme güç piyasasında 6.000 TL |
| Dengesizlikte {rule:imbalance.lowPriceThreshold@2026-12-31} taban | Var | Kesinleşmedi |
| Tavan fiyatta {rule:imbalance.ceilingStep@2026-12-31} ek | Var | Kesinleşmedi |
| Grup sınırı | {rule:imbalance.groupLimit@2026-12-31} | {rule:imbalance.groupLimit@2027-01-01} |
| Depolamasız lisanslı GES toleransı | {rule:kupst.tolerance.licensed} | {rule:kupst.tolerance.licensed} |
| Dengeleme güç piyasasında {rule:balancing.quarterHour@2028-01-01}lık uzlaştırma | Yok | {from:balancing.quarterHour} tarihine ertelendi |
| 10 yılı dolan lisanssız, ayrı sayaç noktası | Fazlanın tamamı satılıyordu | 2027 boyunca yine tamamı satılır |

İhlalle kazanç veya zarar doğmuşsa ceza [bu tutarları aşabilir](#ariza-bildirimi).

## Arızayı {rule:dbp.reportWindow@2027-01-01} içinde açıklayın {% #ariza-bildirimi %}

Yeni adres [DBP](https://dahilibilgi.epias.com.tr/homepage). Arıza veya bakımla emre amade güç tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} ve üzeri değişirse gecikmeden açıklayın. Süre kural olarak en geç {rule:dbp.reportWindow@2027-01-01}; arızada olay anında, planlı bakımda karar kesinleşince başlar. Yalnız nihaî yıllık devre dışı olma planı “mümkün olan en kısa sürede” açıklanır. Ölçü kurulu gücünüz değil, değişen emre amade güçtür. YEK-G santrallerinde arıza ve plansız bakım için ayrıca güç eşiği aranmaz. Daha küçük olaylar dâhilî bilgi sayılıyorsa açıklamak zorunludur.

Tesisiniz bir toplayıcıdaysa arızayı ona hemen bildirin. Portföyü adına açıklamayı toplayıcı yapar. EPİAŞ katılımcısı olmayan tüzel kişilerin ilgili bilgilerini de muhatap piyasa katılımcısı açıklar.

Örnek: 50 MW'lık lisanslı santralinizde saat 10:15'te 35 MW devreden çıktı. En geç 11:15'te açıklamanız gerekir. Meşru menfaatiniz gerektiriyorsa ve tüm şartları sağlıyorsanız açıklamayı geciktirebilirsiniz. Bilgiyi gizli tutar, ona göre işlem yapmaz, kamuyu yanıltmaz ve bilgiyi gerekçesiyle hemen EPİAŞ'a bildirirsiniz. EPİAŞ bunları EPDK'ya iletir. Geciktirme sebebi kalkınca dâhilî bilgiyi, geciktirme kararını ve gerekçesini kamuya açıklayın. Olay gerçekleşmezse açıklama yapmayabilirsiniz. Geçerli gerekçe yoksa EPİAŞ ihlali EPDK'ya raporlar ve ceza {rule:dbp.fine.disclosure@2027-01-01} tutarına kadar uygulanır.

Daha ağır olanı, açıklanmamış arıza bilgisini kullanıp gün içi piyasasında açığınızı kapatmaktır. Bu, dâhilî bilgi suistimalidir; şirkete {rule:dbp.fine.abuseCompany@2027-01-01} tutarına kadar ceza uygulanır. İşlem kararına katılan gerçek kişiler de, işlemi bizzat girmeseler bile, {rule:dbp.fine.disclosure@2027-01-01} tutarına kadar ceza alabilir. İhlalle kazanç sağlanmış veya zarar doğmuşsa ceza, bu tutarları aşsa bile bunun iki katından az olamaz.

{% source rule="dbp.reportWindow" /%}
{% source rule="dbp.plantThreshold" /%}
{% source rule="dbp.fine.disclosure" /%}
{% source rule="dbp.fine.abuseCompany" /%}
{% source doc="transparencyRegulation" article="madde 7, 8 ve 13" /%}
{% source doc="dbpMinimumDataDecision" article="madde 3–6 ve ek liste, sıra 1–3, 8 ve 17" /%}

## İletim bedeli {rule:licensed.transmissionExport@2027-01-01} oldu {% #iletim-bedeli %}

Santraliniz Türkiye Elektrik İletim A.Ş.'nin (TEİAŞ) şebekesine bağlıysa şebekeye verdiğiniz her MWh için iletim bedeli ödersiniz. Dağıtıma bağlı santrallerin 2027 ulusal tarifesi 31 Aralık 2026 itibarıyla yayımlanmadı.

| Şebekeye verilen enerji için | 2026 | 2027 |
| --- | --- | --- |
| Sistem kullanım bedeli | {rule:transmission.exportSystemUse@2026-12-31} | {rule:transmission.exportSystemUse@2027-01-01} |
| Sistem işletim bedeli | {rule:transmission.exportSystemOperation@2026-12-31} | {rule:transmission.exportSystemOperation@2027-01-01} |
| Lisanslı santral, toplam | {rule:licensed.transmissionExport@2026-12-31} | {rule:licensed.transmissionExport@2027-01-01} |

Örnek: 50 MW'lık lisanslı santraliniz bir ayda şebekeye 6.000 MWh verdi. Yalnız MWh başına bedel 2026'da 1.022.340 TL tutuyordu, 2027'de **1.641.720 TL** tutar. Aylık fark 619.380 TL.

**Öğlen zarar artık daha yüksek fiyatta başlıyor.** Elektriği piyasa takas fiyatından (PTF) satıyorsanız sınır {rule:licensed.transmissionExport@2027-01-01}. PTF bunun altına inerse sattığınız her MWh cebinizden para çıkarır. PTF 100 TL ise kaybınız MWh başına **173,62 TL**. Bu sınırı ek ücret hariç biz hesapladık, kararda yazmaz. YEKDEM'deyseniz veya sabit fiyatla satıyorsanız sizin için geçerli değildir. Üretimi kısmadan önce satışınıza ve üretim planınıza (KGÜP) bakın. Eksik üretim dengesizlik ve plandan sapma bedeli (KÜPST) doğurabilir.

Lisanslı santral ayrıca gücüne göre yıllık sabit bedel öder. MW başına tutar bölgeye göre değişir: 2026'da 123.429,69–273.224,42 TL idi, 2027'de 198.213,48–438.766,09 TL. Üretimi kısmak bu bedeli azaltmaz. İletim ek ücreti iki yılda da bu bedellerin üstüne gelir; 2027'de oranı {rule:transmission.surcharge@2027-01-01}.

**Lisanssız santral** verdiği enerji için yalnız MWh başına sistem kullanım bedelini öder; yıllık sabit bedel ödemez. Tüketiminiz aynı ölçüm noktasındaysa bedel, 15 dakikalık mahsuplaşmadan kalan fazlaya uygulanır. Ayrı noktadaysa veya sistem kullanım anlaşmanızda veriş gücü sıfırsa üretimin tamamı için ödersiniz.

{% source rule="licensed.transmissionExport" /%}
{% source rule="transmission.surcharge" /%}
{% source doc="transmissionTariff2026Decision" article="karar tablosu ve ek 1, madde 4.1, 4.7, 4.30, 4.34 ve 4.39" /%}
{% source doc="transmissionTariff2027Decision" article="karar tablosu ve ek 1, madde 4.1, 4.7, 4.30, 4.34 ve 4.39" /%}

## Fiyat tavanı: gün öncesinde 7.500, dengelemede 6.000 TL {% #fiyat-tavani %}

Tavan 2026 sonunda iki piyasada da {rule:market.priceCeiling@2026-12-31} idi. EPDK'nın 15201 sayılı kararıyla 1 Ocak 2027'de gün öncesi piyasasında 7.500 TL'ye, dengeleme güç piyasasında 6.000 TL'ye çıktı. Taban ikisinde de sıfır.

**Silinen tekliflerinizi yenileyin.** EPİAŞ, 1 Ocak 2027 ve sonrası için önceden girilmiş gün öncesi tekliflerini sildi. Olağan kapanış, teslimden bir gün önce saat {rule:market.dayAheadOfferClose}. Excel ile yüklüyorsanız [EPİAŞ duyurusundaki](https://www.epias.com.tr/tum-duyurular/piyasa-duyurulari/elektrik/dgp/azami-fiyat-limitinin-gun-oncesi-piyasasi-icin-7-500-tl-mwh-ve-dengeleme-guc-piyasasi-icin-6-000-tl-mwh-olarak-belirlenmesine-iliskin-kurul-karari/) yeni şablonu kullanın veya dosyanızdaki azami fiyatı 7.500 TL yapın. Web servisi kullanıyorsanız azami fiyatı orada da değiştirin, yoksa kayıt hata verebilir. Teklifleri toplayıcınız giriyorsa ondan teyit alın.

**Eksik ürettiğiniz saat daha pahalıya gelebilir.** Eksiği piyasa takas fiyatı (PTF) ile sistem marjinal fiyatının (SMF) yükseğinden geri alırsınız. Üstüne sistem enerji açığındaysa {rule:imbalance.k.deficit@2027-01-01}, enerji fazlasındaysa {rule:imbalance.k.surplus@2027-01-01} eklenir. PTF'den sattığınız 2 MWh eksik kalırsa, satış geliriniz düşüldükten sonraki kaybınız:

- Sistem enerji açığında, PTF 3.000 TL, SMF 6.000 TL: **6.720 TL**. Aralık 2026'da SMF 4.500 TL tavandayken 4.017 TL.
- Sistem enerji fazlasında, PTF 7.500 TL, SMF 6.000 TL: **1.222,50 TL**. Gün öncesi tavanına {rule:imbalance.ceilingStep@2027-01-01} eklenir.

İki örnekte de 2027 tutarı [henüz kesinleşmedi](#dengesizlik-formulu). 15201 sayılı karar iki tavan koyuyor ama {rule:imbalance.ceilingStep@2027-01-01} ekin hangisine bağlı olduğunu söylemiyor; biz gün öncesi tavanını kullandık.

Bu saatlerde plandan sapma toleransı aşarsa KÜPST de PTF ile SMF'nin yükseğinden hesaplanır.

{% source doc="priceLimits2027Decision" article="madde 1–2 (geçici madde 1/5)" /%}
{% source doc="priceLimitsDecision" article="madde 1 (geçici madde 1/5)" /%}
{% source doc="consolidatedDuy" article="madde 70/4, 109 ve 110/1–2" /%}
{% source rule="market.dayAheadOfferClose" /%}
{% source rule="imbalance.k.deficit" /%}

## Dengesizlik 2027'de nasıl hesaplanır? {% #dengesizlik-formulu %}

2027'de dengesizlik bedelini 2026'nın formülüyle hesaplıyoruz; EPDK'nın [güncel yönetmelik metni](https://www.epdk.gov.tr/Detay/DownloadDocument?id=LJSDjh5r4hM%3D) de bu formülü içeriyor. Ocak 2025 tarihli bir değişiklik 1 Ocak 2027 için daha sade bir formül öngörmüştü ve açıkça kaldırılmadı. Bugünkü katsayılarla ikisi yalnız {rule:imbalance.lowPriceThreshold@2027-01-01}'in altında ve tavan fiyatta ayrışıyor; bu saatleri “kesinleşmedi” diye gösteriyoruz.

Örnek bir öğle saati: sistemde fazla var, PTF ve SMF sıfır. 15 MWh sattınız, 17 MWh ürettiniz. 2 MWh fazla için para almazsınız, üstüne **212 TL** eksi tutar yazılır (kesinleşmedi). Ayrıntılı hesap ve hesaplayıcı [enerji dengesizliği rehberinde](/tr/rehber/enerji-dengesizligi/#nasil-hesaplanir).

Yenilenebilir Enerji Kaynakları Destekleme Mekanizması (YEKDEM) yönetmeliğinin 23/6 maddesi de bu {rule:imbalance.lowPriceThreshold@2027-01-01} değerine dayanıyor. Ucuz ve enerji fazlası olan saatlerde beklenen üretimi aşan kısmın YEKDEM desteği o maddeyle kesilebiliyor. Dengesizlik katsayılarını ({rule:imbalance.k.deficit} ve {rule:imbalance.k.surplus}) değiştiren bir karar yayımlanmadı.

{% source doc="consolidatedDuy" article="madde 110/1–2 ve 132/A" /%}
{% source doc="amendment2025" article="madde 13 ve 20/b (Yönetmelik 110/1-2)" /%}
{% source doc="amendmentDecember2025" article="madde 17" /%}
{% source doc="imbalanceThresholdDecision" article="karar metni" /%}
{% source rule="imbalance.k.deficit" /%}
{% source doc="yekdemRegulation" article="madde 23/6–7" /%}

## Grup sınırı {rule:imbalance.groupLimit@2027-01-01} oldu {% #grup-siniri %}

Dengeden sorumlu gruptaysanız (DSG) 2026'da saatlik piyasa hacminizin {rule:imbalance.groupLimit@2026-12-31} kadarı grup içinde değerlendiriliyordu. Bu hacim, o saatteki üretim, alış ve satışlarınızdan hesaplanır. 1 Ocak 2027'den itibaren sınır {rule:imbalance.groupLimit@2027-01-01}. Aşan kısmın tutarı bireysel dengesizliğiniz olarak hesaplanır ve grup sorumlusuna ayrıca yazılır. Kuralın ayrıntısı [DSG bölümünde](/tr/rehber/enerji-dengesizligi/#dsg-kim-tasir) anlatılır.

Örnek: hacminiz 50 MWh, eksiğiniz 4 MWh. PTF 2.700 TL, SMF 3.800 TL ve sistem açık. 2026'da 1,50 MWh sınırı aşıyordu, grup dışında hesaplanan ek maliyet 1.992 TL oluyordu. 2027'de aşan miktar 1,55 MWh, grup dışı ek maliyet **2.058,40 TL** çıkar. Grup dışında hesaplanan maliyet saatte 66,40 TL arttı. Size yansıyan fark grup sonucuna ve sözleşmenize bağlıdır.

{% source doc="amendment2024" article="madde 24 (Yönetmelik 111/3-5)" /%}
{% source rule="imbalance.groupLimit" /%}
{% source doc="consolidatedDuy" article="madde 111/3-5" /%}

## Lisanssız santraller {% #lisanssiz-santraller %}

Güneş için üretim planından sapma (KÜPST) toleransı iletime bağlıysanız {rule:kupst.tolerance.unlicensedTransmission}, dağıtıma bağlıysanız {rule:kupst.tolerance.unlicensedDistribution} olarak kalıyor. İletime bağlı bazı tesisler ve toplayıcıdaki birimler ayrı kurala tabidir. Tam tablo [KÜPST oranları](/tr/hesapla/kupst/#oranlar) bölümünde yer alır.

23 Aralık 2026'dan beri 5/1-ç ve 5/1-h tesislerinizin grubuna müstakil tüketim tesisi de ekleyebilirsiniz. Üretim ve tüketim tesisleri aynı vergi kimlik numarasına sahip olmalı, tüketim tesisleri aynı abone grubunda yer almalıdır. Birden fazla tüketim tesisi ekliyorsanız istisnalar dışında tedarikçi seçme hakkını kullanıp elektriği tek tedarikçiden almalısınız. 5/1-ç tesisindeki fazlayı başka tesise aktaramazsınız. Meskenlerde bedelli üretim sınırı yoktur. Diğer gruplarda sınır aşılınca mahsuplaşma sürer, kalan fazlaya ödeme yapılmaz.

Tüketim yerinizde 2026 veya 2027 yıllık tüketimi {rule:consumer.eligibleLimit@2027-01-01} sınırını aşarsa 2027'de tedarikçinizi seçebilirsiniz. Faturanızın tarifesi için aşağıdaki sınırlara bakın.

Konutlarda Son Kaynak Tedarik Tarifesi yıllık sınırı {rule:sktt.residentialLimit@2026-12-31} yerine {rule:sktt.residentialLimit@2027-01-01} oldu. Çatısında GES olan evler de bu sınıra tabidir. Yüksek tüketimli gruba ilk kez giriyorsanız ve ikili anlaşmanız yoksa geçiş hemen olmaz. 2026 veya 2027'de sınıra ulaştığınız ayı izleyen üçüncü ayın başında yeni tarife uygulanır. Yeni mesken sınırı nedeniyle geçiş en erken 1 Ocak 2027'de başlar. Ticarethane ve sanayide sınır {rule:sktt.otherLimit@2027-01-01} olarak kalıyor.

On yılı dolan santraliniz tüketim tesisinizden farklı ölçüm noktasındaysa 2027'de de ihtiyaç fazlasının tamamını satabilirsiniz.

2027'nin yıllık işletim bedelini iki ayrı yere, temmuz ve aralık aylarının son iş gününe kadar ödersiniz. Yalnız santralin işletmede olduğu aylar sayılır.

| Kurulu güç (üst sınır dâhil) | Şebeke işletmecisine | Görevli tedarik şirketine |
| --- | ---: | ---: |
| 50 kW'a kadar | 0 TL | 0 TL |
| 50–250 kW | 12.039 TL | 8.610 TL |
| 250 kW–5 MW | 24.077 TL | 17.220 TL |
| 5 MW üzeri | 48.151 TL | 34.438 TL |

{% source rule="kupst.tolerance.unlicensedTransmission" /%}
{% source rule="consumer.eligibleLimit" /%}
{% source rule="sktt.residentialLimit" /%}
{% source doc="unlicensedAfterTenYearsDecree" article="madde 2/1 (b)" /%}
{% source doc="unlicensed2026SaleDecision" article="karar metni" /%}
{% source doc="unlicensed2027SaleDecision" article="karar metni" /%}
{% source doc="unlicensedFees2027Decision" article="15217-6 ve 15217-7 sayılı kararlar" /%}
{% source doc="unlicensedRegulation" article="madde 36/2" /%}
{% source doc="nettingDecision" article="madde 5, 6/3–4 ve 7" /%}
{% source doc="nettingAmendmentDecember2026" article="madde 1–3" /%}

## Lisanssız GES'te SCADA kuralları ve cezaları {% #scada %}

Kurulu gücü {rule:unlicensed.scadaBaseline} ve üzeri lisanssız tesislerin SCADA bağlantı yükümlülüğü 2021'den beri var. Dağıtıma bağlı tesislerde acil durum talimatı eşiği, kabul edilmiş elektriksel (AC) kurulu güçte **{rule:unlicensed.scadaThreshold} ve üzeridir**. Tam 900 kWe bu eşiğe dâhildir. Ölçü panel DC gücü değil, işletmedeki AC güçtür. Fabrika çatı veya arazi santrallerinde sistem, tüketimi kesmeden yalnız üretimi kontrol edebilmelidir. 900 kWe altı tesislerde mevcut SCADA ve arıza hükümleri sürebilir. Kapsamınızı şebeke işletmecinizden yazılı doğrulayın.

İki cezai şart **{before:unlicensed.scadaPenaltyStart}** gününe kadar ertelendi, **{from:unlicensed.scadaPenaltyStart}** itibarıyla uygulanır:

- **16/1-(f) (entegrasyon):** Uzaktan izleme, açma ve kapama yoksa her ay 1 aylık sistem kullanım bedeli uygulanır.
- **16/1-(g) (acil açma):** Acil talimatta SCADA veya haberleşme arızasıyla uzaktan açma yapılamazsa ihlal başına 1 aylık bedel uygulanır. Aynı ayda tavan {rule:unlicensed.scadaOpenFaultCap@2027-05-01} aylık bedeldir. Bu tavan yalnız (g) bendine aittir.

Diğer iki yaptırım **{from:unlicensed.scadaFaultDailyPenalty}** gününden beri yürürlükte ve erteleme dışındadır. Yazılı ve kalıcı veri saklayıcısıyla uyarıya rağmen ekipman bir ayda onarılmazsa günlük ceza başlar. İzleme veya kontrolün aksadığı her gün aylık bedelin **{rule:unlicensed.scadaFaultDailyPenalty}**'i uygulanır (16/1-(ç)). Onarımın yapılmadığı tespit edildiğinde de aynı kural geçerlidir. Aynı gün (g) cezası kesildiyse günlük ceza uygulanmaz. Acil yük atma talimatına uyulmayan üretim kısmına ödeme yapılmaz. Bu kısma karşılık gelen tutar üreticiden tahsil edilir.

Bağlantı anlaşmasını yenileme için verilen 60 günlük başvuru süresi 18 Aralık 2026'da doldu. Başvurmadıysanız da Kurul onaylı güncel anlaşma hükümleri uygulanır. Acil durum bitince şebeke işletmecisi {rule:unlicensed.scadaReenergizeNotice} içinde telefon ve kalıcı veri saklayıcısıyla size bildirir. Bildirimden sonra santrali yeniden enerjilendirmek tesis sahibinin sorumluluğudur.

{% source rule="unlicensed.scadaBaseline" /%}
{% source rule="unlicensed.scadaThreshold" /%}
{% source rule="unlicensed.scadaPenaltyStart" /%}
{% source rule="unlicensed.scadaOpenFaultCap" /%}
{% source rule="unlicensed.scadaFaultDailyPenalty" /%}
{% source rule="unlicensed.scadaReenergizeNotice" /%}
{% source doc="unlicensedAmendmentOctober2026" article="madde 5 ve 6 (Ek madde 4 ve geçici madde 14)" /%}
{% source doc="scadaPenaltyDecision" article="madde 1–3 (Bağlantı Anlaşması 16/1 (ç), (f) ve (g))" /%}

## Diğer tarihler {% #diger-tarihler %}

24 Aralık 2026'da kullanımda olan sayacınız 2016'da piyasaya sunulduysa veya son muayenesi 2016'da yapıldıysa şebeke işletmecinizle görüşün. Muayene ya da değişim için son tarih 31 Aralık 2027.

Gün öncesi piyasasında işlem yapıyorsanız Piyasa Yönetim Sistemi (PYS) duyurularını izleyin. TEİAŞ kaynaklı sorunla frekans rezervi alımı 10:30'a kadar bitmezse piyasa en çok {rule:market.dayAheadMaxDelay@2027-01-01} ertelenir.

YEKDEM'e başvurduysanız lisansınızı 2027 Nihai YEK Listesi'nde kontrol edin. Lisanslı GES'inizin ilk kısmi veya tam kabulünden itibaren sekiz yıl yıllık lisans bedeli ödemezsiniz. Muafiyet dışındaki 2026 brüt üretiminiz için 2027'de iç tüketim dâhil kWh başına 0,015 kuruş ödersiniz. OSB veya endüstri bölgesindeyseniz dağıtım bedelini kendi bölgenizin 15143 sayılı kararından okuyun.

Temmuz–aralık bildirimlerini ocak sonuna, ocak–haziran bildirimlerini temmuz sonuna kadar EPDK'ya elektronik imzayla gönderin.

- Üretim şirketiyseniz ve santralinizin tüm kurulu gücü işletmeye geçmediyse ilerleme raporu verin. Kabulü tamamlanmamış yardımcı kaynak üniteleriniz için ayrı ilerleme raporu verin.
- Elektrik fiyatını toplayıcı lisansı sahipleri ve ilgili dönemde piyasada faaliyet gösteren tedarik şirketleri bildirir. Yalnızca üretim lisansınız varsa bu bildirimi yapmazsınız.

Üretim lisansınız varsa ve bir tesisinizin mekanik kurulu gücü 100 MW'ı aşıyorsa bağımsız denetim raporu gerekir. Önceki yılın raporunu 15 Mayıs'a kadar EPDK'ya elektronik imzayla gönderin.

{% source doc="finalYek2027" article="15163 sayılı karar" /%}
{% source doc="regionalDistribution2027" article="bölgeye göre dağıtım bedeli tabloları" /%}
{% source doc="boardDecember2026" article="15174 madde 1/B ve 15182 ek 1, s. 27–28" /%}
{% source doc="licenceRegulation" article="madde 43" /%}
{% source doc="meterInspectionAmendment" article="madde 1 (geçici madde 3)" /%}
{% source rule="market.dayAheadMaxDelay" /%}
{% source doc="amendment2025" article="madde 12 ve 19 (Yönetmelik 91/2 ve geçici madde 40)" /%}
{% source rule="balancing.quarterHour" /%}

## Yapılacaklar {% #yapilacaklar %}

- Piyasa katılımcısı olan lisanslı santral: EPİAŞ'ın kullanıcı yönetim sisteminde (EKYS) DBP kullanıcınız yoksa hemen tanımlayın. [Canlı sisteme](https://dahilibilgi.epias.com.tr/homepage) girebildiğinizi deneyin.
- Gün öncesi piyasasına teklif giren santral: 2027 için önceden girdiğiniz teklifler [silindi](#fiyat-tavani), yenilerini girdiğinizi kontrol edin.
- Toplayıcıdaki santral: arızayı kimin, kime, kaç dakikada haber vereceğini yazılı belirleyin.
- DSG üyesi: aşan kısmın size nasıl yansıtıldığını sözleşmenizden kontrol edin.
- Dağıtıma bağlı, {rule:unlicensed.scadaThreshold} ve üzeri lisanssız GES: {before:unlicensed.scadaPenaltyStart} gününe kadar uzaktan izleme, açma ve kapamayı çalıştırın.
- Dağıtıma bağlı santral: 2027 ulusal dağıtım tarifesini Resmî Gazete'den izleyin.

---

2027 uygulaması için son kontrol tarihi: 31 Aralık 2026. Resmî yükümlülük ve uyuşmazlıklarda güncel mevzuat metinlerini esas alın.

[Pyracast, güneş santralleri için saatlik üretim tahmini hazırlar ve seçtiğiniz saatte e-postayla gönderir.](/tr/)
