# -*- coding: utf-8 -*-
"""カタログ属性の補完（brand / アウトレット判定 / シリーズ）と、それを使った配信制御。

gsfeed.xml には brand / product_type / custom_label / sale_price が無いため、
Meta・Google のカタログ広告は「通常価格品とアウトレット品」「ブランド」「シリーズ」を
区別できない。EC側（アラジン）のフィード改修には時間がかかるため、サイトのカテゴリを
巡回して属性を補い、補助フィードとして Meta / Merchant Center に流し込む。

  build_attribute_rows()        … id / brand / custom_label_0(outlet|regular) /
                                  custom_label_1(シリーズ) / product_type を作る
  write_supplement_csv()        … 補助フィード CSV（Meta / Merchant Center 共通）
  meta_supplementary_feed()     … Meta カタログに補助フィードを作成し CSV をアップロード
  meta_product_sets()           … 通常価格×ブランド（×シリーズ）の商品セットを作成
  meta_swap_catalog_ads()       … 「すべての商品」の広告をブランド別広告へ差し替え
  google_split_listing_group()  … ショッピング商品グループを custom_label_0 で分割し
                                  outlet を除外
"""
from __future__ import annotations

import csv
import json
import re
import time
from pathlib import Path

import requests

from .meta_ads import MetaAdsClient, MetaAdsError

SITE = "https://www.fullmarksstore.jp"
HEADERS = {"User-Agent": "Mozilla/5.0 (fullmarks-ads-tool)"}
REPORT_DIR = Path(__file__).resolve().parent.parent / "reports"
EXCLUDED_FILE = Path(__file__).resolve().parent.parent / "config" / "excluded_products.txt"


def load_excluded_ids() -> set[str]:
    """config/excluded_products.txt の商品ID（恒久除外）を読む。"""
    if not EXCLUDED_FILE.exists():
        return set()
    return {ln.strip() for ln in EXCLUDED_FILE.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.startswith("#")}
SUPPLEMENT_CSV = REPORT_DIR / "catalog_attributes.csv"
SEASON_SETS_FILE = Path(__file__).resolve().parent.parent / "config" / "season_sets.json"

# サイトのブランド絞り込みカテゴリ → ブランド表記
BRAND_CATEGORIES = {
    "FILTER_BRAND_HO": "HOUDINI",
    "FILTER_BRAND_NR": "NORRONA",
    "FILTER_BRAND_PO": "POC",
    "FILTER_BRAND_HE": "HESTRA",
    "FILTER_BRAND_AC": "ACLIMA",
    "FILTER_BRAND_SR": "SAIL RACING",
    "FILTER_BRAND_KA": "KANG",
    "FILTER_BRAND_POW": "POW",
    "FILTER_BRAND_PU": "PLUS ONE WORKS",
}
# 商品ID先頭2桁（11桁IDは先頭の7を除く）→ ブランド。カテゴリ未掲載品の補完用
BRAND_BY_ID_PREFIX = {
    "10": "HESTRA", "11": "POC", "12": "NORRONA", "13": "HOUDINI",
    "14": "ACLIMA", "15": "SAIL RACING", "16": "POW", "17": "PLUS ONE WORKS",
    "21": "KANG",
}
OUTLET_CATEGORIES = ["OUTLET", "HOUDINI_OUTLET", "NORRONA_OUTLET", "POC_OUTLET",
                     "HESTRA_OUTLET", "ACLIMA_OUTLET", "SAILRACING_OUTLET"]
LABEL_OUTLET = "outlet"
LABEL_REGULAR = "regular"
LABEL_UNAVAILABLE = "unavailable"  # 在庫ありなのに商品ページが404等 → 商品セットから外す

# シリーズ名抽出で読み飛ばすトークン（性別表記・品番）
_SKIP_TOKENS = {"ms", "ws", "m's", "w's", "mens", "womens", "men's", "women's",
                "unisex", "kids", "jr", "junior"}


def _get_with_retry(url: str, attempts: int = 5) -> requests.Response:
    """プロキシ切断などの一時的な失敗に備え、指数バックオフで再試行する。"""
    for i in range(attempts):
        try:
            resp = requests.get(url, timeout=30, headers=HEADERS)
            resp.raise_for_status()
            return resp
        except requests.RequestException:
            if i == attempts - 1:
                raise
            time.sleep(2 ** i)
    raise RuntimeError("unreachable")


