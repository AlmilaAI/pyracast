---
title: "GES'ler için 1 Ocak 2027'de ne değişiyor?"
description: "1 Ocak 2027'de güneş santralleri için değişen kurallar: DBP arıza bildirimi, para cezaları, DSG sınırı, dengesizlik formülü ve lisanssız takvimi."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-28"
checked: "2026-12-28"
sources:
  - fines2027Notice
  - transparencyRegulation
  - transparencyEffectiveDate
  - dbpMinimumDataDecision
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
  - epiasDuyEnglish
  - regionalDistribution2027
  - boardDecember2026
  - finalYek2027
  - unlicensedRegulation
  - yekdemRegulation
cover:
  url: "/content-media/2027-degisiklikleri-kapak.png"
  alt: "1 Ocak 2027, güneş santralleri için yeni piyasa kuralları. Güneş panellerinin üzerinde yükselen güneş ve yeni kural eşiği."
topic:
  id: "mevzuat"
  title: "Piyasa kuralları ve takvim"
questions:
  - question: "1 Ocak 2027'de güneş santralleri için hangi kurallar değişiyor?"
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

1 Ocak'ta tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} ve üzeri güç değişimini {rule:dbp.reportWindow@2027-01-01} içinde yeni platformda açıklayacaksınız. Yılbaşından önce EPİAŞ'ın kullanıcı yönetim sisteminde (EKYS) yetkili kullanıcınızı tanımlayın, toplayıcıdaysanız arıza bildirim akışını netleştirin. Dengeden sorumlu grupta sınır {rule:imbalance.groupLimit@2026-12-31} yerine {rule:imbalance.groupLimit@2027-01-01} oluyor. Dengesizlik formülünde iki resmî metin ayrışıyor; [fark](#dengesizlik-formulu) uç fiyatlı saatlerde çıkar.

| Konu | 31 Aralık 2026'ya kadar | 1 Ocak 2027'den itibaren |
| --- | --- | --- |
| Arıza açıklaması | Piyasa Mesaj Sistemi | Yeni platform, {rule:dbp.reportWindow@2027-01-01} |
| Açıklamama cezası, en çok | Yok (yükümlülük 1 Ocak 2027'de başlar) | {rule:dbp.fine.disclosure@2027-01-01} |
| Şirkete suistimal cezası | Yok (yükümlülük 1 Ocak 2027'de başlar) | {rule:dbp.fine.abuseCompany@2027-01-01} |
| Dengesizlikte {rule:imbalance.lowPriceThreshold@2026-12-31} taban | Var | Kesinleşmedi |
| Tavan fiyatta {rule:imbalance.ceilingStep@2026-12-31} ek | Var | Kesinleşmedi |
| Grup sınırı | {rule:imbalance.groupLimit@2026-12-31} | {rule:imbalance.groupLimit@2027-01-01} |
| Depolamasız lisanslı GES toleransı | {rule:kupst.tolerance.licensed} | {rule:kupst.tolerance.licensed} |
| {rule:balancing.quarterHour@2028-01-01} uzlaştırma | Yok | {from:balancing.quarterHour} tarihine ertelendi |
| 10 yılı dolan lisanssız, ayrı sayaç noktası | Fazlanın tamamı satılır | Limit belli değil |

## Arızayı {rule:dbp.reportWindow@2027-01-01} içinde açıklayın {% #ariza-bildirimi %}

Yeni adres, Enerji Piyasaları İşletme A.Ş.'nin (EPİAŞ) Dâhilî Bilgi Platformu (DBP). Arıza ya da bakımda tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} ve üzeri güç değişirse gecikmeden açıklayın. Süre en geç {rule:dbp.reportWindow@2027-01-01}. Ölçü kurulu gücünüz değil, değişen güçtür. YEK-G santrallerinde arıza ve plansız bakım için ayrıca güç eşiği aranmaz. Daha küçük diğer olaylar ise duyulursa fiyatı önemli ölçüde etkileyebilecek dâhilî bilgi sayılıyorsa açıklanır.

Tesisiniz bir toplayıcıdaysa arızayı ona hemen bildirin. Portföyü adına açıklamayı toplayıcı yapar. EPİAŞ katılımcısı olmayan tüzel kişilerin ilgili bilgilerini de muhatap piyasa katılımcısı açıklar.

Örnek: 50 MW'lık lisanslı santralinizde saat 10:15'te 35 MW devreden çıktı. En geç 11:15'te açıklamanız gerekir. Meşru menfaatiniz gerektiriyorsa ve tüm şartları sağlıyorsanız açıklamayı geciktirebilirsiniz. Bilgiyi gizli tutar, ona göre işlem yapmaz, kamuyu yanıltmaz ve bilgiyi gerekçesiyle hemen EPİAŞ'a bildirirsiniz. EPİAŞ bunları EPDK'ya iletir. Geciktirme şartı kalkınca açıklamayı yine yaparsınız. Geçerli gerekçe yoksa EPİAŞ ihlali EPDK'ya raporlar ve ceza {rule:dbp.fine.disclosure@2027-01-01} üst sınırına kadar çıkar.

Daha ağır olanı, açıklanmamış arıza bilgisini kullanıp gün içi piyasasında açığınızı kapatmaktır. Bu, dâhilî bilgi suistimalidir ve şirket için üst sınır {rule:dbp.fine.abuseCompany@2027-01-01} olur. İşlem kararına katılan gerçek kişiler de, işlemi bizzat girmeseler bile, {rule:dbp.fine.disclosure@2027-01-01} tutarına kadar ceza alabilir. İhlalden kazanç sağlanmış veya zarar doğmuşsa ceza bunun iki katından az olamaz.

{% source rule="dbp.reportWindow" /%}
{% source rule="dbp.plantThreshold" /%}
{% source rule="dbp.fine.disclosure" /%}
{% source rule="dbp.fine.abuseCompany" /%}
{% source doc="transparencyRegulation" article="madde 7, 8 ve 13" /%}
{% source doc="dbpMinimumDataDecision" article="madde 3–6 ve ek liste, sıra 1–3, 8 ve 17" /%}

## Dengesizlik formülünde iki metin ayrışıyor {% #dengesizlik-formulu %}

Dengeleme ve Uzlaştırma Yönetmeliğinde (DUY) 2025 Ocak ayında yayımlanan değişiklik, 1 Ocak 2027 için yeni formül getirdi. Aynı değişiklikteki {rule:balancing.quarterHour@2028-01-01} dengeleme {from:balancing.quarterHour} tarihine ertelendi, formülün tarihi ise yerinde kaldı. Yeni metinde {rule:imbalance.lowPriceThreshold@2026-12-31} tabanı ve tavan fiyattaki {rule:imbalance.ceilingStep@2026-12-31} artışı yok. Ucuz saatteki fazla üretim borcu da yok. Mevzuat Bilgi Sistemi de bu sade formülü gösteriyor. EPİAŞ'ın 29 Aralık 2025 tarihli İngilizce metninde ise üç kademe de var. **Ocak hesabı kesinleşmedi.**

Para farkı belirli saatlerde çıkar. Eksik ürettiğiniz saatte PTF ile SMF'nin büyüğü {rule:imbalance.lowPriceThreshold@2026-12-31} altında veya {rule:market.priceCeiling} tavanda olmalıdır. Fazla ürettiğiniz saatte ise küçüğünün {rule:imbalance.lowPriceThreshold@2026-12-31} altında olması yeter. Ayrıntılı hesap ve tarihe duyarlı hesaplayıcı [enerji dengesizliği rehberinde](/tr/rehber/enerji-dengesizligi/#nasil-hesaplanir) yer alır.

İlk örnekte bir öğle saati düşünün: sistemde fazla var, PTF ve SMF {rule:market.priceFloor}. 15 MWh sattınız, 17 MWh ürettiniz. 2026 kuralına göre 2 MWh fazla için para almaz, üstüne **212 TL** eksi tutar yazılır. Yeni metin uygulanırsa borç çıkmaz.

İkincisinde sistem açık, iki fiyat da {rule:market.priceCeiling} ve siz 2 MWh eksiksiniz. 2026 kuralıyla, açığı PTF'den almaya göre **1.017 TL** fazla ödersiniz. Yeni metinde bu fark 540 TL'ye iner.

28 Aralık 2026'ya kadar Resmî Gazete'de bu çelişkiyi gideren bir düzeltme çıkmadı. Bütçenizi 2026 kuralına göre yapın: uç fiyatlı saatlerde pahalı olan odur. Ocak'ta böyle bir saatiniz varsa uygulanan hesabı kesin uzlaştırma bildiriminde görürsünüz.

Yenilenebilir Enerji Kaynakları Destekleme Mekanizması (YEKDEM) yönetmeliğinin 23/6 maddesi de bu {rule:imbalance.lowPriceThreshold@2026-12-31} değerine dayanıyor. Ucuz ve enerji fazlası olan saatlerde beklenen üretimi aşan kısmın YEKDEM desteği o maddeyle kesilebiliyor. O madde yerinde dururken dayandığı değer yeni formülde yok. Dengesizlik katsayıları ({rule:imbalance.k.deficit} ve {rule:imbalance.k.surplus}) ile {rule:market.priceFloor} ve {rule:market.priceCeiling} fiyat sınırları için 2027'ye özel bir değişiklik yayımlanmadı.

{% source doc="consolidatedDuy" article="madde 110/1–2 ve dipnot 22" /%}
{% source doc="epiasDuyEnglish" article="madde 110/1–2, s. 102–104" /%}
{% source doc="amendment2025" article="madde 13 ve 20/b (Yönetmelik 110/1-2)" /%}
{% source doc="amendmentDecember2025" article="madde 17" /%}
{% source doc="imbalanceThresholdDecision" article="karar metni" /%}
{% source rule="imbalance.k.deficit" /%}
{% source rule="market.priceCeiling" /%}
{% source doc="yekdemRegulation" article="madde 23/6–7" /%}

## Grup sınırı {rule:imbalance.groupLimit@2027-01-01} oluyor {% #grup-siniri %}

Dengeden sorumlu gruptaysanız (DSG) 2026'da saatlik piyasa hacminizin {rule:imbalance.groupLimit@2026-12-31} kadarı grup içinde değerlendirilir. Bu hacim, o saatteki üretim, alış ve satışlarınızdan hesaplanır. 1 Ocak 2027'den itibaren sınır {rule:imbalance.groupLimit@2027-01-01}. Aşan kısmın tutarı bireysel dengesizliğiniz olarak hesaplanır ve grup sorumlusuna ayrıca yazılır. Kuralın ayrıntısı [DSG bölümünde](/tr/rehber/enerji-dengesizligi/#dsg-kim-tasir) anlatılır.

Örnek: hacminiz 50 MWh, eksiğiniz 4 MWh. PTF 2.700 TL, SMF 3.800 TL ve sistem açık. 2026'da 1,50 MWh sınırı aşar ve grup dışında hesaplanan ek maliyet 1.992 TL olur. 2027'de aşan miktar 1,55 MWh, grup dışı ek maliyet **2.058,40 TL** çıkar. Grup dışında hesaplanan maliyet saatte 66,40 TL artar. Size yansıyan fark grup sonucuna ve sözleşmenize bağlıdır.

{% source doc="amendment2024" article="madde 24 (Yönetmelik 111/3-5)" /%}
{% source rule="imbalance.groupLimit" /%}
{% source doc="consolidatedDuy" article="madde 111/3-5" /%}

## Lisanssız santraller {% #lisanssiz-santraller %}

Güneş için üretim planından sapma (KÜPST) toleransı iletime bağlıysanız {rule:kupst.tolerance.unlicensedTransmission}, dağıtıma bağlıysanız {rule:kupst.tolerance.unlicensedDistribution} olarak kalıyor. İletime bağlı bazı tesisler ve toplayıcıdaki birimler ayrı kurala tabidir. Tam tablo [KÜPST oranları](/tr/hesapla/kupst/#oranlar) bölümünde yer alır.

5/1-ç ve 5/1-h tesislerini birlikte mahsuplaştırıyorsanız 23 Aralık'tan beri gruba müstakil tüketim tesisi de ekleyebilirsiniz. Bu tüketimi 5/1-h üretimiyle karşılayabilirsiniz. Bedelli üretim sınırı geçerli. 5/1-ç tesisindeki fazlayı başka tesise aktaramazsınız.

Kojenerasyon tesisiniz (5/1-d), 5/1-h tesisleri ve size ait müstakil tüketim tesisleriyle grup kurabilir. Fazlasını başka tesiste mahsuplaştırmak için çağrı mektubuna 2 Nisan 2026'dan önce hak kazanmış olmanız gerekir. Bu istisnada aynı kişiye ait müstakil tüketim tesisi aynı dağıtım bölgesinde olmalıdır.

1 Ocak'ta serbest tüketici limiti {rule:consumer.eligibleLimit@2027-01-01} oluyor. Bu limit tedarikçi seçimi için geçerli. Faturanızın tarifesi için aşağıdaki sınırlara bakın.

Konutlarda Son Kaynak Tedarik Tarifesi yıllık sınırı {rule:sktt.residentialLimit@2026-12-31} yerine {rule:sktt.residentialLimit@2027-01-01} oluyor. Çatısında GES olan evler de bu sınıra tabidir. İkili anlaşmanız yoksa sınıra ilk kez ulaştığınız ayı izleyen üçüncü ayın başında yüksek tüketim tarifesine geçersiniz. 2026 tüketiminiz de hesaba katılır. Ticarethane ve sanayide sınır {rule:sktt.otherLimit@2027-01-01} olarak kalıyor.

On yılı dolan santraliniz tüketim tesisinizden farklı ölçüm noktasındaysa Resmî Gazete'yi izleyin. 2026'da ihtiyaç fazlasının tamamı satılabiliyor. 28 Aralık'a kadar 2027 için bir limit yayımlanmadı. Limit gelirse aşan üretim YEKDEM'e bedelsiz katkı sayılır.

Dağıtıma bağlı, işletmedeki elektriksel kurulu gücü {rule:unlicensed.scadaThreshold} ve üzeri GES'lerde SCADA cezası {from:unlicensed.scadaPenaltyStart} günü başlıyor. Bağlantı kurulmayan her ay için bir aylık sistem kullanım bedeli ödenir. Yalnızca bağlantı kurmak yetmez. Acil durumda uzaktan açılamayan tesis için üç aylık bedele kadar ayrı ceza uygulanabilir. Anlaşmayı yenileme başvurusunun süresi 18 Aralık'ta doldu. Başvurmadıysanız da onaylı güncel anlaşma hükümleri uygulanır.

{% source rule="kupst.tolerance.unlicensedTransmission" /%}
{% source rule="consumer.eligibleLimit" /%}
{% source rule="sktt.residentialLimit" /%}
{% source rule="unlicensed.scadaThreshold" /%}
{% source rule="unlicensed.scadaPenaltyStart" /%}
{% source doc="unlicensedAfterTenYearsDecree" article="madde 2/1 (b)" /%}
{% source doc="unlicensed2026SaleDecision" article="karar metni" /%}
{% source doc="nettingDecision" article="madde 6/3 (a) ve (c)" /%}
{% source doc="nettingAmendmentDecember2026" article="madde 1–3" /%}

## Diğer tarihler {% #diger-tarihler %}

24 Aralık 2026'da kullanımda olan sayacınız 2016'da piyasaya sunulduysa veya son muayenesi 2016'da yapıldıysa şebeke işletmecinizle görüşün. Muayene ya da değişim için son tarih 31 Aralık 2027.

Gün öncesi piyasasında işlem yapıyorsanız Piyasa Yönetim Sistemi (PYS) duyurularını izleyin. TEİAŞ kaynaklı sorunla frekans rezervi alımı 10:30'a kadar bitmezse piyasa en çok {rule:market.dayAheadMaxDelay@2027-01-01} ertelenir.

YEKDEM'e başvurduysanız lisansınızı 2027 Nihai YEK Listesi'nde kontrol edin. 2026 faaliyetiniz için 2027'de ödeyeceğiniz yıllık lisans bedelini 15174 sayılı kararın B tablosundan bulun. OSB veya endüstri bölgesindeyseniz dağıtım bedelini kendi bölgenizin 15143 sayılı kararından okuyun.

Ocak ve temmuz sonunda önceki altı ay için EPDK'ya şu bildirimleri elektronik imzayla yapın.

- Kurulu gücün tamamı işletmeye geçmediyse ilerleme raporunu verin. Yardımcı kaynak ünitelerinde kabul tamamlanmadıysa yardımcı kaynak ilerleme raporunu verin.
- Toplayıcı lisansınız varsa elektrik fiyatını bildirin.

Üretim lisansınız varsa her tesisin mekanik kurulu gücüne bakın. Birinde 100 MW'ı aşıyorsanız önceki yılın bağımsız denetim raporunu 15 Mayıs'a kadar verin.

{% source doc="finalYek2027" article="15163 sayılı karar" /%}
{% source doc="regionalDistribution2027" article="bölgeye göre dağıtım bedeli tabloları" /%}
{% source doc="boardDecember2026" article="15174 madde 1/B ve 15182 ek 1, s. 27–28" /%}
{% source doc="meterInspectionAmendment" article="madde 1 (geçici madde 3)" /%}
{% source rule="market.dayAheadMaxDelay" /%}
{% source doc="amendment2025" article="madde 12 ve 19 (Yönetmelik 91/2 ve geçici madde 40)" /%}
{% source rule="balancing.quarterHour" /%}

## Yapılacaklar {% #yapilacaklar %}

- Piyasa katılımcısı olan lisanslı santral: EKYS'de DBP kullanıcınızı tanımlayın. Girişi [deneme ortamında](https://dahilibilgi-prp.epias.com.tr/homepage) sınayın.
- Toplayıcıdaki santral: arızayı kimin, kime, kaç dakikada haber vereceğini yazılı belirleyin.
- DSG üyesi: aşan kısmın size nasıl yansıtıldığını sözleşmenizden kontrol edin.
- {rule:unlicensed.scadaThreshold} ve üzeri lisanssız GES: {before:unlicensed.scadaPenaltyStart} gününe kadar uzaktan izleme, açma ve kapamayı çalıştırın.
- Herkes: formül düzeltmesini, 2027 tarifelerini ve lisanssız satış limitini Resmî Gazete'den izleyin.

---

2027 uygulaması için son kontrol tarihi: 28 Aralık 2026. Resmî yükümlülük ve uyuşmazlıklarda güncel mevzuat metinlerini esas alın.

[Pyracast, güneş santralleri için saatlik üretim tahmini hazırlar ve her sabah gün öncesi tekliflerinden önce e-postayla gönderir.](/tr/)
