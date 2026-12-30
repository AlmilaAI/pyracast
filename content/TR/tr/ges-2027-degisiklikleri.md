---
title: "GES'ler için 1 Ocak 2027'de ne değişti?"
description: "1 Ocak 2027'de güneş santralleri için değişen kurallar: DBP arıza bildirimi, para cezaları, DSG sınırı, dengesizlik formülü ve lisanssız takvimi."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-30"
checked: "2026-12-28"
sources:
  - fines2027Notice
  - transparencyRegulation
  - transparencyEffectiveDate
  - dbpMinimumDataDecision
  - amendmentOctober2026
  - amendmentDecember2026
  - groupLimit2027Decision
  - amendment2024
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
  - question: "Lisanssız santrallerde 2027 takvimi ve SCADA cezası ne zaman?"
    type: "Lisanssız GES"
    anchor: "lisanssiz-santraller"
next:
  question: "Enerji dengesizliği saatlik olarak nasıl hesaplanır?"
  href: "/tr/rehber/enerji-dengesizligi/"
---

1 Ocak'tan itibaren arıza veya bakımla emre amade güç değişimi DBP'de açıklanır. Eşik tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} ve üzeridir. Bildirim gecikmeden, kural olarak en geç {rule:dbp.reportWindow@2027-01-01} içinde yapılır; planlı bakım kesinleşince açıklanır. EPİAŞ'ın kullanıcı yönetim sisteminde (EKYS) yetkili kullanıcınız yoksa hemen tanımlayın. Toplayıcıdaysanız arıza bildirim akışını netleştirin. Dengeden sorumlu grupta sınır {rule:imbalance.groupLimit@2026-12-31} yerine {rule:imbalance.groupLimit@2027-01-01} oldu. Dengesizlik formülünde iki resmî metin ayrışıyor; [fark](#dengesizlik-formulu) uç fiyatlı saatlerde çıkar.

| Konu | 31 Aralık 2026'ya kadar | 1 Ocak 2027'den itibaren |
| --- | --- | --- |
| Arıza açıklaması | Piyasa Mesaj Sistemi | DBP, {rule:dbp.reportWindow@2027-01-01} |
| Açıklamama cezası | DBP yükümlülüğü henüz yürürlükte değildi | {rule:dbp.fine.disclosure@2027-01-01} tutarına kadar |
| Şirkete suistimal cezası | Yeni yönetmelik hükümleri henüz yürürlükte değildi | {rule:dbp.fine.abuseCompany@2027-01-01} tutarına kadar |
| Dengesizlikte {rule:imbalance.lowPriceThreshold@2026-12-31} taban | Var | Kesinleşmedi |
| Tavan fiyatta {rule:imbalance.ceilingStep@2026-12-31} ek | Var | Kesinleşmedi |
| Grup sınırı | {rule:imbalance.groupLimit@2026-12-31} | {rule:imbalance.groupLimit@2027-01-01} |
| Depolamasız lisanslı GES toleransı | {rule:kupst.tolerance.licensed} | {rule:kupst.tolerance.licensed} |
| {rule:balancing.quarterHour@2028-01-01} uzlaştırma | Yok | {from:balancing.quarterHour} tarihine ertelendi |
| 10 yılı dolan lisanssız, ayrı sayaç noktası | Fazlanın tamamı satılır | Limit belli değil |

İhlalle kazanç veya zarar doğmuşsa ceza, tablodaki tutarları aşsa bile bunun iki katından az olamaz.

## Arızayı {rule:dbp.reportWindow@2027-01-01} içinde açıklayın {% #ariza-bildirimi %}

Yeni adres, Enerji Piyasaları İşletme A.Ş.'nin (EPİAŞ) Dâhilî Bilgi Platformu (DBP). Arıza veya bakımla emre amade güç tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} ve üzeri değişirse gecikmeden açıklayın. Kural olarak süre en geç {rule:dbp.reportWindow@2027-01-01}; planlı bakımı kesinleşince açıklayın. Ölçü kurulu gücünüz değil, değişen emre amade güçtür. YEK-G santrallerinde arıza ve plansız bakım için ayrıca güç eşiği aranmaz. Daha küçük olaylar dâhilî bilgi sayılıyorsa açıklamak zorunludur.

