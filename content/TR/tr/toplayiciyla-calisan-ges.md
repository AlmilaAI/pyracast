---
title: "Toplayıcıyla çalışan GES: sözleşme, KÜPST, dengesizlik ve DBP"
heading: "Toplayıcıyla çalışan GES:"
headingAccent: "sözleşme, KÜPST, dengesizlik ve DBP"
description: "Toplayıcıyla çalışan GES'te dengesizlik, toplu KÜPST, {rule:dbp.reportWindow@2027-01-01} içinde DBP arıza bildirimi ve sözleşme kontrol listesi."
market: TR
language: tr
published: "2026-12-29"
updated: "2026-12-30"
checked: "2026-12-29"
sources:
    - aggregationRegulation
    - consolidatedDuy
    - amendment2024
    - amendment2025
    - amendmentDecember2025
    - amendmentOctober2026
    - amendmentDecember2026
    - deviationDecision
    - imbalanceCoefficientsDecision
    - imbalanceThresholdDecision
    - groupLimit2026Decision
    - groupLimit2027Decision
    - transparencyRegulation
    - transparencyEffectiveDate
    - dbpMinimumDataDecision
    - fines2027Notice
    - yekdemRegulation
    - unlicensedRegulation
    - unlicensedAfterTenYearsDecree
    - epiasDayAheadProcess
    - epiasBilateral
    - epiasIntradayProcess
    - epiasIntradayGate
cover:
    url: "/guides/toplayici-ges-kapak-1344.jpg"
    alt: "Toplayıcıyla çalışan güneş santrali: sözleşme, toplu KÜPST, dengesizlik ve DBP sorumluluğu."
topic:
    id: "toplayici"
    title: "Toplayıcı ve portföy yönetimi"
questions:
    - question: "Toplayıcıyla çalışan GES'te dengesizlik ve KÜPST nasıl hesaplanır?"
      type: "Toplayıcı rehberi"
    - question: "Toplayıcı neden DSG'ye giremez, tek saatte fark ne olur?"
      type: "Karşılaştırma"
      anchor: "karsilastirma"
    - question: "Toplayıcı sözleşmesinde ve aylık dökümde neyi kontrol etmeliyim?"
      type: "Kontrol listesi"
      anchor: "sozlesme-kontrol"
next:
    question: "Enerji dengesizliği saatlik olarak nasıl hesaplanır?"
    href: "/tr/rehber/enerji-dengesizligi/"
examples:
    standalone:
        kind: imbalance
        sold: 30
        actual: 26
        ptf: 2500
        smf: 3500
        direction: deficit
        group: none
    dsg:
        kind: imbalance
        sold: 30
        actual: 26
        ptf: 2500
        smf: 3500
        direction: deficit
        group: member
    standaloneKupst:
        kind: kupst
        plant: licensed
        plan: 30
        actual: 26
        ptf: 2500
        smf: 3500
    pool:
        solarMw:
            value: 50
            unit: MW
        windMw:
            value: 50
            unit: MW
        weightedTolerance:
            value: 0.115
            unit: ratio
        plan:
            value: 50
            unit: MWh
        actual:
            value: 48
            unit: MWh
        dev:
            value: 2
            unit: MWh
        toleranceMwh:
            value: 5.75
            unit: MWh
        dsgCapMwh:
            value: 1.47
            unit: MWh
        standaloneTotal:
            value: 5120
            unit: TL
        dsgMinTotal:
            value: 3341.3
            unit: TL
        manyFaultsKupst:
            value: 448
            unit: TL
observations:
    epiasAggregator:
        asOf: "2026-12-26"
        pureSolarTotal: 80
        pureSolarAgg: 49
        allSolarTotal: 98
        allSolarAgg: 60
---

Lisanslı GES'iniz toplayıcıyla çalışıyorsa EPİAŞ'a karşı teminat ve dengesizlikten toplayıcı sorumludur. TEİAŞ'a karşı plan bildirimlerinin sorumlusu da odur. Aşağıdaki örnekte standart bir lisanslı GES, 2027'de bir öğle saatinde {example:standalone.sold@2027-01-15} satıp {example:standalone.produced@2027-01-15} üretiyor. Tek başına çalışırsa o saatin PTF'ye göre ek maliyeti **{example:pool.standaloneTotal}** olur. Portföyde ters yönde sapan santraller bu açığı kapatırsa portföyün dengesizlik yükü sıfıra kadar inebilir.

