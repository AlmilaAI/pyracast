---
title: "Lisanssız GES'te 10 yıl sonrası: gelir, lisans ve toplayıcı"
heading: "Lisanssız GES'te 10 yıl sonrası"
headingAccent: "YEKDEM bitince ne kazanırsınız?"
description: "10 yıllık YEKDEM bitince lisanssız GES ne kazanır? LÜ-2 eksi öğle riski, 750 kW ve üzeri lisanslıya geçiş hesabı ve LÜY Ek 2 toplayıcılık şartları."
market: TR
language: tr
published: "2026-12-29"
updated: "2026-12-30"
checked: "2026-12-29"
sources:
  - unlicensedAfterTenYearsDecree
  - unlicensed2026SaleDecision
  - unlicensedAfterTenYearsDistributionDecision
  - tariffsApril2026Decision
  - yekdemDecree7189
  - epiasYekdemDecember2026
  - law5346
  - law7599
  - unitInvestmentCostDecision
  - boardDecember2026
  - regionalDistribution2027
  - unlicensedRegulation
  - aggregationRegulation
  - consolidatedDuy
  - deviationDecision
  - unlicensedAmendmentOctober2026
  - scadaPenaltyDecision
  - licenceRegulation
cover:
  url: "/guides/lisanssiz-10-yil-kapak-1344.jpg"
  alt: "10 yıl sonrası lisanssız güneş santrali: şebekeye bağlanan paneller ve piyasa geçişi."
topic:
  id: "lisanssiz"
  title: "Lisanssız GES ve 10 yıl sonrası"
questions:
  - question: "10 yıllık YEKDEM bitince lisanssız GES ne kazanır?"
    type: "10 yıl sonrası"
  - question: "Öğle saatinde lisanssız GES neden cepten ödeme çıkarır?"
    type: "LÜ-2 eksi riski"
    anchor: "ogle-eksi-riski"
  - question: "750 kW ve üzeri lisanssız GES lisanslıya mı, toplayıcıya mı geçmeli?"
    type: "Karşılaştırma"
    anchor: "lisansliya-gecis"
next:
  question: "1 Ocak 2027'de güneş santralleri için hangi kurallar değişti?"
  href: "/tr/rehber/ges-2027-degisiklikleri/"
examples:
  cap90:
    value: 2673.2
    unit: "TL/MWh"
  lu2NetHigh:
    value: 2017.19
    unit: "TL/MWh"
  lu2NetMid:
    value: 1343.99
    unit: "TL/MWh"
  lu2NetLow:
    value: -556.01
    unit: "TL/MWh"
  lu2NetZero:
    value: -656.01
    unit: "TL/MWh"
  licNetHigh:
    value: 2667.14
    unit: "TL/MWh"
  licNetMid:
    value: 1696.94
    unit: "TL/MWh"
  licNetLow:
    value: -203.06
    unit: "TL/MWh"
  licNetZero:
    value: -303.06
    unit: "TL/MWh"
  distGap:
    value: 352.95
    unit: "TL/MWh"
  highGap:
    value: 649.95
    unit: "TL/MWh"
  feeCapPerMwmRef:
    value: 2700000
    unit: "TL"
  annualDistSave:
    value: 529428
    unit: "TL"
  annualLicFee:
    value: 0.15
    unit: "TL/MWh"
---

Diyelim ki dağıtıma bağlı GES'inizde 10 yıllık YEKDEM bitti. Lisanssız kalırsanız Aralık 2026'da dağıtım bedelinden sonra elinize en fazla **{example:lu2NetHigh}** geçer.

Brüt satış tavanı, güncel güneş YEKDEM fiyatının {rule:unlicensed.afterTenYearsYekShare}'ı. Aralık 2026'da bu tavan {example:cap90}. O saatin Piyasa Takas Fiyatı (PTF) daha düşükse elektriği PTF'den satarsınız.

Şebekeye verdiğiniz elektrik için {rule:unlicensed.distributionExportLu2} dağıtım bedeli (LÜ-2) ödersiniz. Öğlen PTF sıfıra inerse sattığınız her MWh için **cebinizden 656,01 TL çıkar**.

