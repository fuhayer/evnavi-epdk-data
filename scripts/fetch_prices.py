#!/usr/bin/env python3
"""Şarj operatörlerinin güncel kWh fiyatlarını KENDİ RESMİ SİTELERİNDEN çeker → data/prices.json

EPDK verisinde fiyat yoktur. Her operatör için resmi fiyat sayfası ve fiyatı okuyan bir desen tanımlıdır.
Bir sayfa okunamazsa (site değişti, erişilemedi) uydurma değer üretilmez: önceki geçerli fiyat
`checkedAt` tarihiyle korunur ve `stale: true` olarak işaretlenir.

Yardımcı siteler (öncelik hep resmi sitede): resmi sayfası betikte olmayan ya da okunamayan/engelleyen
firmalar için fiyat karşılaştırma siteleri (sarjharitasi.tr, sarjfiyatlari.com.tr) okunur. İkisinde de varsa
son kontrol tarihi en yeni olan alınır; 90 günden eski değer alınmaz. Bu kayıtlar `sourceKind: "aggregator"`.

Kullanım: python3 scripts/fetch_prices.py
"""

from __future__ import annotations

import html
import json
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Safari/605.1.15"
# robots.txt kontrolünde kendimizi bu adla tanıtırız.
BOT_NAME = "evnavi-epdk-data"
NUM = r"(\d{1,2}[.,]\d{1,2})"

