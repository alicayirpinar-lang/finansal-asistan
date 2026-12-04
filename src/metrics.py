"""Getiri metrikleri (plan bölüm 7.4) — kullanıcının asıl hedefini ölçer:
"sistemi bir yıl takip etseydim portföyüm ne kazandırırdı?"

Üç kapsam (scope):
  gercek / deneme — portföy bazlı: toplam getiri, XIRR, benchmark karşılaştırması
  tezler          — tez bazlı: isabet oranı, ort. kazanç/kayıp, expectancy

Her rapor turunda hesaplanıp portfolio_metrics'e anlık görüntü yazılır;
dashboard son kaydı okur. Az veriyle dürüst davranır: hesaplanamayan metrik
None kalır ve 'notlar' alanında nedeni yazar.
"""
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import yfinance as yf

from src import prices, storage

MIN_XIRR_DAYS = 7      # bundan kısa sürede yıllıklandırma yanıltıcı olur
MIN_THESES = 5         # bundan az çözülmüş tezle expectancy anlamsız
BENCH = {"BIST100": "XU100.IS", "S&P500": "^GSPC"}


def _xirr(cashflows):
    """Düzensiz nakit akışlarından yıllık getiri. cashflows: [(date, tutar)].
    Negatif = yatırılan para, pozitif = geri dönen/mevcut değer. Bisection —
    scipy bağımlılığı olmadan sağlam kök bulma."""
    if len(cashflows) < 2:
        return None
    t0 = min(d for d, _ in cashflows)

    def npv(rate):
        return sum(cf / (1 + rate) ** ((d - t0).days / 365.0) for d, cf in cashflows)

    lo, hi = -0.999, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        f = npv(mid)
        if abs(f) < 1e-9:
            break
        if f * f_lo < 0:
            hi = mid
        else:
            lo, f_lo = mid, f
    return round(mid * 100, 2)


def _benchmark_return(ticker, start):
    """start'tan bugüne buy-and-hold getirisi (%)."""
    try:
        df = yf.download(ticker, start=start.isoformat(), progress=False,
                         auto_adjust=True)
        closes = df["Close"]
        if hasattr(closes, "columns"):  # tek sembolde de MultiIndex dönebiliyor
            closes = closes.iloc[:, 0]
        closes = closes.dropna()
        if len(closes) < 2:
            return None
        return round(float(closes.iloc[-1] / closes.iloc[0] - 1) * 100, 2)
    except Exception:
        return None