Lisanssız devam ederken bir toplayıcıyla da çalışabilirsiniz. Elektriksel kurulu gücünüz en az {rule:unlicensed.licensedConversionMinPower} ise üretim lisansı için başvurabilirsiniz. Seçim yaparken önce ölçüm noktalarınıza, öğlen ne kadar elektrik tükettiğinize ve o saatlerin PTF'sine bakın.

{% image src="lisanssiz-10-yil-secenekleri.svg" alt="Lisanssız GES'te ilk 10 yıl ile 11. yıldaki üç seçeneğin karşılaştırması: LÜ-2 lisanssız devam, LÜY Ek 2 toplayıcı ve 7599 sayılı Kanun ile lisanslıya geçiş." caption="Dağıtıma bağlı tesis için ilk 10 yıl ve 11. yıl sonrası üç yol (Aralık 2026 YEKDEM ve 4 Nisan 2026 ulusal tarifesi, vergiler hariç)." /%}

## Lisanssız kalırsanız elinize ne geçer? {% #lisanssiz-gelir %}

On yılı şebekeye ilk kez elektrik verdiğiniz günden sayın (LÜY madde 24/1). Süre dolunca satış fiyatını 11415 sayılı Cumhurbaşkanı Kararı'na göre hesaplarsınız.

Her saat için tüketiminizi üretiminizden çıkarın. Bu işleme saatlik mahsuplaşma denir. Kalan elektriğin satış tavanını bulmak için lisanslı GES'lerin güncel YEKDEM fiyatını {rule:unlicensed.afterTenYearsYekShare} ile çarpın. EPİAŞ fiyatı kr/kWh yayımladığı için sonucu bu birimde iki ondalık haneye yuvarlarsınız.

EPİAŞ'ın Aralık 2026 güneş YEKDEM fiyatı 297,02 kr/kWh ({rule:yekdem.solarCurrentPrice@2026-12-01}). Bu fiyatın {rule:unlicensed.afterTenYearsYekShare}'ını alıp yuvarlayınca 267,32 kr/kWh bulursunuz. Brüt tavanınız **{example:cap90}**. PTF daha düşükse görevli tedarik şirketi size PTF'den ödeme yapar.

Dağıtıma bağlıysanız satış fiyatından LÜ-2'yi çıkarın. 4 Nisan 2026 tarihli ulusal tarifede bu bedel vergiler hariç **{rule:unlicensed.distributionExportLu2}**. Dövizle ödeme aldığınız dönemde LÜ-1 ({rule:unlicensed.distributionExportLu1}) ödüyordunuz. İletime bağlı tesislerin, OSB'lerin ve endüstri bölgelerinin tarifeleri ayrı.

Tabloda dağıtıma bağlı bir santralin 1 MWh satışını vergiler hariç hesapladık. Lisanslı santralin PTF'den sattığını ve Tek Terimli Üretici tarifesini kullandığını varsaydık. Dengesizlik giderini ve üretim programından sapma tutarını (KÜPST) düşmedik. Çift terimli tarifede veya ikili anlaşmayla satışta rakamlar değişir.

| Saatlik PTF | Lisanssız brüt | Lisanssız net (LÜ-2 sonrası) | Lisanslı net (PTF satışı, tek terimli) |
| --- | ---: | ---: | ---: |
| PTF 3.200 TL/MWh | {example:cap90} | {example:lu2NetHigh} | {example:licNetHigh} |
| PTF 2.000 TL/MWh | PTF 2.000 TL/MWh | {example:lu2NetMid} | {example:licNetMid} |
| PTF 656,01 TL/MWh | PTF 656,01 TL/MWh | 0 TL | +352,95 TL |
| PTF 100 TL/MWh | PTF 100 TL/MWh | {example:lu2NetLow} | {example:licNetLow} |
| PTF 0 TL/MWh | 0 TL | {example:lu2NetZero} | {example:licNetZero} |

Üretimle tüketimi aynı noktada ölçüyorsanız mahsuplaşmadan kalan fazlanın tamamını satabilirsiniz. Ölçüm noktaları farklıysa satış sınırını EPDK belirler. Sınırı aşan kısım için ödeme alamazsınız.

EPDK 2026'da fazlanın tamamını satmanıza izin verdi. 2027 kararı henüz çıkmadı. Tüketiminiz sıfırsa, depodan şebekeye elektrik verirseniz veya acil yük atma talimatına uymazsanız ödeme kesilebilir.

