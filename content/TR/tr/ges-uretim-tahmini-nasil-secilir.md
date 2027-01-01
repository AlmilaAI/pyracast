---
title: "GES üretim tahmini nasıl seçilir? 30 günlük deneme rehberi"
heading: "GES üretim tahmini"
headingAccent: "nasıl seçilir?"
description: "İki ya da üç GES tahmin sağlayıcısını 30 günde adil kıyaslayın: hata ölçüleri, KÜPST ve dengesizlik maliyeti, sorulacak sorular ve kontrol listesi."
market: TR
language: tr
published: "2027-01-01"
updated: "2027-01-01"
checked: "2027-01-01"
sources:
  - epiasDayAheadProcess
  - consolidatedDuy
  - amendment2024
  - amendment2025
  - amendmentDecember2025
  - deviationDecision
  - imbalanceCoefficientsDecision
  - energyBenchMethodology
  - ieaWindTask36Part2
topic:
  id: "tahmin-dogrulugu"
  title: "Tahmin doğruluğu ve yöntem"
questions:
  - question: "GES üretim tahmini sağlayıcısı nasıl seçilir?"
    type: "Seçim rehberi"
  - question: "Tahmin firmasına sözleşme öncesi hangi sorular sorulmalı?"
    type: "Soru tablosu"
    anchor: "ne-sormali"
  - question: "30 günlük adil deneme için kopyalanabilir kontrol listesi"
    type: "Kontrol listesi"
    anchor: "kontrol-listesi"
next:
  question: "Güneş üretim tahminini nasıl ölçüyoruz?"
  href: "/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/"
observations:
  benchmark:
    from: "2026-04-04"
    until: "2026-11-30"
    allCapModel:
      value: 0.0659
      unit: ratio
    allCapKgup:
      value: 0.0856
      unit: ratio
    allProdModel:
      value: 0.1507
      unit: ratio
    allProdKgup:
      value: 0.1784
      unit: ratio
    yekCapModel:
      value: 0.0654
      unit: ratio
    yekCapKgup:
      value: 0.0887
      unit: ratio
    yekProdModel: "%14,40"
    yekProdKgup:
      value: 0.1866
      unit: ratio
    otherCapModel:
      value: 0.0669
      unit: ratio
    otherCapKgup:
      value: 0.0802
      unit: ratio
    otherProdModel:
      value: 0.1538
      unit: ratio
    otherProdKgup:
      value: 0.1747
      unit: ratio
---

Lisanslı güneş santrali işleten şirketlerde adaylara aynı santrali, aynı saatlerde, plan kapısından önce tahmin ettirin. Sonra toleransı aşan sapmayı ve bunun TL maliyetini saat saat toplayın. Tam aylar üzerinden toplam maliyeti ve hatayı en küçük veren sağlayıcıyı seçin.

## Hangi hata ölçüsüne bakmalı, neden? {% #hangi-hata-olcusu %}

İki oran farklı şeyler söyler; ikisine de birlikte bakın. Yalnız gündüz saatlerini sayın, gece saatlerini paydaya koymayın.

- **AC kurulu güce oranla hata:** Saatlik ortalama mutlak sapmanın santralin AC gücüne bölümüdür. Farklı büyüklükteki santralleri aynı ölçekte kıyaslamanızı sağlar.
- **Toplam üretime oranla hata:** Toplam mutlak sapmanın toplam gerçekleşen üretime bölümüdür. Bulutlu ve düşük üretimli aylarda aynı MWh sapma daha büyük yüzde verir.

Tek başına yüzde, faturadaki yükü anlatmaz. Plan sapma toleransını ve TL bedelini ayrıca hesaplayın.

