---
title: "Güneş üretim tahminini nasıl ölçüyoruz?"
heading: "Tahmin doğruluğunu"
headingAccent: "nasıl ölçüyoruz?"
description: "Güneş tahmininin hatasını nasıl ölçüyoruz? Sabah saatinde sabitlenen tahmin, gündüz saatleri, duruşlar, sonradan hesaplanan günler ve kör deneme."
market: TR
language: tr
published: "2026-12-29"
updated: "2026-12-30"
checked: "2026-12-30"
sources:
  - epiasDayAheadProcess
  - consolidatedDuy
  - epiasIntradayGate
  - energyBenchMethodology
  - ieaWindTask36Part2
cover:
  url: "/guides/tahmin-dogruluk-kapak-1344.jpg"
  alt: "Güneş üretim tahminini ölçme: bulut gölgesi, gün ışığı hatası ve kesim saati."
topic:
  id: "tahmin-dogrulugu"
  title: "Tahmin doğruluğu ve yöntem"
questions:
  - question: "Güneş üretim tahmininde {example:vendorClaim} doğruluk iddiası neden yanıltır?"
    type: "Doğruluk rehberi"
  - question: "Pyracast doğruluğu nasıl ölçer, Karşılaştırma ekranı hangi tahmini gösterir?"
    type: "Yöntem"
    anchor: "gecmis-gunler"
  - question: "Tahmin sağlayıcılarını canlı kör denemede nasıl kıyaslarsınız?"
    type: "Kör deneme"
    anchor: "kor-deneme"
next:
  question: "KGÜP saat kaça kadar bildirilir ve ne zaman düzeltilir?"
  href: "/tr/rehber/kgup/"
examples:
  vendorClaim:
    value: 0.95
    unit: ratio
  dilutedNmae:
    value: 0.05
    unit: ratio
  daylightCapNmae:
    value: 0.12
    unit: ratio
  daylightProdShare:
    value: 0.24
    unit: ratio
  clearDayShare:
    value: 0.04
    unit: ratio
  clearDayCapNmae:
    value: 0.024
    unit: ratio
  cloudyCapNmae:
    value: 0.15
    unit: ratio
  cloudyProdShare:
    value: 0.30
    unit: ratio
  cloudyNightDiluted:
    value: 0.055
    unit: ratio
---

Güneş tahminini yalnız gündüz saatlerinde ölçeriz. Geceyi de katarsanız hata olduğundan küçük görünür. Doğruluk puanı yayımlarken her teslim günü için tek bir tahmin sayarız. Onu ilan ettiğimiz sabah saatinde, gerçek üretim daha bilinmezken sabitleriz.

Örnek bir 10 MW (AC) santral günde 10 saat üretsin, 14 saat sıfır versin. Saatlik mutlak hataların toplamı 12 MWh olsun. Yalnız 10 gündüz saatinde hata saatte 1,2 MWh eder. Aynı sapmayı 24 saate bölüp 10 MW güce oranlarsanız {example:dilutedNmae} görünür. Piyasadaki {example:vendorClaim} iddiaları gece saatleri, geç gelen hava verisi veya çıkarılan zor günlerle şişirilebilir.

## {example:vendorClaim} doğruluk iddiası neden yanıltır? {% #neden-yaniltir %}

Tek bir yüzde gördüğünüzde önce neyin neye bölündüğünü sorun. Hatayı küçük gösteren üç alışkanlık vardır:

- **Geceyi hesaba katmak:** Karanlıkta tahmin de üretim de sıfırdır. Yukarıdaki 12 MWh sapma, 24 saate yayılınca kurulu güce göre {example:dilutedNmae} görünür. Yalnız 10 gün ışığı saatinde bu oran {example:daylightCapNmae} olur. Santral o gün 50 MWh ürettiyse üretime göre hata {example:daylightProdShare} çıkar.
- **Sonradan gelen havayı kullanmak:** Test, bir gün önceki tahmin yerine teslim gününün güncel havasıyla yapılmış olabilir. Teklif verirken o veri elinizde yoktu.
- **Zor günleri atmak:** Ani bulut, sis ve kar günleri çıkarılınca ortalama iyileşir. Oysa dengesizlik ve [KÜPST](/tr/hesapla/kupst/) riski o saatlerde büyür.

{% note text="Tek bir yüzdeye bakarak sağlayıcı seçmeyin. Paydada kaç saat olduğunu, kesim saatini ve çıkarılan gün sayısını yazılı isteyin." /%}

## Hangi ölçü neyi gösterir? {% #hangi-olcu %}