def portfolio_scope(ptype):
    """Bir portföy türünün (gercek/deneme) getiri metrikleri."""
    rows = (storage.get_client().table("portfolio").select("*")
            .eq("portfolio_type", ptype).order("entry_date").execute().data)
    if not rows:
        return None
    notlar = []
    flows = []            # XIRR nakit akışları
    yatirilan = 0.0
    acik_deger = 0.0
    gerceklesen = 0.0     # kapalı pozisyonlardan dönen para
    today = datetime.now(timezone.utc).date()

    for p in rows:
        ep = float(p["entry_price"])
        entry_d = date.fromisoformat(p["entry_date"])
        if p["status"] == "acik":
            qty = float(p["quantity"])
            cur = prices.current_price(p["symbol"], p["market"])
            if cur is None:
                cur = ep
                notlar.append(f'{p["symbol"]}: güncel fiyat alınamadı, alış fiyatı varsayıldı')
            yatirilan += qty * ep
            acik_deger += qty * cur
            flows.append((entry_d, -qty * ep))
            # kısmen kapatılmış açık pozisyonun kapanan dilimi de sayılmalı
            cq = float(p.get("closed_quantity") or 0)
            if cq:
                yatirilan += cq * ep
                flows.append((entry_d, -cq * ep))
                cp = p.get("close_price")
                if cp is None:
                    gerceklesen += cq * ep
                    flows.append((today, cq * ep))
                    notlar.append(f'{p["symbol"]}: kısmi satış fiyatı kayıtlı değil, %0 varsayıldı')
                else:
                    gerceklesen += cq * float(cp)
                    flows.append((today, cq * float(cp)))
        else:  # kapalı
            cq = float(p.get("closed_quantity") or p["quantity"])
            closed_d = date.fromisoformat(p["closed_at"][:10]) if p.get("closed_at") else today
            yatirilan += cq * ep
            flows.append((entry_d, -cq * ep))
            cp = p.get("close_price")
            if cp is None:
                cp = ep
                notlar.append(f'{p["symbol"]}: satış fiyatı kayıtlı değil, %0 varsayıldı')
            gerceklesen += cq * float(cp)
            flows.append((closed_d, cq * float(cp)))

    if not yatirilan:
        return None
    if acik_deger:
        flows.append((today, acik_deger))

    toplam_getiri = round((acik_deger + gerceklesen - yatirilan) / yatirilan * 100, 2)

    baslangic = min(d for d, _ in flows)
    gun = (today - baslangic).days
    xirr = None
    if gun >= MIN_XIRR_DAYS:
        xirr = _xirr(flows)
    else:
        notlar.append(f"süre çok kısa ({gun} gün) — XIRR {MIN_XIRR_DAYS}. günden sonra hesaplanır")

    benchmark = {ad: _benchmark_return(tkr, baslangic) for ad, tkr in BENCH.items()}
    if gun < 2:
        notlar.append("benchmark için de süre çok kısa — birkaç gün sonra anlamlı olur")

    return {
        "yatirilan": round(yatirilan, 2),
        "acik_deger": round(acik_deger, 2),
        "gerceklesen": round(gerceklesen, 2),
        "toplam_getiri_pct": toplam_getiri,
        "xirr_pct": xirr,
        "benchmark_pct": benchmark,
        "baslangic": baslangic.isoformat(),
        "gun": gun,
        "acik_pozisyon": sum(1 for p in rows if p["status"] == "acik"),
        "kapali_pozisyon": sum(1 for p in rows if p["status"] != "acik"),
        "notlar": notlar,
    }