def crawl_category(cat: str, max_pages: int = 150) -> list[str]:
    """カテゴリ一覧ページを巡回して商品ID（フィードの g:id と同じ）を集める。"""
    ids: dict[str, None] = {}
    pat = re.compile(rf"/category/{re.escape(cat)}/(\d{{9,12}})\.html")
    for page in range(1, max_pages + 1):
        url = f"{SITE}/category/{cat}/"
        if page > 1:
            url += f"?request=page&next_page={page}"
        resp = _get_with_retry(url)
        new = [i for i in pat.findall(resp.text) if i not in ids]
        if not new:
            break
        for i in new:
            ids[i] = None
        time.sleep(0.15)
    return list(ids)


def load_feed(path: str | None = None) -> dict[str, dict]:
    """gsfeed.xml を読み、id → {availability, title, price} を返す。"""
    if path:
        text = Path(path).read_text(encoding="utf-8")
    else:
        text = _get_with_retry(f"{SITE}/gsfeed.xml").text
    feed = {}
    for entry in re.findall(r"<entry>.*?</entry>", text, re.S):
        gid = re.search(r"<g:id>(.*?)</g:id>", entry).group(1)
        feed[gid] = {
            "availability": re.search(r"<g:availability>(.*?)<", entry).group(1),
            "title": re.search(r"<title>(.*?)</title>", entry).group(1),
            "price": re.search(r"<g:price>(\d+)", entry).group(1),
        }
    return feed


def brand_from_id(pid: str) -> str:
    s = pid[1:] if len(pid) == 11 and pid.startswith("7") else pid
    return BRAND_BY_ID_PREFIX.get(s[:2], "")


def series_from_title(title: str) -> str:
    """商品名からシリーズ名を取り出す（例: 'lofoten Gore-Tex Pro Jacket (M)' → 'lofoten'）。"""
    for tok in re.split(r"\s+", title.strip()):
        t = tok.lower().strip("[]()【】")
        if not t or t in _SKIP_TOKENS or re.fullmatch(r"[\d\-/]+", t):
            continue
        t = t.replace("ø", "o").replace("å", "a").replace("/", "")
        return re.sub(r"[^a-z0-9]", "", t)[:30]
    return ""


def check_product_pages(ids: list[str], workers: int = 8) -> set[str]:
    """商品ページが 200 で開けない商品IDの集合を返す（在庫あり商品の死リンク検出）。"""
    from concurrent.futures import ThreadPoolExecutor

    def status(pid: str) -> tuple[str, int]:
        url = f"{SITE}/item/{pid}.html"
        for attempt in range(3):
            try:
                r = requests.get(url, timeout=20, headers=HEADERS)
                if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                return pid, r.status_code
            except requests.RequestException:
                if attempt == 2:
                    return pid, 0
                time.sleep(2 ** attempt)
        return pid, 0

    with ThreadPoolExecutor(max_workers=workers) as ex:
        # 404/410（ページが無い）だけを死リンクとする。時間切れ(0)や一時的な 5xx は
        # サイトが遅い日に大量に出るため、販売不可とはみなさない（2026-12-21）。
        return {pid for pid, code in ex.map(status, ids) if code in (404, 410)}


def is_sale_id(pid: str) -> bool:
    """商品コードが 7 始まり11桁ならセール品（アウトレット）。"""
    return len(pid) == 11 and pid.startswith("7") and pid.isdigit()


