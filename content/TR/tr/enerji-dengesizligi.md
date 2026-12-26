---
title: "Enerji dengesizliği neye mal olur, KÜPST'den farkı ne?"
description: "Güneş santralinde sattığınızdan az ya da fazla üretmenin saatlik faturası: pozitif ve negatif dengesizlik fiyatları, DSG sınırı ve KÜPST'den farkı."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-26"
checked: "2026-12-26"
sources:
  - consolidatedDuy
  - amendmentDecember2025
  - amendment2025
  - amendmentOctober2026
  - amendmentDecember2026
  - imbalanceCoefficientsDecision
  - imbalanceThresholdDecision
  - priceLimitsDecision
  - groupLimit2026Decision
  - groupLimit2027Decision
  - deviationDecision
  - epiasIntradayGate
  - transparencyRegulation
  - unlicensedRegulation
  - aggregationRegulation
  - yekdemRegulation
  - yekdemDecision7667
cover:
  url: "/content-media/dengesizlik-kapak.png"
  alt: "Enerji dengesizliği: eksik veya fazla üretimin saatlik bedeli. Güneş panellerinin üzerinde eğilmiş denge çizgisi."
topic:
  id: "dengesizlik"
  title: "Enerji dengesizliği ve uzlaştırma"
questions:
  - question: "Sattığımdan az ya da fazla üretirsem dengesizlik ne tutar?"
    type: "Dengesizlik rehberi"
  - question: "Dengesizlik ile KÜPST arasındaki fark nedir?"
    type: "Karşılaştırma"
    anchor: "kupst-farki"
  - question: "Dengeden sorumlu grupta dengesizliği kim taşır?"
    type: "DSG ve toplayıcı"
    anchor: "dsg-kim-tasir"
next:
  question: "Plandan sapma tutarı (KÜPST) nasıl hesaplanır?"
  href: "/tr/rehber/kupst-nedir/"
examples:
  hour:
    kind: imbalance
    sold: 10
    actual: 8
    ptf: 2450
    smf: 3200
    direction: deficit
    group: none
---

10 Aralık 2026 öğle saatinde (12:00–13:00) {example:hour.sold} sattınız ve planladınız, {example:hour.produced} ürettiniz. PTF {example:hour.dayAheadPrice}, SMF {example:hour.systemMarginalPrice} ve sistem enerji açığındaydı. Bu 2 MWh açık size {example:hour.netLoss} net dengesizlik kaybı ve 192 TL KÜPST çıkarır. Örnekteki santral lisanslı, depolamasız ve grup dışı. Aylık arıza sayısı sınırın altında.

EPİAŞ eksik 2 MWh için sizden {example:hour.epiasAmount} keser. Gün öncesinde o 2 MWh'i {example:hour.dayAheadAmount} karşılığında sattığınız için cebinizden net {example:hour.netLoss} gider. Saate {rule:plan.intradayGateBeforeDelivery} kalana kadar GİP'te eksiği kapatırsanız dengesizlik çıkmaz. Açık, henüz açıklanmamış bir arıza gibi dâhilî bilgiden doğuyorsa işlem yapmadan önce bilgiyi DBP'de açıklayın. KGÜP kilitli değilse saate yarım saat kalana kadar onu da güncelleyin. Fark toleransın içinde kalırsa KÜPST çıkmaz.

{% chart name="imbalance.hour" /%}

## Kendi saatinizi hesaplayın {% #hesapla role="exercise" %}

{% calc kind="imbalance" title="Kendi saatinizin dengesizlik tutarını hesaplayın" sold=10 actual=8 ptf=2450 smf=3200 direction="deficit" group="none" /%}

## Eksik ve fazla üretim hangi fiyattan uzlaşır? {% #nasil-hesaplanir %}

Enerji dengesizliği, bir saatteki net üretiminiz ile net satışınız arasındaki farktır. Net satışta alışlar düşülür, talimatlar da sayılır. Her saat kendi içinde kapanır. Öğleden sonraki fazla üretim öğle saatindeki açığı kapatmaz. Tolerans da yoktur, farkın tamamı hesaba girer.

Sattığınızdan az üretirseniz negatif dengesizliğe düşersiniz. Eksiği sistemden pahalıya geri alırsınız. 31 Aralık 2026'ya kadar EPİAŞ en yüksek fiyatı PTF, SMF ve {rule:imbalance.lowPriceThreshold@2026-12-31} arasından seçer. Üstüne ceza oranı ekler. Sistem enerji açığındaysa bu oran {rule:imbalance.k.deficit}, enerji fazlasında ya da dengedeyse {rule:imbalance.k.surplus} olur. PTF ile SMF'den yüksek olanı {rule:market.priceCeiling} tavanına eşitse hesap tavanın {rule:imbalance.ceilingStep@2026-12-31} üstünden başlar. Ceza oranı onun üstüne biner.