def _isabet_hesapla(items):
    """Bir tez listesinden (dict: pct, gun) isabet/ortalama/expectancy/süre hesaplar —
    thesis_scope() ve segment kırılımı aynı formülü paylaşır.

    20 Ağustos 2026: ortalama kazanç/kayıp tek başına eksikti — kaç günde
    geldiği bilinmeden expectancy'yi yıllıklandırmak/yorumlamak mümkün değildi
    (ör. varant vadesi seçimi için de gerekli bilgi). 'gun' = tez açılışından
    son kontrolün (=sonuçlanma anının) çekildiği ana kadar geçen süre."""
    n = len(items)
    gains = [it["pct"] for it in items]
    kazananlar = [g for g in gains if g > 0]
    kaybedenler = [abs(g) for g in gains if g <= 0]
    isabet = len(kazananlar) / n
    ort_kazanc = sum(kazananlar) / len(kazananlar) if kazananlar else 0.0
    ort_kayip = sum(kaybedenler) / len(kaybedenler) if kaybedenler else 0.0
    gunler = sorted(it["gun"] for it in items if it.get("gun") is not None)
    ort_gun = sum(gunler) / len(gunler) if gunler else None
    medyan_gun = gunler[len(gunler) // 2] if gunler else None
    return {
        "n": n,
        "isabet_orani": round(isabet, 3),
        "ort_kazanc_pct": round(ort_kazanc, 2),
        "ort_kayip_pct": round(ort_kayip, 2),
        "expectancy_pct": round(isabet * ort_kazanc - (1 - isabet) * ort_kayip, 2),
        "ort_gun": round(ort_gun, 1) if ort_gun is not None else None,
        "medyan_gun": round(medyan_gun, 1) if medyan_gun is not None else None,
    }


# 4 Aralık 2026: isabet oranı 50'ye göre okunuyordu — ama hisseler genelde
# yukarı sürüklendiği için "hiç bakmadan hep yükselir demek" de %50'nin
# üstünde isabet alır. Doğru kıyas, aynı tezler ve aynı tarih aralıkları
# üzerinde bu taban oran ile endeksin aynı aralıktaki hareketidir (yöntem:
# arXiv 2607.12248 "When Directional Accuracy Lies" — TimesFM araştırması
# sırasında bulundu). Tez bazında hiç ölçülmüyordu.
ENDEKS = {"BIST": BENCH["BIST100"], "US": BENCH["S&P500"]}
KAPANIS_SAATI_UTC = {"BIST": 15, "US": 21}   # seans kapanışı, yaklaşık


def _endeks_kapanislari(baslangic):
    """Tez dönemini kapsayan günlük endeks kapanışları: {piyasa: Series}."""
    seriler = {}
    for piyasa, tkr in ENDEKS.items():
        df = yf.download(tkr, start=baslangic.isoformat(), progress=False,
                         auto_adjust=True)
        closes = df["Close"]
        if hasattr(closes, "columns"):  # tek sembolde de MultiIndex dönebiliyor
            closes = closes.iloc[:, 0]
        closes = closes.dropna()
        if getattr(closes.index, "tz", None) is not None:
            closes.index = closes.index.tz_localize(None)
        seriler[piyasa] = closes
    return seriler


def _endeks_o_an(seri, an, piyasa):
    """`an` itibarıyla bilinen son endeks kapanışı: o günün seansı kapanmışsa
    o günün, kapanmamışsa bir önceki işlem gününün kapanışı. Tez fiyatları seans
    içi anlık fiyat olduğundan yarım günlük bir sapma kalır — iki uçta aynı kural
    uygulandığı için yöne dönük yanlılık yaratmaz, sadece gürültü ekler."""
    gun = an.date() if an.hour >= KAPANIS_SAATI_UTC[piyasa] else an.date() - timedelta(days=1)
    deger = seri.asof(pd.Timestamp(gun))
    return float(deger) if pd.notna(deger) else None


def _kiyas_hesapla(items):
    """Aynı tezler, aynı tarih aralıkları üzerinde:
    - hep_yukselir_isabet: hiç bakmadan "yükselir" deseydik isabet (taban oran)
    - fazla_isabet: sistemin isabeti eksi taban oran — asıl yön becerisi
    - mcnemar: iki kural aynı tezde ayrıştığında kim haklı çıktı (yükseliş
      tezlerinde ikisi aynı şeyi söyler; farkı yalnız düşüş tezleri yaratır)
    - ort_getiri = ort_endeks_katkisi + ort_alfa: getirinin ne kadarı sadece
      endeksin tez yönünde gitmesinden, ne kadarı hisse seçiminden geliyor
    - alfa_t / alfa_ga95: seçim becerisi sıfırdan anlamlı biçimde farklı mı"""
    n = len(items)
    sistem = [it["pct"] > 0 for it in items]
    taban = [round(it["ham"], 2) > 0 for it in items]
    lehte = sum(1 for s, t in zip(sistem, taban) if s and not t)
    aleyhte = sum(1 for s, t in zip(sistem, taban) if t and not s)
    alfalar = [it["sign"] * (it["ham"] - it["endeks"]) for it in items]
    ort_alfa = sum(alfalar) / n
    se = None
    if n > 1:
        var = sum((a - ort_alfa) ** 2 for a in alfalar) / (n - 1)
        se = (var / n) ** 0.5
    return {
        "n": n,
        "sistem_isabet": round(sum(sistem) / n, 3),
        "hep_yukselir_isabet": round(sum(taban) / n, 3),
        "fazla_isabet": round((lehte - aleyhte) / n, 3),
        "mcnemar_lehte": lehte,
        "mcnemar_aleyhte": aleyhte,
        "mcnemar_z": round((lehte - aleyhte) / (lehte + aleyhte) ** 0.5, 2) if lehte + aleyhte else None,
        "ort_getiri_pct": round(sum(it["sign"] * it["ham"] for it in items) / n, 2),
        "ort_endeks_katkisi_pct": round(sum(it["sign"] * it["endeks"] for it in items) / n, 2),
        "ort_alfa_pct": round(ort_alfa, 2),
        "alfa_pozitif_oran": round(sum(1 for a in alfalar if a > 0) / n, 3),
        "alfa_t": round(ort_alfa / se, 2) if se else None,
        "alfa_ga95": [round(ort_alfa - 1.96 * se, 2), round(ort_alfa + 1.96 * se, 2)] if se else None,
    }


def _piyasa_kiyasi(gains):
    """Her teze açılış→kapanış aralığındaki endeks getirisini ("endeks") ekler;
    genel + piyasa + yön kırılımında kıyas döner. Yeterli veri yoksa None."""
    tarihli = [g for g in gains
               if g["acilis"] and g["kapanis"] and g["piyasa"] in ENDEKS]
    if len(tarihli) < MIN_THESES:
        return None
    seriler = _endeks_kapanislari(min(g["acilis"] for g in tarihli).date() - timedelta(days=10))
    for g in tarihli:
        seri = seriler.get(g["piyasa"])
        if seri is None or seri.empty:
            continue
        bas = _endeks_o_an(seri, g["acilis"], g["piyasa"])
        son = _endeks_o_an(seri, g["kapanis"], g["piyasa"])
        if bas and son:
            g["endeks"] = (son / bas - 1) * 100
    olculen = [g for g in gains if "endeks" in g]
    if len(olculen) < MIN_THESES:
        return None

    def kirilim(anahtar):
        gruplar = {}
        for g in olculen:
            gruplar.setdefault(g[anahtar], []).append(g)
        return {k: _kiyas_hesapla(v) for k, v in gruplar.items() if len(v) >= MIN_THESES}

    return {
        "genel": _kiyas_hesapla(olculen),
        "piyasalar": kirilim("piyasa"),
        "yonler": kirilim("yon"),
        "olculemeyen": len(gains) - len(olculen),
        "endeksler": ENDEKS,
    }


def _sonuc_kontrolu(t):
    """Tezi SONUÇLANDIRAN kontrol satırı (result == status); yoksa en son
    kontrol. 4 Aralık 2026: eskiden her zaman en son kontrol alınıyordu —
    geçmiş kapanışla düzeltilen tezlerde düzeltme satırı daha eski tarihli
    olduğundan sonraki kontroller onu gölgeliyordu."""
    tablo = storage.get_client().table("thesis_checks")
    satir = (tablo.select("checked_at,price_at_check").eq("thesis_id", t["id"])
             .eq("result", t["status"]).order("checked_at", desc=True)
             .limit(1).execute().data)
    if satir:
        return satir
    return (tablo.select("checked_at,price_at_check").eq("thesis_id", t["id"])
            .order("checked_at", desc=True).limit(1).execute().data)


def thesis_scope():
    """Çözülmüş tezlerden isabet + expectancy (plan 7.4). Deneme portföyünden
    bağımsızdır — sistemin öğrenme/başarı ölçüsü tezlerin kendisidir.

    31 Temmuz 2026: harmanlanmış tek sayı, "düşük güven/hiç önerilmemiş"
    tezlerin (çoğunluk) "orta/kritik" (gerçekten bildirim giden) tezlerin
    performansını gizlemesine yol açıyordu (ör. ABD makro/düşük segmenti
    %0 isabetliyken genel oran %71 görünüyordu). `segmentler` alanı
    (kaynak × güven kırılımı, isabet_karnesi view'ıyla aynı gruplama ama
    yüzdesel büyüklüklerle) bunu görünür kılar."""
    resolved = (storage.get_client().table("theses")
                .select("id,symbol,direction,status,entry_price_ref,kaynak,final_confidence,created_at,market")
                .in_("status", ["hedefe_ulasti", "tez_bozuldu", "suresi_doldu"])
                .not_.is_("entry_price_ref", "null").execute().data)
    gains = []
    for t in resolved:
        checks = _sonuc_kontrolu(t)
        if not checks or not checks[0]["price_at_check"]:
            continue
        ref = float(t["entry_price_ref"])
        son = float(checks[0]["price_at_check"])
        sign = 1 if t["direction"] == "yukselis" else -1
        gun = acilis = kapanis = None
        try:
            acilis = datetime.fromisoformat(t["created_at"].replace("Z", "+00:00"))
            kapanis = datetime.fromisoformat(checks[0]["checked_at"].replace("Z", "+00:00"))
            gun = round((kapanis - acilis).total_seconds() / 86400, 1)
        except (TypeError, ValueError, KeyError):
            acilis = kapanis = None
        ham = (son - ref) / ref * 100
        gains.append({
            "symbol": t["symbol"], "status": t["status"],
            "kaynak": t.get("kaynak") or "haber",
            "final_confidence": t.get("final_confidence") or "dusuk",
            "pct": round(ham * sign, 2),
            "gun": gun,
            # piyasa kıyası için (çıktıya yazılmaz):
            "ham": ham, "sign": sign, "yon": t["direction"], "piyasa": t.get("market"),
            "acilis": acilis, "kapanis": kapanis,
        })

    n = len(gains)
    out = {"cozulmus_tez": n, "notlar": []}
    if n < MIN_THESES:
        out["notlar"].append(f"yetersiz veri ({n} çözülmüş tez) — "
                             f"expectancy ≥{MIN_THESES} tezle hesaplanır")
        return out

    genel = _isabet_hesapla(gains)
    genel.pop("n", None)  # cozulmus_tez zaten ayni bilgiyi tasiyor
    out.update(genel)

    segment_gruplari = {}
    for g in gains:
        key = (g["kaynak"], g["final_confidence"])
        segment_gruplari.setdefault(key, []).append(g)
    segmentler = []
    for (kaynak, guven), items in segment_gruplari.items():
        if len(items) < 2:  # tek örnekli segment yorum taşımaz, gösterilmez
            continue
        segmentler.append({"kaynak": kaynak, "final_confidence": guven, **_isabet_hesapla(items)})
    segmentler.sort(key=lambda s: -s["n"])
    out["segmentler"] = segmentler

    try:
        kiyas = _piyasa_kiyasi(gains)
        if kiyas:
            out["kiyas"] = kiyas
            for s in segmentler:
                items = [g for g in segment_gruplari[(s["kaynak"], s["final_confidence"])]
                         if "endeks" in g]
                if len(items) >= MIN_THESES:
                    k = _kiyas_hesapla(items)
                    s["fazla_isabet"] = k["fazla_isabet"]
                    s["ort_alfa_pct"] = k["ort_alfa_pct"]
    except Exception as e:  # kıyas ek bilgi — çökerse ana metrikler yine yazılsın
        out["notlar"].append(f"piyasa kıyası hesaplanamadı: {type(e).__name__}: {e}")
    return out


def compute_and_store():
    """Tüm kapsamları hesapla ve portfolio_metrics'e yaz. Rapor turundan çağrılır."""
    client = storage.get_client()
    results = {}
    for scope, fn in (("gercek", lambda: portfolio_scope("gercek")),
                      ("deneme", lambda: portfolio_scope("deneme")),
                      ("tezler", thesis_scope)):
        m = fn()
        if m is not None:
            client.table("portfolio_metrics").insert(
                {"scope": scope, "metrics": m}).execute()
            results[scope] = m
    return results