{% source rule="unlicensed.afterTenYearsYekShare" /%}
{% source rule="unlicensed.distributionExportLu2" /%}
{% source doc="epiasYekdemDecember2026" article="Aralık 2026 fiyat tablosu" /%}
{% source doc="unlicensedAfterTenYearsDecree" article="madde 2/1–3" /%}
{% source doc="unlicensed2026SaleDecision" article="14671 sayılı karar" /%}
{% source doc="unlicensedAfterTenYearsDistributionDecision" article="14681 sayılı karar" /%}
{% source doc="unlicensedRegulation" article="madde 24/1, 28/9, ek madde 3/2 ve ek madde 4" /%}

## Öğlen neden cebinizden para çıkabilir? {% #ogle-eksi-riski %}

Öğlen PTF düşse de dağıtım bedeli değişmez. Dağıtıma bağlı lisanssız santralinizde LÜ-2 ödüyorsanız başa baş noktası **{rule:unlicensed.distributionExportLu2}**. PTF bunun altına inerse satış geliriniz dağıtım bedelini karşılamaz.

Pyracast'ta EPİAŞ'ın {obs:noonFloor.period} dönemine ait fiyatlarını inceledik. {obs:noonFloor.days} günün her birinde {obs:noonFloor.hour} arasındaki PTF'ye baktık. Fiyat **{obs:noonFloor.below}** gün {obs:noonFloor.threshold} eşiğinin altında kaldı. Bu günlerin {obs:noonFloor.zero}'sinde fiyat sıfırdı.

Aynı saatlerde PTF **{obs:noonFloor.belowLu2}** gün bugünkü LÜ-2 bedelinin altındaydı.

Bu karşılaştırmadan geçmişte ne kadar ödediğinizi çıkaramayız. Peki, en düşük fiyatlı {obs:noonFloor.below} günde bugünkü tarife geçerli olsaydı ne olurdu? O öğle saatlerinde sattığınız her MWh için cebinizden en az **556,01 TL** çıkardı.

Santraliniz tüketimle aynı sahadaysa öğlene kaydırabileceğiniz işler var mı? O saatlerde kendi elektriğinizi kullanırsanız şebekeden daha az alırsınız. Dağıtım bedelini bile karşılamayan fiyattan sattığınız miktar da azalır. Güneş üretirken hangi yükü hangi saatte çalıştırmanın şebeke çekişini (kWh) azalttığını örnek eğride [öz tüketim simülatörüyle](/tr/hesapla/oz-tuketim/) deneyebilirsiniz.

Tüketimi düşük bir arazi GES'inde öğlen ürettiğiniz elektriğin çoğunu şebekeye verirsiniz. Böyle bir tesiste düşük fiyatlı saatlerde kaç MWh sattığınıza bakın.

Dağıtıma bağlı lisanssız tesislerde genel SCADA yükümlülüğü 50 kW ve üzeri için geçerli. İşletmedeki elektriksel kurulu gücünüz **{rule:unlicensed.scadaThreshold} ve üzeri** ise bir yükümlülüğünüz daha var. Acil durumlarda uzaktan açma ve kapama için SCADA entegrasyonunu tamamlamanız gerekiyor.

Anlaşmayı yenilemek için son başvuru günü 18 Aralık 2026'ydı. Entegrasyonu tamamlamazsanız {from:unlicensed.scadaPenaltyStart} itibarıyla her ay bir aylık sistem kullanım bedeli kadar ceza ödersiniz. Acil açma yapılamazsa aynı ay ayrıca üç aylık sistem kullanım bedeline kadar ceza çıkabilir.

{% source rule="unlicensed.distributionExportLu2" /%}
{% source rule="unlicensed.scadaThreshold" /%}
{% source rule="unlicensed.scadaPenaltyStart" /%}
{% source doc="unlicensedRegulation" article="madde 21/7 ve geçici madde 14" /%}

## Toplayıcıyla çalışırsanız daha çok kazanır mısınız? {% #toplayici-secenegi %}

