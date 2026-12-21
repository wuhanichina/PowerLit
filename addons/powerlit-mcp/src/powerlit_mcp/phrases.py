"""Small, edition-specific search vocabulary. English phrases and evidence are never rewritten."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable

# Aliases, English literal, and preferred part if the part actually matches the same section and literal.
# Rows are ordered by usefulness to a first-time reader. A definition can name more than one Chinese form.
SOURCES = {
    "10.1038/s41467-021-26355-z": (
        ("储能|电力储能|储能系统", "energy storage", 21),
        (
            "年电量满足率|全年电量满足率|电量满足率|年度电量满足率|全年用电量满足率|按电量计算的可靠性",
            "total annual electricity demand met",
            16,
        ),
        (
            "缺电小时|缺电小时数|缺电时数|缺电时间|缺电时长|年缺电小时数|缺电小时比例",
            "hours of unmet electricity demand",
            25,
        ),
        ("供电可靠性|可靠性|供电可靠性定义|可靠性定义", "reliability", 66),
        ("储能容量|储能规模", "storage capacity", 62),
        ("初始储能状态|储能初始状态|储能初始电量|初始荷电状态", "initial status of storage", 62),
        ("12小时储能|12h储能|储能12小时|十二小时储能", "12 h of storage", 16),
        ("电池储能|蓄电池储能", "battery storage", 61),
        ("供电缺口|电力缺口|缺电比例", "power supply gap", 25),
        ("缺电量|未满足的用电需求|未满足需求", "unmet electricity demand", 25),
        ("长时间缺电|长时缺电|连续缺电|连续供电缺口", "long-duration gaps", 26),
        ("缺电持续曲线|缺电时长曲线", "power supply gap represents", 25),
        ("理想输电|完美输电|无输电约束", "perfect transmission", 6),
        ("资源充裕性|电力充裕性|供电充裕性", "resource adequacy", 29),
        ("风光发电|风光互补|风电和光伏", "solar and wind generation", 45),
        ("风光配比|风光比例|风电光伏配比|风光组合", "mix of solar and wind", 16),
        ("无储能|没有储能|不配置储能", "without storage", 16),
        ("风电|风力发电", "wind power", 0),
        ("容量因子|发电容量因子", "capacity factor", 53),
        ("季节变化|季节性", "seasonal", 0),
        ("过剩发电|多余发电量", "excess generation", 0),
        ("逐时需求|小时用电需求", "hourly demand", 0),
        ("地球物理约束|地理约束", "geophysical constraints", 0),
        ("图2|图二", "Fig. 2", 16),
    ),
    "10.1038/s41467-026-69015-w": (
        ("备用|备用配置|系统备用", "reserves", 66),
        ("净负荷|净需求|净负荷预测|日前净负荷", "net demand", 63),
        ("购入电量|购电量|购电|能量购入|进口电量|输入电量", "imports", 67),
        ("外送电量|外送|出口电量", "exports", 67),
        ("净购入电量|净购入|净平衡|净电量", "net balance", 77),
        ("弃电|弃电量|弃风弃光", "energy curtailment", 77),
        ("上调备用|向上备用|上备用", "upward reserves", 66),
        ("下调备用|向下备用|下备用", "downward reserves", 66),
        ("运行备用|运行备用配置", "operational reserves", 64),
        ("备用容量|备用需求", "reserve capacity", 67),
        ("不平衡电量|电量不平衡|不平衡能量", "energy imbalance", 63),
        ("正负号|外送符号|外送方向", "negative means", 77),
        ("总不平衡量|不平衡总量|总不平衡电量|日均不平衡电量", "total imbalances", 69),
        ("实时电价|实时价格", "real-time prices", 84),
        ("平衡市场|不平衡市场", "imbalance market", 84),
        ("日前概率预测|概率预测", "probabilistic day-ahead", 0),
        ("联合分布|联合概率分布", "joint distribution", 0),
        ("联合预测|联合预测模型", "joint forecasting", 67),
        ("区间评分|区间得分", "interval score", 0),
        ("置信区间|预测置信区间", "confidence intervals", 64),
        ("负荷削减|切负荷|失负荷", "demand shedding", 66),
        ("可再生能源|新能源", "renewable energy", 0),
        ("预测技巧|预测技能", "forecast skill", 9),
        ("预测误差|预测偏差", "forecast errors", 0),
        ("光伏发电|太阳能发电", "solar generation", 0),
        ("电力需求|用电需求", "electricity demand", 0),
        ("图6|图六|图6图注", "Fig. 6", 76),
    ),
    "10.1038/s41467-024-48450-7": (
        ("可靠性|供电可靠性|平均可靠性|系统可靠性", "reliability", 52),
        ("碳价|碳价格|碳价情景", "carbon price", 48),
        (
            "折现投资|投资折现额|折现投资成本|折现后的投资|折现投资额|贴现投资",
            "discounted investment costs",
            51,
        ),
        (
            "需求加权可靠性|需求加权平均可靠性|按需求加权的可靠性|用电需求加权可靠性|负荷加权可靠性",
            "demand-weighted mean reliability",
            52,
        ),
        ("表2|表二|表2标题", "Table 2", 51),
        (
            "投资口径|表2脚注|投资包括什么|投资构成|投资包含哪些费用|投资范围",
            "investment includes",
            53,
        ),
        ("投资|投资额", "investment", 52),
        ("排放|排放量|累计排放|累计排放量|碳排放|二氧化碳排放", "emissions", 52),
        ("碳定价|碳定价政策", "carbon pricing", 49),
        ("离网光伏|离网光伏系统|离网光伏人口占比", "off-grid PV", 41),
        ("缺电惩罚|可靠性惩罚|缺供电惩罚", "reliability penalty", 0),
        ("未满足需求成本|缺供电成本|缺电成本|未满足需求的成本", "cost of unmet demand", 102),
        ("未满足用电需求|未满足的需求|未满足需求", "unmet demand", 102),
        ("电网可靠性|主网可靠性", "grid reliability", 98),
        ("电网延伸|电网扩展", "grid extension", 0),
        ("碳排放强度|电网排放强度|排放强度", "emissions intensity", 0),
        ("柴油机|柴油发电", "diesel", 0),
        ("微网|微电网", "mini-grids", 0),
        ("最低成本|最小成本|低成本路径", "least-cost", 0),
        ("人口分母|覆盖人口|未通电人口|无电人口|4.7亿人|新增供电人口", "470 million", 23),
        ("第三等级|第三级|需求等级3|三级需求", "Tier 3", 52),
        ("需求分级|需求等级|用电等级", "demand tier", 0),
        ("通电|电气化", "electrification", 0),
        ("电力普及|普及供电|全民通电", "universal electricity access", 0),
        ("太阳辐照|太阳能辐照", "solar insolation", 33),
        ("敏感性|灵敏度", "sensitivity", 0),
        ("缺电损失|失负荷成本", "loss of load", 102),
        ("隐含排放|隐含碳排放", "embedded emissions", 107),
    ),
}

HAN = re.compile(r"[\u3400-\u9fff]")
PREFIX = re.compile(
    r"^(?:请问|请帮我|帮我|我想|请|文中的|论文中的|本文中的|原文中的|文中|论文中|本文中|本文的|原文中|原文的|关于|检索一下|查找一下|查一下|检索|查找|搜索|什么是|如何定义|查|找出|找|一下|有关){1,5}"
)
SUFFIX = re.compile(
    r"(?:是什么|是什么意思|是如何定义的|如何定义|怎么定义|的定义|怎么算|怎么计算|如何计算|在哪里|是多少|有什么影响|的含义|的原文|相关段落|的相关段落|的计算方法)$"
)


def key_of(text: str) -> str:
    return re.sub(
        r"\s+",
        "",
        unicodedata.normalize("NFKC", text).casefold().strip(" \t。?!,:“”‘’「」《》"),
    )


def resolve(doi: str, query: str, glossary: dict[str, str]) -> tuple[str, int]:
    """Only map whole, known terms. Unknown questions and English input run as literal queries."""
    if not HAN.search(query):
        return query, 0
    key = key_of(query)
    inner = PREFIX.sub("", key).lstrip(":,").strip("“”‘’「」《》")
    candidates = (key, inner, SUFFIX.sub("", inner))
    rows = SOURCES.get(doi, ())
    for candidate in candidates:
        for aliases, word, prefer in rows:
            if candidate in aliases.split("|"):
                return word, prefer
        if candidate in glossary:
            return glossary[candidate], 0
    return query, 0


def search(
    doi: str, query: str, glossary: dict[str, str], rank: Callable[[str], list[int]], limit: int
):
    """The caller restricts rank() to the chosen edition and section before this function runs."""
    lookup, preferred = resolve(doi, query, glossary)
    found = rank(lookup)
    if preferred and preferred in found:
        found = [preferred] + [v for v in found if v != preferred]
    hints = []
    if not found:
        for labels, phrase, _ in SOURCES.get(doi, ()):
            if phrase.casefold() != lookup.casefold() and rank(phrase):
                hints.append(labels.split("|")[0])
                if len(hints) >= 3:
                    break
    return found[:limit], {"lookup": lookup, "translated": lookup != query, "suggestions": hints}