Sattığınızdan fazla üretirseniz pozitif dengesizlik doğar. Sistem fazla elektriği PTF ile SMF'den düşük olanını kırparak alır. Kırpma oranı sistem enerji fazlasındayken {rule:imbalance.l.surplus}, enerji açığında ya da dengedeyken {rule:imbalance.l.deficit} olur. 13 Aralık 2026 saat 12:00–13:00'te PTF 2.750 TL/MWh, SMF 900 TL/MWh ve sistem enerji fazlasındaydı. O saatte satmadan ürettiğiniz her 1 MWh için 2.750 TL yerine 846 TL aldınız.

31 Aralık 2026'ya kadar PTF ya da SMF {rule:imbalance.lowPriceThreshold@2026-12-31} altına inince kural tersine döner. Fazla üretim para getirmez. {rule:imbalance.lowPriceBase@2026-12-31} üstüne kesinti oranı eklenir ve o saat için eksi tutar hesaplanır. Fatura dönemindeki diğer pozitif dengesizlik alacaklarınız bunu karşılayabilir. Karşılamazsa kalan kısım borç olur.

1 Ocak 2027'den itibaren yayımlanan formülde taban eşiği, ucuz saatteki borç ve tavan artışı yok. Yukarıdaki hesaplayıcı da seçtiğiniz tarihe göre yürürlükteki kuralı uygular.

{% source doc="consolidatedDuy" article="madde 110/1-2 ve 111/1-2" /%}
{% source doc="amendmentDecember2025" article="madde 17" /%}
{% source doc="amendment2025" article="madde 13 ve 20/b (Yönetmelik 110/1-2)" /%}
{% source rule="imbalance.k.deficit" /%}
{% source doc="imbalanceThresholdDecision" article="karar metni" /%}
{% source rule="market.priceCeiling" /%}
{% source doc="transparencyRegulation" article="madde 7 ve 8" /%}

## Dengesizlik ile KÜPST arasındaki fark nedir? {% #kupst-farki %}

İki kalem aynı üretim sayacına bakar ama ayrı taahhüdü ölçer. Dengesizlik piyasadaki net satışınıza, KÜPST ise TEİAŞ'a bildirdiğiniz beklenen üretim planına bakar. Talimatlar ikisinde de sayılır. Birini düzeltince öteki kendiliğinden silinmez. Santral türüne göre tolerans ve katsayılar [KÜPST rehberinde](/tr/rehber/kupst-nedir/#oranlar) ayrıntılı yer alır.