Toplayıcıya geçince satış tavanınız değişmez. Tavan yine güncel güneş YEKDEM fiyatının {rule:unlicensed.afterTenYearsYekShare}'ı. Saatlik PTF daha düşükse o fiyattan satarsınız. Lisanssız Elektrik Üretim Yönetmeliği'ne (LÜY Ek Madde 2/3) göre mahsuplaşma da değişmez. Fazla elektriği yine şebeke işletmecisi ölçer. Ödemeyi artık görevli tedarik şirketi yerine toplayıcı yapar.

İlk 10 yıl boyunca lisanssız santralinizi bir toplayıcının portföyüne katamazsınız. On yıl dolunca LÜY Ek Madde 2 ve Toplayıcılık Yönetmeliği'nin 9. maddesi buna izin verir. Santral OSB tüzel kişiliğine aitse süre dolsa da portföye giremez.

Santraliniz için **alt güç sınırı yok**. Elektriksel kurulu gücünüz {rule:unlicensed.licensedConversionMinPower} eşiğinin altında da olsa toplayıcıyla çalışabilirsiniz. Toplayıcının portföyündeki tesislerin işletmedeki toplam elektriksel kurulu gücü en fazla {rule:aggregator.portfolioTotalLimit} olabilir. Lisanssız tesislerin toplam gücü için üst sınır {rule:aggregator.portfolioUnlicensedLimit}.

Peki, ek gelir nereden gelebilir? Aynı dengeleme bölgesindeki tesisler TEİAŞ'ın onayıyla bir dengeleme birimi veya yan hizmet birimi oluşturabilir. Bu gelirden alacağınız payı toplayıcıyla baştan konuşun.

Santraliniz büyükse veya iletime bağlıysa ertesi günün üretim programını (KGÜP) kimin bildireceğini öğrenin. Uzaktan kontrolü ve acil yük atma işini kim üstlenecek? Ödeme vadesini görevli tedarik şirketinin vadesiyle karşılaştırın. Örnek bir rapor isteyip kesintileri tek tek kontrol edin.

İmzadan önce şu dört soruya yazılı yanıt isteyin.

- Komisyon oranı ne kadar?
- KÜPST'nin ve talimata uymama cezalarının ne kadarını siz ödeyeceksiniz?
- Yan hizmet gelirinden pay alacak mısınız?
- Para hesabınıza kaçıncı gün yatacak?

Şebeke işletmecisine ayın ilk 20 gününde başvurursanız bir sonraki fatura döneminde toplayıcıya geçersiniz. Daha geç başvurursanız geçiş ikinci fatura dönemine kalır.

{% source doc="unlicensedRegulation" article="madde 24/5, 34/2 ve ek madde 2" /%}
{% source doc="aggregationRegulation" article="madde 2/2, 9, 10 ve 14" /%}
{% source rule="aggregator.portfolioTotalLimit" /%}
{% source rule="aggregator.portfolioUnlicensedLimit" /%}
{% source doc="consolidatedDuy" article="madde 22/4 (h), 32/C-2, 69/8, 69/10–11, 75/3–4 ve 110/6" /%}

## Lisansa geçmek hangi santralde kazandırır? {% #lisansliya-gecis %}

On yılı doldurduysanız ve elektriksel kurulu gücünüz **en az {rule:unlicensed.licensedConversionMinPower}** ise üretim lisansı için başvurabilirsiniz. Aynı kişiye ait bitişik tesisleri birleştirerek de bu sınıra ulaşabilirsiniz. Geçiş koşullarını 10 Aralık 2026'da yayımlanan 7599 sayılı Kanun belirliyor.

Santralinizin dağıtıma bağlı olduğunu, PTF'den satış yaptığınızı ve tek terimli tarifeyi kullandığınızı varsayalım.

Dağıtım bedeliniz yarıdan fazla düşer. LÜ-2'de {rule:unlicensed.distributionExportLu2} öderken Tek Terimli Üretici tarifesinde {rule:licensed.distributionExportSingleTerm} ödersiniz. Aradaki fark **{example:distGap}**.

Satış tavanınız da güncel güneş YEKDEM fiyatının tamamına çıkar. Aralık 2026'da bu tutar {rule:yekdem.solarCurrentPrice@2026-12-01}. Lisansınız boyunca saatlik PTF bu fiyatı aşarsa aradaki farkı YEKDEM'e katkı bedeli olarak ödersiniz.

