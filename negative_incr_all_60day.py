# -*- coding: utf-8 -*-
"""
串联两个脚本，自动批量补采全部店铺最近 60 天的差评（含商家回复及回复日期）：
  1. 店铺导航:  nav_search_negative.navigate_to_negative_list(kw)
              从首页搜索并进入目标店铺的「差评」列表顶部
  2. 增量采集:  子进程运行 collect_native_incr.py --cutoff-days 60
              从差评列表顶部往下采集，遇到 review_date < 今天-60天 的旧评论即停止，
              按 hash 去重入库 store_reviews_negative，并输出 CSV/JSON。

单店失败不中断整批，继续下一家；校验码时暂停等待人工处理。
数据库可用即入库（store_reviews_negative）；不可用仅输出 CSV/JSON（外网场景）。

用法：
    py -3.10 -u negative_incr_all_60day.py                 # 从第 1 家开始
    py -3.10 -u negative_incr_all_60day.py <start_index>   # 从第 N 家开始(续跑)
"""
import sys
import os
import csv
import time
import subprocess
import json

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

_STORES_PATH = os.path.join(BASE, "stores_config.json")


def _load_shops():
    """从权威参数表 stores_config.json 读取店铺清单,返回 (org_code补零, store_name, kw) 列表。
    不再依赖 _test_nav_all(该文件被 .gitignore 忽略,跨环境会 ImportError)。"""
    shops = []
    if not os.path.exists(_STORES_PATH):
        print(f"[参数表] {_STORES_PATH} 不存在", file=sys.stderr)
        return shops
    try:
        with open(_STORES_PATH, "r", encoding="utf-8") as f:
            stores = json.load(f).get("stores", [])
    except Exception as e:
        print(f"[参数表] 读取 {_STORES_PATH} 失败: {e}", file=sys.stderr)
        return shops
    for s in stores:
        oc = str(s.get("org_code", "")).strip()
        name = (s.get("store_name") or "").strip()
        if not oc or not name:
            continue
        oc_norm = ("0" + oc) if not oc.startswith("0") else oc
        kw = (s.get("kw") or "").strip() or name
        shops.append((oc_norm, name, kw))
    return shops


# (org_code补零, store_name, 搜索关键词 kw)——唯一数据源 stores_config.json
SHOPS = _load_shops()

CUTOFF_DAYS = 60                         # 采集最近 60 天差评(边界=今天-60天)
CAPTURE_SCRIPT = os.path.join(BASE, "collect_native_incr.py")
OUT_CSV = os.path.join(BASE, "_negative_incr_all_results.csv")


def run_capture(org_code: str, shop_name: str) -> tuple:
    """子进程运行 collect_native_incr.py 采集该店最近 30 天差评。
    脚本自身具备增量停止/去重入库/CSV/JSON 输出。返回 (成功?, 备注)。"""
    cmd = [sys.executable, "-u", CAPTURE_SCRIPT,
           "--shop", shop_name, "--org-code", org_code,
           "--cutoff-days", str(CUTOFF_DAYS)]
    try:
        # 不捕获输出,子进程 print 实时流到同一控制台
        rc = subprocess.run(cmd, cwd=BASE).returncode
        return rc == 0, f"returncode={rc}"
    except Exception as e:
        return False, f"子进程异常: {e!r}"