Size düşen payı özel sözleşmeniz belirler. Yalnız mevzuatın doğrudan düzenlediği mahsuplarda mevzuat geçerlidir. Piyasa katılımcısıysanız arızayı geç bildirmek ceza riski doğurur. Dâhilî Bilgi Platformunda (DBP) açıklama ihlalinde 2027'de **{rule:dbp.fine.disclosure@2027-01-01}** tutarına kadar ceza uygulanabilir. İhlalle kazanç veya zarar doğmuşsa ceza bu tutarı aşabilir.

## Kim toplayıcıya girebilir, kim giremez? {% #kim-girebilir %}

İşletmedeki elektriksel kurulu gücü (kısaca güç) **{rule:aggregator.licensedPlantLimit}** veya altında olan lisanslı GES, toplayıcı portföyüne katılabilir. EPİAŞ'ın 26 Aralık 2026 verilerinden {obs:epiasAggregator.allSolarTotal} lisanslı GES'lik bir örneklem çıkardık. Bunların {obs:epiasAggregator.allSolarAgg} tanesi toplayıcıyla çalışıyor. Başka üretim kaynağıyla sınıflandırılmayan {obs:epiasAggregator.pureSolarTotal} tesiste bu sayı {obs:epiasAggregator.pureSolarAgg}.

Güç sınırına uymak tek başına yetmez. DUY madde 32/C'ye göre Bakanlık kabulüne, uzlaştırma kayıtlarına, ikili anlaşmalara ve portföy yapısına da bakılır.

Gücünüz {rule:aggregator.licensedPlantLimit} sınırını aşarsa bir sonraki fatura döneminden itibaren portföyden çıkarılırsınız. Kaydınız, lisans sahibi piyasa katılımcısının portföyüne döner. Toplayıcının da sınırı var. Portföyündeki toplam üretim gücü {rule:aggregator.portfolioTotalLimit}, bunun lisanssız payı {rule:aggregator.portfolioUnlicensedLimit} sınırını aşamaz.

On yıllık alım garantisi dolan lisanssız GES de ihtiyaç fazlası enerjisi için toplayıcıya geçebilir. Bugün tesis başına güç sınırı yok, Kurul gerekirse alt veya üst sınır koyabilir. İhtiyaç fazlasını yine şebeke işletmecisi belirler, parayı toplayıcı öder. Garanti sonrası fiyat ve mahsuplaşma kuralları siz toplayıcıya geçince değişmez.

İletime bağlı lisanssız üretici, günlük üretim planını (KGÜP) ve emre amade kapasitesini (EAK) kendisi bildirir. Bunun için sistem yetkisini toplayıcı verir. Dağıtıma bağlı lisanssız tesislerde ise toplayıcı, acil durum talimatlarını uygulayabilmek için uzaktan kontrol mekanizması kurar.

On yıllık alım garantisi süren lisanssız tesis toplayıcıya giremez. OSB tüzel kişiliğinin lisanssız tesisleri ve OSB üretim lisansı sahipleri de giremez.

{% source doc="aggregationRegulation" article="madde 2/2, 5/1, 5/3, 8/2, 9/1–2 ve 10/1–5" /%}
{% source doc="consolidatedDuy" article="madde 32/C, 69/8–11, 75/4 (e) ve 132/C-3" /%}
{% source doc="amendmentOctober2026" article="madde 16 (Yönetmelik 75/4 (e))" /%}
{% source doc="unlicensedRegulation" article="ek madde 2" /%}

## Toplayıcı neden DSG'ye giremez? {% #dsg-farki %}

Toplayıcı lisansı olan şirket dengeden sorumlu gruba (DSG) giremez. Tedarik lisansına toplayıcılık eklenen şirket de giremez. İkisi de grup sorumlusu olamaz.

Bir şirket toplayıcılık yetkisini sonradan alırsa kural o fatura döneminden itibaren işler. Katılımcıları DSG üyesiyse çıkarılır, grubun tarafıysa grup dağıtılır. Tüm lisanslı santrallerini toplayıcıya devreden üretim şirketi de aynı dönemde DSG'den çıkar veya grubu dağılır.

