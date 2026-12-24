"""The words for the things of her world and for her actions, in en, zh, zh-tw and ja.

The truth check of her note at the end of a visit (app/world_time.py) reads these tables: a note that
names a thing that the record of the visit does not have, or that says that she did an action that the
record does not have, is not kept. The record is English: the `en` words of a thing are the words that
the engine writes for it (blocks.words and blocks.plural). Each block, item and animal of the engine has
an entry (tests/suites/test_suite_world.py, section 20), so a new item cannot be forgotten.
"""

from __future__ import annotations

from typing import NamedTuple


class Names(NamedTuple):
    # English words, lower case; a plural with "s" or "es" also counts.
    en: tuple[str, ...]
    zh: tuple[str, ...]
    zh_tw: tuple[str, ...]
    ja: tuple[str, ...]
    # False: a note can name it with no check, because her land has it in each part (stone, trees,
    # flowers), or because its words are common words in a note ("path").
    check: bool = True


# A CJK word is here only when it is not a common part of other words: not 花, 门, 床, 石 or 土.
THINGS: dict[str, Names] = {
    # The land: everywhere, so not checked.
    "bedrock": Names(("bedrock",), ("基岩",), ("基岩",), ("岩盤",), check=False),
    "stone": Names(("stone",), ("石头", "石块"), ("石頭", "石塊"), ("石ころ",), check=False),
    "dirt": Names(("dirt",), ("泥土",), ("泥土",), ("土くれ",), check=False),
    "grass": Names(("grass",), ("草地",), ("草地",), ("草原",), check=False),
    "sand": Names(("sand",), ("沙子",), ("沙子",), ("砂浜",), check=False),
    "water": Names(("water",), ("湖水",), ("湖水",), ("湖",), check=False),
    "log": Names(("log",), ("原木", "木头"), ("原木", "木頭"), ("丸太", "原木"), check=False),
    "leaves": Names(("leaf", "leaves"), ("树叶",), ("樹葉",), ("葉っぱ",), check=False),
    "tall_grass": Names(("tall grass",), ("高草",), ("高草",), ("背の高い草",), check=False),
    "red_flower": Names(("red flower",), ("红花",), ("紅花",), ("赤い花",), check=False),
    "yellow_flower": Names(("yellow flower",), ("黄花",), ("黃花",), ("黄色い花",), check=False),
    "blue_flower": Names(("blue flower",), ("蓝花",), ("藍花",), ("青い花",), check=False),
    "white_flower": Names(("white flower",), ("白花",), ("白花",), ("白い花",), check=False),
    "pink_flower": Names(("pink flower",), ("粉花",), ("粉紅花",), ("ピンクの花",), check=False),
    # Her planted flower is a bud until it opens; the record names the flower.
    "bud": Names(("bud",), ("花苞",), ("花苞",), ("つぼみ",), check=False),
    # "path" is a common word for a way on the land.
    "path": Names(("path",), ("小路",), ("小路",), ("小道",), check=False),
    # An open door is a door (the entry "door" checks it).
    "door_open": Names(("door",), (), (), ("ドア",), check=False),
    # In the stone of the hills.
    "coal_ore": Names(("coal ore",), ("煤矿",), ("煤礦",), ("石炭の鉱石",)),
    "iron_ore": Names(("iron ore",), ("铁矿", "铁矿石"), ("鐵礦", "鐵礦石"), ("鉄鉱石", "鉄鉱")),
    "clay": Names(("clay",), ("黏土", "粘土"), ("黏土", "粘土"), ("粘土",)),
    # What she makes and keeps.
    "planks": Names(("plank",), ("木板",), ("木板",), ("板材",)),
    "glass": Names(("glass",), ("玻璃",), ("玻璃",), ("ガラス",)),
    "brick": Names(("brick",), ("砖",), ("磚",), ("レンガ", "煉瓦")),
    "stone_brick": Names(("stone brick",), ("石砖",), ("石磚",), ("石レンガ",)),
    "torch": Names(("torch",), ("火把",), ("火把",), ("松明", "たいまつ")),
    "lantern": Names(("lantern",), ("灯笼",), ("燈籠",), ("提灯", "ランタン")),
    "door": Names(("door",), (), (), ("ドア",)),
    "fence": Names(("fence",), ("栅栏", "篱笆"), ("柵欄", "籬笆"), ("フェンス",)),
    "ladder": Names(("ladder",), ("梯子",), ("梯子",), ("はしご",)),
    "chest": Names(("chest",), ("箱子", "宝箱"), ("箱子", "寶箱"), ("チェスト",)),
    "bed": Names(("bed",), (), (), ("ベッド",)),
    "table": Names(("table",), ("桌子",), ("桌子",), ("テーブル",)),
    "bench": Names(("bench",), ("长椅", "长凳"), ("長椅", "長凳"), ("ベンチ",)),
    "sign": Names(("sign",), ("木牌", "告示牌"), ("木牌", "告示牌"), ("看板",)),
    "farmland": Names(("farmland",), ("农田", "耕地"), ("農田", "耕地"), ("耕地",)),
    "thatch": Names(("thatch",), ("茅草",), ("茅草",), ("茅葺",)),
    "sapling": Names(("sapling",), ("树苗",), ("樹苗",), ("苗木",)),
    "crop": Names(("crop",), ("庄稼", "作物"), ("莊稼", "作物"), ("作物",)),
    "flower_pot": Names(("flower pot",), ("花盆",), ("花盆",), ("植木鉢",)),
    "sticks": Names(("stick",), ("木棍",), ("木棍",), ("木の棒",)),
    "coal": Names(("coal",), ("煤",), ("煤",), ("石炭",)),
    "iron": Names(("iron",), ("铁锭",), ("鐵錠",), ("鉄インゴット",)),
    "seeds": Names(("seed",), ("种子",), ("種子",), ("種子",)),
    "wheat": Names(("wheat",), ("小麦", "麦子"), ("小麥", "麥子"), ("小麦",)),
    "bread": Names(("bread",), ("面包",), ("麵包",), ("パン",)),
    "fishing_rod": Names(("fishing rod",), ("钓竿", "鱼竿", "钓鱼竿"), ("釣竿", "魚竿", "釣魚竿"), ("釣り竿", "釣竿")),
    # The animals (life.py). "fish" is also the item.
    "cat": Names(("cat",), ("猫",), ("貓",), ("猫", "ねこ", "ネコ")),
    "rabbit": Names(("rabbit",), ("兔",), ("兔",), ("兎", "うさぎ", "ウサギ")),
    "bird": Names(("bird",), ("鸟",), ("鳥",), ("鳥",)),
    "fish": Names(("fish",), ("鱼",), ("魚",), ("魚",)),
}

