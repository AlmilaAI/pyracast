---
title: "GES'te kar sonrası üretim düştü: yarınki planı kesmeli mi?"
heading: "GES'te kar sonrası üretim düştü."
headingAccent: "Yarınki tahmini değiştirmeden önce neyi kontrol etmeli?"
description: "Kış sabahı düşük GES üretiminde kar, sis, sayaç sessizliği, arıza ve kısıtı ayırın; yarınki GÖP ve KGÜP kararını kanıtla verin."
market: TR
language: tr
published: "2026-12-29"
updated: "2026-12-29"
checked: "2026-12-29"
sources:
  - epiasDayAheadProcess
  - epiasKgupProcess
  - consolidatedDuy
  - epiasIntradayProcess
  - epiasIntradayGate
  - amendmentOctober2026
  - amendmentDecember2025
  - epiasTransparencyDataListDecision
  - dbpMinimumDataDecision
  - transparencyRegulation
  - deviationDecision
topic:
  id: "kis-tahmini"
  title: "Kış işletmesi ve kar tahmini"
questions:
  - question: "GES'te kar sonrası üretim düştü; yarınki GÖP ve KGÜP'ü değiştirmeden önce neyi kontrol etmeli?"
    type: "Kış karar rehberi"
  - question: "Düşük kış üretiminde kar, sis, sayaç sıfırı, arıza ve şebeke kısıtı nasıl ayrılır?"
    type: "Beş neden"
    anchor: "bes-neden"
  - question: "Kar sabahı sonrası yarınki tahmini körlemesine kısmak neden ters teper?"
    type: "Erime günü riski"
    anchor: "erime-gunu-tuzagi"
next:
  question: "Güneş üretim tahminini dürüstçe nasıl ölçeriz?"
  href: "/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/"
examples:
  blindCutShare:
    value: 0.50
    unit: ratio
---

Kar yağışı sonrası üretim düştü diye yarınki gün öncesi teklifinizi ve KGÜP'ü otomatik aşağı çekmeyin. Önce saha verisiyle nedeni ayırın. Düşüş kar örtüsü, sis, sayaç sessizliği, arıza veya şebeke kısıtından doğabilir.

Doğrulanmamış bir kesinti, paneller ertesi sabah açıldığında büyük fazla üretim yaratır. Satış (GÖP ve GİP) ile üretim planı (KGÜP) kararını kendi kapı saatlerinde ayrı yönetin.

## Düşük kış üretiminde birbirine benzeyen beş neden {% #bes-neden %}

Kış sabahı üretim grafiği yere yapıştığında beş farklı olay aynı görüntüyü verir. Yarınki planı değiştirmeden önce hangisinin yaşandığını saha kanıtıyla ayırın.

| Olası neden | Sahada ilk kanıt | Yarınki teklif ve plana etkisi |
| --- | --- | --- |
| **Kar örtüsü veya ince don tabakası** | Kamera ve saha gözü panellerin kapalı olduğunu gösterir; ışınım yüksek, dizi akımı düşük kalır. | Yarının sıcaklığına, rüzgârına ve temizlik planına göre karar verin. |
| **Dondurucu sis veya alçak havza bulutu** | Paneller temizdir; yerel kamera görüşü düşüktür ve tüm diziler düşük ama paralel üretir. | Hava modeli dar havza sisini geç görebilir; yerel rüzgâr dönüşünü izleyin. |
| **Sayaç sessizliği ve geçici sıfır** | İnverter ve trafo köşkü normal akım üretir; dış portalda saat sıfır veya boş görünür. | Yarınki tahmini kesmeyin. Yanlış sıfırı not alıp eğitimden ayırın. |
| **İnverter, dizi veya köşk arızası** | Belirli inverter veya köşklerde akım sıfırdır; soğuk sabah koruması ya da kesici açmıştır. | Kalan AC gücü MW belirleyin. Arıza sürecekse teklif, EAK ve KGÜP'ü güncelleyin. |
| **Şebeke kısıtı veya geçici sınır** | TEİAŞ yük atma (YAT) talimatı, dağıtım kısıtı veya aktif bağlantı sınırı vardır. | Hava kaynaklı kesinti yapmayın. Bağlantı sınırının kalkacağı saati doğrulayın. |

{% note text="Dış portalda görülen sıfır tek başına panelin karla kaplı olduğunu kanıtlamaz. Önce inverter akımını, trafo köşkünü ve saha kamerasını kontrol edin." /%}

## Kapılar kapanmadan sabah kontrol akışı {% #sabah-kontrol-akisi %}

Kış günlerinde en pahalı hatalar, saha ile masanın aynı saate farklı varsayımla bakmasından doğar. Kararı kapı saatlerine göre sıraya koyun.

