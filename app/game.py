"""Lightweight casual wordplay and idiom chain engine for Telegram groups.

Inspired by Koishi-chatter & AstrBot game modules, designed to be completely
non-blocking and self-contained with automatic session timeouts.
"""

from __future__ import annotations

import html
import os
import random
import re
import time

from .i18n import t
from .names import mask_muted, mentions_muted

# Common Chinese idioms for game initialisation and candidate selection
_IDIOMS: tuple[str, ...] = (
    "一心一意", "意气风发", "发扬光大", "大快人心", "心旷神怡",
    "怡然自得", "得意洋洋", "洋洋得意", "意味深长", "长驱直入",
    "入木三分", "分秒必争", "争先恐后", "后来居上", "上下同心",
    "心心相印", "印贼作父", "万象更新", "欣欣向荣", "荣华富贵",
    "贵在坚持", "持之以恒", "恒久流传", "传为美谈", "谈笑风生",
    "生龙活虎", "虎虎生威", "威风凛凛", "春暖花开", "开门见山",
    "山清水秀", "秀色可餐", "餐风露宿", "宿兴夜寐", "天下第一",
    "一马当先", "先见之明", "明察秋毫", "毫无疑问", "问心无愧",
    "愧不敢当", "当机立断", "断章取义", "义不容辞", "辞旧迎新",
    "新陈代谢", "谢天谢地", "地大物博", "博学多才", "才华横溢",
    "溢于言表", "表里如一", "一目了然", "然荻读书", "书香门第",
    "水落石出", "出类拔萃", "萃聚一堂", "堂堂正正", "正大光明",
    "明日黄花", "花好月圆", "圆木警枕", "枕戈待旦", "旦夕祸福",
    "福星高照", "照本宣科", "科班出身", "身临其境", "境由心生",
    "風和日丽", "丽句清词", "词不达意", "气吞山河", "河清海晏",
)

