"""
大众点评评价结构化解析器
从 uiautomator dump 的文本节点中,按 y 坐标分组提取结构化评价记录
字段:用户名、日期、评分、评价内容、商家回复
"""
import re
from typing import List, Dict, Optional


class ReviewParser:
    """解析大众点评评价卡片,提取结构化字段"""

    # 评分文字(大众点评评分档位,与 csv_exporter 的 sentiment 映射对齐)
    SCORE_TEXTS = {
        "很差", "较差", "一般", "好评", "很好", "满意", "超赞",
        "很糟糕", "糟糕", "还行", "不错", "非常满意",
        "超预期", "很棒", "还可以",  # 新增(positive/neutral 档位)
    }

    # 日期正则:3月27日 / 2025年8月26日 / 2024-03-27 / 3天前 / 昨天 / 今天
    DATE_PAT = re.compile(
        r"^\d{1,2}月\d{1,2}日$"
        r"|^\d{4}年\d{1,2}月\d{1,2}日$"
        r"|^\d{4}[-/.]\d{1,2}([-/.]\d{1,2})?$"
        r"|^\d+天前$"
        r"|^(前天|昨天|今天|刚刚)$"
        r"|^\d+小时前$"
    )

    # 商家回复前缀(兼容多种格式:"商家回复:" / "XXX(商家):" / "XXX（商家）：" / "商家:")
    # 括号支持全角（）和半角(),冒号支持全角：和半角:
    MERCHANT_PAT = re.compile(r"^(?:商家回复|.+?[（(]商家[）)]|商家)\s*[:：]")

    # 人均价格(可能出现在评价内容首行)
    PRICE_PAT = re.compile(r"[￥¥]\s*(\d+(?:\.\d+)?)\s*/?\s*人?")

    # 用户签名特征:"发布过X条..."
    USER_SIG_PAT = re.compile(r"^发布过\d+条")

    # UI 噪声关键词(这些是控件文本,非评价内容)
    UI_NOISE = {
        "全部", "最新", "差评", "中评", "好评", "带图/视频", "语音评价",
        "当地人评价", "筛选", "评价", "搜索", "规则", "图片", "播放",
        "有帮助", "评论", "说点什么吧～", "头像", "有帮助按钮", "评论按钮",
        "收起", "展开", "全文",  # 折叠/展开按钮文本
        "打卡后评价", "通过大众点评消费",  # 评价标签
        "外卖评价",  # 外卖渠道标签(易被误认作用户名,实际用户多为匿名用户)
        "已收藏", "打卡", "写评价",  # 底部操作栏
        "查看全部", "顶部查看全部",
        "搜索栏", "返回", "收藏", "分享", "更多",
        "搜索评价内容",  # 列表页顶部搜索框占位文本(易被误认作用户名)
        "关注的人",  # 卡片头部标签(易被误认作用户名)
        "常用",  # 卡片头部标签(易被误认作用户名)
        "gridView_item_wrapper",
    }

    # 用户名列对齐容差(px): 用户名与日期同处左侧一列(x≈114), 位置/身份标签
    # 如"上海人"在右侧(x≈297), 不能作为用户名候选
    USER_COL_TOL = 60
    # 卡片头部垂直带(px): 用户名/签名/标签位于日期上方或下方一小段距离内,
    # 超出该范围视为上一张卡片的正文/回复, 不再向上回溯
    HEADER_GAP = 60

    # UI 噪声正则(匹配"正文N"、"共N条回复"、"图片N"、"X条评论"、菜单(N) 等)
    UI_NOISE_PAT = re.compile(
        r"^正文\d+$|^图片\d+$|^评论\d+$|^共\d+条回复$"
        r"|^\d+条评论$|^\d+小时前有新增评价$"
        r"|^(菜单|优惠|推荐菜|评价)\s*\(\d+\)$"
        r"|^吃过[\u4e00-\u9fa5]{0,8}\d+次[\u4e00-\u9fa5]{0,8}$"  # 消费次数标签(如"吃过本店3次"/"吃过53次本帮江浙菜",易被误认作用户名)
        r"|^\d+.*?语音$|^语音.*?\d+$"  # 数字+语音混合标签(如'59"语音'/'59语音',图片/语音节点content-desc,易被误认作用户名)
        # 分项评分行(如"口味1.5 环境1.5 服务2.5"/"口味:2.5"), 长度近20会被误当用户名,
        # 且其后紧跟总评分会被边界逻辑误判为下一张卡片, 导致正片内容丢失
        r"|^(?:(?:口味|环境|服务)\s*[:：]?\s*\d+(?:\.\d+)?\s*)+$"
        # 地域/身份标签(如"上海人"/"北京人"/"浙江人"/"上海本地人"), 位于用户名右侧,
        # 用户名节点不在屏内时易被回扫误取, 必须排除
        r"|^(?:北京|天津|上海|重庆|河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|河南|湖北|湖南|广东|海南|四川|贵州|云南|陕西|甘肃|青海|台湾|内蒙古|广西|西藏|宁夏|新疆|香港|澳门)(?:本地)?人$"
    )

    def parse(self, text_items: List[Dict]) -> List[Dict]:
        """
        解析文本节点列表,返回结构化评价记录
        以「日期」为锚点切分卡片,兼容两种节点顺序:
          真机:日期 → 用户名 → [人均] → 评分 → 内容
          MuMu:用户名 → [签名] → 日期 → [人均] → 评分 → 内容
        """
        # 第1步:过滤 UI 噪声
        # 注意:单字中文不过滤(可能是用户名如"聪"/"芳"),由 _is_username_candidate 精筛
        valid = []
        for it in text_items:
            text = it["text"].strip()
            if not text or text in self.UI_NOISE:
                continue
            if self.UI_NOISE_PAT.match(text):
                continue
            if not text:
                continue
            if text.isdigit():
                continue
            valid.append({**it, "text": text})

        # 第2步:找所有日期节点索引(卡片锚点)
        date_idxs = [i for i, it in enumerate(valid) if self.DATE_PAT.match(it["text"])]

        # 第2b步:检测第一个日期锚点之前的孤立商家回复 + 孤立评论内容
        #   场景:上一条评论很长,全文展开后上划,日期/用户名移出屏幕,
        #   屏幕上只剩内容残余+图片+商家回复,然后是下一条评论。
        #   - 商家回复:记录到 leading_replies 供调用方处理(已有)
        #   - 评论内容:记录到 leading_content 供调用方补回该评论
        #     (跨屏长评论:内容+图片+回复接近一屏,整条评论在上一屏只有用户名露底、
        #      下一屏只有内容露顶,两屏都无法形成完整卡片,需用详情页身份信息拼回)
        self.leading_replies = []
        self.leading_reply_items = []  # 与 leading_replies 一一对应,含屏幕坐标(bounds)
        self.leading_content = []
        self.leading_content_items = []  # 与 leading_content 一一对应,含屏幕坐标(bounds)
        if date_idxs:
            first_d = date_idxs[0]
            for i in range(first_d):
                if self.MERCHANT_PAT.match(valid[i]["text"]):
                    self.leading_replies.append(valid[i]["text"])
                    self.leading_reply_items.append(valid[i])
                elif (len(valid[i]["text"]) >= 8
                        and not self._is_username_candidate(valid[i]["text"])
                        and not self.USER_SIG_PAT.match(valid[i]["text"])
                        and not self.UI_NOISE_PAT.match(valid[i]["text"])
                        and not self.SEARCH_LINK_PAT.match(valid[i]["text"])):
                    # 孤立评论内容(较长文本,非用户名/签名/搜索链接/商家回复)
                    self.leading_content.append(valid[i]["text"])
                    self.leading_content_items.append(valid[i])

        # 第3步:按日期锚点切分并解析每张卡片
        # 注意:MuMu 顺序下「用户名→[位置标签/签名]→日期」,下一张的头部节点会落在
        # 当前卡片范围内,需把整组头部节点(用户名 + 标签/签名)留给下一张卡片,
        # 避免吞进当前 content
        cards = []
        for k, d_idx in enumerate(date_idxs):
            end_idx = date_idxs[k + 1] if k + 1 < len(date_idxs) else len(valid)
            if k + 1 < len(date_idxs):
                next_d = date_idxs[k + 1]
                next_item = valid[next_d]
                cut = next_d
                # 从日期向上回看卡片头部(最多3个节点): 跳过签名/标签, 找到与日期同列的用户名
                for back in range(1, min(4, next_d - d_idx)):
                    idx = next_d - back
                    item = valid[idx]
                    if not self._near_date_header(item, next_item):
                        break
                    if self._is_username_candidate(item["text"]):
                        if self._aligned_with_date(item, next_item):
                            cut = idx
                        # 右侧位置/身份标签(如"上海人")不对齐, 继续向上找真实用户名
                        continue
                    if (item["text"] in self.UI_NOISE
                            or self.USER_SIG_PAT.match(item["text"])
                            or self.UI_NOISE_PAT.match(item["text"])):
                        continue
                    break
                if cut > d_idx:
                    end_idx = cut
            card = self._parse_one_card(valid, d_idx, end_idx, k > 0)
            if card:
                cards.append(card)

        # 兜底:无日期锚点时用宽松规则
        if not cards and valid:
            cards = self._parse_loose(valid)

        return cards

    # 搜索建议/链接特征:"搜索"开头 或 含引号搜索词
    SEARCH_LINK_PAT = re.compile(r'^搜索[“"]|^查看更多|^相关推荐|^猜你想找')

    def _is_username_candidate(self, text: str) -> bool:
        """判断文本是否像用户名(非噪声/非评分/非人均/非日期/非商家回复)"""
        if not text or len(text) > 20:
            return False
        if text in self.UI_NOISE or text in self.SCORE_TEXTS:
            return False
        if self.DATE_PAT.match(text) or self.MERCHANT_PAT.match(text):
            return False
        if self.USER_SIG_PAT.match(text) or self.UI_NOISE_PAT.match(text):
            return False
        if self.PRICE_PAT.match(text):
            return False
        # 过滤搜索建议/链接(如 搜索"炸猪排"看真实经验总结)
        if self.SEARCH_LINK_PAT.match(text):
            return False
        return True

    def _near_date_header(self, item: Dict, date_item: Dict) -> bool:
        """节点是否位于日期锚点附近的卡片头部带内(上方或下方 HEADER_GAP 内)"""
        b = item.get("bounds") or []
        db = date_item.get("bounds") or []
        if len(b) != 4 or len(db) != 4:
            return True  # 无坐标信息时不做限制, 保持向后兼容
        return b[3] >= db[1] - self.HEADER_GAP and b[1] <= db[3] + self.HEADER_GAP

    def _aligned_with_date(self, item: Dict, date_item: Dict) -> bool:
        """节点左边界是否与日期同一列(用户名所在列), 用于排除右侧位置/身份标签"""
        b = item.get("bounds") or []
        db = date_item.get("bounds") or []
        if len(b) != 4 or len(db) != 4:
            return True  # 无坐标信息时不做限制
        return abs(b[0] - db[0]) <= self.USER_COL_TOL

    def _parse_one_card(self, items: List[Dict], d_idx: int, end_idx: int,
                        has_prev_card: bool) -> Optional[Dict]:
        """
        解析单个评价卡片(以日期节点为锚点)
        :param d_idx: 日期节点在 items 中的索引
        :param end_idx: 本卡片结束索引(下一个日期锚点,exclusive)
        :param has_prev_card: 是否有上一张卡片(影响用户名候选:日期前一节点可能属上张卡片)
        """
        card = {
            "user": "", "date": items[d_idx]["text"], "score": "",
            "content": "", "avg_price": "", "merchant_reply": "",
            "merchant_reply_bounds": "",
            "content_bounds": "",  # 内容节点bounds(用于判断评论是否在屏幕底部)
            "date_bounds": items[d_idx].get("bounds", ""),  # 日期节点bounds(用于score补救定位)
        }

        # 1. 找用户名:
        #   真机顺序:日期 → 用户名(取 d_idx+1)
        #   MuMu 顺序:用户名 → [头像/位置标签/签名] → 日期
        #   日期后可能紧跟评价标签(如"外卖评价"/"打卡后评价")而非用户名,需跳过
        #   注意:用户名与日期同列(x≈114),右侧位置标签(如"上海人")必须排除
        user_idx = -1
        date_item = items[d_idx]
        # 真机:日期后扫描最多3个节点,只跳过评价标签/签名噪声,找第一个用户名候选
        for look in range(1, min(4, end_idx - d_idx)):
            cand_item = items[d_idx + look]
            cand_text = cand_item["text"]
            if self._is_username_candidate(cand_text):
                if self._aligned_with_date(cand_item, date_item):
                    user_idx = d_idx + look
                    card["user"] = cand_text
                    break
                # 右侧位置/身份标签, 继续向后找真实用户名
                continue
            # 只跳过评价标签("外卖评价"等)和签名;评分/人均/内容都是用户名之后的东西,停止
            if cand_text in self.UI_NOISE or self.USER_SIG_PAT.match(cand_text):
                continue
            break
        if user_idx < 0:
            # MuMu:向前扫描(最多3个节点),跳过头像/签名/位置标签,找用户名候选
            for back in range(1, min(4, d_idx + 1)):
                prev_item = items[d_idx - back]
                prev_text = prev_item["text"]
                if not self._near_date_header(prev_item, date_item):
                    break
                if self._is_username_candidate(prev_text):
                    if self._aligned_with_date(prev_item, date_item):
                        user_idx = d_idx - back
                        card["user"] = prev_text
                        break
                    # 右侧位置/身份标签(如"上海人"),继续向上找真实用户名
                    continue
                # 遇到头像/签名等可跳过的噪声,继续向前
                if (prev_text in self.UI_NOISE
                        or self.USER_SIG_PAT.match(prev_text)
                        or self.UI_NOISE_PAT.match(prev_text)):
                    continue
                # 遇到其他非噪声文本(如上一条评论的内容/商家回复),停止
                break

        # 2. 从日期向后扫描找评分/人均/商家回复/内容
        score_found = False
        content_start = -1
        for j in range(d_idx + 1, end_idx):
            if j == user_idx:
                continue
            text = items[j]["text"]

            # 商家回复(记录坐标,供点击进入详情页取回复日期)
            if self.MERCHANT_PAT.match(text):
                card["merchant_reply"] = text
                card["merchant_reply_bounds"] = items[j]["bounds"]
                continue

            # 人均
            price_match = self.PRICE_PAT.match(text)
            if price_match:
                card["avg_price"] = price_match.group(1)
                continue

            # 评分(未找到内容前)
            if not score_found and text in self.SCORE_TEXTS:
                card["score"] = text
                score_found = True
                continue

            # 跳过签名
            if self.USER_SIG_PAT.match(text):
                continue

            # 其余归入内容
            # 边界检查:若当前节点像用户名,且后续3个节点内出现日期(可能隔签名/图片标签),
            # 则当前节点是下一张卡片的用户名,本卡片停止合并
            if self._is_username_candidate(text):
                # 关键修复:若当前卡片已记录商家回复,则后续用户名必然属于下一张卡片
                # 大众点评列表页评论结构:日期→用户名→评分→人均→内容→商家回复,
                # 商家回复是评论最后部分,其后的用户名节点不可能是当前评论内容。
                # 此判断不依赖下一张日期是否在屏内,避免日期被滚出屏时
                # 把下一张卡片用户名误并入当前 content(如"毛小贼"被并入上一条 content 末尾)
                if card["merchant_reply"]:
                    break
                # 向后看最多3个节点,只要遇到日期/签名/评分就认定是下一卡片锚点
                # 关键:用户名后紧跟签名"发布过X条..."也是卡片头部特征——
                # 长评论(内容+图片+回复接近一屏)跨屏时,用户名露在屏幕底部,
                # 日期/评分/内容在屏外看不到,仅凭"用户名+签名"组合即可判定
                # 这是新卡片边界,否则用户名会被吞进上一条评论内容(丢用户)
                # 追加评分(SCORE_TEXTS)为头部特征:正常卡结构"用户名→评分"两节点相邻,
                # 本卡评分已被消费(score_found),若某用户名候选后紧跟评分节点,几乎必是
                # 下一张卡的头部,应判为新卡边界。修复:折叠长评论无商家回复在屏内时,
                # 下一卡"用户名(讲话呢)+评分(超预期)"被误并入本卡 content 的污染。
                hit_header = False
                for k in range(1, min(4, len(items) - j)):
                    nxt = items[j + k]["text"]
                    if (self.DATE_PAT.match(nxt) or self.USER_SIG_PAT.match(nxt)
                            or nxt in self.SCORE_TEXTS):
                        hit_header = True
                        break
                    # 遇到非签名/非图片标签的其他用户名候选,放弃(可能是内容里的专有名词)
                    if (not self.UI_NOISE_PAT.match(nxt)
                            and not self.PRICE_PAT.match(nxt)
                            and nxt not in self.SCORE_TEXTS
                            and not self.MERCHANT_PAT.match(nxt)):
                        break
                if hit_header:
                    break
            # 折叠保护:长评论在列表页折叠时,最后一条可见内容以省略号(…/…)结尾,
            # 其后节点不再属于本卡正文(商家回复在 MERCHANT_PAT 分支已单独处理,不受影响)。
            # 若不在此截断,把下一卡的用户名/评分等噪声并入折叠残片,会让 hash 与详情页
            # 完整版不一致,进而击穿 DB 子串去重,产生"同评论不同 hash"的重复记录。
            if card["content"].rstrip().endswith(("…", "...")):
                continue
            if card["content"]:
                card["content"] += "\n" + text
            else:
                card["content"] = text
            card["content_bounds"] = items[j]["bounds"]  # 记录内容节点底部bounds

        # MuMu 顺序:用户名在日期前,日期前可能还有签名节点,内容在日期后
        # 上面已处理日期后部分;若用户名在日期前且评分未找到,检查日期前是否有评分(罕见)

        # 无内容且无商家回复则视为无效
        if not card["content"] and not card["merchant_reply"]:
            return None
        return card

    def _parse_loose(self, items: List[Dict]) -> List[Dict]:
        """宽松解析:按日期锚点切分卡片(无用户名签名时兜底)"""
        cards = []
        current = None
        for item in items:
            text = item["text"]
            if self.DATE_PAT.match(text):
                # 新卡片
                if current and current.get("content"):
                    cards.append(current)
                current = {"user": "", "date": text, "score": "",
                           "content": "", "avg_price": "", "merchant_reply": "",
                           "merchant_reply_bounds": ""}
            elif self.MERCHANT_PAT.match(text) and current:
                current["merchant_reply"] = text
                current["merchant_reply_bounds"] = item["bounds"]
            elif current:
                # 先尝试提取人均
                price_match = self.PRICE_PAT.match(text)
                if price_match:
                    current["avg_price"] = price_match.group(1)
                elif text in self.SCORE_TEXTS:
                    current["score"] = text
                elif text not in self.UI_NOISE and not text.isdigit():
                    if current["content"]:
                        current["content"] += "\n" + text
                    else:
                        current["content"] = text
        if current and current.get("content"):
            cards.append(current)
        return cards