def build_attribute_rows(feed_path: str | None = None, check_pages: bool = True) -> list[dict]:
    """フィード全商品に brand / custom_label_0 / custom_label_1 / product_type を付ける。

    check_pages=True の場合、在庫あり商品の商品ページを実際に開き、404 等の商品には
    custom_label_0 = unavailable を付けて広告の商品セットから外す（死リンク広告の防止）。
    """
    feed = load_feed(feed_path)
    dead: set[str] = set(load_excluded_ids())
    if check_pages:
        dead |= check_product_pages([pid for pid, f in feed.items() if f["availability"] == "in stock"])
    brand_map: dict[str, str] = {}
    for cat, brand in BRAND_CATEGORIES.items():
        for i in crawl_category(cat):
            brand_map.setdefault(i, brand)
    outlet: set[str] = set()
    for cat in OUTLET_CATEGORIES:
        outlet.update(crawl_category(cat))
    # サイトの OUTLET 一覧は企画（ブラックフライデー等）の準備で空になったり SALE 一覧へ移ったりする
    # （2026-11-20 に発覚。一覧だけに頼るとセール品が通常品扱いになり広告に出てしまう）。
    # 商品コードが 7 始まり11桁のものは全てセール品（2026-09-28 ユーザー確認）なので、一覧に無くても outlet とする。
    outlet.update(pid for pid in feed if is_sale_id(pid))

    rows = []
    for pid, f in feed.items():
        brand = brand_map.get(pid) or brand_from_id(pid)
        series = series_from_title(f["title"])
        label = LABEL_OUTLET if pid in outlet else LABEL_REGULAR
        if pid in dead:
            label = LABEL_UNAVAILABLE
        rows.append({
            "id": pid,
            "brand": brand,
            "custom_label_0": label,
            "custom_label_1": series,
            "product_type": f"{brand} > {series}" if brand and series else brand,
            "availability": f["availability"],
            "title": f["title"],
        })
    # 歯止め: 前回の CSV よりアウトレット判定が大きく減っていたら止める（一覧の取りこぼしで広告に出るのを防ぐ）
    if SUPPLEMENT_CSV.exists():
        with open(SUPPLEMENT_CSV, encoding="utf-8") as fh:
            prev = sum(1 for r in csv.DictReader(fh) if r.get("custom_label_0") == LABEL_OUTLET)
        now = sum(1 for r in rows if r["custom_label_0"] == LABEL_OUTLET)
        if prev >= 50 and now < prev * 0.6:
            raise RuntimeError(f"アウトレット判定が急減しました（前回 {prev} → 今回 {now}）。"
                               "サイトの一覧の変更が疑われるため、CSV を更新しません。")
    return rows


