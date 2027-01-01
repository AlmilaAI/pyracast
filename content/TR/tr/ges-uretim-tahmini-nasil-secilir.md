---
title: "GES üretim tahmini firması nasıl seçilir? 30 günlük adil deneme"
heading: "GES üretim tahmini firması"
headingAccent: "nasıl seçilir?"
description: "GES üretim tahmini firması seçerken iki ya da üç adayı 30 günde adil karşılaştırın: hata ölçüleri, TL maliyeti, sorulacak sorular ve kontrol listesi."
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
---

Adaylara aynı santrali, aynı saatler için, KGÜP'ün son bildirim saatinden önce tahmin ettirin. Her saatin hatasını ve bu hatanın TL maliyetini toplayın. Tam ayların sonunda toplamı en küçük olan firmayı seçin.

Bu rehber lisanslı güneş santrali işleten şirketler içindir.

## Hangi hata ölçüsüne bakmalı, neden? {% #hangi-hata-olcusu %}

İki oran farklı şeyler söyler; ikisine de birlikte bakın. Yalnız gündüz saatlerini sayın.

- **AC kurulu güce oranla hata:** Saatlik ortalama mutlak sapmanın santralin AC gücüne bölümüdür. Farklı büyüklükteki santralleri aynı ölçekte kıyaslamanızı sağlar.
- **Toplam üretime oranla hata:** Toplam mutlak sapmanın toplam gerçekleşen üretime bölümüdür. Bulutlu ve düşük üretimli aylarda aynı MWh sapma daha büyük yüzde verir.

Yüzde tek başına faturayı anlatmaz. Parayı iki kalem belirler:

**Plan sapması:** Depolaması olmayan lisanslı bir GES'te [KÜPST](/tr/hesapla/kupst/), plandan sapmanın yalnız {rule:kupst.tolerance.licensed} toleransı aşan kısmından hesaplanır. Toleransın içinde kalan hata KÜPST getirmez.

**Dengesizlik:** Net satışla üretim arasındaki farkın tamamı sayılır, tolerans yoktur. Bedeli o saatin PTF ve SMF değerleri belirler. [Dengesizlik nasıl hesaplanır?](/tr/rehber/enerji-dengesizligi/)

Ortalama hatası aynı olan iki tahminden, pahalı saatlerde yanılan size daha çok ödetir. Bu yüzden denemede hem MWh'i hem TL'yi toplayın.

{% source rule="kupst.tolerance.licensed" /%}
{% source doc="deviationDecision" article="madde 1–3" /%}
{% source doc="consolidatedDuy" article="madde 110–111" /%}

## Adil bir deneme nasıl kurulur? {% #adil-deneme %}

İki veya üç sağlayıcıyı kendi santralinizde aynı anda deneyin. Sonuç tartışılmasın diye beş kuralı baştan yazın.

1. **Kesim saatinden önce zaman damgası:** Ortak bir saat seçin: GÖP teklifi için {rule:market.dayAheadOfferClose}, KGÜP için {rule:plan.firstNotice}. O saatte elinizde olan dosyayı siz saklayın. Sonradan gelen ya da yenilenen dosya sayılmaz.
2. **Herkes için aynı saatler:** Yalnız gündüz saatlerini puanlayın. Bir aday bir gün tahmin göndermediyse o günü herkes için çıkarın, eksik gün sayısını ayrıca yazın.
3. **Duruş ve kısıt herkese aynı işlenir:** Arıza, planlı bakım, TEİAŞ kısıtı ve eksik sayaç saatlerini tek kuralla ayırın. Kıyası inverter çıkışıyla değil, kesinleşmiş UEVM veya doğrulanmış net şebeke verişiyle yapın.
4. **Hiçbir gün seçilip atılmaz:** Zor günler de sayılır. En çok yanılınan birkaç güne saat saat ayrıca bakın.
5. **Açık ve bozuk hava birlikte görülür:** Güneşli günlerde bütün tahminler birbirine benzer. Fark parçalı bulutta, siste ve hava aniden değişince görülür.

{% source rule="market.dayAheadOfferClose" /%}
{% source rule="plan.firstNotice" /%}
{% source doc="energyBenchMethodology" article="1 The task — Why gate-aligned?" /%}
{% source doc="ieaWindTask36Part2" article="Section 2.4, Section 3.1.1 ve Chapter 5" /%}

## Deneme ne kadar sürmeli? {% #ne-kadar-surmeli %}

En az 30 gün, tercihen tam bir takvim ayı. Ay bitip üretim verisi kesinleşince TL maliyetini de hesaplayabilirsiniz.

Hava hep açık geçtiyse karar vermeyin, bulutlu günleri de görmek için bir ay daha uzatın. Kararı seçilmiş birkaç iyi haftaya göre değil, tam aylara göre verin.

## Tahmin firmasına ne sormalı? {% #ne-sormali %}

Denemeye başlamadan önce adaylara aynı dokuz soruyu yazılı gönderin. Yanıtları yan yana koyun.

