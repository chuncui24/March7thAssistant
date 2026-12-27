# -*- coding: utf-8 -*-
"""任务内动态攻略读取：打开游戏内攻略面板第一条，识别阵容，构造 Lineup。

供 currency_wars.py 在"进入对局后、开始打之前"调用，实现每局自动选第一条攻略。
只用传入的 Automation 对象（已提权、已初始化），不新建进程、不冲突。
"""
from dataclasses import dataclass
import json
import os
import re
import time
from pathlib import Path

import sys

def _asset_root() -> Path:
    """冻结后 __file__ 在 libraries/ 下，而 assets 随 exe 放在同级（见 module/localization）。"""
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    return base if (base / "assets").is_dir() else Path(__file__).resolve().parent

ROOT = _asset_root()
CH_DIR = ROOT / "assets" / "images" / "share" / "character"
NAMES = json.loads((ROOT / "assets" / "config" / "character_names.json").read_text(encoding="utf-8"))
_IS_ANDROID = sys.platform == "android" or hasattr(sys, "getandroidapilevel")
from utils.paths import error_screenshots_dir
OUT_DIR = Path(error_screenshots_dir())  # 读攻略失败的诊断截图与本次读到的攻略，落在项目标准日志目录
if not _IS_ANDROID:
    OUT_DIR.mkdir(parents=True, exist_ok=True)


def _save_debug_image(image, filename):
    if _IS_ANDROID:
        return
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    image.save(OUT_DIR / filename)

# 面板导航坐标（截图1920x1080）
GUIDE_ICON = (1585, 35, 1635, 95)       # 对局右上角四个图标最左的书本（实测 x1590-1635,y35-95）
RECOMMEND_TAB = None                    # 推荐攻略 tab 位置由 OCR 实时定位（对局面板默认已选中）
FIRST_TITLE = (70, 245, 440, 280)       # 列表第一条标题区
FILTER_BUTTON = (38, 940, 88, 990)      # 热门攻略左下角筛选漏斗按钮
DRAWER_MIN_X = 1250                     # 右侧筛选抽屉起始 X
DRAWER_SCROLL_POINT = (1600, 620)       # 右侧筛选抽屉滚动锚点
BACK_DETAIL = (45, 35, 80, 75)          # 详情页左上返回
BACK_LIST = (1825, 38, 1875, 85)        # 列表右上返回
EQUIP_TRACK_CLOSE = (1326, 249, 1372, 295)  # 「装备追踪」弹窗右上角 X 关闭按钮（实测 1332..1366, 255..289）


@dataclass(frozen=True)
class GuideFilter:
    """热门攻略筛选条件（按羁绊或角色）。"""
    kind: str  # "bond" 或 "character"
    name: str
    target_count: int | None = None

    @property
    def tab_label(self) -> str:
        return {
            "bond": "羁绊",
            "character": "角色",
            "code": "攻略码",
            "mine": "我的阵容",
        }.get(self.kind, self.kind)

    def as_dict(self) -> dict:
        data = {"kind": self.kind, "name": self.name}
        if self.target_count is not None:
            data["target_count"] = self.target_count
        return data

    def summary(self) -> str:
        if self.kind == "code":
            preview = self.name if len(self.name) <= 24 else f"{self.name[:24]}..."
            return f"攻略码:{preview}"
        if self.kind == "mine":
            return f"我的阵容:{self.name}"
        prefix = f"{self.target_count}" if self.target_count is not None else ""
        return f"{self.tab_label}:{prefix}{self.name}"


def parse_guide_filter(kind=None, target=None) -> GuideFilter | None:
    """规范化攻略筛选参数；无效或空输入返回 None。"""
    if not kind or not target:
        return None
    raw_kind = str(kind).strip().lower()
    if raw_kind in ("bond", "羁绊"):
        norm_kind = "bond"
    elif raw_kind in ("character", "char", "角色"):
        norm_kind = "character"
    elif raw_kind in ("code", "攻略码"):
        norm_kind = "code"
    elif raw_kind in ("mine", "lineup", "我的阵容"):
        norm_kind = "mine"
    else:
        return None
    raw_target = str(target).strip()
    if not raw_target or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_target):
        return None
    target_count = None
    name = raw_target
    if norm_kind == "bond":
        m = re.match(r"^(\d+)\s*(.+)$", raw_target)
        if m and m.group(2).strip():
            target_count = int(m.group(1))
            name = m.group(2).strip()
    max_len = 300 if norm_kind == "code" else 40
    if not name or len(name) > max_len:
        return None
    if norm_kind == "mine" and name.isdigit():
        target_count = int(name)
    return GuideFilter(kind=norm_kind, name=name, target_count=target_count)