| Konu | Enerji dengesizliği | KÜPST |
| --- | --- | --- |
| Neyi karşılaştırır? | Net üretim ile net satışı (GÖP, GİP, ikili anlaşma, VEP, talimat) | Net üretim ile beklenen üretim planını (güncel KGÜP, talimatlar, frekans hizmetleri) |
| Tolerans var mı? | Yok, farkın tamamı hesaba girer | Var, depolamasız lisanslı GES'te {rule:kupst.tolerance.licensed} |
| Fazla üretimde ne olur? | Düşük fiyattan satılır (2026'da ucuz saatte eksi tutar yazılır) | Eksik ya da fazla fark etmez, toleransı aşan kısma kesilir |
| DSG içinde mahsuplaşır mı? | Üyenin piyasa hacminin {rule:imbalance.groupLimit} sınırına kadar evet | Hayır, piyasa katılımcısı birim bazında öder |
| Son düzeltme kapısı | Teslim saatinden {rule:plan.intradayGateBeforeDelivery} önce (GİP kapanışı) | GİP kapandıktan sonraki {rule:plan.updateAfterIntradayGate} (saate yarım saat kala) |

{% calc kind="kupst" title="Aynı saatin KÜPST tutarını karşılaştırın" plant="licensed" plan=10 actual=8 ptf=2450 smf=3200 folded=true /%}

Bulutu görüp GİP'te saate {rule:plan.intradayGateBeforeDelivery} kalana kadar 2 MWh alırsanız dengesizliği kapatırsınız. Arkasından KGÜP'ü de saate yarım saat kalana kadar 8 MWh'e yeterince yaklaştırmazsanız toleransı aşan kısma yine KÜPST çıkar. Sadece KGÜP'ü indirip GİP'te alım yapmazsanız bu kez KÜPST sıfırlanır ama {example:hour.netLoss} dengesizlik kalır. Saate yarım saat kalana kadar DGP talimatı geldiyse ya da santral kısıt listesindeyse KGÜP kilitlenir.

{% source doc="amendmentOctober2026" article="Yönetmelik 69/1 ve 71/3" /%}
{% source rule="plan.intradayGateBeforeDelivery" /%}
{% source rule="kupst.tolerance.licensed" /%}

## Dengeden sorumlu grupta ve toplayıcıda faturayı kim taşır? {% #dsg-kim-tasir %}

Dengeden sorumlu taraf olan lisanslı GES, YEKDEM'de olsa bile dengesizliğini kendi üstlenir. YEKDEM santrali de elektriğini piyasada satar. Destek hesabında, kapsamdaki üretim için YEK fiyatından PTF'nin {rule:yekdem.solarJ} kadarı düşülür. Sorumlu sizseniz yanlış satışın dengesizlik maliyeti de sizde kalır. Ucuz ve enerji fazlası olan saatlerde beklenen üretimi aşan kısmın YEKDEM desteği de kesilebilir.

Dengeden sorumlu grupta (DSG) üyelerin ters yönlü hataları birbirini eritir, ama bir üst sınır vardır. Alışı ve çekişi olmayan bir GES'te piyasa hacmi, o saatte uzlaştırmaya esas üretim ile net satıştan büyük olanıdır. Hatanız bu hacmin {rule:imbalance.groupLimit} sınırını aşmazsa tamamı grup havuzuna girer. Sınırı aşarsanız üstte kalan MWh havuza girmez. EPİAŞ o kısmı bireysel fiyattan grup sorumlusuna ayrıca yazar. Size yansıyan fark grup sonucuna ve sözleşmenize bağlıdır.

Santral toplayıcıdaysa piyasaya karşı sorumluluk toplayıcıdadır ve toplayıcılar hiçbir DSG'ye giremez. Faturanın size dönüp dönmeyeceğini toplayıcı sözleşmeniz belirler. Lisanssız GES'ler piyasada ve ikili anlaşmayla doğrudan satış yapamaz. Lisanssız üretici KÜPST'yi ödemezse görevli tedarik şirketi ya da toplayıcı o ayın alacağından düşebilir.

{% source doc="consolidatedDuy" article="madde 20/4-5, 111/3-5 ve 132/Ç-18" /%}
{% source rule="imbalance.groupLimit" /%}
{% source rule="yekdem.solarJ" /%}
{% source doc="yekdemRegulation" article="madde 23/6–7" /%}
{% source doc="aggregationRegulation" article="madde 5/8" /%}
{% source doc="unlicensedRegulation" article="madde 24/5" /%}

## {from:imbalance.groupLimit@2027-01-01} günü ne değişiyor? {% #ne-degisiyor %}

{% note text="1 Ocak 2027'de genel DSG mahsuplaşma sınırı {rule:imbalance.groupLimit@2026-12-31} yerine {rule:imbalance.groupLimit@2027-01-01} oluyor. Saatlik uzlaştırma sürüyor." /%}

{from:imbalance.groupLimit@2027-01-01} günü genel DSG sınırı {rule:imbalance.groupLimit@2027-01-01} oranına iner. Dağıtım ve görevli tedarik şirketi gruplarında ayrı sınır sürer.

Aynı gün yürürlüğe girecek metinde {rule:imbalance.lowPriceThreshold@2026-12-31} tabanı ve tavan fiyattaki {rule:imbalance.ceilingStep@2026-12-31} artışı yok. Ucuz saatteki fazla üretim borcu da kalkıyor. İki fiyat da {rule:imbalance.lowPriceThreshold@2026-12-31} ile {rule:market.priceCeiling} arasındaysa ve katsayılar aynıysa birim fiyat değişmez. Yıl bitmeden yeni bir düzeltme çıkmazsa Ocak 2027 bu metinle uzlaşır. Ayrıntılar [1 Ocak 2027 değişiklikleri](/tr/rehber/ges-2027-degisiklikleri/#dengesizlik-formulu) rehberinde yer alır. DGP'de {rule:balancing.quarterHour@2028-01-01} uzlaştırma {from:balancing.quarterHour} tarihinden önce başlamaz. Enerji dengesizliği o tarihten sonra da saatlik hesaplanır.

{% source rule="imbalance.groupLimit" /%}
{% source doc="amendment2025" article="madde 13 ve 20/b (Yönetmelik 110/1-2)" /%}
{% source rule="balancing.quarterHour" /%}

---

Kesin tutar EPİAŞ nihai uzlaştırma bildiriminde yer alır. Sözleşme ya da uyuşmazlıkta Dengeleme ve Uzlaştırma Yönetmeliği ile ilgili EPDK Kurul Kararlarını esas alın.

[Pyracast, güneş santralleri için saatlik üretim tahmini hazırlar ve her sabah gün öncesi tekliflerinden önce e-postayla gönderir.](/tr/)