Bireysel depolamasız lisanslı bir GES'te [KÜPST](/tr/hesapla/kupst/) toleransı {rule:kupst.tolerance.licensed}'dir. Bu bandı aşan sapma; PTF, SMF ve {rule:kupst.priceFloor} tabanının en yükseğiyle ve {rule:kupst.coefficient.licensed} katsayısıyla çarpılır. O ay en az {rule:kupst.manyFaults} arıza kaydı girilirse katsayı {rule:kupst.coefficient.licensedManyFaults}'e çıkar.

[Enerji dengesizliği](/tr/rehber/enerji-dengesizligi/) satışla gerçekleşen net üretim arasındaki farkın tamamına yazar, toleransı yoktur. Sistem açığında eksik üretime {rule:imbalance.k.deficit} ek bedel, sistem fazlasında fazla üretime {rule:imbalance.l.surplus} kesinti uygulanır. Ters yönde veya sistem dengedeyken oran {rule:imbalance.k.surplus}'tür.

Bu yüzden iki sağlayıcı aynı ortalama MWh hatayı verse bile yüksek fiyatlı saatlerde şaşan taraf daha pahalıdır. Denemede hem MWh sapmasını hem gerçekleşen PTF ve SMF ile çıkan TL farkını toplayın.

{% source rule="kupst.tolerance.licensed" /%}
{% source rule="kupst.priceFloor" /%}
{% source rule="imbalance.k.deficit" /%}
{% source doc="deviationDecision" article="madde 1–3" /%}
{% source doc="consolidatedDuy" article="madde 110–111" /%}

## Adil bir deneme nasıl kurulur? {% #adil-deneme %}

İki veya üç sağlayıcıyı kendi santralinizde canlı kıyaslayın. Sonucun tartışmasız olması için beş kuralı deneme başlamadan yazılı koyun.

1. **Kesim saatinden önce zaman damgası:** Ortak bir kapı seçin. GÖP teklifi için {rule:market.dayAheadOfferClose}, ilk KGÜP için {rule:plan.firstNotice} öncesini esas alın. Tahmin dosyalarını kapı anında siz arşivleyin; geç gelen veya sonradan yenilenen dosyayı puana almayın.
2. **Herkes için aynı saatler:** Yalnız gündüz saatlerini puanlayın. Bir sağlayıcı bir gün tahmin göndermediyse o günü ortak ortalamadan herkes için çıkarın. Eksik gün sayısını yan tabloda ayrıca gösterin.
3. **Duruş ve kısıt herkese aynı işlenir:** Arıza, planlı bakım, TEİAŞ kısıtı ve eksik sayaç saatlerini tek kuralla ayırın. Kıyası inverter çıkışıyla değil, kesinleşmiş UEVM veya doğrulanmış net şebeke verişiyle yapın.
4. **Hiçbir gün seçilip atılmaz:** Zor günleri dönem dışına itmeyin. Genel ortalamaya ek olarak en çok sapılan günlerin saatlik hatalarını yan yana inceleyin.
5. **Açık ve bozuk hava birlikte görülür:** Yalnız güneşli günlerde bütün modeller birbirine yakın çıkar. Asıl fark parçalı bulut, sis ve ani hava geçişinde ortaya çıkar.

{% source rule="market.dayAheadOfferClose" /%}
{% source rule="plan.firstNotice" /%}
{% source doc="energyBenchMethodology" article="1 The task — Why gate-aligned?" /%}
{% source doc="ieaWindTask36Part2" article="Section 2.4, Section 3.1.1 ve Chapter 5" /%}

## Deneme ne kadar sürmeli? {% #ne-kadar-surmeli %}

Başlangıç için 30 takvim günü, tercihen tam bir uzlaştırma ayı pratik bir süredir. Ay bitince kesinleşmiş EPİAŞ üretim verisi ve uzlaştırma fiyatlarıyla TL maliyetini kapatabilirsiniz.

Deneme boyunca hava hep açık ve tekdüze geçtiyse karar vermeyin. Bulutlu ve ani değişimli günleri görene kadar süreyi bir ay daha uzatın. Seçilmiş birkaç iyi haftaya değil, tam aylara bakarak karar verin.

