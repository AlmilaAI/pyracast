---
title: "Güneş üretim tahminini dürüstçe nasıl ölçeriz?"
heading: "Geçmiş günleri"
headingAccent: "nasıl hesaplıyoruz?"
description: "Güneş tahmininde {example:vendorClaim} doğruluk iddiası neden yanıltır? Gün ışığı hatası, kesim saati, duruşlar ve kör deneme kuralları."
market: TR
language: tr
published: "2026-12-29"
updated: "2026-12-29"
checked: "2026-12-29"
sources:
  - epiasDayAheadProcess
  - consolidatedDuy
  - epiasIntradayGate
  - energyBenchMethodology
  - ieaWindTask36Part2
cover:
  url: "/guides/tahmin-dogruluk-kapak-1344.jpg"
  alt: "Güneş üretim tahminini dürüstçe ölçme: bulut gölgesi, gün ışığı hatası ve kesim saati."
topic:
  id: "tahmin-dogrulugu"
  title: "Tahmin doğruluğu ve yöntem"
questions:
  - question: "Güneş üretim tahmininde {example:vendorClaim} doğruluk iddiası neden yanıltır?"
    type: "Doğruluk rehberi"
  - question: "Pyracast geçmiş günleri ve duruş saatlerini nasıl hesaplar?"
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

Güneş tahminini yalnız gündüz saatlerinde ölçün. Geceyi de katarsanız hata olduğundan küçük görünür.

Örnek bir 10 MW (AC) santral günde 10 saat üretsin, 14 saat sıfır versin. Tahmin o gün toplam 12 MWh şaşsın. Gündüz saatlerine bölerseniz hata saatte 1,2 MWh eder. Aynı sapmayı 24 saate bölüp 10 MW güce oranlarsanız {example:dilutedNmae} görünür.

Piyasada sık görülen {example:vendorClaim} doğruluk iddiaları böyle kolayca şişirilebilir. Sonradan gelen hava verisi ve hesaptan çıkarılan zor günler de aynı işi görür. Dürüst ölçüm, teklif kapısından önce kilitlenen tahmini kullanır ve kötü günleri saklamaz.

## {example:vendorClaim} doğruluk iddiası neden yanıltır? {% #neden-yaniltir %}

Size tek bir yüzde gösterirlerse önce neyin neye bölündüğünü sorun. Hatayı küçük gösteren üç alışkanlık var.

- **Geceyi hesaba katmak:** Karanlıkta tahmin de sıfırdır, üretim de. Yukarıdaki 12 MWh sapma, 24 saate yayılınca kurulu güce göre {example:dilutedNmae} görünür. Yalnız 10 gün ışığı saatinde bu oran {example:daylightCapNmae} olur. Santral o gün 50 MWh ürettiyse üretime göre hata {example:daylightProdShare} çıkar.
- **Sonradan gelen havayı kullanmak:** Test, bir gün önceki tahmin yerine teslim gününün güncel havasıyla yapılmış olabilir. Teklif verirken o veri elinizde yoktu.
- **Zor günleri sessizce atmak:** Ani bulut, sis ve kar günleri çıkarılınca ortalama güzelleşir. Oysa dengesizlik ve [KÜPST](/tr/hesapla/kupst/) riski tam da o saatlerde büyür.

{% note text="Tek bir yüzdeye bakarak sağlayıcı seçmeyin. Paydada kaç saat olduğunu, kesim saatini ve çıkarılan gün sayısını yazılı isteyin." /%}

## Hangi ölçü neyi gösterir? {% #hangi-olcu %}

Üç ölçüyü yan yana okuyun. Hepsi saatlik mutlak sapmadan (|tahmin − gerçekleşen|) çıkar, ama her biri başka bir soruyu yanıtlar. MAE ortalama mutlak hatadır; nMAE onun kapasiteye bölünmüş hâlidir.