# brand: EPDK verisindeki "marka" alanı. Desenler sayfanın düz metni üzerinde çalışır ("raw": True ise
# sayfaya gömülü veri dahil ham HTML üzerinde); her desen 1 (tek fiyat) veya 2 (en düşük–en yüksek) sayı yakalar.
# Not: Eşarj (esarj.com) robots.txt ile tüm otomatik erişimi yasakladığı için listede yoktur.
OPERATORS = [
    {"brand": "zes", "url": "https://zes.net/tr/fiyatlandirma",
     "ac": rf"AC\s*{NUM}\s*₺",
     "dc": rf"DC-2\s*{NUM}\s*₺\s*/\s*kWh\s*-\s*{NUM}\s*₺",
     "note": "Fiyatlar lokasyona göre değişebilir."},
    {"brand": "Trugo", "url": "https://www.trugo.com.tr/price",
     "ac": rf"AC cihazlar için 1 kWh ücreti\s*{NUM}\s*TL",
     "dc": rf"DC cihazlar için 1 kWh ücreti\s*{NUM}\s*TL\s*-\s*{NUM}\s*TL",
     "note": "Fiyatlar lokasyona göre değişebilir."},
    {"brand": "EN YAKIT", "url": "https://www.enyakit.com.tr/ucretlendirme",
     "dc": rf"{NUM}\s*TL/kWh fiyatla",
     "note": "Ağın tamamı DC. Seçili istasyonlarda kampanyalı fiyat uygulanabilir."},
    {"brand": "oncharge", "url": "https://www.oncharge.com.tr/fiyatlar",
     # Sayfada kampanya fiyatları da var ("Genel fiyat" öncesi); genel tarife güç sınırıyla yazılan satırdır.
     "ac": rf"AC şarj\s*{NUM}\s*TL/kWh\s*22",
     "dc": rf"DC hızlı şarj\s*{NUM}\s*TL/kWh\s*40",
     "note": "Lokasyon veya soket bazlı fiyatlar değişebilir."},
    {"brand": "Otojet", "url": "https://www.oto-jet.com.tr/fiyatlarimiz",
     "ac": rf"AC Tarife\s*₺\s*{NUM}",
     "dc": rf"DC Tarife\s*₺\s*{NUM}"},
    {"brand": "D-Charge", "url": "https://dcharge.com.tr/tarifeler",
     "ac": rf"Tüm AC Soketler\s*{NUM}\s*TL",
     "dc": rf"Tüm DC Soketler\s*{NUM}\s*TL"},
    {"brand": "beefull", "url": "https://beefull.com/tarifeler/elektrikli-arac-tarifesi/",
     "ac": rf"AC SOKET TARİFESİ\s*Fiyat\s*/\s*Birim\s*{NUM}\s*TL",
     "dc": rf"DC SOKET TARİFESİ\s*Fiyat\s*/\s*Birim\s*{NUM}\s*TL"},
    {"brand": "ovolt", "url": "https://ovolt.com.tr/tarifeler", "raw": True,
     "ac": rf'"currentType":"AC","oldPrice":"[^"]*","currentPrice":"{NUM}\s*TL',
     "dc": rf'"currentType":"DC","oldPrice":"[^"]*","currentPrice":"{NUM}\s*TL\s*-\s*{NUM}\s*TL',
     "note": "Seçili lokasyonlarda kampanyalı fiyat uygulanabilir."},
    # Astor sitesi fiyatı kendi harita servisinden (echargo) yükler; site de bu özeti gösterir.
    {"brand": "ASTOR", "url": "https://astorsarj.com.tr",
     "api": "https://map-api.echargo.com/api/app/tariff/summary", "kind": "echargo"},
    {"brand": "K-ŞARJ", "url": "https://ksarj.com/fiyatlandirma/",
     "ac": rf"AC Soket Tarifesi\s*₺\s*{NUM}",
     "dc": rf"DC Soket Tarifesi\s*₺\s*{NUM}"},
    {"brand": "KES", "url": "https://kessarj.com/fiyat-ve-tarifeler",
     "ac": rf"tüm AC soketler\s*{NUM}\s*TL",
     "dc": rf"kadar tüm DC soketler\s*{NUM}\s*TL.*?ve üzeri tüm DC Soketler\s*{NUM}\s*TL"},
    {"brand": "AKSA ŞARJ", "url": "https://www.aksasarj.com.tr/ucretler",
     "ac": rf"AC\s*{NUM}\s*-\s*{NUM}\s*TL\s*/\s*kWh",
     "dc": rf"kWh\s*DC\s*{NUM}\s*-\s*{NUM}\s*TL",
     "note": "Fiyatlar lokasyona göre değişebilir."},
    {"brand": "MKS-ŞARJ", "url": "https://mkssarj.com/tarife",
     "ac": rf"AC Tip 2 Soketler\s*{NUM}\s*TL",
     "dc": rf"DC CCS\s*{NUM}\s*TL"},
    {"brand": "MİGGO", "url": "https://www.mig-go.com",
     "ac": rf"AC Tarife\s*{NUM}\s*₺",
     "dc": rf"DC Tarife\s*{NUM}\s*₺"},
    {"brand": "NEVA ŞARJ", "url": "https://nevasarj.com/sayfalar/istasyonlarimiz/arac-sarj-ac-dc-kwh-fiyat-tarifeleri.html",
     "ac": rf"AC Soketler\s*{NUM}\s*TL",
     "dc": rf"DC Soketler\s*{NUM}\s*TL"},
    {"brand": "i-şarj", "url": "https://www.isarj.com/tarifeler/",
     "ac": rf"BİRİM AC\s*{NUM}\s*TL",
     "dc": rf"BİRİM DC\s*{NUM}\s*TL"},
    {"brand": "ŞarjMatik", "url": "https://sarjmatik.com.tr/ChargingPrices/",
     "ac": rf"AC 22 kW Soketler\s*₺\s*{NUM}",
     "dc": rf"DC 60-90 kW Soketler\s*₺\s*{NUM}"},
    {"brand": "ŞARJON", "url": "https://sarjon.com.tr/fiyatlar/",
     "ac": rf"AC\s*{NUM}\s*TL\s*/\s*kWh\s*DC-1",
     "dc": rf"DC-1\s*{NUM}\s*TL\s*/\s*kWh\s*DC-2\s*{NUM}\s*TL",
     "note": "DC fiyatı istasyonun gücüne göre değişir."},
    {"brand": "LUMİCLE", "url": "https://lumicle.com.tr",
     "ac": rf"AC Soket Tarifesi:\s*{NUM}\s*₺",
     "dc": rf"DC Soket Tarifesi\s*{NUM}\s*₺"},
    {"brand": "TORA", "url": "https://torasarj.com/fiyatlar/",
     "ac": rf"AC Soket Tarifesi\s*{NUM}\s*TL",
     "dc": rf"DC Soket Tarifesi\s*{NUM}\s*TL"},
    {"brand": "efish", "url": "https://www.efish.com.tr/tr/fiyatlandirma/",
     "ac": rf"FİYATLANDIRMA AC\s*{NUM}\s*TL",
     "dc": rf"TL/kWh DC\s*{NUM}\s*TL"},
    {"brand": "ADZE", "url": "https://www.adze.com/tr/fiyat-tarifesi",
     "ac": rf"AC şarj\s*{NUM}\s*TL/kWh",
     "dc": rf"DC hızlı şarj \(40-350 kW\) ise\s*{NUM}\s*TL"},
    {"brand": "tunçmatik", "url": "https://tuncmatikcharge.com/fiyatlar/",
     "ac": rf"AC Soket Tarifesi\s*{NUM}\s*₺",
     "dc": rf"DC Soket Tarifesi\s*{NUM}\s*₺"},
    {"brand": "varr TM", "url": "https://www.varr.com.tr",
     "ac": rf"Tüm AC Soketler\s*{NUM}\s*TL",
     "dc": rf"Tüm DC Soketler\s*;?\s*{NUM}\s*TL"},
    {"brand": "ZEPLİN CAR rental", "url": "https://www.zeplinenerji.com",
     "ac": rf"AC Soketler\s*=\s*{NUM}\s*TL",
     "dc": rf"DC Soketler\s*=\s*{NUM}\s*TL"},
]