## Tahmin firmasına ne sormalı? {% #ne-sormali %}

Denemeye başlamadan önce adaylara aynı dokuz soruyu yazılı gönderin. Yanıtları yan yana koyduğunuzda kimin ölçülebilir çalıştığı hızla görülür.

| Konu | Sorulacak soru | İyi yanıt nasıl görünür? |
| --- | --- | --- |
| **Zaman damgası** | Tahminler kesim saatinden önce zaman damgasıyla mı kayda giriyor? | Gönderim anı değişmez biçimde saklanır; kesim sonrası yenileme puana girmez. |
| **Geçmiş sonuçlar** | Yayımlanan sonuçlarda zayıf ve bulutlu aylar da var mı? | Yalnız yaz ortalaması değil, tüm ayların dökümü ve zor aylar birlikte gösterilir. |
| **Duruş ve kısıt** | Planlı bakım, arıza ve kısıt saatleri nasıl işleniyor? | Planlı duruş tahmine girer; kısıtlı ve arızalı saatler hata hesabından aynı kuralla ayrılır. |
| **Kar ve kış** | Kar örtüsü ve erime günlerinde model nasıl davranıyor? | Modelin sınırı açıkça anlatılır; saha bilgisi [kış karar akışına](/tr/rehber/ges-kar-yagisi-ve-kis-tahmini/) uyumla işlenir. |
| **Santral sayısı** | Paylaşılan doğruluk rakamı kaç santralden geliyor? | Santral sayısı, tarih aralığı ve seçim ölçütü rakamın hemen yanında yazar. |
| **Yeniden sayım** | Sonuçları başka biri yeniden hesaplayabilir mi? | Ham tahminler, kesim saati ve yöntem açıktır; ekibiniz hesabı doğrulayabilir. |
| **Fiyat** | Ücret neye göre hesaplanıyor, ek bedel var mı? | MW veya santral başına tarife açıktır; kurulum, destek ve kullanıcı kapsamı yazılıdır. |
| **Teslim biçimi** | Tahmin nasıl ve saat kaçta ulaşıyor? | E-posta, Excel, portal veya API akışı kesimden önce gelir; [şablonunuza](/tr/hesapla/tahmin-dosyasi/) uyar. |
| **Çıkış koşulu** | Sözleşmeyi sonlandırmak istersek süreç nasıl işler? | Fesih bildirimi, yenileme şartı ve veri silme takvimi sözleşmede nettir. |

## Hangi rakamlar yanıltır, nasıl anlaşılır? {% #yaniltici-rakamlar %}

Tek bir yüksek yüzde gördüğünüzde rakamın arkasındaki dört ayrıntıyı hemen kontrol edin.

- **Gece saatlerini katmak:** Karanlıkta üretim de tahmin de sıfırdır. Hatayı 24 saate bölmek, yalnız gündüz saatlerine göre oranı olduğundan çok küçük gösterir.
- **DC güce bölmek:** AC güç veya bağlantı sınırı yerine daha yüksek DC panel gücünü paydaya koymak yüzdeyi düşürür.
- **Sonradan gelen havayla hesap:** Bir gün önceki hava tahmini yerine teslim gününün havasıyla yapılan test gerçek kesimi yansıtmaz.
- **Zor günleri elemek:** Bulutlu, sisli veya karlı günleri atmak ortalamayı parlatır; oysa maliyet o saatlerde büyür.

{% note text="Paydada kaç gündüz saati olduğunu, kesim saatini, ölçülen santral sayısını ve çıkarılan günleri yazılı görmeden hiçbir yüzdeyi kıyaslamayın." /%}

Örnek açık ve bulutlu gün hesaplarını [tahmin doğruluğunu nasıl ölçüyoruz](/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/) rehberinde görebilirsiniz.

## Pyracast'ın ölçümü ve 30 günlük kör deneme {% #pyracast-olcumu %}