Tablodaki PTF 3.200 TL/MWh örneğine bakın. Dağıtım bedeliyle satış tavanındaki farklar sayesinde lisanslıyken elinize **{example:highGap}** daha fazla geçer.

Fiyat beklentinize göre teklifinizi ve üretim programınızı hazırlayabilirsiniz. Üretimi kısıp kısamayacağınız satış taahhütlerinize, teknik koşullara ve sistem işletmecisinin talimatlarına bağlı.

Gün Öncesi Piyasası'nda (GÖP) olağan teklif kapanışı teslimden bir gün önce saat {rule:market.dayAheadOfferClose}'dadır. TEİAŞ kaynaklı erteleme varsa PYS'de duyurulan saat geçerlidir. Saat {rule:plan.firstNotice} olmadan [KGÜP ve EAK](/tr/rehber/kgup/) bildirimlerinizi yapın; bu süre değişmez. KGÜP saatlik üretim planınızı, EAK ise kullanabileceğiniz gücü gösterir.

Sattığınız miktarla ürettiğiniz miktar farklıysa [enerji dengesizliği](/tr/rehber/enerji-dengesizligi/) oluşur. Üretiminiz plandan saparsa yalnızca toleransı aşan kısım için [KÜPST](/tr/hesapla/kupst/) ödersiniz. Depolamasız lisanslı GES'te tolerans {rule:kupst.tolerance.licensed}. KÜPST hesabında taban fiyat {rule:kupst.priceFloor}.

Lisans aldıktan sonra da toplayıcıyla çalışabilirsiniz. Bunun için santralinizin işletmedeki elektriksel kurulu gücü **{rule:aggregator.licensedPlantLimit} ve altında** olmalı.

{% source rule="unlicensed.licensedConversionMinPower" /%}
{% source rule="licensed.distributionExportSingleTerm" /%}
{% source doc="law7599" article="madde 8 (5346 s. Kanun 6/2)" /%}
{% source doc="aggregationRegulation" article="madde 8/2" /%}
{% source doc="deviationDecision" article="madde 1–5" /%}

## Lisans için ne ödersiniz, paranızı kaç yılda geri alırsınız? {% #gecis-bedeli %}

Geçişte lisans alma bedelini bir kez, YEKDEM'e katkı bedeli olarak ödersiniz. Kanundaki üst sınır, EPDK'nın güneş için belirlediği güncel birim yatırım tutarına bağlı. MW başına ödeyeceğiniz bedel bu tutarın {rule:unlicensed.licensedConversionFeeCap}'unu geçemez.

EPDK'nın 13134 sayılı kararında güneş için birim yatırım tutarı **MWm başına {rule:licensed.solarUnitInvestmentCost}**. Bunun {rule:unlicensed.licensedConversionFeeCap}'u **MWm başına {example:feeCapPerMwmRef}** eder.

Bu rakamı şimdilik örnek hesapta kullanıyoruz. EPDK geçiş bedelini hesaplarken mekanik gücü mü (MWm), elektriksel gücü mü (MWe) kullanacağını henüz açıklamadı. Kesin bedel ve lisans süresi de henüz belli değil.

2027'de gücü 10 MW'ı aşmayan santraller için standart lisans alma bedeli {rule:licensed.smallPlantLicenceFee@2027-01-01}. Yeni başvurularda yenilenebilir enerji santralleri bu bedelin {rule:licensed.renewableFeePayableShare@2027-01-01}'unu öder. 15174 sayılı karara göre on yılını doldurup lisansa geçenler bu indirimden yararlanamaz.

Yıllık lisans bedeli ayrı. İlk kısmi veya tam kabulden itibaren sekiz yıl bu bedeli ödemezsiniz. On yılı doldurduysanız muafiyet süreniz de büyük olasılıkla dolmuştur.

15174 sayılı Karara göre 2026'da lisanslı üretim yapan ve muafiyeti bulunmayan tesisler 2027'de yıllık lisans bedeli öder. Birim bedel iç tüketim dâhil brüt üretim üzerinden kWh başına 0,015 kuruştur ({example:annualLicFee}). Lisansa 2027'de geçiyorsanız ilk yıllık bedelin hangi üretim dönemine göre hesaplanacağını EPDK'dan teyit edin.