{% image src="kis-sabahi-karar-akisi.svg" alt="GES'te kar sonrası düşük üretimde üç aşamalı sabah karar akışı. Önce inverter akımı, kamera ve şebeke kısıtı doğrulanır; ardından sayaç sessizliği, arıza veya kısıt ve doğrulanmış kar ya da sis ayrılır; son adımda G-1 12:30 GÖP, G-1 15:30 KGÜP, S-60 dk GİP ve S-30 dk son KGÜP kapılarına göre karar verilir." caption="Normal piyasa takvimi. Satış ve plan kapıları ayrıdır; önce neden doğrulanır." /%}

1. **GÖP kapanışı ({rule:market.dayAheadOfferClose}) öncesi:** Panellerin kapalı olup olmadığını sahadan doğrulayın. Ekipman arızasını ve şebeke kısıtını ayırın. Ertesi gün hava sıfırın üstüne çıkacaksa tüm günü körlemesine kısmayın.
2. **KGÜP ve EAK bildirimi ({rule:plan.firstNotice}) öncesi:** Öğleden sonraki erime durumunu yeniden görün. Piyasa Yönetim Sistemi (PYS) erişiminiz yoksa planı Bölgesel Yük Tevzi Merkezine (BYTM) {rule:plan.firstNoticeWithoutAccess}'a kadar verin.
3. **Teslim gününde GİP ve son KGÜP:** Ertesi sabah kar geç açılırsa ya da erken erirse gün içine dönün. Satışınızı gün içi piyasasında (GİP) teslime {rule:plan.intradayGateBeforeDelivery} kalana kadar düzeltin. Talimat veya kısıt yoksa KGÜP'ü teslime {rule:plan.frozenBeforeDelivery} kalana kadar güncelleyin.
4. **Arıza ve DBP kontrolü:** Düşüş arızadan doğuyorsa toplayıcınıza derhâl haber verin. {from:dbp.reportWindow} itibarıyla arıza veya bakım güç değişimini en geç {rule:dbp.reportWindow@2027-01-01} içinde DBP'de açıklayın. Eşik tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} ve üzeridir.

Tüm kapı saatleri [KGÜP rehberinde](/tr/rehber/kgup/) ayrıntılıdır. Ekipman kaybında izlenecek adımları [arıza aracında](/tr/hesapla/ariza/) görebilirsiniz.

{% source rule="market.dayAheadOfferClose" /%}
{% source rule="plan.firstNotice" /%}
{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="plan.frozenBeforeDelivery" /%}
{% source doc="epiasKgupProcess" article="KGÜP bildirim ve güncelleme süreci" /%}

## Kar sabahı sonrası kör kesinti neden ters teper? {% #erime-gunu-tuzagi %}

Kar örtüsü sabah saatlerinde üretimi neredeyse sıfırlayabilir. Sıcaklık yükselir, güneş açar veya rüzgâr çıkarsa paneller birkaç saatte temizlenir. Dünkü kar görüntüsüne bakıp yarının tamamını yarıya indirmek, erime gününde ters yönde büyük sapma doğurur.

Aşağıda gerçek bir tesis kaydı olmayan, tamamen sentetik bir 10 MW (AC) santral örneği var.

{% image src="kis-erime-gunu-sentetik-ornek.svg" alt="Sentetik 10 MW AC güneş santralinde kar sabahı sonrası kör {example:blindCutShare} kesinti ve erime günü karşılaştırması. Hava tahmini toplam 40,0 MWh, kör {example:blindCutShare} kesilmiş plan 20,0 MWh, saat 10:00'dan sonra panellerin açıldığı gerçekleşen üretim 34,0 MWh. Saatlik toplam mutlak sapma hava tahmininde 6,0 MWh iken kör kesintide 18,0 MWh'e çıkıyor." caption="Sentetik örnek (gerçek tesis verisi değildir). Sabah açığını küçültmek için yapılan kör kesinti, erime sonrası öğle saatlerinde fazla üretim yaratır." /%}

Bu sentetik günde hava tahmini 08:00–16:00 arasında toplam **40,0 MWh** bekliyor. Dünkü kar nedeniyle planı ve teklifi körlemesine {example:blindCutShare} düşürdüğünüzde toplam **20,0 MWh** yazarsınız.

Ertesi sabah 08:00–10:00 arasında kar panelleri tutar; üretim toplam 1,0 MWh'te kalır. Saat 10:00'dan sonra erime hızlanır ve santral gün sonunda **34,0 MWh** üretir.

- **Hava tahmininde** sabah saatlerinde toplam 6,0 MWh açık çıkar; öğleden sonra sapma sıfırdır.
- **Kör {example:blindCutShare} kesintide** sabah açığı 3,0 MWh azalır. Buna karşılık 10:00–16:00 arasında **16,0 MWh** beklenmedik fazla üretim oluşur.
- Saatlik toplam mutlak sapma 6,0 MWh'ten **18,0 MWh'e** çıkar.