Lisanslı güneş santrali işleten şirketler için yayımladığımız [KGÜP tahmini doğruluğu](https://pyracast.app/tr/kgup-tahmini-dogrulugu/) sayfasında tek tek ayları gösteriyoruz. Saatlik üretimi yayımlanan 58 lisanslı güneş santralinden verisi ve ilk KGÜP'ü karşılaştırmaya yeten 49'u ölçüldü. Toplayıcıların bildirdiği KGÜP'ler de kapsamdadır.

{obs:benchmark.period} dönemi, gündüz saatlerinde ortalama hata (model tahmini / ilk KGÜP):

| Grup | Santral | AC güce oranla | Toplam üretime oranla | Model daha yakın |
| --- | ---: | ---: | ---: | ---: |
| **YEKDEM** (2026 nihai YEK listesi) | 31 | {obs:benchmark.yekCapModel} / {obs:benchmark.yekCapKgup} | {obs:benchmark.yekProdModel} / {obs:benchmark.yekProdKgup} | 31/31 |
| **Diğer** (listede olmayanlar) | 18 | {obs:benchmark.otherCapModel} / {obs:benchmark.otherCapKgup} | {obs:benchmark.otherProdModel} / {obs:benchmark.otherProdKgup} | 17/18 |
| **Tümü** | 49 | {obs:benchmark.allCapModel} / {obs:benchmark.allCapKgup} | {obs:benchmark.allProdModel} / {obs:benchmark.allProdKgup} | 48/49 |

- **Model tahmini:** Bugünkü modelimiz o gün çalışsaydı ne tahmin ederdi? Bir gün önceki hava tahminleri ve önceki günlerin üretimiyle hesaplandı.
- **İlk KGÜP:** Santral için bildirilen ilk üretim programı. Sonraki güncellemeler sayılmadı.

Veri: EPİAŞ Şeffaflık Platformu. Hesap: Pyracast, 1 Ocak 2027. Aylara göre döküm, zayıf aylar dâhil, aynı sayfada açıktır.

Kendi santralinizde sınamak için [30 günlük kör deneme](https://pyracast.app/tr/30-gun-deneme/) sayfasındaki Excel dosyasını indirebilirsiniz. Mevcut tahmininizle Pyracast tahminini kendi dosyanızda saatine göre yapıştırırsınız; veri paylaşmazsınız. İki tahminin de aynı kesim saatinden önce elinizde olan hâlini kullanın.

## Denemeye başlamadan kontrol listesi {% #kontrol-listesi %}

Aşağıdaki listeyi kopyalayıp deneme davetine ve karar tablonuza ekleyebilirsiniz.

1. Deneme tarihlerini ve en az 30 günlük tam ay kapsamını belirleyin.
2. Tek kesim saati seçin ({rule:market.dayAheadOfferClose} GÖP veya {rule:plan.firstNotice} KGÜP) ve dosyaları kapı anında arşivleyin.
3. Eğitim için geçmiş üretim verisini tüm adaylara aynı gün ve aynı kapsamda verin.
4. Duruş, bakım, kısıt ve eksik sayaç saatleri için ortak eleme kuralını baştan yazın.
5. Hesap paydasını netleştirin: yalnız gündüz saatleri, AC kurulu güç ve toplam üretim.
6. Karşılaştırmayı kesinleşmiş UEVM veya doğrulanmış net şebeke verişiyle kapatın.
7. MWh sapmasının yanına KÜPST ve dengesizlik TL tutarını ekleyin; en kötü günleri ayrıca inceleyin.
8. Sözleşme öncesi dokuz sorunun yanıtlarını yazılı alın.

---

30 günlük kör deneme başlatmak için [iletişim sayfasından](/tr/iletisim/) yazabilir veya [deneme şablonunu](https://pyracast.app/tr/30-gun-deneme/) indirebilirsiniz.
