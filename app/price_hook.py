"""Lightweight secondhand digital hardware price estimation hook.

Provides hardware benchmark price ranges, trade pitfalls, and depreciation estimates.
Supports direct /price queries and injects factual price context during model banter.
"""

from __future__ import annotations

import json
import os
import re

from .i18n import normalize_locale

_HARDWARE_BENCHMARKS_EN: dict[str, tuple[str, str]] = {
    # CPU / Platform
    "2950x": ("$110~$150 (CPU only, complete rig $280~$350 depending on motherboard)", "1st/2nd gen Threadripper runs very hot with high power consumption; single-core performance surpassed by modern budget CPUs, suitable for multi-threaded scrap workstations, wide price spread"),
    "x399": ("$100~$140", "HEDT motherboards retain value better than CPUs, but check for aging VRMs and noisy chipset fans"),
    "1950x": ("$70~$100", "1st gen Threadripper, only suitable for budget workstations or collectors"),
    "5600": ("$60~$80", "Extremely popular budget CPU with high market liquidity"),
    "5800x3d": ("$200~$240", "End-game gaming CPU for AM4 platform, holds value exceptionally well"),
    "12400": ("$70~$90", "Popular mainstream budget CPU, iGPU version costs $10~$15 more"),
    "13600k": ("$200~$230", "Balanced performance, check for degradation risks and stability"),
    # GPU / Graphics Card
    "1080": ("$80~$100 (Flagships like ROG ~$105)", "Aging GPU from 2016 with heavy mining history, dried thermal paste common, inspect carefully for hidden defects"),
    "1080ti": ("$115~$145", "Legendary GPU but high power draw and heat, beware of VRAM and power delivery aging"),
    "1060": ("$35~$55 (6GB ~$50, 3GB ~$35)", "Classic budget GPU with transparent pricing, watch out for fake cards and heavy internet cafe wear"),
    "2060": ("$95~$120", "Entry ray-tracing GPU, high risk of refurbished mining cards"),
    "3060": ("$170~$210", "Mainstream card, beware of mining cards and replaced VRAM modules on secondhand markets"),
    "3080": ("$300~$380", "Heavy crypto mining card, always perform stress test to check junction and memory temperatures"),
    "4060": ("$240~$280", "Modern energy-efficient 1080p GPU, low mining risk, modest secondhand depreciation"),
    # Memory / Storage
    "ddr4 3200": ("Single 16GB ~$20~$25, 32GB kit ~$40~$50", "DDR4 is very affordable, high compatibility across older systems, minimal brand premium"),
    "ddr5 6000": ("32GB kit ~$70~$100", "Mainstream sweet-spot frequency, SK Hynix A-die/M-die chips hold higher value"),
}
# Reference price ranges (CNY) and pitfalls for common hardware.
_HARDWARE_BENCHMARKS: dict[str, tuple[str, str]] = {
    # CPU / platform
    "2950x": ("800~1100 元（单 CPU，整机视主板成色 2000~2500 元）", "一代/二代线程撕裂者发热与功耗极高，单核性能已被新锐家用 U 碾压，适合多开工作站捡垃圾，二手挂价与成交价差距大"),
    "x399": ("700~1000 元", "HEDT 特殊主板通常比 CPU 本身保值，但供电老化和风扇噪音需注意"),
    "1950x": ("500~700 元", "初代撕裂者，仅适合多线程收藏或极低成本工作站"),
    "5600": ("450~550 元", "主流千元神 U，流通性极高"),
    "5800x3d": ("1400~1700 元", "AM4 游戏毕业 U，极其保值"),
    "12400": ("500~650 元", "主流平民神 U，带核显版稍贵 80~100 元"),
    "13600k": ("1400~1600 元", "性能均衡，注意缩缸风险与体质"),
    # GPU
    "1080": ("550~700 元（旗舰如 ROG 约 650~750 元）", "年代久远（2016年），矿潮重度参与者，硅脂大多干涸，购买/出二手需防暗病"),
    "1080ti": ("800~1000 元", "传奇神卡但功耗发热极大，需格外关注供电与显存虚焊风险"),
    "1060": ("250~380 元（6G 版约 350 元，3G 版约 250 元）", "钉子户卡，价格透明，假卡与网吧淘汰卡较多"),
    "2060": ("650~850 元", "光追门槛卡，翻新卡重灾区"),
    "3060": ("1200~1500 元", "甜品卡，二手必须注意避开矿卡和翻新显存"),
    "3080": ("2200~2700 元", "矿潮主力，买前务必烤机看结温与显存温度"),
    "4060": ("1700~2000 元", "功耗低、架构新，相对省心，二手跌幅有限"),
    # Memory / storage
    "ddr4 3200": ("单条 16G 约 130~160 元，套条 32G 约 280~350 元", "DDR4 处于白菜价区间，普条金条溢价极小，品牌仅带来少量保值"),
    "ddr5 6000": ("套条 32G 约 500~700 元", "主流起步甜品频率，海力士 A-die/M-die 颗粒更值钱"),
}