Aradaki fark her saat paraya yansır. Genel DSG kuralında bir üyenin bireysel dengesizliği grup içinde bir sınıra kadar sayılır. Bu sınır 1 Ocak 2027'den itibaren saatlik piyasa hacminin {rule:imbalance.groupLimit@2027-01-01}'udur. 2026'da {rule:imbalance.groupLimit@2026-12-31}'ti. Aşan kısım bireysel fiyattan grup sorumlusuna yazılır.

Toplayıcı ise denge sorumluluğunu aldığı üretim ve tüketim için tek dengeden sorumlu taraftır. Portföydeki ters yönlü sapmalar {rule:imbalance.groupLimit@2027-01-01} sınırına takılmadan birbirini kapatır. Piyasaya karşı teminatı ve dengesizliği toplayıcı üstlenir.

{% image src="toplayici-sorumluluk-akisi.svg" alt="Lisanslı GES'ten toplayıcıya ve piyasaya sorumluluk akışı: tesis sahibi dâhilî bilgiyi derhâl bildirir; toplayıcı GÖP, KGÜP ve DBP bildirimlerini yapar." caption="Lisanslı GES ile toplayıcı arasındaki sorumluluk ve normal piyasa takvimi." /%}

{% source doc="consolidatedDuy" article="madde 20/4–5, 34/3–4 ve 111/1–5" /%}
{% source doc="amendment2024" article="madde 6 ve 24" /%}
{% source doc="amendmentDecember2025" article="madde 2 (Yönetmelik 20/5)" /%}
{% source doc="aggregationRegulation" article="madde 5/7–8" /%}
{% source rule="imbalance.groupLimit" /%}

## Toplu KÜPST ne zaman geçerli olur? {% #toplu-kupst %}

KÜPST, üretim plandan toleransın dışına çıkacak kadar saptığında ödenen tutardır. Toplayıcıya geçmeniz tek başına toplu KÜPST getirmez. Kurul kararında iki ayrı hesap var.

**Dengeleme birimi topluluğu kurulmuşsa** hesap topluluk için birlikte yapılır. Topluluğa girecek lisanslı santraller aynı dengeleme bölgesinde ve aynı şebeke seviyesinde (dağıtım veya iletim) olmalı. Kendi başına dengeleme birimi olan santral giremez. Teknik şartlar da sağlanmalı, TEİAŞ topluluğu uygun bulup kaydetmeli.

Toplulukta her kaynak, toleransı gücü oranında etkiler. Örneğin {example:pool.solarMw} güneş ({rule:kupst.tolerance.licensed}) ile {example:pool.windMw} rüzgâr ({rule:kupst.tolerance.wind}) birleşince tolerans {example:pool.weightedTolerance} olur. Katsayı {rule:kupst.coefficient.aggregatorGroup} olarak sabit kalır, ayın arıza sayısı onu artırmaz.

**Topluluk kurulmamışsa** EPİAŞ, KÜPST'yi santraliniz için ayrı hesaplar. Depolamasız standart lisanslı GES'te tolerans {rule:kupst.tolerance.licensed}, katsayı {rule:kupst.coefficient.licensed} olur. Arıza kayıtları uzlaştırmaya esas veriş-çekiş birimi (UEVÇB) başına sayılır. Bir fatura döneminde {rule:kupst.manyFaults} veya daha fazla kayıt girilirse katsayı {rule:kupst.coefficient.licensedManyFaults}'e çıkar. Depolamalı ve birden çok kaynaklı tesislerin tolerans ve katsayı tablosu ayrıdır.

Taban fiyat her durumda {rule:kupst.priceFloor} olarak uygulanır.

Topluluğa girmeyen lisanssız GES'te hesaba yalnız üretim miktarı girer. Dağıtıma bağlı tesiste hesap piyasa katılımcısı başına yapılır ({rule:kupst.tolerance.unlicensedDistribution} tolerans, {rule:kupst.coefficient.unlicensedDistribution} katsayı). İletime bağlı tesiste esas olan santral başına hesaptır ({rule:kupst.tolerance.unlicensedTransmission} tolerans, {rule:kupst.coefficient.unlicensedTransmission} katsayı). Kurulun 14907 sayılı kararının 5'inci maddesindeki muafiyetler saklıdır.