Tesisiniz bir toplayıcıdaysa arızayı ona hemen bildirin. Portföyü adına açıklamayı toplayıcı yapar. EPİAŞ katılımcısı olmayan tüzel kişilerin ilgili bilgilerini de muhatap piyasa katılımcısı açıklar.

Örnek: 50 MW'lık lisanslı santralinizde saat 10:15'te 35 MW devreden çıktı. En geç 11:15'te açıklamanız gerekir. Meşru menfaatiniz gerektiriyorsa ve tüm şartları sağlıyorsanız açıklamayı geciktirebilirsiniz. Bilgiyi gizli tutar, ona göre işlem yapmaz, kamuyu yanıltmaz ve bilgiyi gerekçesiyle hemen EPİAŞ'a bildirirsiniz. EPİAŞ bunları EPDK'ya iletir. Geciktirme sebebi kalkınca dâhilî bilgiyi, geciktirme kararını ve gerekçesini kamuya açıklayın. Olay gerçekleşmezse açıklama yapmayabilirsiniz. Geçerli gerekçe yoksa EPİAŞ ihlali EPDK'ya raporlar ve ceza {rule:dbp.fine.disclosure@2027-01-01} tutarına kadar uygulanır.

Daha ağır olanı, açıklanmamış arıza bilgisini kullanıp gün içi piyasasında açığınızı kapatmaktır. Bu, dâhilî bilgi suistimalidir; şirkete {rule:dbp.fine.abuseCompany@2027-01-01} tutarına kadar ceza uygulanır. İşlem kararına katılan gerçek kişiler de, işlemi bizzat girmeseler bile, {rule:dbp.fine.disclosure@2027-01-01} tutarına kadar ceza alabilir. İhlalle kazanç sağlanmış veya zarar doğmuşsa ceza, bu tutarları aşsa bile bunun iki katından az olamaz.

{% source rule="dbp.reportWindow" /%}
{% source rule="dbp.plantThreshold" /%}
{% source rule="dbp.fine.disclosure" /%}
{% source rule="dbp.fine.abuseCompany" /%}
{% source doc="transparencyRegulation" article="madde 7, 8 ve 13" /%}
{% source doc="dbpMinimumDataDecision" article="madde 3–6 ve ek liste, sıra 1–3, 8 ve 17" /%}

## Dengesizlik formülünde iki metin ayrışıyor {% #dengesizlik-formulu %}

Dengeleme ve Uzlaştırma Yönetmeliğinde (DUY) 21 Ocak 2025'te yayımlanan değişiklik, 1 Ocak 2027 için yeni formül getirdi. Aynı değişiklikteki {rule:balancing.quarterHour@2028-01-01} dengeleme {from:balancing.quarterHour} tarihine ertelendi, formülün tarihi ise yerinde kaldı. Yeni formülde {rule:imbalance.lowPriceThreshold@2026-12-31} tabanı ve tavandaki {rule:imbalance.ceilingStep@2026-12-31} artışı yok. Ucuz saatteki fazla üretim borcu da yok. Üçü de 29 Aralık 2025'te yayımlanan değişiklikte var. **Ocakta bu üç kademenin uygulanıp uygulanmayacağı kesinleşmedi.**

Para farkı belirli saatlerde çıkar. Eksik ürettiğiniz saatte PTF ile SMF'nin büyüğü {rule:imbalance.lowPriceThreshold@2026-12-31} altında veya {rule:market.priceCeiling} tavanda olmalıdır. Fazla ürettiğiniz saatte ise küçüğünün {rule:imbalance.lowPriceThreshold@2026-12-31} altında olması yeter. Ayrıntılı hesap ve tarihe duyarlı hesaplayıcı [enerji dengesizliği rehberinde](/tr/rehber/enerji-dengesizligi/#nasil-hesaplanir) yer alır.