def write_supplement_csv(rows: list[dict], path: Path = SUPPLEMENT_CSV) -> Path:
    """Meta / Merchant Center 共通の補助フィード CSV を書く（id をキーに属性だけ上書き）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "brand", "custom_label_0", "custom_label_1", "product_type"])
        for r in rows:
            w.writerow([r["id"], r["brand"], r["custom_label_0"],
                        r["custom_label_1"], r["product_type"]])
    return path


def summarize_rows(rows: list[dict]) -> dict:
    in_stock = [r for r in rows if r["availability"] == "in stock"]
    by_brand: dict[str, dict[str, int]] = {}
    for r in in_stock:
        b = by_brand.setdefault(r["brand"] or "(不明)", {"regular": 0, "outlet": 0, "unavailable": 0})
        b[r["custom_label_0"]] += 1
    return {
        "feed_total": len(rows),
        "in_stock": len(in_stock),
        "in_stock_regular": sum(1 for r in in_stock if r["custom_label_0"] == LABEL_REGULAR),
        "in_stock_outlet": sum(1 for r in in_stock if r["custom_label_0"] == LABEL_OUTLET),
        "in_stock_unavailable": [r["id"] for r in in_stock if r["custom_label_0"] == LABEL_UNAVAILABLE],
        "excluded_by_config": sorted(load_excluded_ids()),
        "brand_unknown": sum(1 for r in in_stock if not r["brand"]),
        "by_brand": by_brand,
    }


# ---------- Meta: 補助フィード ----------

SUPPLEMENT_FEED_NAME = "属性補完（brand/outlet/series）補助フィード"


def meta_supplementary_feed(client: MetaAdsClient, catalog_id: str,
                            primary_feed_id: str, csv_path: Path,
                            apply: bool = False) -> dict:
    """補助フィードを（無ければ）作成し、CSV をアップロードする。"""
    feeds = client.get_all(f"{catalog_id}/product_feeds",
                           fields="id,name,primary_feed_ids")
    # primary_feed_ids は読み出しで返らないため、名前で既存の補助フィードを探す
    existing = next((f for f in feeds if f.get("name") == SUPPLEMENT_FEED_NAME
                     or f.get("primary_feed_ids")), None)
    plan = {
        "catalog_id": catalog_id,
        "primary_feed_id": primary_feed_id,
        "supplementary_feed": existing,
        "csv": str(csv_path),
        "rows": sum(1 for _ in open(csv_path, encoding="utf-8")) - 1,
        "apply": apply,
    }
    if not apply:
        plan["note"] = "--apply で作成/アップロードを実行"
        return plan
    if existing is None:
        created = client.post(f"{catalog_id}/product_feeds",
                              name=SUPPLEMENT_FEED_NAME,
                              primary_feed_ids=json.dumps([primary_feed_id]))
        existing = {"id": created["id"], "name": SUPPLEMENT_FEED_NAME}
        plan["supplementary_feed"] = existing
        plan["created"] = True
    upload = client.post_file(f"{existing['id']}/uploads", csv_path)
    plan["upload"] = upload
    return plan


def meta_feed_upload_status(client: MetaAdsClient, feed_id: str) -> dict:
    ups = client.get(f"{feed_id}/uploads",
                     fields="id,start_time,end_time,error_count,warning_count,"
                            "num_deleted_items,num_detected_items,num_persisted_items",
                     limit=1).get("data", [])
    return ups[0] if ups else {}


# ---------- Meta: 商品セット ----------

def _set_filter(brand: str | None = None, series: str | None = None) -> dict:
    conds = [{"custom_label_0": {"eq": LABEL_REGULAR}}]
    if brand:
        conds.append({"brand": {"eq": brand}})
    if series:
        conds.append({"custom_label_1": {"eq": series}})
    return {"and": conds} if len(conds) > 1 else conds[0]


def planned_product_sets(rows: list[dict], min_items: int = 8) -> list[dict]:
    """作成する商品セット（通常価格×ブランド、NORRONAはシリーズ別も）を決める。"""
    in_stock = [r for r in rows if r["availability"] == "in stock"
                and r["custom_label_0"] == LABEL_REGULAR]
    sets = [{"name": "通常価格_全ブランド", "filter": _set_filter(),
             "expected": len(in_stock)}]
    brands: dict[str, int] = {}
    for r in in_stock:
        if r["brand"]:
            brands[r["brand"]] = brands.get(r["brand"], 0) + 1
    for b, n in sorted(brands.items(), key=lambda x: -x[1]):
        if n >= min_items:
            sets.append({"name": f"通常価格_{b}", "filter": _set_filter(b), "expected": n})
    series: dict[str, int] = {}
    for r in in_stock:
        if r["brand"] == "NORRONA" and r["custom_label_1"]:
            series[r["custom_label_1"]] = series.get(r["custom_label_1"], 0) + 1
    for s, n in sorted(series.items(), key=lambda x: -x[1]):
        if n >= min_items:
            sets.append({"name": f"通常価格_NORRONA_{s}",
                         "filter": _set_filter("NORRONA", s), "expected": n})
    return sets


def _id_filter(rows: list[dict], brand: str | None = None, series: str | None = None) -> dict:
    """retailer_id の列挙による商品セット条件。本体フィードの日次取得でラベルが消えても壊れない。"""
    ids = [r["id"] for r in rows if r["custom_label_0"] == LABEL_REGULAR
           and (brand is None or r["brand"] == brand)
           and (series is None or r["custom_label_1"] == series)]
    return {"retailer_id": {"is_any": ids}}


def load_season_sets(path: Path = SEASON_SETS_FILE) -> dict:
    """config/season_sets.json を読み、指定カテゴリを巡回して商品IDを入れる。

    返り値: {"exclude": [語], "sets": {セット名: {"brand", "categories", "category_ids"}}}
    """
    if not path.exists():
        return {"exclude": [], "sets": {}}
    conf = json.loads(path.read_text(encoding="utf-8"))
    crawled: dict[str, list[str]] = {}
    sets = {}
    for name, c in conf.get("sets", {}).items():
        ids = None
        if c.get("categories"):
            ids = set()
            for cat in c["categories"]:
                if cat not in crawled:
                    crawled[cat] = crawl_category(cat)
                ids.update(crawled[cat])
        sets[name] = {**c, "category_ids": ids}
    return {"season": conf.get("season"), "exclude": conf.get("exclude_title_words", []), "sets": sets}


def _season_filter(flt: dict, rows: list[dict], conf: dict, exclude: list[str]) -> dict:
    """retailer_id 条件を、季節のカテゴリと夏物の語で絞り込む。

    conf["include_title"] の語を商品名に含む商品は、カテゴリ外でも残す（新作ではない定番の冬物）。
    conf["exclude_title_words"] はそのセットだけで外す語（共通の exclude に足す）。
    conf["min_price"] は税込価格の下限（例 10000 → 1万円未満の小物を外す）。
    """
    words = exclude + conf.get("exclude_title_words", [])
    pat = re.compile(r"(?<![A-Za-z])(" + "|".join(re.escape(w) for w in words) + r")(?![A-Za-z])",
                     re.I) if words else None
    keep = [w.lower() for w in conf.get("include_title", [])]
    title = {r["id"]: r.get("title", "") for r in rows}
    price = {r["id"]: int(r.get("price") or 0) for r in rows}
    floor = int(conf.get("min_price") or 0)  # これ未満（税込）の小物は外す。価格が分からない商品は残す
    ids = [i for i in flt["retailer_id"]["is_any"]
           if (conf["category_ids"] is None or i in conf["category_ids"]
               or any(w in title.get(i, "").lower() for w in keep))
           and not (pat and pat.search(title.get(i, "")))
           and not (floor and 0 < price.get(i, 0) < floor)]
    return {"retailer_id": {"is_any": ids}}


def meta_product_sets(client: MetaAdsClient, catalog_id: str, rows: list[dict],
                      apply: bool = False, by_id: bool = True, season: dict | None = None) -> dict:
    """通常価格×ブランド(×シリーズ)の商品セットを作成/更新する。

    by_id=True（既定）: 条件を retailer_id の列挙にする。Meta は本体フィードを取得するたびに
    補助フィードの属性（brand / custom_label）を消すため、ラベル条件のセットは毎日空になり
    広告セットが自動停止する（error 4469006）。ID列挙なら取得後も維持される。
    既存の同名セットは filter を更新する。
    season（load_season_sets() の結果）に載っているセットは、そのカテゴリの商品だけに絞り、
    夏物の語を含む商品を外す（brand 付きのセットは season 側だけで定義される新しいセット）。
    """
    existing = {ps["name"]: ps for ps in client.get_all(
        f"{catalog_id}/product_sets", fields="id,name,product_count,filter")}
    plan = []
    planned = planned_product_sets(rows)
    outlet_ids = [r["id"] for r in rows if r["availability"] == "in stock"
                  and r["custom_label_0"] == LABEL_OUTLET]
    planned.append({"name": "アウトレット_全ブランド（在庫あり）", "filter": None,
                    "expected": len(outlet_ids), "_ids": outlet_ids})
    season = season or {"exclude": [], "sets": {}}
    names = {s["name"] for s in planned}
    for name, c in season["sets"].items():
        if c.get("brand") and name not in names:
            planned.append({"name": name, "filter": None, "expected": None, "_brand": c["brand"]})
    for s in planned:
        cur = existing.get(s["name"])
        if s.get("_ids") is not None:
            flt = {"retailer_id": {"is_any": s["_ids"]}}
        elif s.get("_brand"):
            flt = _id_filter(rows, s["_brand"])
        elif by_id:
            name = s["name"].replace("通常価格_", "")
            if name == "全ブランド":
                flt = _id_filter(rows)
            elif name.startswith("NORRONA_"):
                flt = _id_filter(rows, "NORRONA", name.split("_", 1)[1])
            else:
                flt = _id_filter(rows, name)
        else:
            flt = s["filter"]
        conf = season["sets"].get(s["name"])
        if conf and "retailer_id" in flt:
            flt = _season_filter(flt, rows, conf, season["exclude"])
        n_ids = len(flt.get("retailer_id", {}).get("is_any", [])) if by_id else None
        item = {"name": s["name"], "expected": s["expected"], "ids_in_filter": n_ids,
                "existing_id": cur["id"] if cur else None,
                "current_count": cur.get("product_count") if cur else None}
        if conf:
            item["season"] = season.get("season")
            if cur and cur.get("filter"):
                cf = json.loads(cur["filter"]) if isinstance(cur["filter"], str) else cur["filter"]
                before = set(cf.get("retailer_id", {}).get("is_any", []))
                after = set(flt["retailer_id"]["is_any"])
                item["removed"], item["added"] = len(before - after), len(after - before)
        if apply:
            if cur is None:
                res = client.post(f"{catalog_id}/product_sets", name=s["name"], filter=json.dumps(flt))
                item["created_id"] = res.get("id")
            else:
                client.post(cur["id"], filter=json.dumps(flt))
                item["updated"] = True
        plan.append(item)
    return {"catalog_id": catalog_id, "apply": apply, "by_id": by_id, "product_sets": plan}


# ---------- Meta: 広告差し替え ----------

def meta_swap_catalog_ads(client: MetaAdsClient, old_ad_id: str,
                          product_sets: list[dict], message: str | None = None,
                          apply: bool = False) -> dict:
    """「すべての商品」広告を、商品セットごとの広告に置き換える（旧広告は停止）。

    product_sets: [{"id": ..., "name": ...}, ...]
    message: 本文テンプレート。省略時は旧広告のものを流用。
    """
    old = client.get(old_ad_id,
                     fields="id,name,status,adset_id,creative{id,object_story_spec,"
                            "asset_feed_spec,product_set_id,instagram_user_id}")
    ig_user = old["creative"].get("instagram_user_id")
    spec = old["creative"]["object_story_spec"]
    template = dict(spec.get("template_data", {}))
    if message:
        template["message"] = message
    plan = {"old_ad": {"id": old["id"], "name": old["name"], "status": old["status"],
                       "product_set_id": old["creative"].get("product_set_id")},
            "adset_id": old["adset_id"], "message": template.get("message"),
            "new_ads": [], "apply": apply}
    for ps in product_sets:
        name = f"fullmarks-dpa-{ps['name']}"
        tpl = dict(template)
        if ps.get("message"):
            tpl["message"] = ps["message"]
        entry = {"name": name, "product_set_id": ps["id"], "message": tpl.get("message")}
        if apply:
            creative = client.post(
                f"{client.config.ad_account_id}/adcreatives",
                name=name,
                object_story_spec=json.dumps({"page_id": spec["page_id"],
                                              "template_data": tpl}),
                product_set_id=ps["id"],
                asset_feed_spec=json.dumps(old["creative"].get("asset_feed_spec") or {}),
                **({"instagram_user_id": ig_user} if ig_user else {}),
            )
            ad = client.post(f"{client.config.ad_account_id}/ads",
                             name=name, adset_id=old["adset_id"],
                             creative=json.dumps({"creative_id": creative["id"]}),
                             status="ACTIVE")
            entry.update(creative_id=creative["id"], ad_id=ad["id"])
        plan["new_ads"].append(entry)
    if apply:
        client.set_status(old_ad_id, "PAUSED")
        plan["old_ad"]["status"] = "PAUSED"
    return plan


# ---------- Google: 商品グループへ除外ノード追加 ----------

def google_add_listing_exclusion(gclient, campaign_id: str, value: str,
                                 apply: bool = False) -> dict:
    """分割済みの商品グループに custom_label_0 = value の除外ノードを追加する。"""
    rows = gclient.search(
        "SELECT ad_group.id, ad_group_criterion.resource_name, "
        "ad_group_criterion.listing_group.type, ad_group_criterion.negative, "
        "ad_group_criterion.listing_group.case_value.product_custom_attribute.value "
        f"FROM ad_group_criterion WHERE campaign.id={campaign_id} "
        "AND ad_group_criterion.type='LISTING_GROUP' AND ad_group_criterion.status!='REMOVED'")
    root = next((r for r in rows if r.ad_group_criterion.listing_group.type_.name == "SUBDIVISION"), None)
    existing = [r.ad_group_criterion.listing_group.case_value.product_custom_attribute.value for r in rows]
    plan = {"campaign_id": campaign_id, "value": value, "already": value in existing, "apply": apply}
    if root is None:
        plan["note"] = "ルートが未分割です（pla-split を先に実行）"
        return plan
    if plan["already"] or not apply:
        return plan
    client = gclient.client
    cid = gclient.customer_id
    svc = client.get_service("AdGroupCriterionService")
    op = client.get_type("AdGroupCriterionOperation")
    c = op.create
    c.ad_group = client.get_service("AdGroupService").ad_group_path(cid, root.ad_group.id)
    c.status = client.enums.AdGroupCriterionStatusEnum.ENABLED
    c.negative = True
    c.listing_group.type_ = client.enums.ListingGroupTypeEnum.UNIT
    c.listing_group.parent_ad_group_criterion = root.ad_group_criterion.resource_name
    c.listing_group.case_value.product_custom_attribute.index = client.enums.ProductCustomAttributeIndexEnum.INDEX0
    c.listing_group.case_value.product_custom_attribute.value = value
    res = svc.mutate_ad_group_criteria(customer_id=cid, operations=[op])
    plan["result"] = [r.resource_name for r in res.results]
    return plan


# ---------- Google: ショッピング商品グループ分割 ----------

def google_split_listing_group(gclient, campaign_id: str, apply: bool = False,
                               bid_yen: float = 20.0) -> dict:
    """商品グループを custom_label_0 で分割し、outlet を除外する。

    結果のツリー:
      すべての商品 (SUBDIVISION)
        ├ custom_label_0 = outlet   → 除外
        └ その他すべて              → 入札 bid_yen
    """
    rows = gclient.search(
        "SELECT ad_group.id, ad_group_criterion.resource_name, "
        "ad_group_criterion.listing_group.type, "
        "ad_group_criterion.listing_group.parent_ad_group_criterion, "
        "ad_group_criterion.cpc_bid_micros, ad_group_criterion.negative "
        f"FROM ad_group_criterion WHERE campaign.id={campaign_id} "
        "AND ad_group_criterion.type='LISTING_GROUP' AND ad_group_criterion.status!='REMOVED'")
    current = [{"resource": r.ad_group_criterion.resource_name,
                "type": r.ad_group_criterion.listing_group.type_.name,
                "parent": r.ad_group_criterion.listing_group.parent_ad_group_criterion,
                "bid": r.ad_group_criterion.cpc_bid_micros / 1e6,
                "negative": r.ad_group_criterion.negative} for r in rows]
    ad_group_ids = {r.ad_group.id for r in rows}
    plan = {"campaign_id": campaign_id, "current_tree": current,
            "ad_groups": sorted(ad_group_ids), "apply": apply,
            "new_tree": [
                {"node": "root", "type": "SUBDIVISION"},
                {"node": "custom_label_0 = outlet", "type": "UNIT", "negative": True},
                {"node": "その他すべて", "type": "UNIT", "bid_yen": bid_yen},
            ]}
    if len(current) != 1 or current[0]["type"] != "UNIT":
        plan["note"] = "既に分割済みのため何もしない（手動で確認してください）"
        return plan
    if not apply:
        plan["note"] = "--apply で分割を実行"
        return plan

    client = gclient.client
    customer_id = gclient.customer_id
    ag_id = next(iter(ad_group_ids))
    svc = client.get_service("AdGroupCriterionService")
    ag_service = client.get_service("AdGroupService")
    ad_group_rn = ag_service.ad_group_path(customer_id, ag_id)
    lg_type = client.enums.ListingGroupTypeEnum
    idx_enum = client.enums.ProductCustomAttributeIndexEnum
    ops = []
    # 1) 既存ルートを削除
    op = client.get_type("AdGroupCriterionOperation")
    op.remove = current[0]["resource"]
    ops.append(op)
    # 2) 新ルート(SUBDIVISION)
    root_tmp = -1
    op = client.get_type("AdGroupCriterionOperation")
    c = op.create
    c.ad_group = ad_group_rn
    c.status = client.enums.AdGroupCriterionStatusEnum.ENABLED
    c.resource_name = svc.ad_group_criterion_path(customer_id, ag_id, root_tmp)
    c.listing_group.type_ = lg_type.SUBDIVISION
    ops.append(op)
    root_rn = c.resource_name
    # 3) outlet → 除外
    op = client.get_type("AdGroupCriterionOperation")
    c = op.create
    c.ad_group = ad_group_rn
    c.status = client.enums.AdGroupCriterionStatusEnum.ENABLED
    c.negative = True
    c.listing_group.type_ = lg_type.UNIT
    c.listing_group.parent_ad_group_criterion = root_rn
    c.listing_group.case_value.product_custom_attribute.index = idx_enum.INDEX0
    c.listing_group.case_value.product_custom_attribute.value = LABEL_OUTLET
    ops.append(op)
    # 4) その他すべて → 入札
    op = client.get_type("AdGroupCriterionOperation")
    c = op.create
    c.ad_group = ad_group_rn
    c.status = client.enums.AdGroupCriterionStatusEnum.ENABLED
    c.cpc_bid_micros = int(bid_yen * 1_000_000)
    c.listing_group.type_ = lg_type.UNIT
    c.listing_group.parent_ad_group_criterion = root_rn
    c.listing_group.case_value.product_custom_attribute.index = idx_enum.INDEX0
    ops.append(op)
    resp = svc.mutate_ad_group_criteria(customer_id=customer_id, operations=ops)
    plan["result"] = [r.resource_name for r in resp.results]
    return plan