{% source doc="deviationDecision" article="madde 1/3, 2/1 (b)–(f), 3/1–3, 4/1 ve 5" /%}
{% source doc="aggregationRegulation" article="madde 8/4–7" /%}
{% source doc="consolidatedDuy" article="madde 110/6" /%}
{% source rule="kupst.coefficient.aggregatorGroup" /%}
{% source rule="kupst.priceFloor" /%}

## Tek saatte üç senaryo: kendi başına, DSG ve toplayıcı {% #karsilastirma %}

2027'de bir öğle saati düşünün. {example:pool.solarMw} depolamasız standart lisanslı GES'iniz {example:standalone.sold@2027-01-15} sattı, KGÜP'e de aynı miktarı yazdı. Bulut geldi, net üretim {example:standalone.produced@2027-01-15}'te kaldı. Açığınız 4 MWh. Sistem de enerji açığında. PTF 2.500 TL/MWh, SMF 3.500 TL/MWh.

Tablodaki dengesizlik maliyeti net kayıptır. Açık için EPİAŞ'a ödediğiniz borçtan aynı miktarın PTF satış gelirini düştük. KÜPST bunun üstüne eklenir.

| Kalem | Kendi başına | DSG ({rule:imbalance.groupLimit@2027-01-01}) | Toplayıcı (örnek senaryo) |
| --- | ---: | ---: | ---: |
| Grup içi mahsuplaşma | Yok | En çok {example:pool.dsgCapMwh} | Portföy netine bağlı |
| Bireysel dengesizlik ek maliyeti | {example:standalone.netLoss@2027-01-15} | En az {example:dsg.netLoss@2027-01-15} | Portföy netine ve sözleşmeye bağlı |
| KÜPST (normal ay) | {example:standaloneKupst.amount@2027-01-15} | {example:standaloneKupst.amount@2027-01-15} | 0 TL (aşağıdaki topluluk) veya santral başına |
| Toplam ek maliyet (PTF'ye göre) | **{example:pool.standaloneTotal}** | En az **{example:pool.dsgMinTotal}** | Portföy netine ve sözleşmeye bağlı |

**Kendi başına** çalışan santral, 4 MWh açık için EPİAŞ'a {example:standalone.epiasAmount@2027-01-15} borçlanır. Aynı miktarın PTF karşılığı {example:standalone.dayAheadAmount@2027-01-15} eder. Aradaki fark {example:standalone.netLoss@2027-01-15}, KÜPST {example:standaloneKupst.amount@2027-01-15} tutar. Fatura döneminde UEVÇB başına {rule:kupst.manyFaults} veya daha fazla arıza kaydı girilirse KÜPST {example:pool.manyFaultsKupst}'ye çıkar.

**DSG'de** alışı ve çekişi olmayan santralin piyasa hacmi {example:standalone.sold@2027-01-15}'tir. Grup, açığın en çok {example:pool.dsgCapMwh}'ini kapatır. Kalan {example:dsg.billed@2027-01-15} bireysel fiyattan {example:dsg.netLoss@2027-01-15} ek maliyet doğurur. Grubun sonucu bunu değiştirmez. DSG'de KÜPST mahsuplaşmaz, {example:standaloneKupst.amount@2027-01-15} aynen kalır.

**Toplayıcıda** başka bir santral aynı saatte 4 MWh fazla üretirse portföy dengesizliği sıfırlanabilir.

KÜPST için {example:pool.solarMw} güneş ile {example:pool.windMw} rüzgârın aynı toplulukta olduğunu düşünün. Tolerans {example:pool.weightedTolerance} olur. Rüzgâr o saat 2 MWh fazla verirse {example:pool.plan}'lik toplam planda sapma {example:pool.dev}'e iner. Bu sapma {example:pool.toleranceMwh} toleransın altında kalır, topluluğun KÜPST'si **0 TL** çıkar. Yine de 2 MWh net portföy açığı sürer. Rüzgâr da açık verirse portföy maliyeti tek santralin üstüne çıkabilir.

Bu tutarlar karşılaştırma içindir, faturanıza yansıyanı sözleşmeniz belirler. Uç fiyatlı saatlerin 2027 tutarı [henüz kesinleşmedi](/tr/rehber/ges-2027-degisiklikleri/#dengesizlik-formulu). Ocak ayının şubatta yayımlanan dökümünde bu saatleri ayrıca inceleyin.

{% source rule="imbalance.k.deficit" /%}
{% source rule="imbalance.groupLimit" /%}
{% source rule="kupst.tolerance.licensed" /%}
{% source doc="deviationDecision" article="madde 1–4" /%}
{% source doc="amendment2025" article="madde 13 ve 20/b" /%}
{% source doc="amendmentDecember2026" article="madde 5" /%}

## YEKDEM'de plan üstü üretim riski sürer mi? {% #yekdem-plan-ustu %}

Evet. Lisanslı YEKDEM santraliniz toplayıcı portföyünde olsa da plan üstü üretim kuralına uyar.

Kural, TEİAŞ yük atma (YAT) talimatı verince devreye girer. Sistem enerji fazlasındayken PTF veya SMF eşik fiyatın altına inerse de aynı kural çalışır. O saatte net üretiminiz, talimat ve rezervlerle düzeltilmiş KGÜP'ü aştıysa aradaki fazlaya bakılır. PTF, yerli aksam dâhil YEK fiyatının altındaysa bu fazla YEKDEM desteği almaz. KGÜP bildirilmemişse KGÜP girdisi sıfır sayılır.

Dar bir istisna var. Santraliniz dengeleme birimi topluluğundaysa ve topluluk kendisine verilen talimatı yerine getirmezse bu fıkra o topluluğa uygulanmaz. Talimat topluluktaki bir santrale ayrıca verilirse kesinti kuralı o santral için yine geçerlidir. Talimatsız ucuz öğle saatlerinde veya topluluk dışındaki santrallerde risk sürer.

Toplayıcı ilk KGÜP'ü teslimden bir gün önce (G−1) {rule:plan.firstNotice}'a kadar bildirir. Bu ilk planı ve güncellemeleri siz de görmelisiniz. Yukarıdaki şartlar oluşursa düşük tutulan plan destek gelirinizi azaltabilir. Maddenin dayandığı eşik değerin 2027'deki durumunu [2027 değişiklikleri rehberinden](/tr/rehber/ges-2027-degisiklikleri/#dengesizlik-formulu) izleyin.

{% source doc="yekdemRegulation" article="madde 23/1, 23/3, 23/6 ve 23/7" /%}
{% source doc="consolidatedDuy" article="madde 73/7" /%}
{% source rule="plan.firstNotice" /%}

## Arızada {rule:dbp.reportWindow@2027-01-01} içinde DBP bildirimi ve ceza sorumluluğu {% #dbp-sorumlulugu %}

Arıza veya bakımla emre amade gücünüz değişirse bu, EPİAŞ Dâhilî Bilgi Platformunda (DBP) açıklanır. Eşik tesiste {rule:dbp.plantThreshold@2027-01-01}, portföyde {rule:dbp.portfolioThreshold@2027-01-01} ve üzeridir. Açıklama gecikmeden, kural olarak en geç **{rule:dbp.reportWindow@2027-01-01}** içinde yapılır; planlı bakımda süre karar kesinleşince başlar. Gece ve tatil de buna dâhildir. Meşru menfaat şartları varsa açıklama geciktirilebilir. Sebep kalkınca bilgiyle birlikte geciktirme kararı ve gerekçesi de açıklanır; olay gerçekleşmezse açıklama yapılmayabilir.

Toplayıcı, portföyündeki tesisin DBP açıklamasını yapar. Siz de piyasa katılımcısıysanız dâhilî bilgiyi toplayıcıya **derhâl** bildirmek zorundasınız. Piyasa katılımcısı değilseniz arızayı kime, nasıl bildireceğinizi sözleşmeye yazdırın.

Santraliniz küçük olsa da açıklama gerekebilir. Aynı portföydeki iki santralin emre amade gücü aynı anda 25 MW ve 28 MW düşsün. İkisi de tek başına {rule:dbp.plantThreshold@2027-01-01} tesis eşiğine ulaşmaz. Toplam 53 MW ise {rule:dbp.portfolioThreshold@2027-01-01} portföy eşiğini geçer. YEK-G santrallerinde arıza ve plansız bakım için sayısal güç eşiği aranmaz. Eşiğin altındaki olay da fiyatları önemli ölçüde etkileyebilecek dâhilî bilgiyse açıklanır.

Arıza bilgisi dâhilî bilgiyse açıklanmadan önce kullanılamaz. Bu bilgiyle işlem yapmak, teklif vermek, teklifi değiştirmek veya iptal etmek suistimaldir.

2027'de açıklama ihlalinde ve gerçek kişi suistimalinde **{rule:dbp.fine.disclosure@2027-01-01}** tutarına kadar ceza uygulanabilir. Şirket suistimalinde ceza **{rule:dbp.fine.abuseCompany@2027-01-01}** tutarına kadar çıkar. İhlalle kazanç veya zarar doğmuşsa ceza, bu tutarları aşsa bile bunun iki katından az olamaz.

EPDK idari para cezasını toplayıcıya kesse bile sözleşmede rücu maddesi, yani cezayı geri isteme hakkı bulunabilir. Bu maddenin sınırlarını imzadan önce okuyun. Bildirim akışını [KGÜP rehberindeki](/tr/rehber/kgup/#dbp) takvimle kurun. Arıza anında hangi saatlerin açık kaldığını ve DBP bildirim sınırını [arıza etkisi simülatöründe](/tr/hesapla/ariza/) görebilirsiniz.

{% source doc="transparencyRegulation" article="madde 4/1 (c), 7/1–6, 8 ve 13/1–3" /%}
{% source doc="dbpMinimumDataDecision" article="bent 3–4, 6 ve ek liste, sıra 1–3, 8 ve 17" /%}
{% source rule="dbp.reportWindow" /%}
{% source rule="dbp.fine.disclosure" /%}
{% source rule="dbp.fine.abuseCompany" /%}

## Santral sahibinin sözleşme ve aylık uzlaştırma kontrol listesi {% #sozlesme-kontrol %}

Toplayıcılık hizmeti anlaşması özel hukuka tabidir, EPDK onayına gitmez. İmzadan önce ve aylık dökümü denetlerken şu beş başlığı yazılı olarak netleştirin:

1. **Dengesizlik paylaşımı:** Portföy içi mahsuplaşmanın indirimi faturanıza nasıl yansıyor? Size bireysel dengesizlik fiyatı mı yazılıyor, yoksa portföyün gerçekleşen oranı mı bölüştürülüyor? 2027'de uç fiyatlı saatlerin tutarı sonradan değişirse farkı kim üstlenecek?
2. **KÜPST topluluğu ve dağıtımı:** Santraliniz dengeleme birimi topluluğunda mı, tek başına mı kayıtlı? Topluluğa KÜPST çıkarsa santrallere hangi saatlik formülle paylaştırılıyor?
3. **DBP arıza bildirimi:** Sahada arıza çıkınca kime haber verilecek? Hangi yazılı ve saat damgalı kanaldan, en geç kaçıncı dakikada? Gece ve tatilde kim nöbetçi? Geç bildirimde ceza rücusunun sınırı ne?
4. **Saatlik plan ve uzlaştırma dökümü:** G−1 {rule:plan.firstNotice} KGÜP değerini ve sonraki değişiklikleri görebiliyor musunuz? Gün içi piyasası (GİP) teslimden {rule:plan.intradayGateBeforeDelivery} önce kapanır, plan {rule:plan.updateAfterIntradayGate} daha güncellenir. Bunlardan önce veriye erişiminiz var mı? Ertesi ay yayımlanan ön ve nihai EPİAŞ uzlaştırma dökümlerini saat saat isteme hakkınız yazılı mı?
5. **Portföy sınırı ve çıkış şartı:** Toplayıcı {rule:aggregator.portfolioTotalLimit} veya lisanssızda {rule:aggregator.portfolioUnlicensedLimit} sınırına yaklaşırsa size nasıl haber verecek? Teminat iadesi ve fesih ihbar süresi kaç gün?

{% source doc="aggregationRegulation" article="madde 4/1 (j), 5/1 ve 10/1–5" /%}
{% source doc="consolidatedDuy" article="madde 69/1, 71/3, 132/A ve 132/Ç-18" /%}
{% source rule="plan.intradayGateBeforeDelivery" /%}

---

Son mevzuat kontrol tarihi: 29 Aralık 2026. Resmî yükümlülük ve sözleşme uyuşmazlıklarında güncel mevzuat metinlerini esas alın.

[Pyracast, güneş santralleri için saatlik üretim tahmini hazırlar ve seçtiğiniz saatte e-postayla gönderir.](/tr/)