Sahada karın ne zaman kayacağını eğim, takip açısı, rüzgâr, sıcaklık ve mekanik temizlik belirler. Kanıtlı erime veya temizlik bilgisi olmadan günü tek oranla kesmeyin. Belirsiz saatleri gün içinde GİP ve KGÜP kapılarında yönetin.

## Satış, KGÜP ve KÜPST kararını ayrı yönetin {% #satis-ve-plan %}

Kış sabahı iki farklı maliyeti birbirine karıştırmayın. Biri satış pozisyonuna, diğeri üretim planına bakar.

- **Satış ve dengesizlik:** [Enerji dengesizliği](/tr/rehber/enerji-dengesizligi/) gerçekleşen net üretim ile sattığınız miktar arasındaki farktır ve toleransı yoktur. Sistemin açık verdiği soğuk saatlerde eksik üretim pahalıya mal olur. Erime günündeki beklenmedik fazla üretim ise düşük fiyattan uzlaşır.
- **KGÜP ve KÜPST:** [KÜPST](/tr/hesapla/kupst/) gerçekleşen üretim ile düzeltilmiş üretim planı arasındaki farktan doğar. Depolamasız lisanslı GES'te {rule:kupst.tolerance.licensed} tolerans vardır. Bu bandı aşan hem eksik hem fazla sapma bedel yazar.

**KGÜP'ü aşağı çekmek satış açığınızı kapatmaz.** Yalnız KÜPST hesabına giren planı değiştirir. Satış pozisyonunu düzeltmek için kapı kapanmadan GİP'te işlem yapın. İkisinin ayrımı [dengesizlik ve KÜPST farkı](/tr/rehber/enerji-dengesizligi/#kupst-farki) bölümünde anlatılır.

{% source rule="kupst.tolerance.licensed" /%}
{% source doc="consolidatedDuy" article="madde 69/1, 71/3, 110 ve 111" /%}

## Aynı gün sayaç verisi ve geçici sıfır uyarısı {% #sayac-ve-gecici-sifir %}

Kış sabahı dış bir portalda sıfır görmek, santralin durduğunu tek başına kanıtlamaz. EPİAŞ Şeffaflık Platformundaki gerçek zamanlı üretim verisi geçicidir. Haberleşme gecikmesi nedeniyle ilk okumada sıfır görünen saatler sonradan pozitife dönebilir.

14968 sayılı Kurul Kararı eki listede (sıra 66) santral bazında saatlik üretim verisi yer alır. Bu verinin 1 Ocak 2027'den itibaren teslim günü (G) yayımlanması öngörülür. Yine de bu takvim, verinin {rule:market.dayAheadOfferClose} GÖP kapısından önce eksiksiz ulaşacağını garanti etmez.

Kar veya sis şüphesinde dış portala değil, kendi inverter sisteminize ve saha kamerasına bakın. Trafo köşkü sayacını da kontrol edin. Santral çalışıyorken sıfır yazan saatleri ayrıca not alın.

Yanlış sıfırları arıza ya da kar sanıp bırakırsanız sonraki günlerin tahmin eğitimi bozulur. Pyracast'ın bu saatleri nasıl ayırdığı [doğruluk ve duruş rehberinde](/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/#duruslar-ve-sinirlar) yer alır.

{% source doc="epiasTransparencyDataListDecision" article="ek liste, sıra 66" /%}
{% source doc="transparencyRegulation" article="madde 7/6 ve 8" /%}

## Saha ekibi ile ticaret masası için kış notları {% #kis-kontrol-listesi %}

Kış günlerinde aynı hatayı tekrarlamamak için saha ve masa arasında dört net kural koyun.

- **Temizlik saatini önceden paylaşın:** Panel temizliği planlandıysa başlama ve bitiş saatini masaya bildirin. Bu bilgiyi {rule:market.dayAheadOfferClose} GÖP veya {rule:plan.firstNotice} KGÜP öncesi iletin.
- **Arızayı karla karıştırmayın:** İnverter veya köşk arızasında etkilenen AC gücü MW ayırın. Toplayıcı ve [DBP bildirimini](/tr/rehber/kgup/#dbp) ayrıca işletin.
- **Şebeke sınırını MW kaydedin:** TEİAŞ talimatı veya dağıtım kısıtı varsa bağlantı sınırını yazılı tutun. Sınırın kalkacağı saati de ekleyin.
- **Yanlış sıfırları işaretleyin:** Haberleşme kopukluğunda sayacın sıfır yazdığı saatleri not alın. Böylece geçmiş gün kıyası ve sonraki tahminler bozulmaz.

---

Yarının saatlik tahminini kapı saatlerinden önce görmek isterseniz [ana sayfadan](/tr/) ücretsiz deneme başlatın veya [bize ulaşın](/tr/contact/).