def _box_rect(box):
    """把 OCR 四点多边形或 4 元组转为 (x1, y1, x2, y2)。"""
    if len(box) == 4 and isinstance(box[0], (int, float)):
        return (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
    xs = [float(pt[0]) for pt in box]
    ys = [float(pt[1]) for pt in box]
    return (min(xs), min(ys), max(xs), max(ys))


def _padded_rect(box, pad=5):
    x1, y1, x2, y2 = _box_rect(box)
    return (max(x1 - pad, 0), max(y1 - pad, 0), x2 + pad, y2 + pad)


def _find_lower_hot_tab(texts):
    """定位第二层子 tab「热门攻略」（避开顶栏大 tab 的同名「热门攻略」）。"""
    hot_boxes = [_box_rect(b) for t, b in texts if "热门攻略" in t]
    if not hot_boxes:
        return None
    rec_boxes = [_box_rect(b) for t, b in texts if "推荐攻略" in t]
    if rec_boxes:
        rec_y = rec_boxes[0][1]
        same_row = [r for r in hot_boxes if abs(r[1] - rec_y) <= 35]
        if same_row:
            return min(same_row, key=lambda r: abs(r[1] - rec_y))
    lower = [r for r in hot_boxes if r[1] > 165 or r[0] < 550]
    if lower:
        return max(lower, key=lambda r: r[1])
    return max(hot_boxes, key=lambda r: r[1]) if len(hot_boxes) >= 2 else None


def _fallback_lower_hot_tab(texts):
    """当 OCR 漏掉未选中的下层「热门攻略」时，用同行「推荐攻略」与「收藏」做几何兜底。"""
    rec_boxes = [_box_rect(b) for t, b in texts if "推荐攻略" in t]
    if not rec_boxes:
        return None
    rec = rec_boxes[0]
    fav_boxes = [
        _box_rect(b) for t, b in texts
        if "收藏" in t and abs(_box_rect(b)[1] - rec[1]) <= 35 and _box_rect(b)[0] > rec[2]
    ]
    if fav_boxes:
        fav = min(fav_boxes, key=lambda r: r[0])
        mid_x = (rec[2] + fav[0]) / 2.0
        half_w = max((rec[2] - rec[0]) * 0.45, 45.0)
        return (mid_x - half_w, min(rec[1], fav[1]), mid_x + half_w, max(rec[3], fav[3]))
    return (rec[2] + 120.0, rec[1], rec[2] + 260.0, rec[3])


def _find_filter_button(texts):
    """定位热门攻略左下角筛选漏斗按钮（优先锚定「近期热门」左侧）。"""
    for t, b in texts:
        if "近期热门" in t:
            x1, y1, _, y2 = _box_rect(b)
            left = max(x1 - 85, 10)
            right = max(x1 - 18, left + 25)
            return (left, max(y1 - 8, 0), right, y2 + 8)
    return FILTER_BUTTON


def _find_drawer_item(texts, label, *, min_x=DRAWER_MIN_X, min_y=120):
    """在右侧筛选抽屉中定位按钮，精确匹配优先于包含匹配。"""
    exact = None
    partial = None
    for t, b in texts:
        rect = _box_rect(b)
        if rect[0] < min_x or rect[1] < min_y:
            continue
        cleaned = t.strip()
        if cleaned == label:
            exact = rect
            break
        if label in cleaned and partial is None:
            partial = rect
    return exact or partial


def _scroll_drawer(auto):
    """向下滚动右侧筛选抽屉，显示更多流派羁绊或角色。"""
    ox, oy = auto.screenshot_pos[0], auto.screenshot_pos[1]
    scale = getattr(auto, "screenshot_scale_factor", 1) or 1
    x = int(ox + DRAWER_SCROLL_POINT[0] * scale)
    y = int(oy + DRAWER_SCROLL_POINT[1] * scale)
    if hasattr(auto, "mouse_move"):
        auto.mouse_move(x, y)
    if hasattr(auto, "mouse_scroll"):
        auto.mouse_scroll(6, -1)
    time.sleep(0.45)


def _score_guide_title(title, guide_filter):
    if guide_filter is None:
        return 0
    m = re.search(r"【([^】]+)】", title)
    bracket = m.group(1) if m else ""
    if guide_filter.target_count is not None:
        if re.search(rf"{guide_filter.target_count}\s*{re.escape(guide_filter.name)}", bracket):
            return 3
    if guide_filter.name in bracket:
        return 2
    if guide_filter.name in title:
        return 1
    return 0


def _pick_guide_title(texts, guide_filter=None):
    """从当前列表中选出最匹配的【...】攻略标题，返回 (title, rect) 或 (None, None)。"""
    candidates = []
    for index, (t, b) in enumerate(texts):
        if not (t.startswith("【") and "】" in t):
            continue
        rect = _box_rect(b)
        if guide_filter is not None and rect[0] >= DRAWER_MIN_X:
            continue
        candidates.append((-_score_guide_title(t, guide_filter), index, t, rect))
    if not candidates:
        return None, None
    if guide_filter is None:
        _, _, title, rect = candidates[0]
        return title, rect
    candidates.sort(key=lambda item: (item[0], item[1]))
    _, _, title, rect = candidates[0]
    return title, rect

# 头像框（详情页截图坐标）
FRONT_BOXES = [(815 + i * 135, 325, 815 + i * 135 + 130, 495) for i in range(4)]
BACK_BOXES = [(500 + i * 118, 570, 500 + i * 118 + 112, 740) for i in range(5)]

# SIFT 阈值
MIN_MATCHES = 10   # 实测 front_0 瓦尔特=13分/top2=7分，旧阈值15+2倍会漏掉主C
RATIO = 1.5


def _click(auto, box, retries=3):
    # 截图可能被缩放到 1920 宽（4K 下 screenshot_scale_factor < 1），
    # 点击前须乘回缩放系数，否则点在约一半位置。
    ox, oy = auto.screenshot_pos[0], auto.screenshot_pos[1]
    scale = getattr(auto, "screenshot_scale_factor", 1) or 1
    sb = ((ox + box[0] * scale, oy + box[1] * scale),
          (ox + box[2] * scale, oy + box[3] * scale))
    for _ in range(retries):
        if auto.click_element_with_pos(sb):
            return True
        time.sleep(0.6)
    return False


def _texts(auto):
    import numpy as np
    from module.ocr import ocr
    return [(t, b) for b, (t, c) in (ocr.recognize_multi_lines(np.array(auto.screenshot)) or [])]


def _dismiss_overlays(auto, logger):
    """关掉挡在备战页上的一次性弹窗（本局奇遇/节点说明等），否则书本图标点不到。"""
    for _ in range(4):
        auto.take_screenshot()
        words = [t for t, _ in _texts(auto)]
        if not any("点击空白处继续" in t or "本局奇遇" in t or "节点说明" in t for t in words):
            return True
        # 点画面中央空白处关弹窗（避开按钮/卡片），_click 已处理 4K 缩放
        _click(auto, (700, 560, 760, 620), retries=1)
        import time as _t
        _t.sleep(0.7)
    return False


def _apply_hot_filter(auto, logger, texts, guide_filter: GuideFilter):
    """切到下层「热门攻略」→ 点漏斗 → 在右侧抽屉按羁绊/角色筛选，返回筛选后的列表 texts。"""
    hot_rect = _find_lower_hot_tab(texts)
    if hot_rect is None:
        # 面板刚展开时未选中的「热门攻略」首帧容易被 OCR 漏字，轮询重读几帧
        for _ in range(5):
            time.sleep(0.4)
            auto.take_screenshot()
            texts = _texts(auto)
            hot_rect = _find_lower_hot_tab(texts)
            if hot_rect is not None:
                break
    if hot_rect is None:
        hot_rect = _fallback_lower_hot_tab(texts)
        if hot_rect is not None:
            logger.info("动态攻略：OCR 未直接识别下层「热门攻略」，改用「推荐攻略/收藏」几何位置兜底")
    if hot_rect is None:
        logger.warning("动态攻略：未识别到下层「热门攻略」子 tab，无法按条件筛选")
        return None
    _click(auto, _padded_rect(hot_rect))
    for _ in range(6):
        time.sleep(0.4)
        auto.take_screenshot()
        texts = _texts(auto)
        if any("近期热门" in t for t, _ in texts):
            break
    funnel = _find_filter_button(texts)
    if not _click(auto, funnel):
        logger.warning("动态攻略：未能点击热门攻略筛选漏斗按钮")
        return None
    drawer_open = False
    for _ in range(5):
        time.sleep(0.4)
        auto.take_screenshot()
        texts = _texts(auto)
        if any("当前已筛选" in t or "阵营羁绊" in t for t, _ in texts) or (
            _find_drawer_item(texts, "羁绊") is not None and _find_drawer_item(texts, "角色") is not None
        ):
            drawer_open = True
            break
    if not drawer_open:
        logger.warning("动态攻略：筛选抽屉未打开，跳过按条件筛选")
        return None
    tab_rect = _find_drawer_item(texts, guide_filter.tab_label)
    if tab_rect is not None:
        _click(auto, _padded_rect(tab_rect))
        time.sleep(0.45)
        auto.take_screenshot()
        texts = _texts(auto)
    target_rect = None
    for attempt in range(5):
        target_rect = _find_drawer_item(texts, guide_filter.name, min_y=220)
        if target_rect is not None:
            break
        if attempt < 4:
            _scroll_drawer(auto)
            auto.take_screenshot()
            texts = _texts(auto)
    if target_rect is None:
        logger.warning(f"动态攻略：筛选抽屉中未找到目标「{guide_filter.summary()}」")
        return None
    _click(auto, _padded_rect(target_rect))
    for _ in range(6):
        time.sleep(0.45)
        auto.take_screenshot()
        texts = _texts(auto)
        if any(t.startswith("【") and "】" in t and _box_rect(b)[0] < DRAWER_MIN_X for t, b in texts):
            break
    logger.info(f"动态攻略：已按「{guide_filter.summary()}」筛选热门攻略")
    return texts


def _wait_for_detail(auto):
    for _ in range(5):
        time.sleep(0.6)
        auto.take_screenshot()
        detail_texts = _texts(auto)
        if any("攻略详情" in t or "运营思路" in t or "阵容详情" in t for t, _ in detail_texts):
            return detail_texts, auto.screenshot.copy()
    return None, None


def _read_detail(auto, logger, guide_filter: GuideFilter | None = None):
    """从当前对局打开攻略面板→目标攻略详情，返回 (texts, image)。失败返回 (None, None)。"""
    if not _dismiss_overlays(auto, logger):
        logger.warning("动态攻略：备战页弹窗未关掉，跳过")
        return None, None
    # 先在游戏截图里识别书本图标再点（找不到就不点，避免盲点误操作）。
    # 项目标准做法：click_element 内部 find_element 定位后走统一输入通道，前后台一致。
    if not auto.click_element("./assets/images/screen/currency_wars/s2_guide_book.png", "image", 0.9,
                              max_retries=3, crop=(1550 / 1920, 20 / 1080, 390 / 1920, 100 / 1080)):
        logger.warning("动态攻略：未找到攻略面板入口（书本图标），跳过")
        return None, None
    # 面板加载需要时间（任务内 OCR 上下文更重），轮询直到出现列表或超时
    texts = []
    for _ in range(5):
        time.sleep(0.6)
        auto.take_screenshot()
        texts = _texts(auto)
        if any("热门攻略" in t or "推荐攻略" in t or "攻略" in t for t, _ in texts):
            break
    if not any("热门攻略" in t or "推荐攻略" in t for t, _ in texts):
        logger.warning(f"动态攻略：未识别到攻略列表，跳过。当前文字={[t for t, _ in texts][:12]}")
        _save_debug_image(auto.screenshot, "reread_fail.png")
        _back_to_battle(auto)
        return None, None
    if guide_filter is not None and guide_filter.kind == "code":
        imported = _import_guide_code(auto, logger, texts, guide_filter.name)
        if imported is not None:
            return imported
        _save_debug_image(auto.screenshot, "reread_code_fail.png")
        _back_to_battle(auto)
        return None, None
    if guide_filter is not None:
        filtered = _apply_hot_filter(auto, logger, texts, guide_filter)
        if filtered is None:
            _save_debug_image(auto.screenshot, "reread_filter_fail.png")
            _back_to_battle(auto)
            return None, None
        texts = filtered
    else:
        # 对局内面板第二层有「推荐攻略|热门攻略|收藏」，推荐攻略才是按当前阵容动态推荐的列表。
        # 默认通常已选中推荐攻略，但显式点一次以防游戏记住了别的 tab。
        rec = next((b for t, b in texts if "推荐攻略" in t), None)
        if rec:
            _click(auto, _padded_rect(rec))
            # 等列表真正切换：轮询到带【】的攻略标题出现（推荐条目都带【】）。
            for _ in range(6):
                time.sleep(0.4)
                auto.take_screenshot()
                texts = _texts(auto)
                if any(t.startswith("【") and "】" in t for t, _ in texts):
                    break
            logger.debug("动态攻略：已点选下层「推荐攻略」tab")
        else:
            logger.warning("动态攻略：未识别到「推荐攻略」tab，沿用默认选中项")
    picked_title, picked_rect = _pick_guide_title(texts, guide_filter)
    target_rect = _padded_rect(picked_rect) if picked_rect else FIRST_TITLE
    if picked_title:
        logger.debug(f"动态攻略：选中列表条目 {picked_title!r}")
    opened = _click(auto, target_rect)
    if not opened:
        logger.warning("动态攻略：无法打开目标攻略，跳过")
        _back_to_battle(auto)
        return None, None
    detail_texts, detail_image = _wait_for_detail(auto)
    if detail_texts is None and guide_filter is not None:
        # 若首击仅收起了右侧筛选抽屉，重读列表再点一次目标标题。
        auto.take_screenshot()
        retry_texts = _texts(auto)
        _, retry_rect = _pick_guide_title(retry_texts, guide_filter)
        if retry_rect is not None and _click(auto, _padded_rect(retry_rect)):
            detail_texts, detail_image = _wait_for_detail(auto)
    if detail_texts is not None:
        return detail_texts, detail_image
    logger.warning("动态攻略：详情页未加载完成，跳过")
    _save_debug_image(auto.screenshot, "reread_detail_fail.png")
    _back_to_battle(auto)
    return None, None


def _back_to_battle(auto, texts=None, *, logger=None, track_equip: bool = False):
    """从详情/列表返回对局。用「看到备战标志」做成功判据，不靠「面板文字消失」（OCR 单帧会漏字）。"""
    for _ in range(8):
        auto.take_screenshot()  # 关键：必须重读当前页，不能用调用方的旧截图
        texts = _texts(auto)
        words = [t for t, _ in texts]
        if _is_equip_track_modal(texts):
            _close_equip_track_modal(auto, logger, texts, track_equip=track_equip)
            continue
        # 注意：详情页也有"前台区域/后台区域"（展示阵容），不能用它判对局！
        # 对局专属标志：备战阶段 / 商店 / 购买经验 / 出战，且绝不能有"攻略详情"。
        in_panel = any("攻略详情" in t or "运营思路" in t or "热门攻略" in t or "我的阵容" in t for t in words)
        in_battle = any("备战阶段" in t or "商店" in t or "购买经验" in t or "出战" in t for t in words)
        if in_battle and not in_panel:
            return True
        # 详情页和列表页的返回箭头都在右上角同一位置（实测），统一用 BACK_LIST。
        # BACK_DETAIL（左上）是错的——那里只有"货币战争 攻略详情"标题，没有返回键。
        _click(auto, BACK_LIST, retries=2)
        time.sleep(0.8)
    return False


def _match_avatars(image):
    """详情页 9 张卡面 → SIFT 配对角色名。返回 (front, back, details)。"""
    import cv2
    import numpy as np
    from PIL import Image

    sift = cv2.SIFT_create(nfeatures=300, contrastThreshold=0.02)
    gallery = {}
    for p in CH_DIR.glob("*.png"):
        g = cv2.cvtColor(np.array(Image.open(p).convert("RGB")), cv2.COLOR_RGB2BGR)
        gray = cv2.cvtColor(g, cv2.COLOR_BGR2GRAY)
        k, d = sift.detectAndCompute(gray, None)
        if d is not None:
            gallery[p.stem] = (k, d)
    bf = cv2.BFMatcher()
    details = {}

    def has_c_mark(card):
        """头像左上角黄色圆圈 C 标志：覆盖完整角标区 [16:46, 10:42]，要求深底 + 黄色 C 像素。"""
        roi = card[16:46, 10:42]
        if roi.size == 0:
            return False
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        yellow = int(((hsv[:, :, 0] >= 18) & (hsv[:, :, 0] <= 38)
                      & (hsv[:, :, 1] >= 110) & (hsv[:, :, 2] >= 150)).sum())
        dark = int((hsv[:, :, 2] < 75).sum())
        return yellow >= 30 and dark >= 150

    c_cards = []

    def one(box, prefix, index):
        card = cv2.cvtColor(np.array(image.crop(box).convert("RGB")), cv2.COLOR_RGB2BGR)
        marked = has_c_mark(card)
        k, d = sift.detectAndCompute(cv2.cvtColor(card, cv2.COLOR_BGR2GRAY), None)
        if d is None:
            return None
        scores = []
        for en, (kg, dg) in gallery.items():
            ms = bf.knnMatch(d, dg, k=2)
            good = [m for m, n in ms if m.distance < 0.72 * n.distance]
            scores.append((len(good), en))
        scores.sort(reverse=True)
        top = scores[0]
        second = scores[1][0] if len(scores) > 1 else 0
        name = NAMES.get(top[1], top[1]) if top[0] >= MIN_MATCHES and top[0] >= RATIO * second else None
        details[f"{prefix}_{index}"] = [
            {"score": s, "en": en, "cn": NAMES.get(en, en)} for s, en in scores[:3]
        ]
        if marked and name:
            c_cards.append(name)  # C 标志角色的名字（输出C，可能多个）
        return name

    front = [n for i, b in enumerate(FRONT_BOXES) if (n := one(b, "front", i))]
    back = [n for i, b in enumerate(BACK_BOXES) if (n := one(b, "back", i))]
    return front, back, details, c_cards


_CN_DIGITS = {"五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _parse_level_token(token: str) -> int | None:
    if not token:
        return None
    if token.isdigit():
        return int(token)
    return _CN_DIGITS.get(token)


def _extract_operation_text(texts) -> str:
    """拼接「运营思路」区域的多行 OCR 文本（截断到「主角光环推荐」之前），并附带顶部速升标签。"""
    op_y = None
    end_y = 960.0
    tags = []
    for t, b in texts:
        cleaned = t.strip()
        r = _box_rect(b)
        if cleaned == "运营思路":
            op_y = r[3]
        elif "主角光环推荐" in cleaned and r[1] > 700:
            end_y = min(end_y, r[1])
        elif r[1] < 220 and re.search(r"速升\s*[\d五六七八九十]+\s*级", cleaned):
            tags.append(cleaned)
    lines = []
    if op_y is not None:
        rows = []
        for t, b in texts:
            cleaned = t.strip()
            r = _box_rect(b)
            if not cleaned or r[1] < op_y - 5 or r[3] > end_y + 5:
                continue
            rows.append((r[1], r[0], cleaned))
        rows.sort()
        if rows:
            lines.append("".join(text for _, _, text in rows))
    if not lines:
        fallback = next((t for t, _ in texts if len(t) >= 30 and ("开局" in t or "升" in t or "阵容" in t)), "")
        if fallback:
            lines.append(fallback)
    if tags:
        lines.extend(tags)
    return " ".join(lines).strip()


def _parse_operation(text):
    result = {"level_from": (1, 2), "three_star_level": 9, "settle_with": (), "key_supports": ()}
    if not text:
        return result
    m = re.search(r"([5-9]|10|[五六七八九])\s*级\s*搜", text)
    if not m:
        m = re.search(r"上\s*([5-9]|10|[五六七八九])\s*(?:级)?\s*(?:开始)?\s*搜", text)
    if not m:
        m = re.search(r"速升\s*([5-9]|10|[五六七八九])\s*级", text)
    if m:
        lvl = _parse_level_token(m.group(1))
        if lvl is not None:
            result["three_star_level"] = lvl
    m = re.search(r"装备先给([\u4e00-\u9fa5]{2,4})", text)
    if m:
        result["key_supports"] = (m.group(1),)
    return result


def _derive_guide_emblems(bonds, guide_filter: GuideFilter | None = None) -> tuple[str, ...]:
    """根据筛选目标和攻略解析出的羁绊列表推导星徽优先顺序（如 幻月游戏·经验 → 幻月游戏星徽）。"""
    ordered = []

    def add(raw_name: str):
        base = re.split(r"[·・]", raw_name.strip(), maxsplit=1)[0].strip()
        if not base or len(base) < 2:
            return
        emblem = base if base.endswith("星徽") else f"{base}星徽"
        if emblem not in ordered:
            ordered.append(emblem)

    if guide_filter is not None and guide_filter.kind == "bond":
        add(guide_filter.name)
    for item in sorted(bonds or (), key=lambda b: -(b.get("target") or 0)):
        if item.get("target"):
            add(item.get("name", ""))
    for item in bonds or ():
        if not item.get("target"):
            add(item.get("name", ""))
    return tuple(ordered)


def _find_apply_button(texts):
    """在攻略详情页定位「应用」按钮，避开标题/说明文案里的同名字符。"""
    candidates = []
    for text, box in texts:
        t = text.strip()
        if t in ("已应用", "取消应用", "使用中", "已使用"):
            return "already_applied", _box_rect(box)
        if t in ("应用攻略", "快速应用", "使用攻略", "应用阵容", "应用", "使用"):
            rect = _box_rect(box)
            # 按钮通常位于右侧或底部操作区；优先更精确的长标签。
            priority = 0 if t in ("应用攻略", "快速应用", "使用攻略", "应用阵容") else 1
            candidates.append((priority, -rect[1], -rect[2], t, rect))
    if not candidates:
        return None, None
    candidates.sort()
    _, _, _, label, rect = candidates[0]
    return label, rect


def _find_confirm_button(texts):
    """在确认弹窗中定位「确定/确认」按钮，仅当明确存在取消或提示词时才返回。"""
    words = [t.strip() for t, _ in texts]
    is_modal = any(w in ("取消", "放弃") or "覆盖" in w or "替换" in w or "是否" in w for w in words)
    if not is_modal:
        return None
    for text, box in texts:
        t = text.strip()
        if t in ("确认", "确定", "覆盖", "替换", "应用"):
            return _box_rect(box)
    return None


def _is_equip_track_modal(texts):
    """判断是否弹出「装备追踪」选择窗口（避免把备战页右上角的「装备追踪中」状态条误判为弹窗）。"""
    words = [t.strip() for t, _ in texts]
    return any(w == "装备追踪" for w in words) and any(
        "请选择要追踪装备的角色" in w or "优选装备" in w or w in ("追踪", "取消")
        for w in words
    )


def _find_equip_track_buttons(texts):
    """在「装备追踪」弹窗中定位每一行的「追踪」按钮（按从上到下排序，最多返回 2 个）。"""
    buttons = []
    for text, box in texts:
        if text.strip() != "追踪":
            continue
        rect = _box_rect(box)
        if rect[0] >= 1050 and 360 <= rect[1] <= 760:
            buttons.append((rect[1], rect))
    buttons.sort(key=lambda item: item[0])
    return [rect for _, rect in buttons[:2]]


def _close_equip_track_modal(auto, logger, texts=None, *, track_equip: bool = True):
    """处理「装备追踪」弹窗：可选点击「追踪」启用局内装备高亮，再点右上角 X（失败补 Esc）退出。"""
    if logger:
        logger.info("动态攻略：检测到「装备追踪」弹窗")
    if track_equip and texts:
        track_rects = _find_equip_track_buttons(texts)
        clicked_tracks = 0
        for rect in track_rects:
            if _click(auto, _padded_rect(rect, pad=10), retries=2):
                clicked_tracks += 1
                time.sleep(0.35)
        if clicked_tracks and logger:
            logger.info(f"动态攻略：已点击 {clicked_tracks} 项「追踪」，准备关闭弹窗")
    if _click(auto, EQUIP_TRACK_CLOSE, retries=2):
        time.sleep(0.5)
        auto.take_screenshot()
        if not _is_equip_track_modal(_texts(auto)):
            return True
    auto.press_key("esc")
    time.sleep(0.5)
    auto.take_screenshot()
    return not _is_equip_track_modal(_texts(auto))


def _apply_guide_in_game(auto, logger, detail_texts, *, track_equip: bool = True):
    """在攻略详情页尝试点击游戏内「应用」按钮并处理确认弹窗/「装备追踪」弹窗。

    只做安全 OCR 定位：找不到按钮或弹窗未识别时仅记录日志并跳过，不影响后续 Lineup 与返回棋盘。
    """
    label, rect = _find_apply_button(detail_texts)
    if label == "already_applied":
        logger.info("动态攻略：当前攻略已处于应用状态，无需重复点击")
        return True
    if rect is None:
        logger.warning("动态攻略：详情页未识别到「应用」按钮，跳过实机应用")
        return False
    if not _click(auto, _padded_rect(rect), retries=2):
        logger.warning(f"动态攻略：未能点击「{label}」按钮，跳过实机应用")
        return False
    logger.info(f"动态攻略：已点击「{label}」，检查是否存在弹窗或状态切换")
    applied = False
    for _ in range(4):
        time.sleep(0.5)
        auto.take_screenshot()
        texts = _texts(auto)
        if _is_equip_track_modal(texts):
            closed = _close_equip_track_modal(auto, logger, texts, track_equip=track_equip)
            logger.info(f"动态攻略：已处理「装备追踪」弹窗并完成攻略应用（关闭={closed}）")
            return True
        status, _ = _find_apply_button(texts)
        if status == "already_applied" and not applied:
            applied = True
            logger.info("动态攻略：已确认游戏内攻略应用成功（按钮已变为「取消应用」），继续观察「装备追踪」弹窗")
            continue
        confirm_rect = _find_confirm_button(texts)
        if confirm_rect is not None:
            if _click(auto, _padded_rect(confirm_rect), retries=2):
                logger.info("动态攻略：已点击确认弹窗，继续检查装备追踪弹窗")
                time.sleep(0.6)
                auto.take_screenshot()
                after_texts = _texts(auto)
                if _is_equip_track_modal(after_texts):
                    _close_equip_track_modal(auto, logger, after_texts, track_equip=track_equip)
                return True
            logger.warning("动态攻略：未能点击确认弹窗按钮")
            return False
    if applied:
        return True
    # 无确认弹窗且按钮文字未变成「已应用/取消应用」时，不盲目报失败；等后续实机截图校对。
    logger.info("动态攻略：未检测到弹窗或状态变化，已发送应用点击（待实机确认角标是否生效）")
    return True


def _find_button(texts, *labels, min_x=0, max_x=1920, min_y=0, max_y=1080):
    """在指定矩形范围内查找按钮（精确匹配优先）。"""
    exact = partial = None
    for t, b in texts:
        cleaned = t.strip()
        rect = _box_rect(b)
        if not (min_x <= rect[0] <= max_x and min_y <= rect[1] <= max_y):
            continue
        if cleaned in labels:
            exact = rect
            break
        if any(lbl in cleaned for lbl in labels) and partial is None:
            partial = rect
    return exact or partial


def _import_guide_code(auto, logger, texts, code: str):
    """严格在顶栏「热门攻略」页点击「输入攻略码」（绝不点「输入阵容码」），粘贴确认并等待进入详情页。"""
    # 若当前误停在「我的阵容」，先切回顶栏「热门攻略」
    if any("输入阵容码" in t for t, _ in texts) or not any("输入攻略码" in t for t, _ in texts):
        top_hot = _find_button(texts, "热门攻略", max_y=165)
        if top_hot is not None and _click(auto, _padded_rect(top_hot)):
            for _ in range(5):
                time.sleep(0.4)
                auto.take_screenshot()
                texts = _texts(auto)
                if any("输入攻略码" in t for t, _ in texts):
                    break
    modal_open = False
    for attempt in range(2):
        btn = _find_button(texts, "输入攻略码", min_x=1200, min_y=900)
        if btn is None or not _click(auto, _padded_rect(btn)):
            logger.warning("动态攻略：未找到「输入攻略码」按钮（请确认处于顶栏「热门攻略」页）")
            return None
        for _ in range(4):
            time.sleep(0.45)
            auto.take_screenshot()
            texts = _texts(auto)
            if any(t.strip() == "输入攻略码" and _box_rect(b)[1] < 500 for t, b in texts):
                modal_open = True
                break
        if modal_open:
            break
    if not modal_open:
        logger.warning("动态攻略：「输入攻略码」弹窗未打开")
        return None
    # 复用 redemption.py 的剪贴板 + 粘贴图标模式（不盲敲中文/特殊字符）
    from module.game import get_game_controller
    game = get_game_controller()
    try:
        copied = game.copy(code)
    except Exception as error:
        logger.error(f"动态攻略：写入剪贴板失败，取消攻略码导入：{error}")
        cancel_btn = _find_button(texts, "取消", min_y=600)
        if cancel_btn is not None:
            _click(auto, _padded_rect(cancel_btn), retries=2)
        return None
    if copied is False:
        logger.error("动态攻略：写入剪贴板返回失败，取消攻略码导入")
        cancel_btn = _find_button(texts, "取消", min_y=600)
        if cancel_btn is not None:
            _click(auto, _padded_rect(cancel_btn), retries=2)
        return None
    # 兑换码的 paste.png 图标尺寸与本弹窗不同（相似度仅 0.69），且裁剪查找会改写 screenshot_pos；
    # 直接使用归一化 crop 区域点击粘贴图标（实测 1414/1920, 502/1080, 59/1920, 64/1080）。
    pasted = auto.click_element((1414 / 1920, 502 / 1080, 59 / 1920, 64 / 1080), "crop")
    if not pasted:
        logger.warning("动态攻略：未能点击攻略码粘贴按钮")
        cancel_btn = _find_button(texts, "取消", min_y=600)
        if cancel_btn is not None:
            _click(auto, _padded_rect(cancel_btn), retries=2)
        return None
    time.sleep(0.5)
    auto.take_screenshot()
    texts = _texts(auto)
    confirm_btn = _find_button(texts, "确认", "确定", min_x=900, min_y=600)
    if confirm_btn is None or not _click(auto, _padded_rect(confirm_btn)):
        logger.warning("动态攻略：未找到「输入攻略码」弹窗的「确认」按钮")
        cancel_btn = _find_button(texts, "取消", min_y=600)
        if cancel_btn is not None:
            _click(auto, _padded_rect(cancel_btn), retries=2)
        return None
    for _ in range(6):
        time.sleep(0.5)
        auto.take_screenshot()
        after = _texts(auto)
        if any("无法识别攻略码" in t for t, _ in after):
            logger.error("动态攻略：游戏提示「无法识别攻略码，请确认后重试」，已取消导入并退出")
            cancel_btn = _find_button(after, "取消", min_y=600)
            if cancel_btn is not None:
                _click(auto, _padded_rect(cancel_btn), retries=2)
                time.sleep(0.4)
            return None
        if any("攻略详情" in t or "运营思路" in t or "阵容详情" in t for t, _ in after):
            logger.info("动态攻略：攻略码导入成功，已进入攻略详情页")
            return after, auto.screenshot.copy()
    logger.warning("动态攻略：提交攻略码后未确认进入详情页")
    return None


def _pick_my_lineup_action(texts, target: GuideFilter):
    """在「我的阵容」页按编号（1..10）或标题关键词定位目标行的「应用阵容/取消应用」按钮。"""
    headers = []
    for t, b in texts:
        cleaned = t.strip()
        rect = _box_rect(b)
        if rect[0] < 1300 and 160 <= rect[1] <= 900 and ("【" in cleaned or len(cleaned) >= 4):
            headers.append((rect[1], cleaned))
    headers.sort()
    matched_y = None
    if target.target_count is not None and 1 <= target.target_count <= 10:
        idx = target.target_count - 1
        if idx < len(headers):
            matched_y = headers[idx][0]
    else:
        for y, title in headers:
            if target.name in title:
                matched_y = y
                break
    if matched_y is None:
        return None, None
    # 同行右侧的「应用阵容」/「取消应用」按钮位于标题下方（不会在标题上方 130px 的上一行）
    for t, b in texts:
        cleaned = t.strip()
        rect = _box_rect(b)
        if rect[0] >= 1450 and -20 <= rect[1] - matched_y <= 150:
            if cleaned in ("取消应用", "应用中", "已应用"):
                return "already_applied", rect
            if cleaned in ("应用阵容", "应用"):
                return "apply", rect
    return None, None


def apply_my_lineup(auto, logger, target: GuideFilter, *, track_equip: bool = True) -> bool:
    """严格切到顶栏「我的阵容」页，按编号或标题应用对应阵容，处理「装备追踪」弹窗并返回备战页。"""
    if not _dismiss_overlays(auto, logger):
        logger.warning("动态攻略：备战页弹窗未关掉，跳过应用「我的阵容」")
        return False
    if not auto.click_element("./assets/images/screen/currency_wars/s2_guide_book.png", "image", 0.9,
                              max_retries=3, crop=(1550 / 1920, 20 / 1080, 390 / 1920, 100 / 1080)):
        logger.warning("动态攻略：未找到攻略面板入口（书本图标），跳过")
        return False
    try:
        texts = []
        for _ in range(5):
            time.sleep(0.6)
            auto.take_screenshot()
            texts = _texts(auto)
            if any("我的阵容" in t or "热门攻略" in t for t, _ in texts):
                break
        mine_tab = _find_button(texts, "我的阵容", max_y=180)
        if mine_tab is None or not _click(auto, _padded_rect(mine_tab)):
            logger.warning("动态攻略：未找到顶栏「我的阵容」标签")
            return False
        for _ in range(5):
            time.sleep(0.5)
            auto.take_screenshot()
            texts = _texts(auto)
            if any("输入阵容码" in t or "应用阵容" in t for t, _ in texts):
                break
        status, rect = _pick_my_lineup_action(texts, target)
        if status == "already_applied":
            logger.info(f"动态攻略：「我的阵容」目标「{target.name}」已处于应用状态")
            return True
        if rect is None or not _click(auto, _padded_rect(rect), retries=2):
            logger.warning(f"动态攻略：「我的阵容」未找到匹配项「{target.name}」的「应用阵容」按钮")
            return False
        logger.info(f"动态攻略：已点击「我的阵容」目标「{target.name}」的「应用阵容」")
        for _ in range(4):
            time.sleep(0.5)
            auto.take_screenshot()
            after = _texts(auto)
            if _is_equip_track_modal(after):
                _close_equip_track_modal(auto, logger, after, track_equip=track_equip)
                return True
        return True
    finally:
        _back_to_battle(auto, logger=logger, track_equip=track_equip)


def read_and_build_lineup(auto, logger, save=True, guide_filter: GuideFilter | None = None,
                          apply_in_game: bool = False, track_equip: bool = True):
    """主入口：读推荐攻略第一条（或按 guide_filter 筛选的热门攻略）→构造 Lineup。返回 (Lineup, info) 或 (None, None)。"""
    texts, image = _read_detail(auto, logger, guide_filter=guide_filter)
    if texts is None:
        return None, None
    try:
        # 头像图片异步加载：文字("攻略详情")先渲染，头像可能还是占位色块。
        # 用识别结果本身当就绪判据，不完整就在当前详情页重截重试，不重新导航。
        # 识别必须在 try 内：OpenCV/SIFT 异常时 finally 仍会关闭攻略面板返回棋盘。
        front, back, details, c_cards = _match_avatars(image)
        for attempt in range(3):
            if len(front) >= 2 and len(front) + len(back) >= 4:
                break
            logger.debug(f"动态攻略：头像未加载完(第{attempt+1}次) front={front} back={back}，等待重截")
            time.sleep(0.8)
            auto.take_screenshot()
            image = auto.screenshot.copy()
            front, back, details, c_cards = _match_avatars(image)
        title = next((t for t, _ in texts if t.startswith("【") and "】" in t), "")
        title_targets = dict(re.findall(r"(\d+)\s*([\u4e00-\u9fa5]{2,6})", title))
        bonds = []
        for i, (t, b) in enumerate(texts):
            m = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)\s*", t)
            if not m:
                continue
            name = next((texts[j][0] for j in range(i - 1, max(-1, i - 5), -1)
                         if 2 <= len(texts[j][0]) <= 10 and re.search(r"[\u4e00-\u9fff]", texts[j][0])
                         and texts[j][1][1][1] < b[0][1]), "")
            if name:
                base_name = re.split(r"[·・]", name, maxsplit=1)[0]
                target = next((int(n) for n, nm in title_targets.items()
                               if nm == name or nm == base_name or name in nm or base_name in nm), 0)
                bonds.append({"name": name, "target": target, "thresholds": [int(x) for x in m.groups()]})
        operation = _extract_operation_text(texts)

        # 识别不完整时宁可回退旧阵容，不能拿残缺阵容覆盖：
        # 漏识别的角色会被 off_roster_bench() 当成阵容外卡卖掉。
        # 详情页共有 4 前台 + 5 后台框，正常攻略至少识别出 2 前台、合计 4 个。
        if len(front) < 2 or len(front) + len(back) < 4:
            tops = {k: (v[0]["cn"], v[0]["score"]) for k, v in details.items()}
            logger.warning(f"动态攻略：头像配对不完整 front={front} back={back} top1={tops} 图尺寸={image.size}")
            _save_debug_image(image, "reread_match_fail.png")
            _back_to_battle(auto)
            return None, None
        op = _parse_operation(operation)
        late_c = front[0]
        transition = op["key_supports"][0] if op["key_supports"] else (front[1] if len(front) > 1 else front[0])
        fallback_core = transition if transition in front + back else late_c
        # 核心 = 头像左上角 C 标志的角色（输出C，可能多个）；没有 C 标志才退回文字推断。
        # 与局外 guide_to_lineup.py 同一套识别，避免"辅助被当核心"。
        detected = [n for n in dict.fromkeys(c_cards) if n in front + back]
        cores = tuple(detected or [fallback_core])
        core = cores[0]
        key_supports = tuple(dict.fromkeys([*op["key_supports"], late_c]))
        stars = tuple((n, 3) for n in dict.fromkeys([*cores, late_c]) if n)

        emblems = _derive_guide_emblems(bonds, guide_filter=guide_filter)
        from tasks.weekly.currency_wars_strategy import Lineup
        lineup = Lineup(
            cores=cores, front=tuple(front), back=tuple(back), stars=stars,
            compatible_front=frozenset(front),
            # _zone_allowed 只看 card 的 front/back 标记和 guide_front，不看 lineup.front。
            # 攻略把只标后台的角色排前台时（如刻律德菈），若不填 guide_front 就永远上不了前台。
            guide_front=frozenset(front),
            combo=frozenset(front + back), combo_goal=0,
            key_supports=key_supports, level_from=op["level_from"],
            three_star_level=op["three_star_level"], settle_with=(), halos=(), emblems=emblems,
        )
        info = {"title": title, "bonds": bonds, "emblems": list(emblems), "operation": operation,
                "front": front, "back": back, "core": core, "details": details}
        if guide_filter is not None:
            info["filter"] = guide_filter.as_dict()
        if apply_in_game:
            info["applied_in_game"] = _apply_guide_in_game(auto, logger, texts, track_equip=track_equip)
        # 完整诊断（含每个头像 top3 匹配分）只在 DEBUG 输出：普通用户日志里太长看不懂。
        # 事后追溯"当时用的哪份攻略"用 auto_guide.json（下面照常写），不必刷在普通日志。
        top3 = {k: [(x["cn"], x["score"]) for x in v[:3]] for k, v in details.items()}
        logger.debug(f"动态攻略详情 title={title!r} bonds={bonds} operation={operation!r} "
                     f"front={front} back={back} core={core} top3={top3}")
        if save and not _IS_ANDROID:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            (OUT_DIR / "auto_guide.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info(f"动态攻略（每局自动读取）：{title} 核心={cores} 前台={tuple(front)} 后台={tuple(back)}")
    except Exception as e:
        logger.warning(f"动态攻略读取失败：{type(e).__name__}: {e}")
        lineup = info = None
    finally:
        _back_to_battle(auto, logger=logger, track_equip=bool(apply_in_game and track_equip))
    return lineup, info