# Homophone character clusters supporting homophone idiom chaining
_HOMOPHONE_GROUPS: tuple[str, ...] = (
    "一意怡衣依医仪移遗疑艺亿忆义议益异翼奕逸溢",
    "心新欣辛薪馨鑫",
    "威微危为违围唯惟维尾委伟伪畏慰胃谓味未位",
    "事世市式势视室试是实识石时十拾食史使始矢士氏示誓逝",
    "之只知肢织汁执直值职植殖止旨址纸指趾至志制帜治质致智置秩",
    "发乏伐罚阀法帆番翻凡烦繁反返犯泛范贩",
    "大达答打搭塔踏",
    "得德底地第帝蒂缔递",
    "洋羊阳杨扬佯疡样恙央秧殃仰养氧痒",
    "长常偿肠尝倘徜场厂畅倡唱",
    "入如茹儒濡蠕汝乳辱褥",
    "分芬吩纷氛坟焚粉份奋愤粪",
    "争征怔峥挣狰症蒸整正政证郑",
    "后候厚逅吼猴喉",
    "上尚裳赏晌伤商汤",
    "印饮隐瘾音阴姻茵银吟淫引蚓",
    "父付妇负附咐阜复赴副傅富赋缚腹覆福幅伏扶芙服浮符俘甫辅抚斧府腐",
    "更耕庚羹梗耿",
    "荣融容蓉溶榕戎绒冗",
    "贵桂柜跪轨诡鬼归圭龟规闺瑰",
    "持池驰迟尺齿耻斥赤炽翅",
    "恒横衡哼亨",
    "传船椽喘串川穿春",
    "谈弹坛檀痰潭谭坦毯叹炭探",
    "生声牲升胜甥省圣盛剩",
    "虎琥浒呼忽狐弧胡壶湖糊蝴护互户沪",
    "开揩慨楷凯铠",
    "山删衫珊煽闪陕扇善膳赡",
    "秀袖绣锈休修羞朽宿臭",
    "餐参残蚕惭惨灿",
    "宿俗诉肃素速粟塑溯",
    "寐妹昧媚枚玫眉梅媒煤霉每美镁",
    "天添田恬甜填舔",
    "下夏厦唬霞暇辖虾匣侠峡狭",
    "人仁壬忍刃认任纫妊",
    "风枫疯峰锋蜂逢缝讽凤奉俸",
    "云匀芸耘陨允孕运晕韵蕴",
    "月乐岳悦阅跃越粤约",
    "日入",
    "水谁睡税瑞",
    "火伙夥获祸惑霍豁活",
    "木目沐牧募墓幕睦慕暮母牡亩姆",
    "金今津矜筋禁襟仅紧锦谨尽劲近进晋浸烬",
    "马吗嘛麻蟆码玛蚂骂",
    "龙笼聋隆垄拢陇",
    "先仙鲜掀纤闲贤弦咸涎衔嫌显险县现线限宪陷羡献",
    "明鸣冥铭螟命",
    "毫豪嚎壕好号浩耗",
    "问闻纹蚊吻紊稳",
    "愧亏岿窥葵魁傀溃馈匮",
    "当铛挡党荡档",
    "断端短段锻缎",
    "辞慈磁雌词祠赐次刺",
    "谢邪协胁挟谐携写泄泻卸屑械懈蟹",
    "博勃脖舶搏膊薄泊帛魄",
    "才材财裁采彩睬踩菜蔡",
    "表婊裱憋别蹩瘪",
    "然燃染冉",
    "书殊抒枢叔淑舒疏蔬输孰赎熟暑黍署鼠蜀薯曙术束述树竖恕庶数墅漱",
    "出初除厨锄雏躇处础储楚搐触矗",
    "萃脆淬悴粹翠催摧榱",
    "堂唐搪塘棠膛糖倘躺烫趟",
    "花哗华哗滑猾化划画话",
    "圆员缘源猿辕远苑怨院愿",
    "枕诊疹振震镇阵针侦珍真贞斟",
    "旦但诞淡弹惮氮胆掸",
    "照朝招昭着爪沼兆诏肇罩",
    "科棵颗磕壳咳可渴克刻客课",
    "身深绅神审婶肾甚渗慎升",
    "境竟敬靖静净径胫痉竞劲镜",
    "丽利励厉立粒笠例隶俐力历沥",
    "河何荷核禾合盒颌阂涸鹤贺褐赫",
    "晏燕咽烟淹焉阉延严言岩沿炎研盐阎筵演掩眼衍厌彦砚唁宴谚堰焰雁验",
)

_CHAR_PHONETIC_MAP: dict[str, set[str]] = {}
for _grp in _HOMOPHONE_GROUPS:
    _chars = set(_grp)
    for _ch in _chars:
        _CHAR_PHONETIC_MAP.setdefault(_ch, set()).update(_chars)


def is_homophone(char_a: str, char_b: str) -> bool:
    """Check if two Chinese characters are identical or belong to the same homophone cluster."""
    if not char_a or not char_b:
        return False
    if char_a == char_b:
        return True
    return char_b in _CHAR_PHONETIC_MAP.get(char_a, set())


