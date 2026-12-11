# -*- coding: utf-8 -*-
"""
从大众点评首页搜索导航到目标店铺差评列表。
调用入口: navigate_to_negative_list(kw) -> dict
"""
import sys
import os
import re
import time
import subprocess
import tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from utils.adb_helper import ADBHelper

# 常量配置（遵循用户要求：无随机延时）
DEFAULT_WAIT = 1.5      # 页面切换等待秒数（固定值，无随机）
MAX_INPUT_RETRY = 3      # 中文输入重试上限
MAX_MATCH_RETRY = 4      # 匹配选店重试上限
MIN_BRAND_LEN = 2        # 品牌词最小长度（rank 模式下候选判断）

ADB_PATH = r"C:\Program Files\Netease\MuMu\nx_main\adb.exe"
PACKAGE = "com.dianping.v1"

# 导出给调用方
adb = None
w, h = None, None
last_shop = None

def init(device_serial=None):
    """初始化: 创建 ADBHelper, 获取屏幕尺寸。调用方可提前 init 复用。"""
    global adb, w, h
    adb = ADBHelper(device_serial=device_serial, adb_path=ADB_PATH)
    w, h = adb.get_screen_size()
    return adb, w, h

def _wait(secs=None):
    """固定等待（无随机），用户要求去掉随机延时。"""
    time.sleep(secs if secs is not None else DEFAULT_WAIT)

def _dump(tries: int = 4, inner: int = 5):
    """稳定 dump UI。uiautomator 在页面有动画时会报 'could not get idle state' 返回空，
    此包装在失败后递增等待并重试，规避批量测试中的偶发 dump 失败。
    :param tries: 外层重试(滑动失焦等场景用)
    :param inner: 内层单次 dump_ui 的尝试次数(探测目标醒目时填 1 加快失败返回)"""
    for i in range(tries):
        try:
            return adb.dump_ui(retries=inner)
        except RuntimeError:
            time.sleep(0.6 + 0.4 * i)  # 失败快速重试(动画/瞬时), 不叠加长等待
    raise RuntimeError("dump_ui 连续失败(页面动画未稳定)")

def _center(item: dict):
    """由 text 节点的 bounds [x1,y1,x2,y2] 计算中心点 (cx, cy)。
    find_elements_by_text / extract_all_text 返回的节点只有 bounds，没有 center。"""
    b = item["bounds"]
    return (b[0] + b[2]) // 2, (b[1] + b[3]) // 2

# 结果页顶部(促销banner/轮播等自绘区域)存在持续动画, 导致 uiautomator dump
# 无法进入 idle 而报 "could not get idle state"(与搜索框光标无关: 搜索框始终
# 固定于顶部, 但下滑越过动画块后 dump 即恢复)。实测下滑约 200~225px 越过动画
# 块后 dump 恢复, 且第一张门店卡标题仍在可视区(cy≈240)。
# 关键: 必须用受控慢速拖动(不打惯性), 快速 swipe 的惯性fling会把第一张门店
# 卡滚出可视区, 导致 dump 到的却是更下方的卡(选错店)。
# 光标聚焦区(搜索框)高度约为屏幕 8% 以下, 扫描区下界取 0.08h 可排除之。
RESULT_TOP_GUARD = 0.08      # 扫描区上界(排除顶部搜索框/筛选行)
PRE_SCROLL_DIST = 250        # 越过顶部动画块的单次最大下滑距离(实测阈值~200-225, 取250留裕量)
DETAIL_PRE_SCROLL = 200      # 详情页循环下滑的单次距离(小幅递减, 越过秒杀等动画块)
DETAIL_MAX_SCROLL_TRIES = 15 # 详情页 dump 失败时最多下滑次数(动画块滚出视口即恢复, 上限兜底)

def _ensure_dumpable():
    """在搜索结果页稳定取 UI XML:
    先直接 dump; 失败(顶部动画块)则受控慢速拖动(不打惯性fling, 避免把第一张
    门店卡滚出可视区)下滑 PRE_SCROLL_DIST 越过动画块恢复 idle, dump 即成功;
    仍不够再补拖一段(兜底). 最终失败按默认重试抛异常由调用方 try-except 兜底。"""
    try:
        return _dump(tries=1, inner=1)
    except RuntimeError:
        pass
    for dist in (PRE_SCROLL_DIST, PRE_SCROLL_DIST + 200):
        # 慢速拖动(1200ms, 无惯性fling), 精确下滑 dist px; 快速swipe的fling会
        # 把第一张门店卡滚出可视区, 导致 dump 到的却是更下方的卡(选错店)
        adb.shell(f"input swipe {w // 2} {int(h * 0.72)} "
                  f"{w // 2} {int(h * 0.72) - dist} 1200")
        time.sleep(0.4)  # 短停等滚动稳定即重试, 不叠加长等待
        try:
            return _dump(tries=1, inner=1)
        except RuntimeError:
            continue
    return _dump()

def _ensure_dumpable_detail(scroll: bool = True):
    """详情页稳定取 UI XML。
    详情页存在优惠/促销banner(神券/代金券/到店套餐抢购区)及『秒杀』倒计时等
    持续动画块时, dump 无法进入 idle(与结果页同因)。而这些动画块一定位于页面的
    某个滚动位置, 持续受控小幅下滑即可把它们滚出视口恢复 idle——因此每家店铺
    最终都必然能 dump 成功, 只需循环下滑直到成功, 而非固定下滑固定距离。
    每次下滑约 DETAIL_PRE_SCROLL px, 最多 DETAIL_MAX_SCROLL_TRIES 次; 下滑中越
    过动画块后『评价 (N)』tab 吸顶仍可点击, 恢复位置不影响后续进评价/切差评。

    :param scroll: 是否允许下滑兜底。WebView 内嵌评价模块的店铺(如古今内衣/珠宝)
        其『查看全部』入口与独立列表的『最新/中评/差评』筛选行都在页面顶部, 下滑
        会把这些关键入口滚出视口导致无法点击/判定, 此时必须静止原地重试 dump
        (动画有切换间隙, 短等即恢复), 而不允许下滑。接收候选/判定列表时传 False。"""
    try:
        return _dump(tries=1, inner=1)
    except RuntimeError:
        if not scroll:
            # 静止模式: 不滑动, 长间隔耐心重试。内嵌评价模块(如古今内衣)含视频
            # 缩略图/轮播等持续小动画, dump_ui 常无法 idle; 但动画有切换间隙,
            # 间隔1s重试即可在间隙抓取。受控总时长上限40s(见project_memory:
            # WebView店dump重试设总时长上限, 超时判NAV_FAIL跳过防单店卡死)。
            deadline = time.time() + 40.0
            while time.time() < deadline:
                try:
                    return adb.dump_ui(retries=1)
                except RuntimeError:
                    time.sleep(1.0)
            raise RuntimeError("评价模块静止 dump 耗时超40s(持续动画)")
    for _ in range(DETAIL_MAX_SCROLL_TRIES):
        adb.shell(f"input swipe {w // 2} {int(h * 0.72)} "
                  f"{w // 2} {int(h * 0.72) - DETAIL_PRE_SCROLL} 1200")
        time.sleep(0.4)  # 短停等滚动稳定即重试, 不叠加长等待
        try:
            return adb.dump_ui(retries=1)
        except RuntimeError:
            continue
    return _dump()

