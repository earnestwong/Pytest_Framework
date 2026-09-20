# -*- coding: utf-8 -*-
"""历史标签页驱动的门店切换+补采。
链路: 回首页 → 稳点搜索栏至'历史搜索/搜索发现'页 → 点目标门店标签 → 详情→评价→差评 → run_capture → 回标签页。
用法: py _store_nav_run.py <org> [tag_keyword]
若省略 tag_keyword,则尝试按 org 对照预置标签。
"""
import sys, os, time, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from utils.adb_helper import ADBHelper
from _capture_fengyu import to_neg_list, adb as fadb, w, h, db_cfg
from _batch_capture import run_capture
from _batch_targets import parse_missing

ADB = r"C:\Program Files\Netease\MuMu\nx_main\adb.exe"
adb = fadb
HIST_WORDS = {"历史搜索", "搜索发现"}
_STORES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stores_config.json")


def _load_stores():
    """读取 stores_config.json,返回记录列表;缺失/解析失败返回空列表。"""
    if not os.path.exists(_STORES_PATH):
        return []
    try:
        with open(_STORES_PATH, "r", encoding="utf-8") as f:
            return json.load(f).get("stores", [])
    except Exception:
        return []


# org(补零后) -> 历史/发现标签页上可点击的门店标签文本。
# 从权威参数表 stores_config.json 的 tag 字段构造;tag 缺失时回退 store_name。
def _build_tag_by_org():
    tagmap = {}
    for s in _load_stores():
        oc = str(s.get("org_code", "")).strip()
        if not oc:
            continue
        oc_norm = ("0" + oc) if not oc.startswith("0") else oc
        tag = (s.get("tag") or "").strip() or (s.get("store_name") or "").strip()
        if tag:
            tagmap[oc_norm] = tag
    return tagmap


TAG_BY_ORG = _build_tag_by_org()


def _texts(x, head=300):
    return [it["text"] for it in adb.extract_all_text(x, min_len=1)][:head]


def home_ok(x):
    return "关注" in x and "附近" in x


def open_hist(retries=20):
    for _ in range(retries):
        x = adb.dump_ui()
        if not home_ok(x):
            adb.back(); adb.human_delay(1.8, 2.4); continue
        best = None
        for b in adb.find_elements_by_text(x, "搜索"):
            cx, cy = b["center"]
            if cy < int(h * 0.15) and (best is None or cx < best[0]):
                best = (cx, cy)
        if not best:
            break
        adb.tap(best[0], best[1], human=True)
        adb.human_delay(3.0, 3.8)
        x = adb.dump_ui()
        ts = _texts(x)
        if any(t in HIST_WORDS for t in ts):
            return True
        if "SearchPagerListView" in x:
            # 意外进了品牌/结果页,back 回到搜索落地 → 历史标签
            adb.back(); adb.human_delay(2.0, 2.5)
            continue
        adb.human_delay(0.8, 1.2)
    return False


def tap_tag_exact(keyword, ymax=0.45):
    """点历史/发现标签页上文本恰好==keyword 的节点(避开底部feed),返回 bool"""
    x = adb.dump_ui()
    cand = None
    for b in adb.find_elements_by_text(x, keyword):
        if (b.get("text") or "").strip() != keyword:
            continue
        cy = b["center"][1]
        if cy < int(ymax * h):
            if cand is None or cy < cand[1]:
                cand = (b["center"][0], cy)
    if cand:
        print(f"    点标签 '{keyword}' @{cand}")
        adb.tap(cand[0], cand[1], human=True)
        return True
    return False


def got_back_to_hist(retries=6):
    for _ in range(retries):
        x = adb.dump_ui()
        ts = _texts(x)
        if any(t in HIST_WORDS for t in ts):
            return True
        adb.back(); adb.human_delay(2.2, 2.8)
    return False


def main():
    org = sys.argv[1]
    keyword = sys.argv[2] if len(sys.argv) > 2 else TAG_BY_ORG.get(org)
    stores = parse_missing(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "missing_unique.txt"))
    st = stores.get(org)
    if not st:
        print(f"!! org={org} 未在 missing 中 (可用: {sorted(stores)})"); return
    targets = st["targets"]
    for t in targets:
        t["got"] = False; t["fwd"] = True; t["reply"] = None

    print(f"\n##### 切换 org={org} {st['shop']} 目标{len(targets)}个 tag='{keyword}' #####")
    if not open_hist():
        print("!! 无法到达历史标签页"); return
    time.sleep(0.5)
    if not keyword or not tap_tag_exact(keyword):
        print("!! 历史标签页未找到可点标签"); return
    adb.human_delay(3.5, 4.5)
    ok = to_neg_list()
    print("  差评列表:", ok)
    if ok:
        run_capture(org, st["shop"], targets, db_cfg)
    got_back_to_hist()
    print("  已退回历史标签页,可继续下一家")


if __name__ == "__main__":
    main()