Santralinizin elektriksel gücü 1 MWe, mekanik gücü 1 MWm olsun. Her iki seçenekte de yılda 1.500 MWh satış için dağıtım bedeli ödediğinizi varsayalım. Birim bedelleri yuvarlamadan hesaplarsak lisanslıyken yılda **{example:annualDistSave}** daha az dağıtım bedeli ödersiniz.

Geçiş bedeli örnekteki {example:feeCapPerMwmRef} olursa yalnızca dağıtım farkıyla paranızı geri almanız beş yılı aşar. Henüz piyasa giderlerini düşmedik. PTF'nin yüksek olduğu saatler bu süreyi kısaltabilir. Dengesizlik, KÜPST ve toplayıcı giderleri uzatabilir.

Karar vermeden önce EPDK'nın açıklayacağı bedelle hesabı yeniden yapın.

{% source rule="unlicensed.licensedConversionFeeCap" /%}
{% source rule="licensed.solarUnitInvestmentCost" /%}
{% source rule="licensed.renewableFeePayableShare" /%}
{% source doc="boardDecember2026" article="15174 sayılı karar, madde 1/A–B ve 15182 sayılı karar, ek 1, s. 21–28" /%}
{% source doc="licenceRegulation" article="madde 43 ve 52/4" /%}

## 2027 başında hangi rakamlara bakmalı? {% #2027-takibi %}

29 Aralık 2026'da Resmî Gazete'yi ve EPİAŞ'ın duyurularını kontrol ettik. 2027 için beklediğimiz dört belge henüz yayımlanmamıştı.

- **Ulusal dağıtım tarifesi.** Yeni tarifede LÜ-2 ile Tek Terimli Üretici bedelini karşılaştırın. Mevcut tarifede LÜ-2 {rule:unlicensed.distributionExportLu2}, Tek Terimli Üretici bedeli ise {rule:licensed.distributionExportSingleTerm}. OSB ve endüstri bölgeleri için 15143 sayılı kararlar ayrıca yayımlandı.
- **Satış sınırı.** Üretim ve tüketim için ölçüm noktalarınız farklıysa 2027 kararına bakın. 14671 sayılı karar yalnızca 2026'yı kapsıyor. EPDK sınır koyarsa aşan kısım için ödeme alamazsınız.
- **Lisans başvurusu.** EPDK'nın 7599 sayılı Kanun uyarınca vereceği kararda MW başına bedeli ve güç birimini kontrol edin. Lisans süresine ve başvuru tarihlerine de bakın.
- **Ocak 2027 YEKDEM fiyatı.** Yeni tablo çıkınca 11415 sayılı Karar'a göre satış tavanınızı yeniden hesaplayın.

Şimdiden şebeke işletmecinizden son bir yılın saatlik üretim ve tüketim verilerini isteyin. Her gün öğlen kaç MWh fazla elektriğiniz kaldığını hesaplayın. 2027 kararları çıkınca üç seçeneği kendi saatlik verilerinizle karşılaştırın.

Dağıtıma bağlı lisanssız santralinizin işletmedeki elektriksel kurulu gücü **{rule:unlicensed.scadaThreshold} ve üzeri** mi? Acil durumlarda uzaktan açma ve kapama için SCADA entegrasyonunu {before:unlicensed.scadaPenaltyStart} gününe kadar tamamlayın.

{% source doc="unlicensed2026SaleDecision" article="14671 sayılı karar" /%}
{% source doc="tariffsApril2026Decision" article="14461 sayılı karar, s. 46–47" /%}
{% source doc="regionalDistribution2027" article="15143 sayılı kararlar" /%}
{% source doc="law7599" article="madde 8" /%}
{% source doc="epiasYekdemDecember2026" article="Aralık 2026 fiyat tablosu" /%}

---

Rehberi en son 29 Aralık 2026'da kontrol ettik. Dağıtıma bağlı tesislerin hesabında 4 Nisan 2026 tarihli ulusal tarifeyi kullandık. Güneş YEKDEM fiyatını EPİAŞ'ın Aralık 2026 tablosundan aldık. Vergileri hesaba katmadık. Resmî yükümlülükleriniz ve olası uyuşmazlıklarda mevzuatın yürürlükteki metnine bakın.

[Pyracast, santralinizin saatlik üretim tahminini gün öncesi teklifinizi vermeden önce sizinle paylaşır.](/tr/)