# Yardımcı sitelerdeki ad (norm) → EPDK "marka" (norm); adı birebir tutanlar için gerekmez.
AGGREGATOR_ALIASES = {
    "VOLTINET": "VOLTI", "MITHRA": "MITHRAPOD", "PLECO": "PLECOADVERTISECHARGE", "VARR": "VARRTM",
    "EKOSARJ": "EKOSARJENEKONOMIKENEKOLOJIKSEKIL", "MYZCOCHARGE": "MYZCO", "ROYALCHARGERS": "ROYAL",
    "EMOD": "EMODMOBILSARJISTASYONU", "RHG": "ENERTURKRHGENERJI", "RHGENERTURK": "ENERTURKRHGENERJI",
    "MERCURYSARJ": "MERCURY", "TORASARJ": "TORA", "KESSARJ": "KES", "HIZZLAN": "HIZZLANCHARGENDRIVE",
    "SARJSTOP": "SSSARJSTOPGUVENLISARJNOKTASI", "KRNENERJI": "KRNENERJISARJISTASYONLARI",
    "SPECTRUM": "SPECTRUMGIRISIMCILIK", "ARCONA": "AARCONA", "MEIS": "MEISCHARGE",
    "POWERPAY": "POWERPAYBYMETROPOLCARD", "SEPAS": "SEPASAKILLICOZUMLERANONIMSIRKETI",
    "SEPASCHARGE": "SEPASAKILLICOZUMLERANONIMSIRKETI", "TEDY": "GOTEDYGO", "MONOKON": "MONOKONELEKTRIK",
    "ASTOR": "ASTORSARJ", "ECON": "ENERGYCHARGINGOPERATORNETWORKECON",
    "PIRIMSARJ": "PIRIMGIDAVEMESRUBATSANVETICLTDSTI", "VERDEPUNTO": "ARARMAKSISARVERDEPUNTO",
    "SARJPARK": "SARJPARKPARKEDINSARJEDIN", "TURUNCUSARJ": "TURUNCUMUHENDISLIK", "ZEPLINENERJI": "ZEPLINCARRENTAL",
    "SKYWORLD": "SKYWORLDSOLARENERJI", "QOPUZENERGY": "QOPUZENERGYPROTONNEUTRON", "ERCCHARGE": "ERCSISTEM",
    "ELARIS": "ELARISELEKTRIKLIARACSARJHIZMETLERI", "3ASARJ": "3A", "VZXSARJVIZYONEKS": "VIZYONEKS",
    "PETROLOFISIEPOWER": "EPOWER", "MIGGOMIGROS": "MIGGO", "SHELLRECHARGE": "SHELL", "TRUGOTOGG": "TRUGO",
    "PLUGDRIVEPGDENERJI": "PLUGDRIVE", "TESLASUPERCHARGER": "TESLA", "CVCHARGING": "CHARGINGVEHICLESCV",
    "FORTISSARJ": "FORTISENERJI", "TUVTURK": "TUVTURK", "AOSTECHNOLOGY": "AOSTECHNOLOGY",
}
AGGREGATOR_MAX_AGE_DAYS = 90
TR_MONTHS = {"OCA": 1, "SUB": 2, "MAR": 3, "NIS": 4, "MAY": 5, "HAZ": 6,
             "TEM": 7, "AGU": 8, "EYL": 9, "EKI": 10, "KAS": 11, "ARA": 12}