Üç ölçüyü yan yana okuyun. Hepsi saatlik mutlak sapmadan (|tahmin − gerçekleşen|) çıkar. MAE ortalama mutlak hatadır; nMAE onun kapasiteye bölünmüş hâlidir.

| Ölçü | Hesap | Ne zaman yarar? |
| --- | --- | --- |
| **Gün ışığı MAE (MWh/saat)** | ∑ \|tahmin − gerçekleşen\| / puanlanan gün ışığı saati | Saatte ortalama kaç MWh şaştığınızı görürsünüz. |
| **Kurulu güce göre gün ışığı nMAE** | Gün ışığı MAE / kapasite (MW, AC veya bağlantı sınırı) | Farklı büyüklükteki santralleri aynı ölçekte kıyaslarsınız. |
| **Üretime göre hata payı** | ∑ \|tahmin − gerçekleşen\| / ∑ gerçekleşen | Sapmanın toplam üretime oranını görürsünüz. |

Üretim azken aynı MWh sapma, üretime göre daha büyük yüzde verir. Kapasiteye göre verilen yüzdede de paydayı sorun: AC inverter gücü mü, bağlantı sınırı mı, DC panel gücü mü?

Bağlı KGÜP yoksa Pyracast ortalama hatayı (MAE) ve hata payını birlikte gösterir. Uygun 15 dakikalık santrallerde çeyrek saat başına da hesaplar. Puanlanan üretim sıfırsa veya çok düşükse hata payı göstermez.

