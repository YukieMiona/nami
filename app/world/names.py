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
# More things of the real game, for the note of a visit to it (app/world_body_visit.py). A term that is in a table above
# takes its place. The body tells of no animal, so a note that names one of these is not kept. The game has more things, and
# they have more words: what is in no table is not checked, such as a person.
GAME_THINGS: dict[str, Names] = {
    "shelf": Names(("shelf", "shelves", "bookshelf", "bookshelves"), ("书架", "架子"), ("書架", "架子"), ("本棚",)),
    "rug": Names(("rug", "carpet"), ("地毯",), ("地毯",), ("絨毯", "カーペット")),
    "coal_ore": Names(("coal ore",), ("煤矿",), ("煤礦",), ("石炭の鉱石", "石炭鉱石")),
    "seeds": Names(("seed", "wheat seed", "pumpkin seed", "melon seed", "beetroot seed"), ("种子", "小麦种子", "南瓜种子"), ("種子", "小麥種子", "南瓜種子"),
                   ("種子", "小麦の種", "カボチャの種", "かぼちゃの種")),
    "crop": Names(("crop", "wheat", "carrot", "potato", "beetroot"), ("庄稼", "作物"), ("莊稼", "作物"), ("作物",)),
    "fish": Names(("fish", "cod", "salmon"), ("鱼",), ("魚",), ("魚",)),
    "crafting_table": Names(("crafting table",), ("工作台", "合成台"), ("工作台", "工作臺", "工作檯", "合成台", "合成臺"), ("作業台", "クラフト台")),
    "furnace": Names(("furnace",), ("熔炉",), ("熔爐",), ("かまど",)),
    "barrel": Names(("barrel",), ("木桶",), ("木桶",), ("樽",)),
    "cobblestone": Names(("cobblestone", "cobbled"), ("圆石", "鹅卵石"), ("圓石", "鵝卵石"), ("丸石",)),
    "obsidian": Names(("obsidian",), ("黑曜石",), ("黑曜石",), ("黒曜石",)),
    "gravel": Names(("gravel",), ("沙砾", "砾石"), ("沙礫", "礫石"), ("砂利",)),
    "lava": Names(("lava", "magma"), ("岩浆", "熔岩"), ("岩漿", "熔岩"), ("溶岩", "マグマ")),
    "cactus": Names(("cactus", "cacti"), ("仙人掌",), ("仙人掌",), ("サボテン",)),
    "pumpkin": Names(("pumpkin",), ("南瓜",), ("南瓜",), ("カボチャ", "かぼちゃ")),
    "wool": Names(("wool",), ("羊毛",), ("羊毛",), ("羊毛",)),
    "diamond": Names(("diamond",), ("钻石", "颗钻"), ("鑽石", "顆鑽"), ("ダイヤ",)),
    "gold": Names(("gold",), ("金矿", "金锭", "金块", "金子", "黄金"), ("金礦", "金錠", "金塊", "黃金"), ("金鉱石", "金インゴット", "金塊", "黄金")),
    "copper": Names(("copper",), ("铜",), ("銅",), ("銅",)),
    "emerald": Names(("emerald",), ("绿宝石",), ("綠寶石",), ("エメラルド",)),
    "pickaxe": Names(("pickaxe",), ("镐",), ("鎬",), ("ツルハシ",)),
    "axe": Names(("axe",), ("斧",), ("斧",), ("斧",)),
    "sword": Names(("sword",), ("剑",), ("劍",), ("剣",)),
    "shovel": Names(("shovel",), ("铲子", "铁锹"), ("鏟子", "鐵鍬"), ("シャベル",)),
    "animal": Names(("sheep", "cow", "pig", "horse", "duck", "dog", "wolf", "wolves"),
                    ("羊", "奶牛", "小牛", "头牛", "牛群", "猪", "鸭", "匹马", "马儿", "狗", "狼"),
                    ("羊", "乳牛", "小牛", "頭牛", "牛群", "豬", "鴨", "匹馬", "馬兒", "狗", "狼"), ("羊", "牛", "豚", "馬", "アヒル", "犬", "オオカミ")),
    # Not with the other animals: her bag can hold the meat, and that is no sheep.
    "chicken": Names(("chicken",), ("小鸡", "母鸡", "公鸡", "只鸡"), ("小雞", "母雞", "公雞", "隻雞"), ("ニワトリ", "にわとり", "鶏")),
    "monster": Names(("monster", "zombie", "skeleton", "creeper", "spider"), ("怪物", "僵尸", "骷髅", "苦力怕", "蜘蛛"),
                     ("怪物", "殭屍", "骷髏", "苦力怕", "蜘蛛"), ("モンスター", "ゾンビ", "スケルトン", "クリーパー")),
    "villager": Names(("villager",), ("村民",), ("村民",), ("村人",)),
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