def norm(s: str) -> str:
    s = (s or "").replace("İ", "I").replace("ı", "i").upper()
    s = unicodedata.normalize("NFKD", s)
    return re.sub(r"[^A-Z0-9]", "", "".join(c for c in s if not unicodedata.combining(c)))


def robots_allows(url: str) -> bool:
    """Sitenin robots.txt kuralları bu sayfaya otomatik erişime izin veriyor mu? (Dosya yoksa izinli sayılır.)"""
    parts = urllib.parse.urlparse(url)
    parser = urllib.robotparser.RobotFileParser()
    try:
        req = urllib.request.Request(f"{parts.scheme}://{parts.netloc}/robots.txt", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            parser.parse(r.read().decode("utf-8", "ignore").splitlines())
    except Exception:  # noqa: BLE001 - robots.txt yok/okunamıyor
        return True
    return parser.can_fetch(BOT_NAME, url)


def page_text(url: str, raw: bool = False) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "tr"})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read().decode("utf-8", "ignore")
    if raw:
        # Next.js gibi sitelerde veri, kaçışlı JSON olarak <script> içinde gömülüdür.
        return body.replace('\\"', '"')
    body = re.sub(r"(?s)<(script|style).*?</\1>|<[^>]+>", " ", body)
    return re.sub(r"\s+", " ", html.unescape(body))


def parse_range(pattern: str | None, text: str) -> dict | None:
    if not pattern:
        return None
    m = re.search(pattern, text, re.IGNORECASE)
    if not m:
        raise ValueError(f"desen bulunamadı: {pattern}")
    values = sorted(float(v.replace(",", ".")) for v in m.groups() if v)
    if not values or not all(3 <= v <= 40 for v in values):  # TL/kWh için makul aralık
        raise ValueError(f"beklenmeyen değer: {values}")
    return {"min": values[0], "max": values[-1]}


def echargo_summary(api: str, site: str) -> tuple[dict | None, dict | None]:
    """echargo altyapılı sitelerin fiyat özeti: currentType 1 = AC, 2 = DC (site bunu olduğu gibi gösterir)."""
    parts = urllib.parse.urlparse(site)
    req = urllib.request.Request(api, headers={"User-Agent": UA, "X-Requested-With": "XMLHttpRequest",
                                               "Origin": f"{parts.scheme}://{parts.netloc}", "Referer": site})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = json.loads(r.read().decode("utf-8", "ignore"))
    if body.get("state") != 0:
        raise ValueError(f"echargo yanıtı: {body.get('message')}")
    out: dict[int, dict] = {}
    for band in (body.get("result") or {}).get("bands") or []:
        energy = band.get("energy") or {}
        lo, hi = energy.get("min"), energy.get("max")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and 3 <= lo <= hi <= 40:
            out[band.get("currentType")] = {"min": round(lo, 2), "max": round(hi, 2)}
    if not out:
        raise ValueError("echargo yanıtında fiyat yok")
    return out.get(1), out.get(2)


def tr_date(text: str | None) -> str | None:
    """"02 Ocak 2027 08:30" / "26 Ara 2026" → "2027-01-02"."""
    m = re.search(r"(\d{1,2})\s+(\S+)\s+(\d{4})", text or "")
    month = TR_MONTHS.get(norm(m.group(2))[:3]) if m else None
    return f"{m.group(3)}-{month:02d}-{int(m.group(1)):02d}" if month else None


def price_cell(text: str) -> dict | None:
    """"9,99" / "9,99–13,49" / "-" → {"min", "max"} (makul aralık dışı = yok)."""
    values = [float(v.replace(",", ".")) for v in re.findall(r"\d{1,2}[.,]\d{1,2}", text or "")]
    if not values or not all(3 <= v <= 40 for v in values):
        return None
    return {"min": min(values), "max": max(values)}


def fetch_html(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "tr"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "ignore")