[EnergyBench yöntemi](https://energybench.live/methodology.html) de Avrupa elektrik piyasalarında modelleri aynı teslim günü ve ortak kesim saatiyle, MAE dâhil ölçülerle kıyaslar.

{% source doc="energyBenchMethodology" article="1 The task ve 3 Scores" /%}

## Örnek iki gün: açık gün ve ani bulut günü {% #ornek-gun %}

Aşağıda sentetik bir 10 MW (AC) santralin iki günü var: biri açık, biri ani bulutlu. İkisinde de gün ışığı 07:00–17:00 arasındadır.

{% image src="ornek-gun-tahmin-anatomisi.svg" alt="Sentetik 10 MW AC güneş santralinde açık gün ve ani bulut günü karşılaştırması. Açık günde 10 puanlanan saatte MAE 0,24 MWh/saat ve hata payı {example:clearDayShare}; ani bulutlu günde 8 puanlanan saatte MAE 1,50 MWh/saat ve hata payı {example:cloudyProdShare}, 14:00-16:00 kısıt işaretli duruş aralığı puandan ayrı." caption="Sentetik 10 MW (AC) santral. Gece saatleri puana girmez; 14:00–16:00 kısıt işaretli saatler puandan ayrıdır." /%}

- **Açık günde (A)** 10 puanlanan saatte üretim 60 MWh, mutlak sapma 2,4 MWh'tir. Gün ışığı MAE 0,24 MWh/saat olur: kurulu güce göre {example:clearDayCapNmae}, üretime göre {example:clearDayShare}.
- **Ani bulutlu günde (B)** 8 puanlanan saatte üretim 40 MWh, sapma 12 MWh olur. MAE 1,50 MWh/saat çıkar: kurulu güce göre {example:cloudyCapNmae}, üretime göre {example:cloudyProdShare}. Sayaç 14:00–16:00 arasını kısıtlı işaretlediği için o iki saat puana girmez.

B gününe 14 gece saatini katarsanız 22 saatlik MAE 0,55 MWh/saat ({example:cloudyNightDiluted}) görünür. İki kısıtlı saat çıkarılmasaydı 10 saatlik MAE 2,24 MWh/saat olurdu. Gün aynı gün; sonucu hangi saatleri saydığınız belirler.

## Yayımlanan puan, Karşılaştırma ve geçmiş günler {% #gecmis-gunler %}

Üç durumu ayrı tutarız:

- **Yayımlanan doğruluk puanı:** Bir puan yayımlarken her teslim günü için tek bir canlı tahmini sayarız. Bu, ilan ettiğimiz sabah saatinde, örneğin 09:00'da elde olan tahmindir. Gerçek üretim o anda bilinmez. Sonradan hesaplanan günler bu puana girmez.
- **Karşılaştırma ekranı:** Otomatik görünüm, puanlanan saatlerin tümünü kapsayan sabah tahminlerine bakar. Aralarından toplam mutlak hatası en düşük olanı gösterir. Yani bu seçim üretim belli olduktan sonra yapılır. Ölçüm yoksa veya hatalar eşitse en yenisi görünür. Belirli bir saatte elinizde hangi tahminin olduğunu görmek için o saati seçin.
- **Sonradan hesaplanan günler:** Uygun bir canlı tahmin yoksa ve veri yetiyorsa günü sonradan hesaplarız. Santrali yeni bağladığınızda eski günler böyledir. Bu hesaba yalnız bir önceki sabahın tahmin saatine kadar yayımlanmış hava tahminleri girer. Üretime en yakın kaydı hiçbir zaman seçmeyiz: güncel sabah saatinin kaydını, o yoksa en son hesaplananı gösteririz. Ekranda günün sonradan hesaplandığını görürsünüz.

Teslimden önceki günün sabah tahmini iki şartı sağlıyorsa özgün kaydını koruruz. Teslim gününün ilk ışığından önce çıkmış olmalı. Güncel yöntemle üretilmiş olmalı, geçici yedek olmamalı. Yine de sonradan girilen duruş, kapasite veya sayaç düzeltmeleri ekrandaki değerleri değiştirebilir. Teklif anındaki tahmini birebir sınamak için kapı saatinde sakladığınız dosyayı kullanın.

## Hesaba hangi saatler ve veriler girer? {% #saatler-ve-veriler %}

Yalnız gün ışığı saatlerini puanlarız. Gün doğumu ve batımı santral koordinatlarından astronomik olarak hesaplanır. Gün ışığına kısmen denk gelen sınır saatleri sayılır, gece saatleri sayılmaz. Eksik sayaç verisinin yerine sıfır yazmaz, o saati puandan düşeriz.

Model, iki gün geriden gelen sayaç verisiyle öğrenir. Örneğin 20 Aralık tahmini en son 18 Aralık verisini kullanır. Yeni santralde üç eşik vardır:

- İlk canlı tahmin için, her birinde en az üç uygun saat olan 7 gün gerekir. Toplamda 40 gün ışığı saati de birikmiş olmalıdır.
- Geçmiş 14 günden azsa tahmin geçici olarak işaretlenir.
- Eksik geçmiş günlerin otomatik hesabı 60 kullanılabilir üretim gününden sonra başlar.

Türkiye'de gün öncesi piyasası (GÖP) olağan olarak bir gün önce {rule:market.dayAheadOfferClose}'da kapanır. İlk KGÜP {rule:plan.firstNotice}'a kadar bildirilir. PYS erişimi olmayan katılımcı planını BYTM'ye {rule:plan.firstNoticeWithoutAccess}'a kadar verir.

Resmî KGÜP bağlantılı lisanslı santrallerde Karşılaştırma, {rule:plan.firstNotice}'dan önce çıkan tahmini ilk KGÜP ile eşler. Yalnız ortak gün ışığı saatlerine bakar. Ortak saat yoksa sayaçla önce tahmini, o da yoksa KGÜP'ü karşılaştırır. {rule:plan.firstNotice} ve sonrasında çıkan yeni tahminler KGÜP ile kıyaslanmaz. Önceki canlı tahmine sonradan girilen duruş düzeltmeleri ise karşılaştırmaya yansıyabilir.

{% source rule="market.dayAheadOfferClose" /%}
{% source rule="plan.firstNotice" /%}
{% source rule="plan.firstNoticeWithoutAccess" /%}

## Duruşlar, şebeke kısıtı ve tahminin sınırları {% #duruslar-ve-sinirlar %}

Santralin durduğu saati hava hatası saymak hem değerlendirmeyi hem öğrenmeyi bozar:

- **Kısıtlı sayaç okuması:** Tek bir çeyrek bile kısıtlı işaretliyse o saatin tamamı karşılaştırmadan ve eğitimden çıkar.
- **Kayıtlı şebeke sınırı:** Girilen sınır beklenen şebeke verişini düşürür. Saat sırf bu yüzden puan dışı kalmaz; ancak net veriş hesabında sınıra denk gelen saatlerden öğrenmeyiz.
- **Kayıtlı tam duruş:** Kapsadığı saatlerde tahmin sıfıra iner ve duruş olarak işaretlenir. Geçerli sayaç okuması varsa bu saatler puanlanabilir. Planlı duruşta geçerli üretim varsa üretimi esas alırız.
- **Kayda girmemiş tam duruş:** Gündüz duruşu sayaç ve uydu verisiyle kanıtlanırsa nedenini sorabiliriz. Soru en erken ertesi gün, yalnız son yedi günün yanıtlanmamış duruşları için gelir. Sayaç yalnız güneş üretimini ölçüyorsa kanıtlı duruş saatleri üretim başlayınca eğitimden çıkar.
- **Yanlış sıfırlar:** Sayaç arızası sıfır yazdırmışsa *"santral çalışıyordu"* yanıtını verin. O saatler eksik veri sayılır. Kayıtlı duruş veya kısıt yoksa eğitimden ve hata hesabından çıkar.

Plansız inverter veya kesici açması, son dakika TEİAŞ kısıt talimatı ve kayda girmeyen panel yıkaması önceden bilinemez. Dar alanlı sis ve panelde uzun kalan kar da hava modellerince zor yakalanır.

Arıza veya bakım çıkarsa satışı GİP'te teslime {rule:plan.intradayGateBeforeDelivery} kalana kadar düzeltebilirsiniz. TEİAŞ talimatı veya kısıtı yoksa KGÜP'ü teslime {rule:plan.frozenBeforeDelivery} kalana kadar güncelleyebilirsiniz. Ayrıntı: [dengesizlik ve KÜPST farkı](/tr/rehber/enerji-dengesizligi/#kupst-farki).

{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="plan.frozenBeforeDelivery" /%}

## Canlı kör deneme nasıl kurulur? {% #kor-deneme %}

Tahmin hizmetini satın almadan önce sağlayıcıyı kendi santralinizde canlı bir kör denemeyle sınayın. Başlangıç için 30 takvim günü pratik bir süredir. Açık, bulutlu ve üretimin hızla değiştiği günleri yeterince görmediyseniz denemeyi uzatın.

Aşağıdaki kurallarda [EnergyBench](https://energybench.live/methodology.html) kesim disiplininden yararlandık. Deneme önerileri için de [IEA Wind Task 36 Bölüm 2](https://iea-wind.org/wp-content/uploads/2022/06/IEAWind_Task36_Recommended_Practice_Part2_2nd_Edition_public.pdf) belgesine baktık.

1. **Aynı santral, aynı dönem:** Sağlayıcıları farklı aylarda veya farklı sahalarda kıyaslamayın. Herkes aynı gün başlasın, aynı gün bitirsin.
2. **Tek ortak kesim saati:** Bütün sağlayıcılar yarının tahminini aynı kapıdan önce teslim etsin. Kapıyı baştan seçin: ya {rule:market.dayAheadOfferClose} GÖP ya {rule:plan.firstNotice} KGÜP. Dosyaları kapı anında siz arşivleyin. Geç gelen veya sonradan yenilenen tahmini puana almayın.
3. **Eğitim ayrı, deneme ayrı:** Geçmiş üretim verisini deneme başlamadan paylaşın. Deneme günleri canlı tahmin edilsin, kimse sonucu önceden görmesin.
4. **Herkes için aynı saatler:** Bir sağlayıcı zor bir günde tahmin göndermezse o günü herkesin puanından çıkarın. Kimin kaç gün göndermediğini ve teslim oranını ayrıca yazın. Kısıtlı ve arızalı saatlerin kuralını baştan koyun, herkese aynısını uygulayın.
5. **En kötü günler:** Dönem ortalamasıyla yetinmeyin. En çok sapılan birkaç günün saatlik hatalarını yan yana koyun. Tahminlerin hangi saatlerde ayrıştığını orada görürsünüz.
6. **Kesinleşmiş ve uyumlu sayaç:** EPİAŞ'ın gerçek zamanlı üretim verisi geçicidir. Son kıyası uzlaştırmaya esas veriş miktarı (UEVM) veya doğrulanmış sayaçla yapın. Net şebeke verişiyle inverter çıkışını karıştırmayın.

**İnverter çıkışı ve net veriş farkı (örnek saat):**

- İnverter AC üretimi: **8 MWh**
- Tesis içi öz tüketim (yardımcı yükler dâhil): **3 MWh**
- Basitleştirilmiş şebekeye net veriş (trafo ve kablo kayıpları hariç): **5 MWh**

Bu saatte 5 MWh net veriş tahminini 8 MWh'lik inverter kaydıyla kıyaslarsanız yapay bir **3 MWh** hata çıkar. Sağlayıcıları aynı sayaç noktasına göre ölçün.

{% source doc="energyBenchMethodology" article="1 The task — Why gate-aligned?" /%}
{% source doc="ieaWindTask36Part2" article="Section 2.4, Section 3.1.1 ve Chapter 5 (Best Practices, s. 25–27)" /%}

---

Yarının tahminini kendi planınızla yan yana görmek için [ana sayfadan](/tr/) hesap açın veya [bize ulaşın](/tr/contact/).