class IdiomGameSession:
    @property
    def is_active(self) -> bool:
        return not self.is_expired()
    """Manages an active idiom solitaire round in one chat."""

    def __init__(self, chat_id: int, initial_word: str = "心旷神怡", *, muted: tuple[str, ...] = ()):
        self.chat_id = chat_id
        self.muted = muted
        self.current_word = initial_word
        self.history: list[str] = [initial_word]
        self.last_ts: float = time.time()
        self.streak: int = 1
        self.contributors: dict[str, int] = {}

    def is_expired(self, timeout: float = 300.0) -> bool:
        return time.time() - self.last_ts > timeout

    def accept(self, user_word: str, player_name: str = "群友") -> tuple[bool, str]:
        """Check if user_word connects with self.current_word.

        Accepts exact matching or homophone matching first character with current word's last character.
        """
        word = (user_word or "").strip()
        if len(word) != 4 or mentions_muted(word, self.muted):
            return False, t("game_idiom_invalid_length")
        if word in self.history:
            return False, t("game_idiom_repeated", word=word)
        target_char = self.current_word[-1]
        exact_match = word[0] == target_char
        homo_match = not exact_match and is_homophone(word[0], target_char)
        if not exact_match and not homo_match:
            return False, t("game_idiom_mismatch", target_char=target_char, word=word[0])

        self.history.append(word)
        self.current_word = word
        self.last_ts = time.time()
        self.streak += 1
        p_name = (player_name or "群友").strip()
        self.contributors[p_name] = self.contributors.get(p_name, 0) + 1

        homo_note = f"（同音「{target_char}→{word[0]}」）" if homo_match else ""

        # Lookup candidate response in idiom corpus
        reply_candidate = self._find_bot_response(word[-1])
        if reply_candidate:
            self.history.append(reply_candidate)
            self.current_word = reply_candidate
            self.last_ts = time.time()
            self.streak += 1
            return (
                True,
                t(
                    "game_idiom_bot_reply",
                    homo_note=homo_note,
                    reply_candidate=reply_candidate,
                    streak=self.streak,
                    next_char=reply_candidate[-1],
                ),
            )

        return (
            True,
            t(
                "game_idiom_bot_stumped",
                homo_note=homo_note,
                word=word[-1],
                streak=self.streak,
            ),
        )

    def accept_move(self, user_word: str, player_name: str = "群友") -> tuple[bool, str]:
        """Live message hook for active group chat idiom game.

        Silently ignores non-matching 4-char casual chat messages so normal conversation is not disrupted.
        """
        if self.is_expired():
            return False, ""
        word = (user_word or "").strip()
        if len(word) != 4:
            return False, ""
        target_char = self.current_word[-1]
        if word[0] != target_char and not is_homophone(word[0], target_char):
            return False, ""
        return self.accept(word, player_name=player_name)

    def finalize_summary(self, *, muted: tuple[str, ...] = ()) -> str:
        """Generate summary report for the completed idiom solitaire game."""
        import html

        total_words = len(self.history)
        mvp_name = ""
        mvp_count = 0
        if self.contributors:
            sorted_c = sorted(self.contributors.items(), key=lambda x: x[1], reverse=True)
            mvp_name, mvp_count = sorted_c[0]

        lines = [
            t("game_idiom_summary_title"),
            t("game_idiom_summary_result", total_words=total_words, streak=self.streak),
        ]
        if mvp_name:
            lines.append(t("game_idiom_summary_mvp", mvp_name=html.escape(mask_muted(mvp_name, muted)), mvp_count=mvp_count))
        return "\n".join(lines)

    def _find_bot_response(self, char: str) -> str | None:
        # Prioritise exact character matching
        for idiom in _IDIOMS:
            if idiom[0] == char and idiom not in self.history and not mentions_muted(idiom, self.muted):
                return idiom
        # Fallback to homophone character matching
        for idiom in _IDIOMS:
            if is_homophone(idiom[0], char) and idiom not in self.history and not mentions_muted(idiom, self.muted):
                return idiom
        return None