_ESTIMATE_PATTERNS = re.compile(
    r"(?:估个价|估价|值多少|多少钱|能卖多少|出二手|收一个|挂多少|二手行情|报价"
    r"|\b(?:how much|worth|price check|cost|estimate|quotation|secondhand price)\b)",
    re.IGNORECASE,
)


def match_hardware_benchmarks(text: str, locale: str | None = None) -> list[tuple[str, str, str]]:
    """Scan input text for hardware keywords and return [(hardware, price_range, tips)]."""
    if not text:
        return []

    loc = normalize_locale(locale)
    is_en = loc == "en"
    base_table = _HARDWARE_BENCHMARKS_EN if is_en else _HARDWARE_BENCHMARKS
    active_benchmarks = dict(base_table)
    raw_override = os.environ.get("HARDWARE_BENCHMARKS_JSON", "").strip()
    if raw_override:
        try:
            extra = json.loads(raw_override)
            if isinstance(extra, dict):
                for k, v in extra.items():
                    clean_k = str(k).strip().lower()
                    if clean_k and isinstance(v, (list, tuple)) and len(v) == 2:
                        active_benchmarks[clean_k] = (str(v[0]), str(v[1]))
        except Exception:
            pass
    sorted_benchmarks = sorted(
        active_benchmarks.items(),
        key=lambda item: len(item[0]),
        reverse=True,
    )
    matches: list[tuple[str, str, str]] = []
    occupied_spans: list[tuple[int, int]] = []

    for hw, (price_range, tips) in sorted_benchmarks:
        # Accept common series prefixes (gtx1080) and speed/size units (3200mhz), but do not
        # let a longer number match a shorter model (56000 must not match 5600).
        left = r"(?<![0-9])" if hw[0].isdigit() else r"(?<![a-z0-9])"
        right = r"(?![0-9])" if hw[-1].isdigit() else r"(?![a-z0-9])"
        pattern = re.compile(
            left + re.escape(hw) + right,
            re.IGNORECASE,
        )
        matched = False
        for m in pattern.finditer(text):
            start, end = m.span()
            if any(start < occ_end and end > occ_start for occ_start, occ_end in occupied_spans):
                continue
            occupied_spans.append((start, end))
            matched = True

        if matched:
            matches.append((hw.upper(), price_range, tips))

    return matches


def is_asking_price(text: str) -> bool:
    """Determine whether the message clearly contains secondhand valuation or price check intent."""
    if not text:
        return False
    return bool(_ESTIMATE_PATTERNS.search(text))


def format_price_context(matches: list[tuple[str, str, str]], locale: str | None = None) -> str:
    """Format matched hardware price benchmarks as factual background prompt for the LLM."""
    if not matches:
        return ""
    loc = normalize_locale(locale)
    if loc == "en":
        lines = ["[Secondhand Hardware Price Context (Real-Time Trade Benchmarks)]"]
        for hw, pr, tips in matches:
            lines.append(f"- {hw}: Reference {pr}. Notes: {tips}")
        lines.append("(You can reference the above price brackets if pricing advice is relevant; keep your tone objective and helpful.)")
        return "\n".join(lines)

    lines = ["【小鲸数码二手行情参考（据真实交易大盘）】"]
    for hw, pr, tips in matches:
        lines.append(f"- {hw}：基准行情 {pr}。注意：{tips}")
    lines.append("（你在回复时可以参考上述价格区间给出客观调侃或建议，别报太离谱的虚价。）")
    return "\n".join(lines)