| Konu | Sorulacak soru | İyi yanıt nasıl görünür? |
| --- | --- | --- |
| **Zaman damgası** | Tahminler kesim saatinden önce zaman damgasıyla mı kayda giriyor? | Gönderim anı değiştirilemez biçimde saklanır, sonradan yenilenen tahmin sayılmaz. |
| **Geçmiş sonuçlar** | Sonuçlar bütün ayları kapsıyor mu? | Yalnız yaz ortalaması değil, her ayın sonucu ayrı ayrı gösterilir. |
| **Duruş ve kısıt** | Planlı bakım, arıza ve kısıt saatleri nasıl işleniyor? | Planlı duruş tahmine girer; kısıtlı ve arızalı saatler hata hesabından aynı kuralla ayrılır. |
| **Kar ve kış** | Kar örtüsü ve erime günlerinde model nasıl davranıyor? | Modelin sınırı açıkça anlatılır; sahadan gelen bilgi tahmine işlenir. [Karlı günde ne yapmalı?](/tr/rehber/ges-kar-yagisi-ve-kis-tahmini/) |
| **Santral sayısı** | Paylaşılan doğruluk rakamı kaç santralden geliyor? | Santral sayısı, tarih aralığı ve seçim ölçütü rakamın hemen yanında yazar. |
| **Yeniden sayım** | Sonuçları başka biri yeniden hesaplayabilir mi? | Ham tahminler, kesim saati ve yöntem açıktır; ekibiniz hesabı doğrulayabilir. |
| **Fiyat** | Ücret neye göre hesaplanıyor, ek bedel var mı? | MW veya santral başına tarife açıktır; kurulum, destek ve kullanıcı kapsamı yazılıdır. |
| **Teslim biçimi** | Tahmin nasıl ve saat kaçta ulaşıyor? | Kullandığınız yolla ve [dosya düzeninizde](/tr/hesapla/tahmin-dosyasi/), kesim saatinden önce gelir. |
| **Çıkış koşulu** | Sözleşmeyi sonlandırmak istersek süreç nasıl işler? | Fesih bildirimi, yenileme şartı ve veri silme takvimi sözleşmede nettir. |

## Hangi rakamlar yanıltır, nasıl anlaşılır? {% #yaniltici-rakamlar %}

Bir doğruluk yüzdesi gördüğünüzde dört şeye bakın.

- **Gece saatlerini katmak:** Karanlıkta üretim de tahmin de sıfırdır. Hatayı 24 saate bölmek, yalnız gündüz saatlerine göre oranı olduğundan çok küçük gösterir.
- **DC güce bölmek:** AC güç veya bağlantı sınırı yerine daha yüksek DC panel gücünü paydaya koymak yüzdeyi düşürür.
- **Sonradan gelen havayla hesap:** Bir gün önceki hava tahmini yerine teslim gününün havasıyla yapılan test gerçek kesimi yansıtmaz.
- **Zor günleri elemek:** Bulutlu, sisli veya karlı günleri çıkarmak ortalamayı iyi gösterir, oysa maliyet en çok o günlerde oluşur.

{% note text="Gece saatlerinin sayılıp sayılmadığını, kesim saatini, santral sayısını ve çıkarılan günleri görmeden iki yüzdeyi karşılaştırmayın." /%}

Örnek açık ve bulutlu gün hesaplarını [tahmin doğruluğunu nasıl ölçüyoruz](/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/) rehberinde görebilirsiniz.

## Pyracast'ın ölçümü ve 30 günlük kör deneme {% #pyracast-olcumu %}

Modelimiz 49 lisanslı güneş santralinin 48'inde üretime ilk KGÜP'ten daha yakın. Bunlar, saatlik üretimi yayımlanan ve karşılaştırmaya yetecek verisi olan santraller. Dönem 4 Nisan–30 Kasım 2026, yalnız gündüz saatleri. Hesap, bugünkü modelimiz o gün çalışsaydı ne tahmin ederdi sorusunu yanıtlar. Kaynak EPİAŞ Şeffaflık Platformu'dur.

Her ayın sonucu, iki hata ölçüsü ve santral gruplarıyla birlikte [KGÜP tahmini doğruluğu](https://pyracast.app/tr/kgup-tahmini-dogrulugu/) sayfasında.

Kendi santralinizde görmek için [30 günlük kör deneme](https://pyracast.app/tr/30-gun-deneme/) sayfasındaki Excel dosyasını indirin. Mevcut tahmininizi, Pyracast tahminini ve üretimi yapıştırın. Karşılaştırma sizin dosyanızda yapılır, sonucu yalnız siz görürsünüz. İki tahminin de aynı kesim saatinden önce elinizde olan hâlini kullanın.

## Denemeye başlamadan kontrol listesi {% #kontrol-listesi %}

Listeyi kopyalayıp adaylara gönderebilirsiniz.

1. Deneme tarihlerini ve en az 30 günlük tam ay kapsamını belirleyin.
2. Tek kesim saati seçin ({rule:market.dayAheadOfferClose} GÖP veya {rule:plan.firstNotice} KGÜP) ve o saatte elinizde olan dosyaları saklayın.
3. Eğitim için geçmiş üretim verisini tüm adaylara aynı gün ve aynı kapsamda verin.
4. Duruş, bakım, kısıt ve eksik sayaç saatleri için ortak eleme kuralını baştan yazın.
5. Hesap paydasını netleştirin: yalnız gündüz saatleri, AC kurulu güç ve toplam üretim.
6. Sonucu kesinleşmiş UEVM veya doğrulanmış net şebeke verişiyle hesaplayın.
7. MWh sapmasının yanına KÜPST ve dengesizlik TL tutarını ekleyin; en kötü günleri ayrıca inceleyin.
8. Sözleşme öncesi dokuz sorunun yanıtlarını yazılı alın.

---

Denemeye başlamak için [bize yazın](/tr/iletisim/).
