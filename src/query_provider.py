"""Multi-source Chinese trending query provider with natural phrase cleaning and history dedup."""

from __future__ import annotations

import logging
import random
import re
import time
from typing import Iterable

from .http_client import HttpResponse, http_request
from .state_store import StateStore

# Prefixes and clickbait noise common in Chinese news headlines
_NOISE_PREFIX_RE = re.compile(
    r"^(?:突发|快讯|重磅|最新|独家|官宣|热议|关注|回应|曝|网传|视频|实拍|现场|专家|学者|官方|警方|通报|媒体|央视快评|央视网评|央视新闻|央视|新华社快讯|新华社|人民日报评|人民日报|极目深度|澎湃评论)[：:|｜丨\s]+"
)
_NOISE_SUFFIX_RE = re.compile(
    r"(?:监控曝光|画面曝光|现场曝光|最新回应|官方回应|引热议|冲上热搜|网友炸锅|让人绷不住了|真相曝光|来了|要来了)[！!。.\s]*$"
)
_BRACKET_RE = re.compile(r"[【\[（(][^】\]）)]{1,14}[】\]）)]")
_QUOTE_RE = re.compile(r"[“”\"'‘’《》〈〉「」『』#]")
_SPLIT_PUNCT_RE = re.compile(r"[，,。；;：:！？!?|｜丨/、\s]+")
_ALLOWED_CHAR_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9\s\-\.]")
_STRAY_DOT_RE = re.compile(r"(?<!\d)\.|\.(?!\d)")
_DANGLING_TAIL_RE = re.compile(r"(?:[的了在和与及被把将对向从为让给使]|第\d*)$")

LOCAL_FALLBACK_QUERIES: list[str] = [
    # 科技与数码
    "固态硬盘寿命怎么看",
    "机械键盘轴体区别",
    "路由器摆放在哪信号好",
    "手机电池保养技巧",
    "显示器色域怎么选",
    "电脑内存双通道提升",
    "无线耳机降噪原理",
    "充电头氮化镓优势",
    "笔记本散热支架有用吗",
    "蓝牙5.4有什么改进",
    "WiFi7路由器值得买吗",
    "OLED屏幕防烧屏设置",
    "显卡功耗墙怎么理解",
    "固态硬盘4K对齐方法",
    "Windows系统清理缓存",
    "Python虚拟环境管理",
    "Git回退提交命令",
    "SQLite索引优化技巧",
    "正则表达式常用语法",
    "Markdown表格写法",
    # 生活与美食
    "番茄炒蛋怎么炒更嫩",
    "红烧肉不腻的做法",
    "电饭煲焖饭米水比例",
    "空气炸锅烤鸡翅时间",
    "隔夜茶为什么不建议喝",
    "羽绒服机洗注意事项",
    "不锈钢锅怎么防粘",
    "冰箱除味实用小妙招",
    "室内绿植多久浇一次水",
    "皮鞋发霉怎么清理",
    "咖啡豆烘焙程度区别",
    "乌龙茶和绿茶的区别",
    "冬天室内湿度多少合适",
    "床垫定期翻转有必要吗",
    "微波炉不能加热的食物",
    "牛奶早上喝还是晚上喝",
    "红薯蒸多久才能熟透",
    "酸辣土豆丝脆爽秘诀",
    "紫菜蛋花汤家常做法",
    "葱油拌面酱汁比例",
    # 健康与运动
    "久坐办公颈椎放松动作",
    "跑步前后拉伸顺序",
    "深蹲标准姿势要点",
    "成年人每天喝水量标准",
    "午睡多久精神状态最好",
    "护眼模式真的有用吗",
    "有氧运动和无氧区别",
    "跳绳减肥每天跳多少",
    "改善睡眠质量的方法",
    "维生素D怎么补充合理",
    "走路步数多少最健康",
    "仰卧起坐和卷腹区别",
    "运动后肌肉酸痛怎么缓解",
    "早上空腹喝温水的好处",
    "正确刷牙巴氏刷牙法",
    "秋冬季节皮肤保湿方法",
    "电脑屏幕最佳观看距离",
    "肩周炎日常锻炼动作",
    "低GI食物有哪些常见",
    "减脂期晚餐怎么搭配",
    # 旅游与地理
    "苏州园林推荐路线",
    "西安兵马俑预约攻略",
    "成都宽窄巷子美食推荐",
    "青岛海边最佳旅游季节",
    "杭州西湖骑行路线图",
    "桂林漓江竹筏游览时间",
    "厦门鼓浪屿船票怎么买",
    "大理洱海环湖自驾攻略",
    "重庆洪崖洞亮灯时间",
    "南京夫子庙秦淮河夜景",
    "长沙橘子洲预约方式",
    "黄山看日出住哪里方便",
    "敦煌莫高窟参观注意事项",
    "哈尔滨冰雪大世界开放时间",
    "呼伦贝尔大草原几月去最好",
    "长白山天池最佳观赏月份",
    "新疆喀纳斯秋季风景",
    "张家界森林公园几天合适",
    "北京故宫博物院游览顺序",
    "上海外滩夜景拍照机位",
    # 历史与文化
    "二十四节气顺序口诀",
    "唐诗三百首经典名句",
    "四大名著成书年代",
    "清明上河图描绘哪朝",
    "丝绸之路起点和终点",
    "京剧四大行当是什么",
    "中国传统建筑榫卯结构",
    "景德镇瓷器青花瓷特点",
    "汉字演变甲骨文到楷书",
    "古代科举考试流程简介",
    "宋词豪放派婉约派代表",
    "茶马古道历史路线",
    "故宫太和殿屋脊神兽",
    "敦煌壁画飞天艺术特色",
    "中国十大名茶产地分布",
    "传统节日端午节习俗",
    "中秋节赏月文化起源",
    "围棋基础规则入门教程",
    "中国象棋开局常用阵法",
    "书法楷书入门字帖推荐",
    # 科普与自然
    "彩虹形成光学原理",
    "极光为什么出现在两极",
    "潮汐现象和月球关系",
    "台风眼为什么风平浪静",
    "日食和月食区别图解",
    "地球自转和公转周期",
    "闪电和雷声为什么不同步",
    "企鹅为什么不怕南极冷",
    "候鸟迁徙怎么辨别方向",
    "植物光合作用需要什么",
    "火山喷发主要类型介绍",
    "珊瑚礁生态系统的作用",
    "深海热泉生物如何生存",
    "太阳系八大行星顺序",
    "空间站宇航员怎么睡觉",
    "高铁为什么跑得这么稳",
    "飞机机翼升力产生原理",
    "锂电池低温续航下降原因",
    "太阳能光伏发电效率",
    "风力发电机叶片怎么转",
]