class WordplayManager:
    """Tracks active game sessions and per-chat leaderboards across multiple chats."""

    def __init__(self):
        self._sessions: dict[int, IdiomGameSession] = {}
        self._scores: dict[int, dict[int, tuple[str, int]]] = {}

    def get_session(self, chat_id: int) -> IdiomGameSession | None:
        sess = self._sessions.get(chat_id)
        if sess and sess.is_expired():
            self._sessions.pop(chat_id, None)
            return None
        return sess

    def start_game(self, chat_id: int, start_word: str = "", *, muted: tuple[str, ...] = ()) -> IdiomGameSession:
        word = start_word.strip() if (start_word and len(start_word.strip()) == 4) else "心旷神怡"
        sess = IdiomGameSession(chat_id, word, muted=muted)
        self._sessions[chat_id] = sess
        return sess

    def stop_game(self, chat_id: int) -> bool:
        if chat_id in self._sessions:
            self._sessions.pop(chat_id, None)
            return True
        return False

    def clean_expired_sessions(self, timeout: float = 300.0) -> int:
        """Purge expired idle idiom game sessions and return count of purged sessions."""
        expired = [cid for cid, s in self._sessions.items() if s.is_expired(timeout)]
        for cid in expired:
            self._sessions.pop(cid, None)
        return len(expired)

    def record_score(self, chat_id: int, user_id: int, name: str, points: int = 1) -> int:
        board = self._scores.setdefault(chat_id, {})
        old_name, old_pts = board.get(user_id, (name or "群友", 0))
        new_pts = old_pts + points
        board[user_id] = (name or old_name, new_pts)
        return new_pts

    def get_leaderboard(self, chat_id: int, limit: int = 5, *, muted: tuple[str, ...] = ()) -> list[dict[str, str | int]]:
        board = self._scores.get(chat_id, {})
        ranked = sorted(board.items(), key=lambda item: item[1][1], reverse=True)[:limit]
        return [
            {"user_id": uid, "name": mask_muted(info[0], muted), "score": info[1]}
            for uid, info in ranked
        ]


_GLOBAL_WORDPLAY = WordplayManager()


def get_wordplay_manager() -> WordplayManager:
    return _GLOBAL_WORDPLAY


# ---------------------------------------------------- Guess Number Game Engine


class GuessNumberGameSession:
    """Manages an active number bomb (guess number) round in one chat."""

    @property
    def is_active(self) -> bool:
        return not self.is_expired()

    def __init__(self, chat_id: int, max_range: int = 100):
    
        self.chat_id = chat_id
        self.max_val = max(10, min(1000, max_range))
        self.low = 1
        self.high = self.max_val
        self.target = random.randint(self.low + 1, self.high - 1) if self.max_val > 2 else 1
        self.attempts = 0
        self.last_ts: float = time.time()

    def is_expired(self, timeout: float = 300.0) -> bool:
        return time.time() - self.last_ts > timeout

    def guess(self, number: int, player_name: str = "群友") -> tuple[bool, str, bool]:
        """Process a guess. Returns (is_valid, reply_message, is_bomb_hit)."""
        self.last_ts = time.time()
        if number <= self.low or number >= self.high:
            return False, t("game_guess_out_of_range", low=self.low, high=self.high), False

        self.attempts += 1
        if number == self.target:
            safe_player = html.escape(str(player_name or "群友"))
            return True, t("game_guess_bomb_hit", player_name=safe_player, target=self.target, attempts=self.attempts), True
        elif number < self.target:
            self.low = number
            return True, t("game_guess_too_small", low=self.low, high=self.high), False
        else:
            self.high = number
            return True, t("game_guess_too_large", low=self.low, high=self.high), False


class GuessNumberManager:
    """Tracks active guess number game sessions across chats."""

    def __init__(self):
        self._sessions: dict[int, GuessNumberGameSession] = {}

    def get_session(self, chat_id: int) -> GuessNumberGameSession | None:
        sess = self._sessions.get(chat_id)
        if sess and sess.is_expired():
            self._sessions.pop(chat_id, None)
            return None
        return sess

    def start_game(self, chat_id: int, max_val: int = 100) -> GuessNumberGameSession:
        sess = GuessNumberGameSession(chat_id, max_val)
        self._sessions[chat_id] = sess
        return sess

    def stop_game(self, chat_id: int) -> bool:
        if chat_id in self._sessions:
            self._sessions.pop(chat_id, None)
            return True
        return False


_GLOBAL_GUESS = GuessNumberManager()


def get_guess_manager() -> GuessNumberManager:
    return _GLOBAL_GUESS