İlk örnekte bir öğle saati düşünün: sistemde fazla var, PTF ve SMF {rule:market.priceFloor}. 15 MWh sattınız, 17 MWh ürettiniz. 2026 kuralına göre 2 MWh fazla için para almaz, üstüne **212 TL** eksi tutar yazılır. Yeni metin uygulanırsa borç çıkmaz.

İkincisinde sistem açık, iki fiyat da {rule:market.priceCeiling} ve siz 2 MWh eksiksiniz. 2026 kuralıyla, açığı PTF'den almaya göre **1.017 TL** fazla ödersiniz. Yeni metinde bu fark 540 TL'ye iner.

28 Aralık 2026'ya kadar Resmî Gazete'de bu çelişkiyi gideren bir düzeltme çıkmadı. Bütçenizi 2026 kuralına göre yapın: uç fiyatlı saatlerde pahalı olan odur. Şubatta yayımlanacak ocak ayı nihai uzlaştırma bildiriminde düşük ve tavan fiyatlı saatlerin borç ve alacaklarını kontrol edin. Toplayıcıyla çalışıyorsanız dökümü ondan isteyin.

Yenilenebilir Enerji Kaynakları Destekleme Mekanizması (YEKDEM) yönetmeliğinin 23/6 maddesi de bu {rule:imbalance.lowPriceThreshold@2026-12-31} değerine dayanıyor. Ucuz ve enerji fazlası olan saatlerde beklenen üretimi aşan kısmın YEKDEM desteği o maddeyle kesilebiliyor. O madde yerinde dururken dayandığı değer yeni formülde yok. Dengesizlik katsayıları ({rule:imbalance.k.deficit} ve {rule:imbalance.k.surplus}) ile {rule:market.priceFloor} ve {rule:market.priceCeiling} fiyat sınırları için 2027'ye özel bir değişiklik yayımlanmadı.

{% source doc="consolidatedDuy" article="madde 110/1–2, dipnot 22 ve madde 132/A" /%}
{% source doc="amendment2025" article="madde 13 ve 20/b (Yönetmelik 110/1-2)" /%}
{% source doc="amendmentDecember2025" article="madde 17" /%}
{% source doc="imbalanceThresholdDecision" article="karar metni" /%}
{% source rule="imbalance.k.deficit" /%}
{% source rule="market.priceCeiling" /%}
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

On yılı dolan santraliniz tüketim tesisinizden farklı ölçüm noktasındaysa Resmî Gazete'yi izleyin. 2026'da ihtiyaç fazlasının tamamı satılabiliyordu. 28 Aralık'a kadar 2027 için bir limit yayımlanmadı. Limit gelirse aşan üretim YEKDEM'e bedelsiz katkı sayılır.

{% source rule="kupst.tolerance.unlicensedTransmission" /%}
{% source rule="consumer.eligibleLimit" /%}
{% source rule="sktt.residentialLimit" /%}
{% source doc="unlicensedAfterTenYearsDecree" article="madde 2/1 (b)" /%}
{% source doc="unlicensed2026SaleDecision" article="karar metni" /%}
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

- Piyasa katılımcısı olan lisanslı santral: EKYS'de DBP kullanıcınız yoksa hemen tanımlayın ve canlı sisteme girebildiğinizi deneyin.
- Toplayıcıdaki santral: arızayı kimin, kime, kaç dakikada haber vereceğini yazılı belirleyin.
- DSG üyesi: aşan kısmın size nasıl yansıtıldığını sözleşmenizden kontrol edin.
- Dağıtıma bağlı, {rule:unlicensed.scadaThreshold} ve üzeri lisanssız GES: {before:unlicensed.scadaPenaltyStart} gününe kadar uzaktan izleme, açma ve kapamayı çalıştırın.
- Herkes: formül düzeltmesini, 2027 tarifelerini ve lisanssız satış limitini Resmî Gazete'den izleyin.

---

2027 uygulaması için son kontrol tarihi: 28 Aralık 2026. Resmî yükümlülük ve uyuşmazlıklarda güncel mevzuat metinlerini esas alın.

[Pyracast, güneş santralleri için saatlik üretim tahmini hazırlar ve her sabah gün öncesi tekliflerinden önce e-postayla gönderir.](/tr/)