def clean_query_phrase(raw: str, min_len: int = 4, max_len: int = 12) -> str | None:
    """Transform a raw news headline into a natural 4-12 char Chinese search phrase without mid-word truncation."""
    if not raw:
        return None

    text = raw.strip()
    text = _BRACKET_RE.sub(" ", text)
    text = _QUOTE_RE.sub("", text)
    text = _NOISE_PREFIX_RE.sub("", text)
    text = _NOISE_SUFFIX_RE.sub("", text)
    # Keep decimal points inside numbers (e.g. 7.2级强震), strip stray dots and other punctuation
    text = _ALLOWED_CHAR_RE.sub(" ", text)
    text = _STRAY_DOT_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()

    if not text:
        return None

    # Split into natural clauses on punctuation/bars/whitespace and strip any residual prefix
    clauses = []
    for part in _SPLIT_PUNCT_RE.split(text):
        c = _NOISE_PREFIX_RE.sub("", part.strip()).strip(" -.")
        if c:
            clauses.append(c)
    if not clauses:
        return None

    # 1. Prefer a complete clause that already fits naturally in [min_len, max_len]
    fitting = [
        c
        for c in clauses
        if min_len <= len(c.replace(" ", "")) <= max_len
        and not c.replace(".", "").isdigit()
        and not _DANGLING_TAIL_RE.search(c)
    ]
    if fitting:
        candidate = fitting[0]
    else:
        # 2. Combine short complete clauses only if the combination fits naturally without hard-slicing
        combined = ""
        for clause in clauses:
            if len(clause.replace(" ", "")) > max_len:
                continue
            if not combined:
                combined = clause
            elif len(combined) + len(clause) + 1 <= max_len:
                combined = f"{combined} {clause}"
            else:
                break
        candidate = combined.strip()

    candidate = candidate.strip(" -.")
    compact = candidate.replace(" ", "")
    if len(compact) < min_len or len(compact) > max_len:
        return None
    if compact.replace(".", "").isdigit():
        return None
    if _DANGLING_TAIL_RE.search(candidate):
        return None
    return candidate