def _wait_device(nav, timeout=180):
    """等待设备重新上线(USB 掉线后自动恢复),上线返回 True。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            nav.adb.get_screen_size()
            return True
        except Exception:
            print("  设备离线,等待重新连接 USB...", flush=True)
            time.sleep(10)
    return False


def _wait_manual_captcha(nav, timeout=900, interval=15):
    """图标点选验证码需人工完成: 轮询直到验证码消失,完成返回 True。"""
    print("  !!! 请在设备上人工完成验证码,完成后自动继续(最多等待 15 分钟)", flush=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            nav.adb.get_screen_size()
        except Exception:
            print("  设备离线,等待重新连接 USB...", flush=True)
            time.sleep(interval)
            continue
        try:
            if not nav._check_captcha():
                print("  [验证] 验证码已消失,继续", flush=True)
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def main():
    start = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    import nav_search_negative as nav
    nav.init()  # 复用导航全局 adb(与 _test_nav_all 一致)

    results = []
    if start > 0 and os.path.exists(OUT_CSV):
        # 续跑: 保留本次起点之前的已完成结果,避免汇总被覆盖丢失
        try:
            with open(OUT_CSV, "r", encoding="utf-8-sig") as f:
                for row in csv.reader(f):
                    if len(row) == 5 and row[0].isdigit() and int(row[0]) <= start:
                        results.append((int(row[0]), row[1], row[2], row[3], row[4]))
        except Exception as e:
            print(f"[汇总] 读取既有 {OUT_CSV} 失败: {e}", flush=True)
    print("=" * 64)
    print(f"批量补采全部 {len(SHOPS)} 家店铺最近 {CUTOFF_DAYS} 天差评"
          f" (Start from index {start + 1})")
    print("=" * 64)

    for idx, (org, name, kw) in enumerate(SHOPS, 1):
        if idx - 1 < start:
            continue
        print(f"\n##### [{idx}/{len(SHOPS)}] org={org} | {name} | kw={kw} #####",
              flush=True)

        if not _wait_device(nav):
            print(f"[停止] 设备离线超过 3 分钟,请重新连接 USB 后从第 {idx} 家续跑:"
                  f" py -3.10 -u negative_incr_all_60day.py {idx - 1}", flush=True)
            break

        # --- 1. 导航到差评列表顶部 ---
        try:
            r = nav.navigate_to_negative_list(kw, do_init=False, verbose=True)
        except Exception as e:
            r = {"ok": False, "shop_name": "", "matched": False,
                 "err": f"导航异常: {e!r}"}

        if not r["ok"]:
            results.append((idx, org, name, "NAV_FAIL", r.get("err", "")))
            print(f"  [NAV_FAIL] {r.get('err','')}", flush=True)
            if "验证码" in r.get("err", ""):
                if not _wait_manual_captcha(nav):
                    print(f"  [停止] 验证码 15 分钟内未完成,请处理后从第 {idx} 家续跑:"
                          f" py -3.10 -u negative_incr_all_60day.py {idx - 1}", flush=True)
                    break
                try:
                    r2 = nav.navigate_to_negative_list(kw, do_init=False, verbose=True)
                except Exception as e:
                    r2 = {"ok": False, "shop_name": "", "err": f"导航异常: {e!r}"}
                if not r2["ok"]:
                    results[-1] = (idx, org, name, "NAV_FAIL", r2.get("err", ""))
                    print(f"  [retry NAV_FAIL] {r2.get('err','')}", flush=True)
                    continue
                print("  [retry] 重试导航成功", flush=True)
            else:
                continue

        # --- 2. 采集最近 60 天差评(子进程) ---
        print(f"  >>> 开始采集 {name} 最近 {CUTOFF_DAYS} 天差评...", flush=True)
        ok, note = run_capture(org, name)
        status = "DONE" if ok else "CAP_FAIL"
        results.append((idx, org, name, status, note))
        print(f"  [{status}] {name}: {note}", flush=True)

    # --- 汇总写 CSV ---
    results.sort(key=lambda r: r[0])
    with open(OUT_CSV, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["index", "org_code", "store_name", "status", "note"])
        w.writerows(results)

    print("\n\n========== 批量补采汇总 ==========")
    ndone = sum(1 for _, _, _, s, _ in results if s == "DONE")
    for idx, org, name, status, note in results:
        print(f"  [{status}] #{idx} {org} | {name} | {note}")
    print(f"\n合计 {len(results)} 家, 采集完成 {ndone} 家, "
          f"失败 {len(results) - ndone} 家")
    print(f"结果已写入: {OUT_CSV}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断] 已手动停止(已采集店铺的结果已落库/CSV)")
        sys.exit(1)