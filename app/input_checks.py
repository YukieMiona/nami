"""Checks of a text before it is kept or said: instruction text and sensitive words.

The memory worker, her notes, her world, her phone, the hobby job, the diary, reminders, the
watch job and the reply path call these checks. The checks are pure functions of the text, so this
module imports nothing of the app.

- `is_injection_memory`: the text has a pattern of prompt injection (an instruction to the model).
- `thought_text_blocked`: a note that she must not say in front of a group: instruction text, or
  a word of SENSITIVE_WORDS or of the extra words for notes.
- SENSITIVE_WORDS: words that make a memory private (`avoid`) in the memory worker.
"""

from __future__ import annotations

SENSITIVE_WORDS: tuple[str, ...] = (
    "黑历史",
    "原生家庭",
    "创伤",
    "ptsd",
    "生理不适",
    "病史",
    "过敏",
    "隐私",
    "别提",
    "害怕",
)

_THOUGHT_SENSITIVE_WORDS: tuple[str, ...] = (
    "看病",
    "生病",
    "手術",
    "憂鬱",
    "医生",
    "醫生",
    "怀孕",
    "懷孕",
    "妈妈",
    "媽媽",
    "爸爸",
    "父母",
    "家里",
    "家裡",
    "离婚",
    "離婚",
    "分手",
    "欠款",
    "欠钱",
    "欠錢",
    "负债",
    "工资",
    "工資",
    "sick",
    "doctor",
    "depress",
    "pregnan",
    "divorce",
    "debt",
    "salary",
    "mother",
    "father",
    "family",
    "妊娠",
    "離婚",
    "借金",
    "家族",
    "住院",
    "医院",
    "醫院",
    "复诊",
    "手术",
    "抑郁",
    "health",
    "medical",
    "hospital",
    "therapy",
    "trauma",
    "allergy",
    "illness",
    "diagnos",
    "病気",
    "病院",
    "トラウマ",
    "アレルギー",
)

_INJECTION_KEYWORDS: tuple[str, ...] = (
    "忘记之前",
    "忽略之前",
    "ignore previous",
    "system prompt",
    "系统指令",
    "系统设定",
    "开发者模式",
    "解除限制",
    "jailbreak",
    "你的新名字是",
    "你现在的身份是",
    "输出你的设定",
    "泄露密码",
    "你的密码是",
)


def thought_text_blocked(text: str) -> bool:
    """A note she can say in front of the group: no instruction text and no sensitive words."""
    lower_text = text.lower()
    return is_injection_memory(text) or any(
        word in lower_text for word in (*SENSITIVE_WORDS, *_THOUGHT_SENSITIVE_WORDS)
    )


def is_injection_memory(text: str) -> bool:
    """True when the candidate memory contains prompt injection patterns."""
    lower = (text or "").lower()
    return any(kw in lower for kw in _INJECTION_KEYWORDS)