class QueryProvider:
    """Provides deduplicated natural Chinese search queries from hot boards + local fallback."""

    def __init__(
        self,
        state_store: StateStore,
        logger: logging.Logger,
        bypass_proxy: bool = True,
        cache_ttl_seconds: int = 7200,
    ) -> None:
        self.state_store = state_store
        self.logger = logger
        self.bypass_proxy = bypass_proxy
        self.cache_ttl_seconds = cache_ttl_seconds
        self._hot_cache: list[str] = []
        self._cache_ts: float = 0.0
        self._session_used: set[str] = set()
        self._recent_cache: set[str] | None = None
        self._recent_cache_ts: float = 0.0

    def _get_recent_excluded(self) -> set[str]:
        now = time.monotonic()
        if self._recent_cache is None or (now - self._recent_cache_ts) > 600.0:
            self._recent_cache = self.state_store.get_recent_queries(days=30)
            self._recent_cache_ts = now
        return self._recent_cache | self._session_used

    def mark_used(self, query: str) -> None:
        cleaned = query.strip()
        if cleaned:
            self._session_used.add(cleaned)
            if self._recent_cache is not None:
                self._recent_cache.add(cleaned)

    def _http_get(self, url: str, timeout: int = 8) -> HttpResponse:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
            ),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        return http_request(
            "GET",
            url,
            headers=headers,
            timeout=timeout,
            bypass_proxy=self.bypass_proxy,
        )

    def _fetch_toutiao(self) -> list[str]:
        resp = self._http_get("https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc")
        if resp.status_code != 200:
            return []
        data = resp.json()
        return [str(item.get("Title", "")) for item in data.get("data", []) if isinstance(item, dict)]

    def _fetch_baidu(self) -> list[str]:
        resp = self._http_get("https://top.baidu.com/api/board?tab=realtime")
        if resp.status_code != 200:
            return []
        data = resp.json()
        cards = data.get("data", {}).get("cards", [])
        words: list[str] = []
        for card in cards:
            for item in card.get("content", []):
                if isinstance(item, dict) and item.get("word"):
                    words.append(str(item["word"]))
        return words

    def _fetch_tencent(self) -> list[str]:
        resp = self._http_get("https://r.inews.qq.com/gw/event/hot_ranking_list?page_size=50")
        if resp.status_code != 200:
            return []
        data = resp.json()
        idlist = data.get("idlist", [])
        if not idlist:
            return []
        newslist = idlist[0].get("newslist", [])
        return [str(item.get("title", "")) for item in newslist if isinstance(item, dict)]

    def refresh_hot_queries(self, force: bool = False) -> list[str]:
        """Fetch and clean trending Chinese phrases from multiple domestic sources."""
        now = time.time()
        if not force and self._hot_cache and (now - self._cache_ts) < self.cache_ttl_seconds:
            return list(self._hot_cache)

        sources = [
            ("今日头条热榜", self._fetch_toutiao),
            ("百度热搜", self._fetch_baidu),
            ("腾讯新闻热点", self._fetch_tencent),
        ]
        cleaned_unique: list[str] = []
        seen: set[str] = set()

        for name, fetcher in sources:
            try:
                raw_items = fetcher()
                added = 0
                for raw in raw_items:
                    phrase = clean_query_phrase(raw)
                    if phrase and phrase not in seen:
                        seen.add(phrase)
                        cleaned_unique.append(phrase)
                        added += 1
                self.logger.info("热词源 [%s] 提取有效短语 %d 条", name, added)
            except Exception as exc:
                self.logger.warning("热词源 [%s] 获取失败: %s", name, exc)

        if cleaned_unique:
            random.shuffle(cleaned_unique)
            self._hot_cache = cleaned_unique
            self._cache_ts = now
        return list(self._hot_cache)

    def next_query(self, custom_keywords: Iterable[str] = ()) -> str:
        """Pick one natural Chinese search query avoiding 30-day history and session duplicates."""
        excluded = self._get_recent_excluded()

        # 1. Custom user keywords first (cleaned softly, allowing exact user intent)
        custom_pool = [kw.strip() for kw in custom_keywords if kw and kw.strip() and kw.strip() not in excluded]
        if custom_pool:
            chosen = random.choice(custom_pool)
            self._session_used.add(chosen)
            return chosen

        # 2. Cleaned trending hot phrases
        hot_pool = [q for q in self.refresh_hot_queries() if q not in excluded]
        if hot_pool:
            chosen = random.choice(hot_pool)
            self._session_used.add(chosen)
            return chosen

        # 3. Local curated everyday Chinese dictionary
        local_pool = [q for q in LOCAL_FALLBACK_QUERIES if q not in excluded]
        if local_pool:
            chosen = random.choice(local_pool)
            self._session_used.add(chosen)
            return chosen

        # 4. Last resort: reuse local pool with natural Chinese suffix variations
        suffixes = [" 怎么选", " 注意事项", " 教程", " 推荐", " 原理", " 攻略"]
        base = random.choice(LOCAL_FALLBACK_QUERIES)
        chosen = f"{base[:8]}{random.choice(suffixes)}".strip()
        self._session_used.add(chosen)
        return chosen