| Ölçü | Hesap | Ne zaman yarar? |
| --- | --- | --- |
| **Gün ışığı MAE (MWh/saat)** | ∑ \|tahmin − gerçekleşen\| / puanlanan gün ışığı saati | Saatte ortalama kaç MWh şaştığınızı görürsünüz. |
| **Kurulu güce göre gün ışığı nMAE** | Gün ışığı MAE / kapasite (MW, AC veya bağlantı sınırı) | Farklı büyüklükteki santralleri aynı ölçekte kıyaslarsınız. |
| **Üretime göre hata payı** | ∑ \|tahmin − gerçekleşen\| / ∑ gerçekleşen | Sapmanın toplam üretime oranını görürsünüz. |

Üretim azken aynı MWh sapma, üretime göre daha büyük bir yüzde verir. Kapasiteye göre verilen yüzdede de paydayı sorun: AC inverter gücü mü, bağlantı sınırı mı, DC panel gücü mü?

Bağlı bir KGÜP planı yoksa Pyracast ortalama hatayı (MAE) ve üretime göre hata payını birlikte gösterir. Uygun 15 dakikalık santrallerde ortalama hatayı çeyrek saat başına da hesaplar. Puanlanan üretim sıfırsa hata payı göstermez.

[EnergyBench yöntemi](https://energybench.live/methodology.html) de Avrupa elektrik piyasalarında modelleri aynı teslim günü ve ortak kesim saatiyle kıyaslar. Kullandığı ölçülerden biri yine MAE'dir.

{% source doc="energyBenchMethodology" article="1 The task ve 3 Scores" /%}

## Örnek iki gün: açık gün ve ani bulut günü {% #ornek-gun %}

Aşağıda sentetik bir 10 MW (AC) santralin iki günü var: biri açık, biri ani bulutlu. İkisinde de gün ışığı 07:00–17:00 arasındadır.

{% image src="ornek-gun-tahmin-anatomisi.svg" alt="Sentetik 10 MW AC güneş santralinde açık gün ve ani bulut günü karşılaştırması. Açık günde 10 puanlanan saatte MAE 0,24 MWh/saat ve hata payı {example:clearDayShare}; ani bulutlu günde 8 puanlanan saatte MAE 1,50 MWh/saat ve hata payı {example:cloudyProdShare}, 14:00-16:00 kısıt işaretli duruş aralığı puandan ayrı." caption="Sentetik 10 MW (AC) santral. Gece saatleri puana girmez; 14:00–16:00 kısıt işaretli saatler puandan ayrıdır." /%}

**Açık günde (A)** santral 10 puanlanan saatte 60 MWh üretir. Mutlak sapma toplam 2,4 MWh'tir. Gün ışığı MAE 0,24 MWh/saat olur. Bu, kurulu güce göre {example:clearDayCapNmae}, üretime göre {example:clearDayShare} eder.

**Ani bulutlu günde (B)** 8 puanlanan saatte üretim 40 MWh'e iner, sapma 12 MWh'e çıkar. MAE 1,50 MWh/saat olur: kurulu güce göre {example:cloudyCapNmae}, üretime göre {example:cloudyProdShare}. Sayaç 14:00–16:00 arasını kısıtlı işaretlediği için o iki saat puana girmez.

Şimdi B gününe 14 gece saatini de katın. 22 saatlik MAE 0,55 MWh/saat ({example:cloudyNightDiluted}) görünür. İki kısıtlı saat çıkarılmasaydı 10 saatlik MAE 2,24 MWh/saat olurdu. Gün aynı gün; sonucu hangi saatleri saydığınız değiştirir.

## Pyracast geçmiş günleri nasıl hesaplıyor? {% #gecmis-gunler %}

Geçmiş bir günü, o tarihte yayımlanmış hava tahminleriyle hesaplarız.

Günün canlı tahmini üç şartı sağlıyorsa özgün kaydını koruruz. Güncel yöntemle üretilmiş olmalı, bir önceki sabah ilk ışıktan önce çıkmış olmalı ve geçici yedek olmamalı.

Böyle bir tahmin yoksa günü sonradan hesaplarız. Santrali yeni bağladığınızda eski günler böyledir. Bu hesaba yalnız bir önceki sabahın tahmin saatine kadar yayımlanmış hava tahminleri girer. Ekranda günün sonradan hesaplandığını görürsünüz.

Aynı gün için birden fazla tahmin varsa seçim şöyle yapılır:

- **Canlı sabah tahminleri:** Otomatik görünüm, uygun olanlar arasından puanlanan saatlerde toplam mutlak hatası en düşük olanı gösterir. Yani bu seçim üretim belli olduktan sonra yapılır. Belirli bir saatte elinizde hangi tahminin olduğunu görmek için o saati seçin.
- **Sonradan hesaplanan günler:** Üretime en yakın kaydı hiçbir zaman seçmeyiz. Güncel sabah saatinin kaydını, o yoksa en son hesaplananı gösteririz.

Sayaç, kapasite veya duruş kaydı sonradan düzeltilirse ekrandaki geçmiş değerler değişebilir. Canlı tahmini korunan günlerde de özgün kayıt durur, görünen sayı güncellenebilir. Teklif anındaki tahmini birebir sınamak istiyorsanız kapı saatinde kendi sakladığınız dosyayı kullanın.

## Hesaba hangi saatler ve veriler girer? {% #saatler-ve-veriler %}

Yalnız gün ışığı saatlerini puanlarız. Gün doğumunu ve batımını santralin koordinatlarından astronomik olarak buluruz. Gün ışığına kısmen denk gelen sınır saatleri de sayılır, gece saatleri sayılmaz. Sayaç verisi eksikse yerine sıfır yazmayız, o saati puandan düşeriz.

Tahmin, santralinizi iki gün geriden gelen sayaç verisiyle öğrenir. Örneğin 20 Aralık tahmini en son 18 Aralık verisini kullanır. 19 ve 20 Aralık üretimi eğitime girmez.

Yeni santralde üç eşik vardır:

- İlk canlı tahmin için, her birinde en az üç uygun saat olan 7 gün gerekir. Toplamda 40 gün ışığı saati de birikmiş olmalı.
- Geçmiş 14 günden azsa tahmini geçici diye işaretleriz.
- Eksik geçmiş günlerin otomatik hesabı, 60 kullanılabilir üretim gününden sonra başlar.

Türkiye'de gün öncesi piyasası (GÖP) olağan olarak bir gün önce {rule:market.dayAheadOfferClose}'da kapanır. TEİAŞ kaynaklı ertelemede PYS'de duyurulan saat geçerlidir. İlk KGÜP {rule:plan.firstNotice}'a kadar bildirilir. Piyasa Yönetim Sistemi (PYS) erişimi olmayan katılımcı, planını Bölgesel Yük Tevzi Merkezine (BYTM) {rule:plan.firstNoticeWithoutAccess}'a kadar verir.

Resmî KGÜP bağlantılı lisanslı santrallerde Karşılaştırma, {rule:plan.firstNotice}'dan önce çıkan tahmini ilk KGÜP ile eşler. Yalnız ortak gün ışığı saatlerine bakar. {rule:plan.firstNotice} ve sonrasında çıkan yeni tahminler KGÜP ile kıyaslanmaz. Önceki canlı tahmine sonradan girilen duruş düzeltmeleri ise karşılaştırmaya yansıyabilir.

{% source rule="market.dayAheadOfferClose" /%}
{% source rule="plan.firstNotice" /%}
{% source rule="plan.firstNoticeWithoutAccess" /%}

## Duruşlar, şebeke kısıtı ve tahminin sınırları {% #duruslar-ve-sinirlar %}

Santralin durduğu saati hava hatası sayarsanız tahmin yanlış öğrenir, siz de yanlış sonuca varırsınız. Bu yüzden her durumun ayrı kuralı var.

- **Kısıtlı sayaç okuması:** Tek bir çeyrek bile kısıtlı işaretliyse o saatin tamamını karşılaştırmadan ve eğitimden çıkarırız. Böylece 15 dakikalık ve saatlik kıyaslar aynı saatleri dışarıda bırakır.
- **Kayıtlı şebeke sınırı:** Girdiğiniz sınır, şebekeye verebileceğiniz üretimin tahminini düşürür. Saat yalnız bu yüzden puan dışı kalmaz. Net veriş hesabında sınıra denk gelen saatlerden öğrenmeyiz.
- **Kayıtlı tam duruş:** Kapsadığı saatlerde tahmin sıfıra iner ve duruş olarak işaretlenir. Geçerli sayaç okuması varsa bu saatler puanlanabilir. Planlı duruşta sayaç geçerli üretim gösteriyorsa üretimi esas alırız.
- **Kayda girmemiş tam duruş:** Gündüz üretimin durduğunu sayaç ve uydu verisiyle kanıtlarsak nedenini size sorabiliriz. Soru en erken ertesi gün, yalnız son yedi günün yanıtlanmamış duruşları için gelir. Sayaç yalnız güneş üretimini ölçüyorsa kanıtlı duruş saatlerini, üretim yeniden başlayınca eğitimden çıkarırız.
- **Yanlış sıfırlar:** Sayaç arızası sıfır yazdırmışsa *"santral çalışıyordu"* yanıtını verin. O sıfırları eksik veri sayarız. Kayıtlı duruş veya kısıt yoksa bu saatler hem eğitimden hem hata hesabından çıkar.

Bazı şeyler önceden bilinemez: plansız inverter veya kesici açması, son dakika TEİAŞ kısıt talimatı, kayda girmeyen panel yıkaması. Dar alana çöken sisi ve panelde uzun kalan karı da hava modelleri zor yakalar.

Arıza veya bakım bilgisi dâhilî bilgiyse kamuya açıklanmadan işlem yapmayın. Açıklamadan sonra GİP hâlâ açıksa satışınızı teslime {rule:plan.intradayGateBeforeDelivery} kalana kadar düzeltebilirsiniz. TEİAŞ talimatı gelmediyse ve kısıt listesinde değilseniz KGÜP'ü teslime {rule:plan.frozenBeforeDelivery} kalana kadar güncelleyebilirsiniz. İkisinin ayrı hesabı: [dengesizlik ve KÜPST farkı](/tr/rehber/enerji-dengesizligi/#kupst-farki).

{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="plan.frozenBeforeDelivery" /%}

## Canlı kör deneme nasıl kurulur? {% #kor-deneme %}

Tahmin hizmetini satın almadan önce sağlayıcıyı kendi santralinizde canlı bir kör denemeyle sınayın. Başlangıç için 30 takvim günü pratik bir süredir. Açık, bulutlu ve üretimin hızla değiştiği günleri yeterince görmediyseniz denemeyi uzatın.

Aşağıdaki kurallarda [EnergyBench](https://energybench.live/methodology.html) kesim disiplininden yararlandık. Deneme önerileri için de [IEA Wind Task 36 Bölüm 2](https://iea-wind.org/wp-content/uploads/2022/06/IEAWind_Task36_Recommended_Practice_Part2_2nd_Edition_public.pdf) belgesine baktık.

1. **Aynı santral, aynı dönem:** Sağlayıcıları farklı aylarda veya farklı sahalarda kıyaslamayın. Herkes aynı gün başlasın, aynı gün bitirsin.
2. **Tek ortak kesim saati:** Bütün sağlayıcılar yarının tahminini aynı kapıdan önce teslim etsin. Kapıyı baştan seçin: ya olağan {rule:market.dayAheadOfferClose} GÖP ya {rule:plan.firstNotice} KGÜP. Dosyaları kapı anında siz arşivleyin. Geç gelen veya sonradan yenilenen tahmini puana almayın.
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

Yarının tahminini kendi planınızla yan yana görmek isterseniz [ana sayfadan](/tr/) ücretsiz deneme başlatın veya [bize ulaşın](/tr/contact/).