# The kinds of thing in her room (app/room.py, the inside of her home) that her land does not have. The truth
# check of her note reads them as the things of her land: the record of a visit has the kind of each room
# thing that she placed, moved or saw ("#1 desk ..."). A bed is in THINGS; a plant and a "thing" are not checked.
ROOM_THINGS: dict[str, Names] = {
    # Not 机 (手机, 机会) and not 本 alone: a CJK word must not be a part of common words.
    "desk": Names(("desk",), ("书桌",), ("書桌",), ("デスク",)),
    "chair": Names(("chair",), ("椅子",), ("椅子",), ("椅子", "チェア")),
    "shelf": Names(("shelf", "shelves"), ("书架", "架子"), ("書架", "架子"), ("本棚",)),
    "lamp": Names(("lamp",), ("台灯",), ("檯燈", "台燈"), ("ランプ",)),
    "rug": Names(("rug",), ("地毯",), ("地毯",), ("絨毯",)),
    "poster": Names(("poster",), ("海报",), ("海報",), ("ポスター",)),
    "cup": Names(("cup",), ("杯子",), ("杯子",), ("カップ", "コップ")),
    "book": Names(("book",), ("书本",), ("書本",), ()),
}
# A word that names two kinds (桌子 is a table of her land and a desk in her room): a thing of one kind is seen
# when the record has the other. The room kind that a thing from her bag becomes (inside.FROM_BAG) is here too.
SAME_KIND: dict[str, tuple[str, ...]] = {
    "table": ("desk",), "desk": ("table",),
    "bench": ("chair",), "chair": ("bench",),
    "chest": ("shelf",), "shelf": ("chest",),
    "lantern": ("lamp",), "torch": ("lamp",), "lamp": ("lantern", "torch"),
}


class Verb(NamedTuple):
    # Regular expressions for English words, lower case, matched at word edges.
    en: tuple[str, ...]
    # Parts of words in zh, zh-tw and ja.
    cjk: tuple[str, ...]


# The actions whose result is in the record, with the words that say that she did one (past tense or a
# done form only). A word is here only when it has no other common meaning in a note about her world: no
# 做了 (做了一个梦), no 立了 (立了一个目标), no 种 alone (一种), no 摸 alone (摸黑).
VERBS: dict[str, Verb] = {
    "feed": Verb(("fed", "feeding"), ("喂", "餵", "餌をあげ", "餌をやっ", "食べさせ")),
    "pet": Verb(("petted", "petting", "pet (?:the|my|her|it|him)", "stroked", "patted"),
                ("摸了摸", "摸摸", "摸了", "抚摸", "撫摸", "撸", "擼", "撫で", "なでた", "なでて")),
    "plant": Verb(("planted", "planting", "sowed", "sown"),
                  ("种下", "种了", "种上", "栽下", "栽了", "播种", "種下", "種了", "種上", "栽種", "播種", "植え", "蒔い")),
    "place": Verb(("placed", "built"),
                  ("放置", "放了", "摆了", "擺了", "摆上", "擺上", "插了", "插上", "搭了", "搭起", "搭建", "建了", "建起",
                   "盖了", "蓋了", "砌了", "置いた", "置いて", "設置", "建て")),
    "dig": Verb(("dug", "digging", "mined", "chopped"),
                ("挖", "砍", "采了", "採了", "开采", "開採", "摘了", "摘下", "掘っ", "掘り", "切り倒")),
    "craft": Verb(("crafted", "crafting"), ("制作", "製作", "合成", "做成", "做出", "打造", "作った", "作って", "作成", "クラフト")),
    "name": Verb(("named", "naming", "called it"),
                 ("取名", "命名", "起名", "起了名", "取了名", "取了个名", "起了个名", "取了個名", "起了個名", "名付け",
                  "名前をつけ", "名前を付け")),
}

# A part of a note with one of these words is not about a thing that she did in this visit: a negation, a
# wish, a try, or an earlier time. The verb check skips that part.
NOT_DONE_WORDS = (
    "没", "沒", "不", "未", "想", "要", "打算", "准备", "準備", "下次", "试", "試", "尝", "嘗", "差点", "差點", "上次",
    "之前", "以前", "昨天", "ない", "なかった", "たい", "つもり", "次は", "次に", "次回", "しよう", "ようと", "前回", "この前",
)
NOT_DONE_EN = (
    "not", "n't", "never", "tried", "try", "want", "wanted", "will", "would", "could", "next time", "failed",
    "almost", "last time", "before", "yesterday",
)
