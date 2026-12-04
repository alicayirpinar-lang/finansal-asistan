"""4 Aralık 2026 tek seferlik düzeltme: iki hatanın bozduğu tez sonuçlarını
günlük kapanışlarla, takip kurallarını birebir uygulayarak yeniden hesaplar.

1) Takip kesintisi: GitHub takip.yml'i 31 Ekim'de (açık depoda 60 gün commit
   olmadığı için) kendiliğinden kapattı. 4 Aralık'ta geri açılınca birikmiş
   tezler vadelerinden haftalarca sonra, o günün fiyatıyla sonuçlandı; aradaki
   hedef/stop dokunuşları hiç görülmedi.
2) Eksi hedef aralığı: tracker._parse_range eksi işareti tanımıyordu; aralığı
   eksi kaydedilmiş tezlere (çoğu düşüş tezi) %10-20 varsayılan hedef uygulandı.

Kapsam: kesinti penceresinde takip edilmesi gereken tezler (yalnız kesinti
penceresi yeniden oynatılır) + aralığı eksi olan tezler (açılıştan itibaren
baştan oynatılır). Diğer tezlere dokunulmaz.

Kurallar tracker.check_thesis ile aynı sırada: stop ihlali > hedef üst sınırı >
hedef alt sınırı (tez açık kalır) > süre doldu. Takip seans kapanışlarından
sonra baktığı için her işlem günü bir kontrol yapılır, o günün kapanışıyla
(BIST 15:10, ABD 21:15 UTC). Bildirim gönderilmez. Eski sonuç kontrolleri
silinmez, sonucu "duzeltildi:<eski>" olarak işaretlenir.

Kullanım (depo kökünden):
  python tools/kesinti_duzeltme.py            # kuru çalıştırma: sadece özet
  python tools/kesinti_duzeltme.py --uygula   # veritabanına yazar
"""
import os
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import yfinance as yf

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src import prices, storage  # noqa: E402
from src.tracker import _horizon_days, _parse_range  # noqa: E402

UTC = timezone.utc
KESINTI_BASLANGIC = datetime(2026, 10, 31, 15, 10, tzinfo=UTC)  # ilk kaçırılan takip
KESINTI_BITIS = datetime(2026, 12, 4, 18, 58, tzinfo=UTC)       # elle tetiklenen ilk takip
KONTROL_SAATI = {"BIST": (15, 10), "US": (21, 15)}
COZULMUS = ("hedefe_ulasti", "tez_bozuldu", "suresi_doldu")
ALANLAR = ("id,symbol,market,direction,status,notification_tier,entry_price_ref,"
           "invalidation_condition,target_range_pct,draft_chain,created_at,resolved_at")