def _screencap(path: str) -> bool:
    """exec-out screencap 截图到本地文件。返回是否成功。"""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "wb") as f:
            subprocess.run([ADB_PATH, "exec-out", "screencap", "-p"],
                           stdout=f, shell=False, timeout=20)
        return os.path.getsize(path) > 0
    except Exception:
        return False

def _pixel_find_view_all():
    """截图像素定位评价内嵌模块里的『查看全部』入口。

    触发场景: 详情页点『评价』tab 后进入内嵌评价模块(如古今内衣/珠宝等 WebView 店),
    模块含视频缩略图/轮播等持续动画, uiautomator 永不进入 idle, dump 文本拿不到任何
    节点。但『查看全部』恒在评价标题行『评价(N) ... 查看全部 >』最右, 且标题行紧贴
    tab 栏(品牌橙下划线)之下。故:

    1) 用橙色像素行定位 tab 栏下沿(tab_bar_bottom);
    2) 在 [tab_bar_bottom+5, tab_bar_bottom+~130] 带内找『既有左侧文字(评价(N)标签)
       又右侧近屏右缘有深色文字簇』的文字行带, 该带即为评价标题行;
    3) 返回其右段文字簇中心作为『查看全部』点击点。

    :return (cx, cy) 或 None。"""
    png = os.path.join(tempfile.gettempdir(), "dianping_viewall.png")
    if not _screencap(png):
        return None
    try:
        from PIL import Image
        img = Image.open(png).convert("RGB")
    except Exception as e:
        # 缺 Pillow 会导致 WebView 店(古今内衣/准国旧/天宝龙凤等评价内嵌模块)无法
        # 像素定位『查看全部』-> 导航误报"无法进入评价列表"。提示安装以便排查,
        # 但保持返回 None 静默降级(不中断普通店整批)。
        print(f"  [nav] 像素定位不可用(Pillow 缺失: {e}); "
              f"WebView 店导航将失败, 请 pip install pillow", flush=True)
        return None
    W, H = img.size
    if W < 10 or H < 10:
        return None
    px = img.load()            # RGB, 查品牌橙下划线
    gp = img.convert("L").load()  # 灰度, 查深色文字块
    # --- 步骤1: 找 tab 栏橙下划线(品牌橙约 RGB 255,126,0)。取最上方第一个橙带底沿,
    #            下方优惠券/促销橙块(y ~0.28h 起)会干扰"取最后", 必须取首个 ---
    tab_bottom = None
    found_band = False
    for y in range(int(0.05 * H), int(0.30 * H)):
        cnt = 0
        for x in range(0, W, 3):
            r, g, b = px[x, y]
            if r > 215 and 70 < g < 155 and b < 70:
                cnt += 1
        if cnt >= 6:
            if found_band:
                tab_bottom = y      # 同一橙带内推进到带底沿(下划线底)
            else:
                found_band = True   # 首个橙带开始
                tab_bottom = y
        elif found_band:
            break                    # 首个橙带结束, 不再向后找更下方橙块
    if not found_band:
        tab_bottom = None
    # --- 步骤2: 在 tab 栏下方找评价标题行(左文字 + 右端深色簇) ---
    lo = tab_bottom + 5 if tab_bottom is not None else int(0.13 * H)
    hi = tab_bottom + 140 if tab_bottom is not None else int(0.30 * H)
    hi = min(hi, H)
    bands = []          # 水平文字行带 [(y_start,y_end)]
    cur = None
    for y in range(lo, hi):
        left = any(gp[x, y] < 140 for x in range(int(0.06 * W), int(0.45 * W)))
        rxs = [x for x in range(int(0.78 * W), int(0.995 * W)) if gp[x, y] < 140]
        if left and len(rxs) >= 3:
            if cur is None:
                cur = [y, y]
            else:
                cur[1] = y
        else:
            if cur:
                bands.append(cur)
                cur = None
    if cur:
        bands.append(cur)
    # 取下面满足条件的行带(高度≤34px 单行; 右段近屏右缘; 宽40~180px)
    for a, b in bands:
        if (b - a) > 34:
            continue
        rxs = [x for y in range(a, b + 1)
               for x in range(int(0.78 * W), int(0.995 * W)) if gp[x, y] < 140]
        if len(rxs) < 15:
            continue
        x1, x2 = min(rxs), max(rxs)
        if (x2 - x1) < 40 or (x2 - x1) > 180:
            continue
        if x2 < int(0.90 * W):   # 需对齐到近屏右缘
            continue
        return (x1 + x2) // 2, (a + b) // 2
    # --- 步骤3兜底: 固定比例(大众点评标准详情页布局: nav+tab上方, 标题行~0.15h) ---
    fx, fy = int(0.95 * W), int(0.15 * H)
    return (fx, fy)

def _pixel_tap_detail_review_tab():
    """详情页持续动画导致 dump 恒失败时的兜底入口。

    触发场景(洁而精川菜馆复兴公园店): 详情页顶部视频 banner 自动播放 + 页面内
    『秒杀』倒计时每秒刷新, 二者叠加使 uiautomator 永远等不到 idle, 静止 dump
    连续超时 -> 文本候选(『评价』tab/『查看全部』)一个都拿不到, 导航死循环后放弃。
    这类页面入口是详情页的『评价』内容 tab(与 优惠/推荐菜 并排), 不是内嵌模块里的
    『查看全部』, 故 _pixel_find_view_all 不适用。

    做法: 受控下滑约 0.25h 让内容 tab 栏吸顶固定在顶部(顶部视频 banner 滚出视口),
    再按比例点击 tab 栏最右的『评价』tab 进入评价模块; 进入后 dump 即可恢复
    (评价模块无上述持续动画), 返回取到的 XML 交回外层继续收集『查看全部』候选。

    比例依据(1200x1920 实测): tab 栏 3 项均匀分布, 『评价』在最右 x≈0.78w;
    吸顶后 tab 行 y≈0.087h。多档微调兜底不同字号/布局。

    :return 取到的 XML(进入评价模块且能 dump); 全失败返回 None。"""
    if os.environ.get("NAV_DEBUG"):
        print("  [evdebug] 详情页静止dump失败 -> 像素点击『评价』内容tab兜底", flush=True)
    # 下滑让内容 tab 栏吸顶(顶部视频 banner 滚出视口)
    adb.shell(f"input swipe {w // 2} {int(h * 0.45)} {w // 2} {int(h * 0.20)} 500")
    _wait(0.8)
    for fx, fy in ((0.78, 0.087), (0.78, 0.10), (0.72, 0.087), (0.84, 0.087)):
        adb.tap(int(fx * w), int(fy * h), human=False)
        _wait(2.0)
        try:
            x = _dump(tries=1, inner=1)
        except RuntimeError:
            continue
        # 命中『评价』tab: xml 含评价模块标志(查看全部 / 评价(N) / 完整筛选行)
        if _is_review_list(x) or "查看全部" in x or "评价(" in x or "评价 (" in x:
            if os.environ.get("NAV_DEBUG"):
                print(f"  [evdebug] 像素点『评价』tab成功 @({fx:.2f}w,{fy:.3f}h)", flush=True)
            return x
    return None