def sarjharitasi() -> dict[str, dict]:
    """sarjharitasi.tr tablosu: marka, AC, DC ve marka başına son kontrol tarihi."""
    url = "https://sarjharitasi.tr/guncel-sarj-ucretleri/"
    out = {}
    for m in re.finditer(r'<tr data-brand-name="[^"]*">(.*?)</tr>', fetch_html(url), re.S):
        row = m.group(1)
        name = re.search(r'class="price-brand">(.*?)</span>', row, re.S)
        if not name:
            continue
        cell = lambda cls: (re.search(rf'class="{cls}">(.*?)</span>', row, re.S) or [None, ""])[1]
        checked = re.search(r'data-last-check="([^"]*)"', row)
        out[norm(html.unescape(name.group(1)))] = {
            "ac": price_cell(cell("price-ac")), "dc": price_cell(cell("price-dc")),
            "checkedAt": tr_date(checked.group(1) if checked else None), "source": url, "via": "sarjharitasi.tr"}
    return out


def sarjfiyatlari() -> dict[str, dict]:
    """sarjfiyatlari.com.tr tablosu; son kontrol tarihi operatör sayfasından (yalnız gerektiğinde) okunur."""
    url = "https://sarjfiyatlari.com.tr/guncel-sarj-fiyatlari"
    out = {}
    for m in re.finditer(r'<tr[^>]*>\s*<td class="sf-rank.*?</tr>', fetch_html(url), re.S):
        row = m.group(0)
        link = re.search(r'<a href="(/sarj-operatoru/[^"]*)">(.*?)</a>', row, re.S)
        if not link:
            continue
        def cell(cls: str) -> dict | None:
            x = re.search(rf'sf-c-{cls}">(.*?)</td>', row, re.S)
            return price_cell(re.sub(r'<span class="sf-sr">.*?</span>|<[^>]+>', "", x.group(1))) if x else None
        out[norm(html.unescape(link.group(2)))] = {
            "ac": cell("ac"), "dc": cell("dc"), "checkedAt": None,
            "source": "https://sarjfiyatlari.com.tr" + link.group(1), "via": "sarjfiyatlari.com.tr"}
    return out


def sarjfiyatlari_checked(entry: dict) -> str | None:
    text = page_text(entry["source"])
    m = re.search(r"Son kontrol:\s*(\d{1,2}\s+\S+\s+\d{4})", text)
    return tr_date(m.group(1)) if m else None


def aggregator_prices() -> dict[str, list[dict]]:
    """EPDK marka (norm) → yardımcı site kayıtları."""
    found: dict[str, list[dict]] = {}
    for reader in (sarjharitasi, sarjfiyatlari):
        try:
            site = reader()
            print(f"✓ yardımcı site {reader.__name__}: {len(site)} firma")
        except Exception as error:  # noqa: BLE001
            print(f"::warning::yardımcı site {reader.__name__} okunamadı ({error})")
            continue
        for name, entry in site.items():
            if entry["ac"] or entry["dc"]:
                found.setdefault(AGGREGATOR_ALIASES.get(name, name), []).append(entry)
    return found


def best_aggregator(entries: list[dict], today: str) -> dict | None:
    """Son kontrolü en yeni kayıt (çok eski olanlar alınmaz)."""
    for e in entries:
        if e["checkedAt"] is None and e["via"] == "sarjfiyatlari.com.tr":
            try:
                if robots_allows(e["source"]):
                    e["checkedAt"] = sarjfiyatlari_checked(e)
                time.sleep(1)
            except Exception:  # noqa: BLE001
                pass
    limit = datetime.fromisoformat(today).toordinal() - AGGREGATOR_MAX_AGE_DAYS
    fresh = [e for e in entries if e["checkedAt"] and datetime.fromisoformat(e["checkedAt"]).toordinal() >= limit]
    return max(fresh, key=lambda e: e["checkedAt"], default=None)


def operator_names() -> dict[str, str]:
    """EPDK verisinden marka → işletmeci ünvanı (fiyatı istasyonlara bağlamak için)."""
    rows = json.loads((DATA_DIR / "stations.json").read_text(encoding="utf-8"))["data"]
    counts: dict[str, dict[str, int]] = {}
    for r in rows:
        by_op = counts.setdefault(norm(r.get("marka")), {})
        op = r.get("sarjAgiIsletmecisiUnvan") or ""
        by_op[op] = by_op.get(op, 0) + 1
    return {brand: max(ops, key=ops.get) for brand, ops in counts.items()}