def _tarih(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def kapsam():
    """[(tez, neden, oynatma_baslangici, oynatma_sonu|None)]"""
    c = storage.get_client()
    cozulmus, bas = [], 0
    while True:  # PostgREST sayfa sınırı (1000)
        parca = (c.table("theses").select(ALANLAR).in_("status", list(COZULMUS))
                 .order("id").range(bas, bas + 999).execute().data)
        cozulmus += parca
        if len(parca) < 1000:
            break
        bas += 1000
    takipte = storage.open_theses() + storage.taslak_gozlem_theses()

    secilen = {}
    for t in cozulmus + takipte:
        if not t.get("entry_price_ref"):
            continue
        acilis = _tarih(t["created_at"])
        cozum = _tarih(t.get("resolved_at"))
        kesintide = acilis < KESINTI_BITIS and (
            t["status"] not in COZULMUS or (cozum and cozum >= KESINTI_BITIS - timedelta(minutes=5)))
        eksi = "-" in str(t.get("target_range_pct") or "")
        if eksi:
            neden = "eksi hedef aralığı" + (" ve takip kesintisi" if kesintide else "")
            secilen[t["id"]] = (t, neden, acilis, None)
        elif kesintide:
            secilen[t["id"]] = (t, "takip kesintisi", max(acilis, KESINTI_BASLANGIC), KESINTI_BITIS)
    return list(secilen.values())


def kapanislar(kayitlar):
    """Ham (temettü/bölünme düzeltmesiz) günlük kapanışlar — takip de canlı ham
    fiyata bakıyor; referans ve stop fiyatları da ham."""
    baslangic = min(k[2] for k in kayitlar).date() - timedelta(days=5)
    bitis = date.today() + timedelta(days=1)
    tickerlar = sorted({prices.yf_ticker(k[0]["symbol"], k[0]["market"]) for k in kayitlar})
    seriler = {}
    for i in range(0, len(tickerlar), 50):
        grup = tickerlar[i:i + 50]
        df = yf.download(grup, start=baslangic.isoformat(), end=bitis.isoformat(),
                         auto_adjust=False, group_by="ticker", progress=False, threads=True)
        for tkr in grup:
            try:
                s = df[tkr]["Close"]
            except KeyError:
                continue
            if hasattr(s, "columns"):
                s = s.iloc[:, 0]
            s = s.dropna()
            if getattr(s.index, "tz", None) is not None:
                s.index = s.index.tz_localize(None)
            if not s.empty:
                seriler[tkr] = s
    return seriler


def yeniden_oynat(t, seri, bas, son):
    """tracker.check_thesis kurallarıyla günlük kapanış üzerinden oynatır.
    Dönen: ("sonuc", durum, an, fiyat, kazanc, gecen, ufuk, stop) ya da ("acik",)."""
    sign = 1 if t["direction"] == "yukselis" else -1
    entry = float(t["entry_price_ref"])
    stop = (t.get("invalidation_condition") or {}).get("stop_fiyat")
    alt, ust = _parse_range(t["target_range_pct"])
    ufuk = _horizon_days(t.get("draft_chain") or {})
    acilis = _tarih(t["created_at"])
    saat, dakika = KONTROL_SAATI.get(t["market"], (21, 15))
    simdi = datetime.now(UTC)
    for gun, kapanis in seri.items():
        an = datetime(gun.year, gun.month, gun.day, saat, dakika, tzinfo=UTC)
        if an <= acilis or an < bas:
            continue
        if (son and an >= son) or an > simdi:
            break
        fiyat = float(kapanis)
        kazanc = sign * (fiyat - entry) / entry * 100
        gecen = (an - acilis).days
        if stop and sign * (fiyat - float(stop)) < 0:
            return ("sonuc", "tez_bozuldu", an, fiyat, kazanc, gecen, ufuk, stop)
        if kazanc >= ust:
            return ("sonuc", "hedefe_ulasti", an, fiyat, kazanc, gecen, ufuk, stop)
        if kazanc >= alt:
            continue  # hedefe yaklaşıldı: tez açık kalır
        if gecen > ufuk:
            return ("sonuc", "suresi_doldu", an, fiyat, kazanc, gecen, ufuk, stop)
    return ("acik",)


def degisiklik(t, sonuc, neden):
    """Yazılacak değişikliğin özeti; değişiklik yoksa None."""
    cozulmus = t["status"] in COZULMUS
    if sonuc[0] == "sonuc":
        durum, an = sonuc[1], sonuc[2]
        eski_an = _tarih(t.get("resolved_at"))
        if cozulmus and durum == t["status"] and eski_an and abs((eski_an - an).total_seconds()) < 3600:
            return None
        return ("coz", durum)
    # Doğru kurallarla bu tarihe kadar sonuçlanmıyor:
    if cozulmus and "eksi" in neden:
        return ("geri_ac", "taslak" if t.get("notification_tier") == "gozlem" else "acik")
    return None  # kesinti penceresinde tetik yok — gerçek sonuç/takip geçerli


def uygula(t, sonuc, neden, karar):
    c = storage.get_client()
    eski = (c.table("thesis_checks").select("id,result").eq("thesis_id", t["id"])
            .in_("result", list(COZULMUS)).execute().data)
    for k in eski:
        c.table("thesis_checks").update({"result": "duzeltildi:" + k["result"]}).eq("id", k["id"]).execute()
    if karar[0] == "coz":
        _, durum, an, fiyat, kazanc, gecen, ufuk, stop = sonuc
        notlar = {"tez_bozuldu": f"stop ihlali: fiyat {fiyat:.2f}, stop {stop}",
                  "hedefe_ulasti": f"hedef aşıldı: %{kazanc:.1f}",
                  "suresi_doldu": f"{ufuk} günlük ufuk doldu, sonuç: %{kazanc:.1f}"}
        c.table("theses").update({
            "status": durum, "resolved_at": an.isoformat(), "expected_horizon_days": ufuk,
            "resolution_note": f"{notlar[durum]} [geçmiş kapanışla düzeltildi: {neden}]",
        }).eq("id", t["id"]).execute()
        c.table("thesis_checks").insert({
            "thesis_id": t["id"], "checked_at": an.isoformat(),
            "price_at_check": round(fiyat, 4), "result": durum,
            "signal_snapshot": {"price": round(fiyat, 4), "entry": float(t["entry_price_ref"]),
                                "gain_pct": round(kazanc, 2), "stop": stop,
                                "elapsed_days": gecen, "horizon_days": ufuk,
                                "duzeltme": "4 Aralık 2026: " + neden, "onceki_durum": t["status"]},
        }).execute()
    else:
        c.table("theses").update({
            "status": karar[1], "resolved_at": None,
            "resolution_note": f"[4 Aralık 2026: {neden} yüzünden erken kapatılmıştı, yeniden takipte]",
        }).eq("id", t["id"]).execute()


def main():
    yaz = "--uygula" in sys.argv
    kayitlar = kapsam()
    print(f"Kapsam: {len(kayitlar)} tez — " + ", ".join(
        f"{n}: {a}" for n, a in Counter(k[1] for k in kayitlar).most_common()))
    seriler = kapanislar(kayitlar)

    gecisler, veri_yok, ornekler, yazilan = Counter(), 0, [], 0
    for t, neden, bas, son in kayitlar:
        seri = seriler.get(prices.yf_ticker(t["symbol"], t["market"]))
        if seri is None:
            veri_yok += 1
            continue
        sonuc = yeniden_oynat(t, seri, bas, son)
        karar = degisiklik(t, sonuc, neden)
        if karar is None:
            gecisler[(t["status"], "(değişmez)")] += 1
            continue
        gecisler[(t["status"], karar[1])] += 1
        if len(ornekler) < 10 and karar[0] == "coz":
            ornekler.append(f"  {t['symbol']:<6} {t['direction']:<8} {t['status']:>13} -> {karar[1]:<13} "
                            f"{sonuc[2].date()} kazanç %{sonuc[4]:+.1f} ({neden})")
        if yaz:
            uygula(t, sonuc, neden, karar)
            yazilan += 1

    print(f"Fiyat verisi bulunamayan: {veri_yok}")
    print("Geçişler (eski -> yeni):")
    for (eski, yeni), n in sorted(gecisler.items(), key=lambda x: -x[1]):
        print(f"  {eski:>13} -> {yeni:<13} {n}")
    print("Örnekler:")
    for o in ornekler:
        print(o)
    print(f"{'YAZILDI' if yaz else 'KURU ÇALIŞTIRMA — hiçbir şey yazılmadı'}: {yazilan} tez")


if __name__ == "__main__":
    main()