# ---------------------------------------------------- Daily Fortune Engine
_FORTUNE_TIERS: tuple[tuple[int, str, str], ...] = (
    (90, "🌟 大吉", "气运如虹，诸事顺遂，今天适合尝试一直想做的事！"),
    (75, "✨ 中吉", "心情明媚，贵人相助，会有意想不到的微小惊喜。"),
    (60, "🌤️ 小吉", "平淡安稳，日常闲适，泡一杯热茶享受当下吧。"),
    (40, "☁️ 平签", "波澜不惊，宜守不宜燥，按部就班即可稳步推进。"),
    (20, "🌧️ 末吉", "略有波折，多喝温水，出门前检查随身物品哦。"),
    (0,  "⚡ 避坑", "宜静心修养，凡事三思，远离杠精保平安。"),
)

_DO_LIST: tuple[str, ...] = (
    "整理桌面", "喝杯热茶", "听首老歌", "摸鱼看番", "提前打卡", "写写代码",
    "散步放空", "吃顿好的", "早点休息", "给好友发表情包", "研究新数码",
)

_DONT_LIST: tuple[str, ...] = (
    "周五部署", "熬夜冲浪", "生闷气", "冲动下单", "立未经验证的flag", "无意义内耗",
    "空腹喝冰饮", "跟杠精争辩", "喝咖啡过量", "拖延关键事务",
)


def get_daily_fortune(user_id: int, date_str: str, seed_version: str = "") -> dict[str, str | int]:
    """Calculate deterministic fortune card for a user on a given date."""
    import hashlib

    # Deterministic score from a hash of user_id and date_str.
    seed_ver = (seed_version or os.environ.get("FORTUNE_SEED_VERSION", "nami_v1")).strip() or "nami_v1"
    seed_str = f"fortune:{user_id}:{date_str}:{seed_ver}"
    digest = hashlib.md5(seed_str.encode("utf-8")).hexdigest()
    score = int(digest[:4], 16) % 101  # 0~100

    tier_label = "🌤️ 吉"
    tier_desc = "顺其自然"
    for threshold, label, desc in _FORTUNE_TIERS:
        if score >= threshold:
            tier_label = label
            tier_desc = desc
            break

    # Map the score to the do/don't entry indexes.
    do_idx = int(digest[4:6], 16) % len(_DO_LIST)
    dont_idx = int(digest[6:8], 16) % len(_DONT_LIST)

    return {
        "score": score,
        "tier": tier_label,
        "desc": tier_desc,
        "good": _DO_LIST[do_idx],
        "bad": _DONT_LIST[dont_idx],
    }


def describe_dice_outcome(emoji: str, value: int) -> str:
    """Decode Telegram native Dice value into human-readable game outcome."""
    e = (emoji or "🎲").strip()
    v = int(value or 0)
    if v <= 0:
        return ""
    if e == "🎲":
        if v == 6:
            return t("dice_d6_max")
        if v == 1:
            return t("dice_d6_min")
        return t("dice_d6_value", v=v)
    if e == "🎯":
        if v == 6:
            return t("dice_dart_bull")
        if v == 1:
            return t("dice_dart_miss")
        return t("dice_dart_value", v=v)
    if e == "🏀":
        if v >= 4:
            return t("dice_basket_swish" if v == 5 else "dice_basket_bank")
        return t("dice_basket_miss")
    if e == "⚽":
        if v >= 3:
            return t("dice_soccer_screamer" if v == 5 else "dice_soccer_goal")
        return t("dice_soccer_miss")
    if e == "🎳":
        if v == 6:
            return t("dice_bowl_strike")
        if v == 1:
            return t("dice_bowl_gutter")
        return t("dice_bowl_value", v=v)
    if e == "🎰":
        if v == 64:
            return t("dice_slot_jackpot")
        if v in (1, 22, 43):
            return t("dice_slot_triple")
        return t("dice_slot_none")
    return t("dice_value", v=v)