def main() -> int:
    path = DATA_DIR / "prices.json"
    previous = {}
    if path.exists():
        previous = {p["brandKey"]: p for p in json.loads(path.read_text(encoding="utf-8")).get("operators", [])}
    names = operator_names()
    today = datetime.now(timezone.utc).date().isoformat()
    result, failures = [], 0
    aggregated = {}
    if all(robots_allows(u) for u in ("https://sarjharitasi.tr/guncel-sarj-ucretleri/",
                                      "https://sarjfiyatlari.com.tr/guncel-sarj-fiyatlari")):
        aggregated = aggregator_prices()

    for op in OPERATORS:
        key = norm(op["brand"])
        entry = {"brand": op["brand"], "brandKey": key, "operatorName": names.get(key),
                 "operatorKey": norm(names.get(key, "")), "source": op["url"], "note": op.get("note")}
        try:
            if not robots_allows(op["url"]):
                raise PermissionError("robots.txt otomatik erişime izin vermiyor")
            if op.get("kind") == "echargo":
                ac, dc = echargo_summary(op["api"], op["url"])
                entry.update(ac=ac, dc=dc, checkedAt=today, stale=False)
            else:
                text = page_text(op["url"], raw=op.get("raw", False))
                entry.update(ac=parse_range(op.get("ac"), text), dc=parse_range(op.get("dc"), text),
                             checkedAt=today, stale=False)
            print(f"✓ {op['brand']}: AC {entry['ac']} DC {entry['dc']}")
        except Exception as error:  # noqa: BLE001
            failures += 1
            old = previous.get(key)
            # Resmi site okunamadı: yardımcı sitedeki değer eldeki son resmi okumadan yeniyse o kullanılır.
            alt = best_aggregator(aggregated.get(key, []), today)
            if alt and (not old or old.get("sourceKind") == "aggregator" or alt["checkedAt"] > (old.get("checkedAt") or "")):
                entry.update(ac=alt["ac"], dc=alt["dc"], checkedAt=alt["checkedAt"], stale=False,
                             source=alt["source"], sourceKind="aggregator", via=alt["via"])
                print(f"::warning::{op['brand']} resmi sitesi okunamadı ({error}); {alt['via']} kullanıldı.")
                result.append(entry)
                continue
            if old and old.get("sourceKind") == "aggregator":
                old = None
            if old:
                entry.update(ac=old.get("ac"), dc=old.get("dc"), checkedAt=old.get("checkedAt"), stale=True)
            print(f"::warning::{op['brand']} fiyatı okunamadı ({error}); "
                  + ("önceki değer korunuyor." if old else "fiyat yok."))
            if not old:
                continue
        result.append(entry)
        time.sleep(1)

    # Resmi sayfası betikte olmayan firmalar: yalnız yardımcı sitelerden.
    official_keys = {norm(op["brand"]) for op in OPERATORS}
    for key in sorted(set(aggregated) - official_keys):
        if key not in names:
            continue  # EPDK'da böyle bir marka yok (eşleşmeyen ad)
        alt = best_aggregator(aggregated[key], today)
        if not alt:
            continue
        result.append({"brand": key, "brandKey": key, "operatorName": names[key], "operatorKey": norm(names[key]),
                       "source": alt["source"], "note": None, "ac": alt["ac"], "dc": alt["dc"],
                       "checkedAt": alt["checkedAt"], "stale": False, "sourceKind": "aggregator", "via": alt["via"]})
        print(f"✓ {key} ({alt['via']}): AC {alt['ac']} DC {alt['dc']} · {alt['checkedAt']}")

    payload = {"v": 1, "currency": "TRY", "unit": "kWh", "vatIncluded": True,
               "source": "Operatörlerin resmi web siteleri; okunamayanlar sarjharitasi.tr / sarjfiyatlari.com.tr", "operators": result}
    new_json = json.dumps(payload, ensure_ascii=False, indent=1) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == new_json:
        print("Fiyatlarda değişiklik yok.")
    else:
        path.write_text(new_json, encoding="utf-8")
        print(f"Yazıldı: {len(result)} operatör ({failures} okunamadı).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