def _dismiss_verify_popup(xml: str) -> bool:
    """关闭『身份核实』风控弹窗(内嵌WebView, 右上角 btn_close_verify 关闭按钮)。
    它会悬浮遮挡首页, 使 _back_to_homepage 检测不到'关注/附近'而只知 back()
    但对 webview 弹窗无效, 于是一直卡在首页识别 -> 整批导航级联失败。
    返回是否成功点击了关闭按钮。"""
    if "身份核实" not in xml and "btn_close_verify" not in xml:
        return False
    m = re.search(r'resource-id="[^"]*btn_close_verify[^"]*"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
                  xml)
    if not m:
        return False
    x1, y1, x2, y2 = map(int, m.groups())
    adb.tap((x1 + x2) // 2, (y1 + y2) // 2, human=False)
    _wait(1.2)
    return True

def _back_to_homepage(tries=12) -> bool:
    """持续back直到回到首页（标志: 有'关注'+'附近'），tries 上限。
    若无法回到首页，兜底尝试拉起大众点评包。
    注意: 页面有持续动画(如语音评价)时 dump 会一直失败,此时不能抛异常
    中断批量测试,而应继续 back 离开动态页面。
    遇『身份核实』风控弹窗先点关闭按钮, 而不是无效 back。"""
    for _ in range(tries):
        try:
            xml = _dump(tries=1, inner=1)  # 快速失败: 动画页 dump 失败立即 back, 不内部反复重试
            if "关注" in xml and "附近" in xml:
                return True
            if _dismiss_verify_popup(xml):
                continue
        except RuntimeError:
            pass  # dump 失败(动画未稳定) -> 继续 back 离开动态页
        adb.back()
        time.sleep(0.6)  # 原1.5s: back后转场短停, 缩短加快回首页
    # 兜底: 包拉起
    adb.shell(f"monkey -p {PACKAGE} -c android.intent.category.LAUNCHER 1")
    _wait(4.0)
    xml = _dump()
    return "关注" in xml and "附近" in xml

def _dismiss_ime_consent(xml: str) -> bool:
    """搜狗输入法首次使用会弹『隐私同意』弹窗, 拦截搜索建议页。
    点击右下角『同意』按钮关闭。返回是否处理过弹窗。
    注意: '同意' 是 '不同意' 的子串, 需排除 '不同意' 节点; 按钮在弹窗最右下。"""
    if "搜狗输入法" not in xml:
        return False
    best = None
    for b in adb.find_elements_by_text(xml, "同意"):
        t = (b.get("text") or "").strip()
        if "不同意" in t:
            continue
        cx, cy = _center(b)
        if best is None or cy > best[1]:
            best = (cx, cy)
    if not best:
        return False
    adb.tap(best[0], best[1], human=False)
    _wait(2.0)
    return True

def _open_search_box() -> bool:
    """点击首页顶部搜索栏，进入搜索建议页（出现'历史搜索'标志）。
    兼容搜狗输入法隐私弹窗与滑块验证码弹窗的拦截。"""
    xml = _dump(tries=2, inner=1)  # 首页搜索框探测: 快速失败即可
    box = None
    # 找y<15%、文本含'搜索'、最靠左的节点
    for b in adb.find_elements_by_text(xml, "搜索"):
        cx, cy = _center(b)
        if cy < int(h * 0.15) and (box is None or cx < box[0]):
            box = (cx, cy)
    if not box:
        return False
    adb.tap(box[0], box[1], human=False)
    time.sleep(0.8)  # 点搜索框后等搜索建议页转场(原1.5s, 缩短)
    xml = _dump(tries=2, inner=1)
    # 搜狗输入法隐私弹窗拦截 -> 点同意
    if _dismiss_ime_consent(xml):
        xml = _dump(tries=2, inner=1)
    # 滑块验证码拦截 -> 自动滑动; 图标验证码需人工
    if _check_captcha():
        return False
    ts = [it["text"] for it in adb.extract_all_text(xml, min_len=1)]
    # 搜索建议页标志: 历史搜索/搜索发现 / 最近搜索/店内热搜(新版改版标题) 或
    # search_edit_text 存在(旧版热搜榜布局输入框为更稳标志)。
    return (any(t in ("历史搜索", "搜索发现", "最近搜索", "店内热搜") for t in ts)
            or 'resource-id="com.dianping.v1:id/search_edit_text"' in xml)

def _clear_input_box() -> None:
    """清空输入框: 连发DEL 25次。
    关键: 在设备端 shell 循环内连发(一次 adb 往返), 避免 25 次独立 adb shell
    每次往返 ~0.19s 累计到 4.8s。汉字占 2 字节, 25 次足够清空长关键词。"""
    nav_adb = adb
    nav_adb.shell('for i in $(seq 25); do input keyevent 67; sleep 0.02; done')

IME_ADBKEYBOARD = "com.android.adbkeyboard/.AdbIME"

def _refocus_search_box() -> bool:
    """重新聚焦搜索输入框(ime set 切输入法可能重置焦点)。
    新版搜索建议页输入框 resource-id 可能为空(非 search_edit_text), 因此
    resource-id 匹配与任意 EditText 类节点(取页面最上 EditText)双保险。"""
    for _ in range(3):
        try:
            xml = _dump(tries=1)
        except RuntimeError:
            time.sleep(0.4)
            continue
        m = re.search(
            r'<node[^>]*resource-id="[^"]*search_edit_text"[^>]*'
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
        if not m:
            m = re.search(
                r'class="android.widget.EditText"[^>]*'
                r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
        if m:
            cx = (int(m.group(1)) + int(m.group(3))) // 2
            cy = (int(m.group(2)) + int(m.group(4))) // 2
            adb.tap(cx, cy, human=False)
            time.sleep(0.3)
            return True
        time.sleep(0.4)
    return False

def _input_chinese(kw: str) -> bool:
    """用 ADBKeyboard 广播注入中文，dump校验框内命中。重试上限 3 次。
    关键: ADBKeyboard 的 ADB_INPUT_TEXT 广播需其 IME 处于激活态才有注入目标。
    默认 IME 若被搜狗等抢占(隐私弹窗/重启后), 广播会静默失败, 因此必须先
    ime set 到 ADBKeyboard 并恢复搜索框焦点再注入。"""
    for attempt in range(MAX_INPUT_RETRY):
        # 每次重试前确保 ADBKeyboard 为当前 IME(被抢占则切回)并恢复焦点
        adb.shell(f"ime set {IME_ADBKEYBOARD}")
        time.sleep(0.4)  # 原0.8s, 缩短
        _refocus_search_box()
        _clear_input_box()
        time.sleep(0.2)  # 原0.3s, 缩短
        # ADBKeyboard 广播注入
        adb.shell(f'am broadcast -a ADB_INPUT_TEXT --es msg "{kw}"')
        time.sleep(0.5)  # 原0.8s, 缩短
        # 校验: 顶区y<0.08h 文本是否含kw
        xml = _dump()
        has_kw = False
        for it in adb.extract_all_text(xml, min_len=1):
            if it["bounds"][3] < int(h * 0.08) and kw in it["text"]:
                has_kw = True
                break
        if has_kw:
            return True
    return False

def _norm(s: str) -> str:
    """归一化店名: 去掉括号/空格等分隔字符, 便于比较。"""
    return re.sub(r"[（()）\[\]【】\s]", "", s or "")

def _card_match(card_text: str, kw: str, min_len: int = MIN_BRAND_LEN):
    """店名匹配（rank 模式选卡依据）, 两级判定:
      - 'full' : 归一化后 kw 与 card 互为子串(全名/分支级匹配, 如
                 kw='老人和金航城店' vs card='老人和(金航城店)' / '老人和金航城店')
      - 'brand': 仅品牌前缀对齐(如 kw='光明村田林店' vs card='光明村大酒家(汇源广场)'),
                 公共前缀长度>=min_len。作为 full 匹配不到时的兜底。
    返回 None 表示不匹配。"""
    cn, kn = _norm(card_text), _norm(kw)
    if not kn or not cn:
        return None
    if kn in cn or cn in kn:
        return "full"
    n = 0
    for a, b in zip(cn, kn):
        if a != b:
            break
        n += 1
    return "brand" if n >= min_len else None

def _pick_top_brand_card(kw: str, skip_texts=(), min_len: int = MIN_BRAND_LEN):
    """rank-first：自上而下遍历结果页门店卡。
    优先返回第一张 full 级匹配卡(确保进入正确分店)；
    全表扫描完仍无 full 时, 回退到第一张 brand 级匹配卡(品牌兜底)。
    没找到则滚动找下一屏（最多10屏）。
    稳定性: 结果页搜索框光标闪烁导致 dump 挂起时, 先下滑失焦恢复 dump(_ensure_dumpable);
    顶部搜索框(内为 kw)与『“{kw}”相关推荐』分栏标题均不视为门店卡, 显式排除。
    :param skip_texts: 已尝试过且被否决的卡片文本集合, 跳过以免重复点同一张卡。"""
    first_brand = None
    for _ in range(10):
        xml = _ensure_dumpable()
        items = adb.extract_all_text(xml, min_len=2)
        # 按 y 升序（自上而下）
        items.sort(key=lambda it: it["bounds"][1])
        for it in items:
            y0, y1 = it["bounds"][1], it["bounds"][3]
            cy = (y0 + y1) // 2
            # 避开顶部搜索框(y<8%)与底部导航(y>92%)，只扫描门店卡片区
            if not (int(RESULT_TOP_GUARD * h) <= cy <= int(0.92 * h)):
                continue
            text = it["text"]
            # 『“{kw}”相关推荐』分栏标题含完整 kw(会误判 full), 非门店卡, 排除
            if "相关推荐" in text:
                continue
            if text in skip_texts:
                continue
            mtype = _card_match(text, kw, min_len)
            if mtype is None:
                continue
            cx = (it["bounds"][0] + it["bounds"][2]) // 2
            if mtype == "full":
                return cx, cy, text
            if first_brand is None:
                first_brand = (cx, cy, text)
        adb.swipe_up(ratio=0.45, human=False, mode="swipe")
        _wait()
    if first_brand:
        return first_brand
    return None, None, None

def _pick_first_card(kw: str):
    """结果页取列表顶部第一张门店卡(不做品牌匹配、不滚动)。
    只解析真实 text 节点(忽略仅有 content-desc 的布局容器, 如 rootView /
    SearchPagerViewPager 等整屏包围节点会排在最前被误当首卡), 再从 y 升序
    跳过顶部搜索框(y<8%)、底部导航(y>92%)、分类筛选tab与『“kw”相关推荐』
    分栏标题等非门店文本, 取第一张门店卡标题。只在当前屏查找, 找不到返回 None。
    :return (cx, cy, card_text); 找不到返回 (None, None, None)"""
    NOISE = ("相关推荐", "智能排序", "离我最近", "好评优先", "人气最高", "筛选",
             "全城", "分类", "排序", "距离",
             # 结果页固定顶部的分类筛选tab标签(非门店卡), 位于扫描带内会先于首卡被选中
             "全部", "商户", "团购", "外卖", "内容", "用户",
             # 新版 WebView 结果页顶部"本店暂无…相关结果，为你推荐"提示行: 含完整 kw
             # 会被 _card_match 误判 full 且 y 最小, 必须先于门店卡排除
             "暂无", "为你推荐", "相关结果",
             # 结果页顶部营销横幅(非门店卡): 惊喜券/满减优惠条(如"满满300减24")
             # 无品牌词却 y 最小, 会被误当首卡点击无效, 必须排除
             "惊喜券", "满减",
             # 结果页浮层/广告(非门店卡): 红包/领券浮层(如"领取成功")会以 y 最小
             # 排在门店卡前, 点击后跳到领券页导致找不到店铺
             "领取成功", "立即领取", "去领取", "领取", "恭喜获得", "我知道了")
    # 优惠券横幅常在顶行(y最小)且文案多变(满300减24 / 满150减12 / 立减等), 逐个
    # 字面过滤不可靠, 用正则识别: 满/减/优惠券/券/立减 + 数字 组合的促销条。
    _PROMO_RE = re.compile(
        r"(满\s*\d+\s*(?:减|立减|免)|立减\s*\d+|减\s*\d+\s*[元]|券\s*后|优惠券|抵用券|代金券)")
    def _is_promo(t: str) -> bool:
        # 数字+满减/券 促销条, 排除真实店名中含"券"的(如"代金券门店"少见, 风险可接受)
        return bool(_PROMO_RE.search(t))
    xml = _ensure_dumpable()
    # 仅取 text 属性非空且有 bounds 的节点, 按 [y,x] 升序
    pat = re.compile(r'text="([^"]+)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"')
    cands = []
    for m in pat.finditer(xml):
        t = m.group(1).strip()
        if not t or len(t) < 2:
            continue
        x1, y1, x2, y2 = map(int, m.groups()[1:])
        cy = (y1 + y2) // 2
        if not (int(RESULT_TOP_GUARD * h) <= cy <= int(0.92 * h)):
            continue
        if any(n in t for n in NOISE):
            continue
        if _is_promo(t):
            continue
        cands.append(((y1, x1), (x1 + x2) // 2, cy, t, (x1, y1, x2, y2)))
    cands.sort()
    # 只保留位于"大门店卡容器"内的候选文本: 门店卡容器高度通常 >120px、宽度接近屏宽;
    # 顶部筛选tab容器仅 ~60px 高, 红包/领券浮层不在卡容器内。优先取卡内文本,
    # 避免浮层广告(如"领取成功")抢在首卡前被选中。
    _big_cards = []
    for mm in re.finditer(
            r'(?:text|content-desc)="gridView_item_wrapper"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml):
        bx1, by1, bx2, by2 = map(int, mm.groups())
        if (by2 - by1) >= 120 and (bx2 - bx1) >= int(w * 0.5):
            _big_cards.append((bx1, by1, bx2, by2))
    if _big_cards:
        kept = [c for c in cands
                if any(bx1 <= c[1] <= bx2 and by1 <= c[2] <= by2
                       for (bx1, by1, bx2, by2) in _big_cards)]
        if kept:
            cands = kept
    # 小区/租房卡片排除: 搜索词含地名或小区名时(如『上海药房(报春一村店)』含小区名
    # 『报春一村』), 点评会把该『小区』卡片排在商户结果之前(见 040115 场景):
    #   y最小的是小区卡(『报春一村』/『4387元/月』/『小区』/『租房』/『二手房』),
    #   目标店『上海药房(报春一村店)』在其下方。若直接取最顶部文本会选中小区卡,
    #   点击进入小区详情页而非店铺(进错店)。
    # 定位含小区标记文本的卡容器(gridView_item_wrapper)边界, 排除其内所有候选。
    # 注意: 卡容器标识在 content-desc 属性(text 为空), 故需匹配 content-desc。
    _card_rects = [tuple(map(int, mm.groups())) for mm in re.finditer(
        r'(?:text|content-desc)="gridView_item_wrapper"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)]
    _comm_rects = []
    for mm in re.finditer(
            r'text="(小区|租房|二手房|有出租房|有二手房)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml):
        mx1, my1, mx2, my2 = map(int, mm.groups()[1:])
        mcx, mcy = (mx1 + mx2) // 2, (my1 + my2) // 2
        # 取包含该标记、面积最小的卡容器(最内层卡片)
        best = None
        for (bx1, by1, bx2, by2) in _card_rects:
            if bx1 <= mcx <= bx2 and by1 <= mcy <= by2:
                area = (bx2 - bx1) * (by2 - by1)
                if best is None or area < best[0]:
                    best = (area, (bx1, by1, bx2, by2))
        if best:
            _comm_rects.append(best[1])
    if _comm_rects:
        def _in_comm(cx_, cy_):
            return any(bx1 <= cx_ <= bx2 and by1 <= cy_ <= by2
                       for (bx1, by1, bx2, by2) in _comm_rects)
        kept = [c for c in cands if not _in_comm(c[1], c[2])]
        if kept:
            if os.environ.get("NAV_DEBUG"):
                print(f"  [card] 排除小区卡 {len(cands) - len(kept)} 个候选文本, "
                      f"首卡改取 ({kept[0][1]},{kept[0][2]}) '{kept[0][3][:20]}'", flush=True)
            cands = kept
    if not cands:
        return None, None, None
    _, cx, cy, text, tb = cands[0]
    # 首卡店名可能被渲染成图片/评分等小文本(如 0506 上海砂锅饭店: 无店名 text 节点,
    # 只有评分 '4.1' 高4px), 点击文本中心会命中评分标签无法进详情。此时改为点击
    # 包含该文本的整张门店卡(gridView_item_wrapper 容器)中心 —— 对正常店是同一张卡。
    return _card_tap_point(xml, cx, cy, text)


def _card_tap_point(xml: str, cx: int, cy: int, text: str):
    """结果页首卡的点击点: 优先改为包含目标文本(cx,cy)的 gridView_item_wrapper 卡片
    容器中心(其宽即屏宽、高即整卡, 点击必中卡体进详情); 找不到容器则退回原文本中心。
    解决首卡店名图片化/无 text 节点时评分小文本被当首卡点击失效的问题。"""
    cards = []
    for m in re.finditer(
            r'(?:text|content-desc)="gridView_item_wrapper"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml):
        x1, y1, x2, y2 = map(int, m.groups())
        cards.append((x1, y1, x2, y2))
    # 取包含目标点、面积最小的容器(最内层卡片), 该卡横跨整屏故 (x1+x2)//2≈屏中
    best = None
    for b in cards:
        bx1, by1, bx2, by2 = b
        if bx1 <= cx <= bx2 and by1 <= cy <= by2:
            area = (bx2 - bx1) * (by2 - by1)
            if best is None or area < best[0]:
                best = (area, b)
    if best:
        _, b = best
        return (b[0] + b[2]) // 2, (b[1] + b[3]) // 2, text
    # 兜底: 无容器(非常见结果页布局)时退回文本中心
    return_cx, return_cy, return_text = cx, cy, text
    return return_cx, return_cy, return_text

def _is_detail_page(xml: str) -> bool:
    """是否已进入店铺详情页（而非仍在结果页）。"""
    if "SearchPagerListView" in xml:
        return False
    return any(t in xml for t in ("写评价", "收藏", "元/人", "优惠"))

def _check_detail_title(kw: str, min_len: int = MIN_BRAND_LEN) -> bool:
    """从详情页全屏文本中核对店名匹配。
    优先全名匹配(确认进入正确分店)；无全名时放宽到品牌前缀匹配。
    扫描整页可见文本节点, 任一命中即视为正确进店。"""
    xml = _dump()
    items = adb.extract_all_text(xml, min_len=2)
    for it in items:
        if _card_match(it["text"], kw, min_len):
            return True
    return False

_DETAIL_TITLE_NOISE = ("视频", "相册", "图片", "详情", "联系", "收藏", "分享",
                       "更多", "关注", "优惠", "菜单", "评价", "导航", "地图",
                       # 店铺经营状态/营业信息等非店名文本
                       "营业中", "营业时间", "休息中", "已打烊", "暂停营业",
                       "人均", "地址", "电话", "车位", "招牌", "推荐菜")

def _looks_noise(text: str) -> bool:
    """判断某文本是否为店名噪声(评分/榜单头衔/收录N年/地址等), 用于决定
    _pick_first_card 的结果页首卡标题是否可信。非噪声视为真实店名。"""
    t = (text or "").strip()
    if not t or len(t) < 2:
        return True
    # 纯数字/评分 (3.4 / 4.3 / 4分)
    if re.fullmatch(r"[\d.]+", t) or re.fullmatch(r"[\d.]+分", t):
        return True
    # 收录 + 数字 + 年
    if re.search(r"收录\d+年", t):
        return True
    # 榜单头衔: 含 '榜' + '第N名' 或 '热门榜/销量榜/环境榜' 等
    if "榜" in t and re.search(r"第\s*\d+\s*名", t):
        return True
    if re.search(r"(热门榜|销量榜|环境榜|口味榜|服务榜|评价榜)", t):
        return True
    # 地址: 以 区/路/街/号 结尾或含 '路' + 数字
    if re.search(r"(区|路|街|巷|号)\s*\d*$", t) and re.search(r"\d", t):
        return True
    # 经营状态/星级/评分相关非店名
    if any(k in t for k in ("星级分", "精选", "广告", "合集")):
        return True
    return False


def _detail_shop_name(xml: str) -> str:
    """从详情页中上部提取店铺名标题(用于把结果页仍到卡的"4.3"之类首卡文案换成真实店名)。
    详情页标题区: 相册/视频按钮 → 店名标题。
    先收集扫描带内(0.18h~0.55h)非噪声文本节点, 再按 y 升序(自上而下)取第一个
    —— 避免"营业中"等若与店名同屏却被 extract_all_text 顺序先返而误取。"""
    cands = []
    for it in adb.extract_all_text(xml, min_len=2):
        b = it["bounds"]
        cy = (b[1] + b[3]) // 2
        if not (int(0.18 * h) <= cy <= int(0.55 * h)):
            continue
        t = (it["text"] or "").strip()
        if not t or any(n in t for n in _DETAIL_TITLE_NOISE):
            continue
        if re.search(r"[¥￥]", t) or re.search(r"/\s*人\s*$", t) or re.match(r"^\d", t):
            continue
        cands.append((b[1], b[3], t))
    if not cands:
        return ""
    cands.sort(key=lambda c: (c[0], c[1]))  # 按 y 升序
    return cands[0][2]

_SUGGEST_FLAGS = ("历史搜索", "搜索发现", "最近搜索", "店内热搜")

def _is_suggest_page(xml: str) -> bool:
    """是否仍在搜索建议页（未提交成功）。
    新版改版后结果页可能改为 WebView 渲染(DPPicassoBoxActivity), 不再含原生
    资源 SearchPagerListView / search_edit_text, 因此不能再用旧标志判断提交是否
    成功; 反过来只要页面不再呈现"搜索建议"特征(有 input 框或历史搜索/热搜标题),
    即视为已离开建议页、提交生效。"""
    if 'resource-id="com.dianping.v1:id/search_edit_text"' in xml:
        return True
    return any(t in xml for t in _SUGGEST_FLAGS)

def _is_result_page(xml: str) -> bool:
    """是否已进入搜索结果页: 顶部同时出现『全部』与『商户』分类tab。
    首页信息流(关注/上海/附近/热点)不含这两个tab, 用于避免转场期间误判提交成功。"""
    return "全部" in xml and "商户" in xml


def _tap_search_button_fallback() -> bool:
    """点击搜索建议页右上角『搜索』按钮(比例坐标, 兼容不同分辨率)。
    新版点评在建议页按回车会选中联想词并跳回首页信息流, 必须点按钮提交。"""
    try:
        adb.tap(int(w * 0.913), int(h * 0.109), human=False)
        return True
    except Exception:
        return False


def _submit_search() -> bool:
    """点右上搜索按钮或回车，确认进入搜索结果页。
    兼容新版 WebView 结果页(无 SearchPagerListView)：以出现『全部/商户』分类tab
    作为提交成功判据；转场期间页面可能是首页信息流, 不能仅凭"不在建议页"判定成功。

    关键: 搜索建议页输入框光标闪烁/联想下拉有持续动画, dump 无法 idle 而反复失败。
    此时原逻辑用回车(keyevent 66)兜底; 但新版点评回车会选中联想词跳回首页信息流,
    因此 dump 失败时改为点击右上角『搜索』按钮(比例坐标)提交。"""
    btn = None
    try:
        xml = _dump(tries=2, inner=1)  # 搜索建议页无动画, 快速失败即可
        # 找y<15%、文本含'搜索'、最靠右节点（右上搜索按钮）
        for b in adb.find_elements_by_text(xml, "搜索"):
            cx, cy = _center(b)
            if cy < int(h * 0.15) and (btn is None or cx > btn[0]):
                btn = (cx, cy)
    except RuntimeError:
        btn = None  # dump 失败(光标/联想动画) -> 用坐标点搜索按钮
    if btn is not None:
        adb.tap(btn[0], btn[1], human=False)
    else:
        _tap_search_button_fallback()
    time.sleep(1.5)  # 结果页转场需要时间, 过短会停在首页信息流导致后续取卡失败
    for _ in range(4):
        try:
            xml = _ensure_dumpable()  # 结果页光标闪烁/动画会挂起 dump, 下滑失焦恢复
        except RuntimeError:
            time.sleep(0.8)
            continue
        if _is_result_page(xml):
            return True
        # 仍在建议页或转场到了首页信息流: 再点一次搜索按钮提交
        _tap_search_button_fallback()
        time.sleep(1.2)
    return False

def _is_review_list(xml: str) -> bool:
    """是否已进入评价列表页。
    评价列表页标志：顶部筛选行同时出现『最新』与『中评』。
    （店铺详情页只有『菜单/优惠/推荐菜/评价』tab 与标签云里的『差评 N』，
    不含『最新/中评』，因此不可再用『差评 in xml』判断——详情页会误判。）"""
    return "最新" in xml and "中评" in xml

def _click_evaluation_tab() -> bool:
    """点击详情页「评价」入口，进入评价列表。
    兼容不同店铺布局：从详情页收集候选入口（『评价』tab、『评价 (N)』标题、
    评价区『查看全部』），按优先级逐个点击，直到检测到评价列表页。

    踩坑总结(多店诊断得出, 是本函数多次回归的根源):
    - 详情页底部那个 pri=1 的『查看全部』(y近屏幕底部) 往往是**别处入口**(品牌/
      相关推荐), 点了会跳进首页推荐信息流, 不再是评价入口。正确入口通常是
      『评价』tab 或 与『评价 (N)』计数同行的『查看全部』。
    - 因此候选优先级: 与计数同行的查看全部(pri=3) > 中上部内嵌模块查看全部(pri=2)
      > 『评价』tab(pri=1) > 纯底部查看全部(pri=0)。『评价』tab 必须高于底部查看全部。
    - 点错入口(落到无任何评价候选的页面, 如推荐页/首页)必须 back() 回详情页,
      继续试下一个候选, 而不是原地空转耗尽轮数。
    - 点『评价』后进入------持动画内嵌模块(dump失败)时走像素定位『查看全部』。
    """
    def _collect_cands(xml, skip=()):
        cands = []
        # 收集『评价 (N)』计数行的 y 区间: 与它同行的『查看全部』才是进独立评价
        # 列表的可靠入口(底部汇总栏, 如老大昌/药房的 y≈0.97h)
        ec_rows = []
        for b in adb.find_elements_by_text(xml, "评价"):
            t = (b.get("text") or "").strip()
            if t.startswith("评价") and "(" in t and ")" in t:
                ec_rows.append((b["bounds"][1], b["bounds"][3]))
        # 咨询类入口的 bounds 禁区(如珠宝/服饰店详情页底部悬浮『在线咨询』框,
        # 其 y 常与评价『查看全部』重叠, 点击会误入客服对话框——见天宝龙凤 0201)。
        # 任何候选入口若与咨询类节点 bound 相交, 一律排除。
        _consult_rects = [b["bounds"] for b in
                          adb.find_elements_by_text(xml, "咨询")
                          if (b.get("text") or "").strip()]

        def _same_ecrow(y1, y2):
            for (c1, c2) in ec_rows:
                if y1 <= c2 and y2 >= c1:
                    return True
            return False

        def _overlaps_consult(x1, y1, x2, y2):
            for (cx1, cy1, cx2, cy2) in _consult_rects:
                if x1 < cx2 and x2 > cx1 and y1 < cy2 and y2 > cy1:
                    return True
            return False

        def _skip(cx, cy, t):
            return any(abs(cx - sx) <= 12 and abs(cy - sy) <= 12
                       for (sx, sy, _s) in skip)

        # 入口①：『查看全部』。兼容三类布局:
        #   pri=3  与『评价 (N)』同行的底部汇总栏入口(最可靠, 如老大昌/药房)
        #   pri=2  页面上中部内嵌模块内的入口(古今内衣/珠宝等新版 WebView)
        #   pri=0  仅出现在底部且不与计数同行 → 极可能是别处入口陷阱(点了跳推荐页),
        #          排最后, 仅当其它候选都失败时兜底
        for b in adb.find_elements_by_text(xml, "查看全部"):
            cx, cy = _center(b)
            x1, y1, x2, y2 = b["bounds"]
            if not (int(0.04 * h) <= cy <= int(0.995 * h)):
                continue
            t = (b.get("text") or "").strip()
            if _overlaps_consult(x1, y1, x2, y2):
                # 该『查看全部』与『在线咨询』悬浮框重叠 → 触碰会进客服, 排除
                if os.environ.get("NAV_DEBUG"):
                    print(f"    [col] 排除与咨询框重叠的查看全部 ({cx},{cy})", flush=True)
                continue
            if _same_ecrow(b["bounds"][1], b["bounds"][3]):
                pri = 3
            elif cy <= int(0.75 * h):
                pri = 2
            else:
                pri = 0
            if not _skip(cx, cy, t):
                cands.append((pri, cx, cy, t))
        # 入口②：文本含『评价』的 tab/标题，避开『写评价/语音评价/当地人评价』
        #   (含'评价(')。普通店(含多数 WebView 内嵌店)点此 tab 进入内嵌模块或独立列表。
        #   优先级取 1: 高于底部陷阱『查看全部』(pri=0), 保证先点 tab 而非底部坑。
        for b in adb.find_elements_by_text(xml, "评价"):
            cx, cy = _center(b)
            if not (int(0.05 * h) <= cy <= int(0.60 * h)):
                continue
            t = (b.get("text") or "").strip()
            if any(k in t for k in ("写评价", "语音评价", "当地人评价", "评价(")):
                continue
            if _skip(cx, cy, t):
                continue
            cands.append((1, cx, cy, t))
        cands.sort(key=lambda c: (-c[0], -c[1], c[2]))  # 优先->同级靠右
        return cands

    tried = []  # 已尝试失败的入口坐标, back 回详情后跳过, 避免反复点同一陷阱
    for _ in range(8):
        xml = None
        try:
            # 静止模式: 收集『查看全部』/『评价』候选时不能下滑(会把顶部入口滚走)
            xml = _ensure_dumpable_detail(scroll=False)
        except RuntimeError:
            # 详情页持续动画(顶部视频banner自动播放 / 秒杀倒计时每秒刷新)使 uiautomator
            # 恒无法 idle, 静止 dump 全失败 -> 文本候选一个都拿不到(洁而精场景)。
            # 兜底: 受控下滑使内容 tab 栏吸顶, 像素点击最右『评价』tab 进评价模块,
            # 进入后 dump 恢复, 下方候选收集即可正常找到『查看全部』。
            xml = _pixel_tap_detail_review_tab()
        if xml is None:
            _wait(2.5)
            continue
        if _is_review_list(xml):
            return True
        if not _is_detail_page(xml):
            # 误跳离详情页(推荐页/首页等): back 回详情再继续
            adb.back()
            _wait(1.0)
            continue
        cands = _collect_cands(xml, skip=tried)
        if os.environ.get("NAV_DEBUG"):
            print(f"  [evdebug] dump len={len(xml)} cands={[(c[1],c[2],c[3],c[0]) for c in cands]} "
                  f"has_查看全部={'查看全部' in xml}", flush=True)
        if not cands:
            _wait()
            continue
        for _pri, _cx, _cy, _t in cands:
            if os.environ.get("NAV_DEBUG"):
                print(f"  [evdebug] 尝试入口 pri={_pri} ({_cx},{_cy}) '{_t}'", flush=True)
            adb.tap(_cx, _cy, human=False)
            _wait(2.5)
            try:
                _x = _dump(tries=1, inner=1)
            except RuntimeError:
                _x = None
            if os.environ.get("NAV_DEBUG"):
                print(f"  [evdebug] 点后dump {'失败(None/idle)' if _x is None else len(_x)} "
                      f"is_review={_x is not None and _is_review_list(_x)}", flush=True)
            if _x is not None and _is_review_list(_x):
                return True
            if _x is None:
                # dump失败 -> 内嵌持续动画模块: 像素定位『查看全部』
                _kw = _pixel_find_view_all()
                if _kw is not None:
                    if os.environ.get("NAV_DEBUG"):
                        print(f"  [evdebug] 像素查看全部=({_kw[0]},{_kw[1]}) 点击", flush=True)
                    adb.tap(_kw[0], _kw[1], human=False)
                    _wait(3.0)
                    try:
                        _x = _dump(tries=1, inner=1)
                    except RuntimeError:
                        _x = None
                    if _x is not None and _is_review_list(_x):
                        return True
                # 像素后用稳定页同样走下方判断
            # 落到稳定非列表页:
            #  - 若仍在详情/内嵌模块页(有评价候选) -> 交回外层重新收集
            #  - 若误跳(无评价内容/推荐/首页) -> back 回详情, 标记该入口失败跳过
            if _x is None:
                # dump全失败(深动画): 该入口不可靠, back 重试下一候选
                adb.back()
                _wait(1.0)
                tried.append((_cx, _cy, _t))
                continue
            nx = adb.extract_all_text(_x, min_len=1)
            nx = "".join(it["text"] for it in nx)
            has_eval_marker = any(k in nx for k in ("查看全部", "评价(", "评价 ("))
            if _is_review_list(_x) or has_eval_marker:
                break  # 新页面仍有评价内容 -> 交外层 while 重新收集(040113 场景)
            # 误跳页面(推荐/首页等无评价含)——back 回详情, 跳过该入口
            if os.environ.get("NAV_DEBUG"):
                print(f"  [evdebug] 误跳页面(无评价标记) -> back 跳过入口", flush=True)
            adb.back()
            _wait(1.0)
            tried.append((_cx, _cy, _t))
    return False

def _check_negative_selected(xml: str) -> bool:
    """校验「差评」tab处于选中态（不是只存在）。
    无 _parse_xml，改用 XML 字符串判断：
    检查 '差评' 附近是否含 selected="true" / checked="true"；
    若无则回退检查是否出现差评评分词。
    特别处理差评数量为 0 的店铺（如上海药房卢湾瞿溪路店）：此时点「差评 0」后
    列表为空、无任何差评评分词，也不能出现 selected 态，但切到空差评列表本身
    就是合法的最终态（采集脚本会识别'看完啦'自然到底得 0 条）——因此识别
    '差评'后紧跟数字 0 的 tab 文本也算已选中。"""
    flags = ('selected="true"', 'checked="true"')
    for m in re.finditer("差评", xml):
        lo = max(0, m.start() - 150)
        hi = min(len(xml), m.end() + 150)
        window = xml[lo:hi]
        if any(f in window for f in flags):
            return True
    if any(t in xml for t in ("很差", "较差", "很糟糕", "糟糕")):
        return True
    # 空差评列表(差评数为0的店, 如上海药房卢湾都市型工业楼宇瞿溪路店): 点「差评」
    # 后进入空列表, 选中态为视觉样式(uiautomator 读不到 checked), 显示空态文案
    # 「暂无评价 / 上滑可查看「全部」」。空差评列表是采集0条的合法终态, 视为已选中。
    if any(t in xml for t in ("暂无评价", "暂无差评", "上滑可查看「全部」")):
        return True
    # 差评 tab 文本为「差评 0」/「差评0」: 该店差评数为 0,已切到空差评列表,视为选中
    for m in re.finditer(r"差评\s*(\d+)", xml):
        if m.group(1) == "0":
            return True
    return False

def _goto_negative_list() -> bool:
    """在评价列表点击「差评」筛选tab，并校验选中。"""
    for _ in range(3):
        try:
            xml = _dump()
        except RuntimeError:
            _wait(1.5)
            continue  # 差评列表也在动画(轮播/加载), dump 短暂失败则重试
        cand = None
        if os.environ.get("NAV_DEBUG"):
            print(f"  [negdbg] dump len={len(xml)} 含最新={'最新' in xml} 中评={'中评' in xml} "
                  f"差评={'差评' in xml} seleterr=None", flush=True)
        # 找y<30%、含'差评'节点，取最上
        for b in adb.find_elements_by_text(xml, "差评"):
            cy = _center(b)[1]
            if cy < int(0.30 * h) and (cand is None or cy < cand[1]):
                cand = _center(b)
        if os.environ.get("NAV_DEBUG"):
            print(f"  [negdbg] 差评候选={cand}", flush=True)
        if not cand:
            _wait()
            continue
        adb.tap(cand[0], cand[1], human=False)
        _wait(2.8)
        try:
            xml = _dump()
        except RuntimeError:
            _wait(1.5)
            continue
        if os.environ.get("NAV_DEBUG"):
            print(f"  [negdbg] 点后dump len={len(xml)} 选中={_check_negative_selected(xml)} "
                  f"差评={'差评' in xml}", flush=True)
        if _check_negative_selected(xml):
            return True
    return False

def _check_captcha() -> bool:
    """检测当前是否有验证码。
    返回 True=需要人工处理；False=无验证码可继续。
    滑块尝试自动解决；图标点选（'请依次点击'）提示人工并暂停。
    注意: dump 失败(如停在搜索结果页、顶部搜索框光标闪烁)时无法检测验证码,
    直接返回 False 视为无验证码, 由调用方 _back_to_homepage 兜底恢复页面,
    而不是抛异常中断整个导航。"""
    try:
        xml = _dump(tries=1)
    except RuntimeError:
        return False
    joined = "".join(it["text"] for it in adb.extract_all_text(xml, min_len=1))
    # 图标点选验证码(需人工): 特征为'请依次点击/依次点击下图'
    # 注意: '身份核实' 是滑块验证码弹窗标题, 不属于图标验证码特征, 不能误判
    if "请依次点击" in joined or "依次点击下图" in joined:
        print("\n!!! 检测到图标点选验证码，请在设备上人工完成验证后继续。")
        return True  # 需要人工
    cap = adb.detect_slide_captcha(xml)
    if cap:
        print(f"  [验证] 检测到滑块验证码，尝试自动滑动: {cap['hint'][:20]}")
        adb.solve_slide_captcha(cap)
        _wait(3.0)
        xml = _dump()
        joined = "".join(it["text"] for it in adb.extract_all_text(xml, min_len=1))
        if ("身份核实" not in joined and "请依次点击" not in joined
                and not adb.detect_slide_captcha(xml)):
            print("  [验证] 滑块验证通过")
            return False
        print("  [验证] 自动滑动后仍有验证，请人工处理")
        return True
    return False

def navigate_to_negative_list(kw: str, do_init: bool = True, verbose: bool = False) -> dict:
    """
    从首页开始导航，最终到目标店铺差评列表顶部。
    :param kw: 店名关键词（可与点评店名不完全一致）
    :param do_init: 是否在内部做 init，调用方提前 init 过传 False
    :param verbose: 是否打印步骤日志（批量测试定位卡点用）
    :return: {"ok": bool, "shop_name": str, "matched": bool, "err": str}
        ok=True -> 已停在差评列表顶部，调用方可开始采集
        ok=False -> 失败，已尽力回首页，调用方跳过即可
    """
    global last_shop
    def _log(msg):
        if verbose:
            print(f"  [nav] {msg}", flush=True)

    if do_init and adb is None:
        init()

    # 1. 验证码预检（如果当前就在验证码页）
    if _check_captcha():
        return {"ok": False, "shop_name": "", "matched": False,
                "err": "需要人工处理验证码"}

    # 2. 回首页
    if not _back_to_homepage():
        return {"ok": False, "shop_name": "", "matched": False,
                "err": "无法回到大众点评首页"}
    _log("已回首页")
    if _check_captcha():
        return {"ok": False, "shop_name": "", "matched": False,
                "err": "需要人工处理验证码"}

    # 3. 开搜索框
    if not _open_search_box():
        return {"ok": False, "shop_name": "", "matched": False,
                "err": "无法打开搜索框"}
    _log("已打开搜索框")

    # 4. 中文输入
    if not _input_chinese(kw):
        return {"ok": False, "shop_name": "", "matched": False,
                "err": f"ADBKeyboard 输入 '{kw}' 失败，重试上限耗尽"}
    _log(f"已输入 {kw}")

    # 5. 提交搜索
    if not _submit_search():
        return {"ok": False, "shop_name": "", "matched": False,
                "err": "提交搜索后无法进入结果页"}
    _log("已进入搜索结果页")

    # 6. 直接进结果页顶部第一张门店卡(用户要求: 不做品牌匹配、不滚动)
    matched_text = None
    for retry in range(MAX_MATCH_RETRY):
        cx, cy, card_text = _pick_first_card(kw)
        if cx is None:
            break
        adb.tap(cx, cy, human=False)
        time.sleep(1.2)  # 原2.0s: 点卡后等详情页转场; 详情页若有动画由 _ensure_dumpable_detail 滑动兜底
        # 详情页有优惠/促销banner持续动画导致 dump 挂起, 用受控下滑兜底
        try:
            xml = _ensure_dumpable_detail()
        except RuntimeError:
            # 详情页顶部轮播(珠宝/服饰等)动画致 dump 无法 idle 时, back 回到结果页
            # 重试取首卡, 而不是抛异常中断整个导航
            adb.back()
            _wait()
            continue
        if _is_detail_page(xml):
            # 结果页首卡标题即真实店名(最可靠来源)。详情页标题区店名标题多被渲染进
            # 动画块/非text节点, _detail_shop_name 扫到的常是 '收录N年/榜单头衔/地址'
            # 等噪声, 因此以 card_text 为准; 仅在 card_text 明显是噪声(评分/榜单/
            # 收录+数字+年/地址)时回退详情页标题。
            _sn = _detail_shop_name(xml)
            if _looks_noise(card_text) and _sn:
                matched_text = _sn
            else:
                matched_text = card_text
            break
        # 顶部第一张卡未进详情(可能点到筛选/分栏) -> 退回结果页重试取第一张
        adb.back()
        _wait()
    if matched_text is None:
        for _ in range(6):
            try:
                if "SearchPagerListView" in _ensure_dumpable():
                    break
            except RuntimeError:
                pass
            adb.back()
            _wait()
        _back_to_homepage()
        return {"ok": False, "shop_name": "", "matched": False,
                "err": f"无法进入结果列表第一家门店，kw={kw}"}

    # 7. 进评价→切差评
    if not _click_evaluation_tab():
        _back_to_homepage()
        return {"ok": False, "shop_name": matched_text, "matched": True,
                "err": "无法进入评价列表"}
    if not _goto_negative_list():
        _back_to_homepage()
        return {"ok": False, "shop_name": matched_text, "matched": True,
                "err": "无法选中差评tab"}

    # 8. 成功
    last_shop = matched_text
    print(f"[done] 导航成功: {kw} -> {matched_text}，已停在差评列表")
    return {"ok": True, "shop_name": matched_text, "matched": True, "err": ""}


# 供命令行测试: python nav_search_negative.py "店名"
if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python nav_search_negative.py <shop_name_keyword>")
        sys.exit(1)
    kw = sys.argv[1]
    init()
    result = navigate_to_negative_list(kw, do_init=False)
    print("\n=== RESULT ===")
    print(result)