def is_high_excitement_dice(emoji: str, value: int) -> bool:
    """True when the dice roll is a jackpot, bullseye, strike, max roll, or critical miss."""
    e = (emoji or "🎲").strip()
    v = int(value or 0)
    if e in ("🎲", "🎯", "🎳"):
        return v in (1, 6)
    if e in ("🏀", "⚽"):
        return v == 5
    if e == "🎰":
        return v in (1, 22, 43, 64)
    return False

# ---------------------------------------------------- Rock Paper Scissors Engine
_RPS_CHOICES: tuple[str, ...] = ("石头", "剪刀", "布")
_RPS_ALIASES: dict[str, str] = {
    "石头": "石头",
    "锤子": "石头",
    "✊": "石头",
    "剪刀": "剪刀",
    "剪子": "剪刀",
    "✌️": "剪刀",
    "布": "布",
    "包袱": "布",
    "🖐️": "布",
    "rock": "石头",
    "scissors": "剪刀",
    "paper": "布",
}
_RPS_WIN_PAIRS: frozenset[tuple[str, str]] = frozenset({
    ("石头", "剪刀"),
    ("剪刀", "布"),
    ("布", "石头"),
})


def normalize_rps_choice(text: str) -> str | None:
    """Normalize rock-paper-scissors gesture and return canonical gesture name.

    Strictly limited to full words/emoji aliases or explicit throw verb phrases to prevent
    false positive matches on unrelated conversation.
    """
    clean = (text or "").strip().rstrip("。！？!?,，~ ")
    clean_lower = clean.lower()
    if clean_lower in _RPS_ALIASES:
        return _RPS_ALIASES[clean_lower]
    if clean in _RPS_ALIASES:
        return _RPS_ALIASES[clean]
    # Match only explicit throw phrases, e.g. 「我出布」「出个石头」「选剪刀」.
    # An optional game prefix and throw verb are allowed, e.g. 「猜拳，我出石头」
    # 「来猜拳出剪刀」「选包袱」.
    match = re.match(r"^(?:(?:(?:来|玩|跟我)?猜拳[，,\s]*)?(?:我(?:要)?(?:出|打|选)|(?:出|打|选)(?:个)?)\s*|(?:(?:来|玩|跟我)?猜拳[，,\s]*))(石头|剪刀|布|剪子|锤子|包袱|✊|✌️|🖐️)$", clean)
    if match:
        candidate = match.group(1)
        return _RPS_ALIASES.get(candidate)
    return None


_RPS_CHOICE_KEYS: dict[str, str] = {
    "石头": "rps_choice_rock",
    "剪刀": "rps_choice_scissors",
    "布": "rps_choice_paper",
}

def play_rock_paper_scissors(user_choice: str, locale: str | None = None) -> dict[str, str]:
    """Evaluate rock-paper-scissors match, returning player choice, bot choice and outcome."""
    norm = normalize_rps_choice(user_choice) or "石头"
    bot_choice = random.choice(_RPS_CHOICES)
    if norm == bot_choice:
        result = t("game_rps_res_tie", locale=locale)
        comment = t("game_rps_tie", locale=locale)
    elif (norm, bot_choice) in _RPS_WIN_PAIRS:
        result = t("game_rps_res_player_win", locale=locale)
        comment = t("game_rps_player_win", locale=locale)
    else:
        result = t("game_rps_res_bot_win", locale=locale)
        comment = t("game_rps_bot_win", locale=locale)

    user_label = t(_RPS_CHOICE_KEYS.get(norm, norm), locale=locale) if _RPS_CHOICE_KEYS.get(norm) else norm
    bot_label = t(_RPS_CHOICE_KEYS.get(bot_choice, bot_choice), locale=locale) if _RPS_CHOICE_KEYS.get(bot_choice) else bot_choice

    return {
        "user_choice": user_label,
        "bot_choice": bot_label,
        "result": result,
        "comment": comment,
    }
