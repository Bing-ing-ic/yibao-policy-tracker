# -*- coding: utf-8 -*-
"""政策解读：本地规则抽取为主，配置大模型后自动补充 / 升级为 LLM 解读。"""
import json
import os
import re
import time
import requests

from . import config, database

# 本轮进程内 LLM 计数：_llm_called 为成功解读条数，_llm_attempted 为已发起尝试条数（含失败），
# _llm_called_by_level 按政策层级统计成功条数，配合分层配额（市级优先）。
_llm_called = 0
_llm_attempted = 0
_llm_called_by_level = {}
_last_llm_error = None
# model -> 冷却截止时间；仅在当前进程/单次流水线内生效。
_model_cooldown_until = {}

# ------------------------------------------------------------ 主题词典
TOPIC_DICT = [
    ("药品目录/用药保障", ["药品目录", "用药保障", "中成药", "生物制品", "创新药", "集采中选药品", "用药"]),
    ("医用耗材", ["医用耗材", "耗材分类", "耗材编码", "植入材料", "口腔种植体", "托槽"]),
    ("医疗服务价格/项目", ["医疗服务价格", "诊疗项目", "立项指南", "诊查", "价格项目"]),
    ("DRG/DIP 付费", ["按病种付费", "按病组", "病种分值", "DRG", "DIP", "分组方案", "清算"]),
    ("长期护理保险", ["长期护理", "长护险", "失能", "护理保险"]),
    ("生育保险", ["生育", "产前检查", "生育津贴"]),
    ("异地就医", ["异地就医", "异地直接结算", "跨省", "省内异地"]),
    ("个人账户共济", ["个人账户", "家庭共济", "个账", "共济"]),
    ("定点机构管理", ["定点医药机构", "定点医疗机构", "定点零售药店", "协议管理", "定点管理"]),
    ("基金监管/智能审核", ["基金监管", "智能监管", "两库", "欺诈骗保", "智能审核", "基金安全", "纠正医药购销"]),
    ("医疗救助/困难群众", ["医疗救助", "困难群众", "低保", "脱贫人口", "资助参保"]),
    ("参保缴费", ["参保", "缴费", "居民医保", "职工医保", "灵活就业", "新就业形态"]),
    ("基层医疗卫生", ["基层医疗卫生", "乡镇卫生院", "社区卫生", "村卫生室", "基层医疗", "家庭医生"]),
    ("门诊统筹/慢特病", ["门诊统筹", "门诊慢特病", "慢特病", "门诊报销", "双通道"]),
    ("医保经办/政务服务", ["经办", "政务服务事项", "办事指南", "清单", "结算服务", "医疗保障经办"]),
    ("数字医保/信息平台", ["信息平台", "接口规范", "医保信息系统", "小程序", "云端", "索引码"]),
]

APPLICABLE_RULES = [
    ("基层医疗卫生机构", ["乡镇卫生院", "社区卫生服务", "村卫生室", "基层医疗卫生", "基层医疗"]),
    ("定点医疗机构", ["定点医疗机构", "医疗机构", "医院", "诊所"]),
    ("定点零售药店", ["定点零售药店", "零售药店", "药店"]),
    ("参保人员（职工/居民）", ["参保人员", "参保群众", "职工", "居民", "灵活就业", "新就业形态"]),
    ("困难群体", ["困难群众", "低保", "脱贫人口", "救助对象"]),
    ("医保经办机构", ["医保局", "经办机构", "医保经办"]),
]

# 基层影响固定 8 维度（与前端矩阵一一对应）；other 兜底不参与关键词命中
IMPACT_DIMENSIONS = [
    ("门诊统筹与慢病", ["门诊统筹", "慢特病", "门诊报销", "双通道", "普通门诊", "门诊待遇"]),
    ("住院与DRG/DIP结算", ["住院", "DRG", "DIP", "病种", "分值", "清算", "按病种", "床旁结算"]),
    ("药品目录与集采配备", ["药品目录", "集采", "中选", "药品", "耗材", "配备", "用药", "采购"]),
    ("医保结算与系统操作", ["结算", "报销", "支付", "经办", "备案", "个人账户", "共济", "参保登记", "异地就医"]),
    ("考核与违规风险", ["监管", "违规", "处罚", "追责", "考核", "协议管理", "欺诈骗保", "风控", "稽核", "追回"]),
    ("信息化与数据上报", ["信息平台", "信息系统", "接口", "数据", "上报", "编码", "小程序", "云端", "索引码"]),
    ("人员与培训", ["培训", "队伍", "人员", "宣传", "告知", "政策解读"]),
    ("其他影响", []),
]

IMPACT_LEVELS = ("高", "中", "低", "未涉及")

# 与乡镇卫生院日常关联度低的事项（降权）
LOW_RELEVANCE = ["遴选公务员", "面试", "大赛", "获奖名单", "公示名单", "网站升级", "平台升级维护", "小程序登录", "答疑", "筹备公告"]

# 人事招聘 / 工会活动 / 赛事等非医保业务条目：采集阶段直接跳过（不抓详情、不调模型）。
# 注意不能单用“遴选/比赛/竞赛”，否则会误杀“定点机构遴选、病种遴选、长护险机构遴选”等核心业务。
NON_POLICY_TITLE_KEYWORDS = [
    # 人事招聘
    "公务员遴选", "公开遴选", "遴选公务员", "事业单位招聘", "事业单位公开招聘",
    "公益性岗位招聘", "公开招聘", "招聘公告",
    # 工会 / 党建 / 文体活动
    "工会", "团建", "运动会", "趣味运动", "文艺汇演", "联欢", "主题党日", "党建活动",
    "演讲比赛", "知识竞赛", "征文活动", "摄影比赛",
    # 赛事（含各类大赛、竞赛、比赛、赛事）
    "大赛", "竞赛", "比赛", "赛事",
]


def is_non_policy_title(title: str) -> bool:
    """标题是否属于人事/活动/赛事等非医保条目（用于列表采集阶段硬过滤）。"""
    t = title or ""
    return any(k in t for k in NON_POLICY_TITLE_KEYWORDS)

# ---- 解读质量清洗：占位值 / 口号 / 泛化风险 / 无数字标准 ----
# 要素 value 为占位（原文确无信息）时整条剔除
_PLACEHOLDER_VAL = re.compile(r"^(无|暂无|无具体|无相关|无明确|待定|暂无数据|未明确|未规定|未列明|未提供|根据实际|视情况|视实际|按实际|结合实际|N/?A|—|–|-|不适用|具体时限未明确|无具体数字|无具体规定)$", re.I)
# 动作口号：无具体对象/事项的泛化表述
_ACTION_SLOGAN = re.compile(r"^(加强领导|提高认识|加强培训|培训工作人员|做好宣传|加强管理|规范管理|提升(服务|质效|能力)|落实责任|完善制度|关注政策修订动态|关注动态|关注评审结果|关注定点变动|加强沟通|做好日常工作|提高服务质量|提升服务质效|规范服务|加强医保基金使用管理)$")
# 风险：真正的处罚/处理动词 vs 单纯禁止措辞 vs 泛化担忧
_RISK_PENALTY = re.compile(r"追回|退回|拒付|扣除|处罚|追责|罚款|骗保|解除协议|暂停协议|取消定点|扣款|追缴|记入诚信|列入失信|移送司法")
_RISK_FORBID = re.compile(r"不得|禁止|严禁")
_RISK_VAGUE = re.compile(r"不当|不规范|不到位|风险|隐患|不按规定|违规使用|违规行为")
# 标准条目必须含数字与计量单位
_STD_NUM = re.compile(r"\d+\s*(%|％|元|万元|岁|年|日|月|级|档|倍|起付线|封顶线|限额|比例|标准|次|人)")
# 要点过短/纯标签词
_POINT_MIN = 8

# 正文尾部常见噪声（附件清单、联系方式、二维码说明）
_TAIL_NOISE = re.compile(r"(附件[一二三四五六七八九十\d]*[：:].*|电子邮箱[：:].*|通讯地址[：:].*|邮编[：:].*|扫一扫|手机打[开印]|二维码|网站地图|主办单位|承办单位)$")


def _prep_content(content, limit=2000):
    """喂给大模型前的轻度清洗：折叠空白、去尾部噪声行，按字数截断。"""
    if not content:
        return ""
    lines = []
    for ln in content.splitlines():
        ln = re.sub(r"\s+", " ", ln).strip()
        if not ln:
            continue
        if _TAIL_NOISE.search(ln):
            continue
        lines.append(ln)
    text = "\n".join(lines)
    return text[:limit]


_EFF_RE = re.compile(r"自?\s*(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*起(?:施行|执行|实施|执行)")
_DATE_RE = re.compile(r"(20\d{2})年(\d{1,2})月(\d{1,2})日")


def _match_topics(text):
    tags = []
    for topic, kws in TOPIC_DICT:
        if any(k in text for k in kws):
            tags.append(topic)
    return tags


def _align_topics(tags):
    """把模型自造标签对齐到标准主题词典；精确命中保留，模糊命中映射，其余剔除。"""
    out = []
    for t in tags or []:
        t = str(t).strip()
        if not t:
            continue
        if any(t == topic for topic, _ in TOPIC_DICT):
            if t not in out:
                out.append(t)
            continue
        for topic, kws in TOPIC_DICT:
            if any(k in t or t in k for k in kws):
                if topic not in out:
                    out.append(topic)
                break
    return out[:5]


def _match_applicable(text):
    out = []
    for name, kws in APPLICABLE_RULES:
        if any(k in text for k in kws):
            out.append(name)
    return out


def _extract_effective_date(text):
    m = _EFF_RE.search(text)
    if m:
        y, mo, d = m.groups()
        return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
    return None


def _policy_type(title, text):
    blob = title + " " + text
    if re.search(r"解读|说明|问答|答问", blob):
        return "政策解读"
    if re.search(r"办法|规定|规程|规则|条例", blob):
        return "管理办法"
    if re.search(r"细则|实施方案|方案|通知", blob) and not re.search(r"公示|公告", blob):
        return "实施细则"
    if re.search(r"目录|清单|名录", blob):
        return "目录清单"
    if re.search(r"公示|公告|通报|名单", blob):
        return "公示公告"
    return "规范性文件"


def _validity(title, text):
    blob = title + " " + text
    if re.search(r"已废止|被废止|失效|停止执行|不再执行|予以废止", blob):
        return "已废止"
    if re.search(r"征求意见", blob):
        return "征求意见"
    if re.search(r"试行|暂行", blob):
        return "试行中"
    return "现行有效"


def _extract_standards(text):
    """抽待遇/支付标准句：须含具体数字与计量单位（比例/金额/限额/起付封顶等）。"""
    out = []
    for s in re.split(r"[。；;\n]", text):
        s = s.strip()
        if len(s) < 8:
            continue
        if _STD_NUM.search(s) and re.search(r"起付线|封顶线|报销比例|限额|标准|支付类别|补助|津贴|筹资|缴费|报销|支付", s):
            if s not in out:
                out.append(s[:120])
    return out[:5]


def _extract_risks(text):
    """抽合规约束/禁止/违规后果句。"""
    out = []
    for s in re.split(r"[。；;\n]", text):
        s = s.strip()
        if 8 <= len(s) <= 120 and re.search(r"不得|禁止|严禁|违规|追回|退回|处罚|追责|不得骗|骗保|扣除|拒付", s):
            if s not in out:
                out.append(s[:120])
    return out[:5]


def _extract_points(text, limit=5):
    sentences = re.split(r"[。；;\n]", text)
    keep = []
    verbs = ("应当", "须", "负责", "规范", "提高", "调整", "落实", "推进", "明确", "统一", "建立", "完善", "做好", "加强", "支持")
    for s in sentences:
        s = s.strip()
        if 8 <= len(s) <= 120 and any(v in s for v in verbs):
            if s not in keep:
                keep.append(s)
        if len(keep) >= limit:
            break
    return keep


def _relevance(title, text, topics):
    score = 30  # 基础分：医保政策对基层均有参考价值
    blob = title + text
    if any(k in blob for k in ["乡镇卫生院", "社区卫生服务", "村卫生室", "基层医疗卫生", "基层医疗"]):
        score += 35
    if any(k in blob for k in ["医疗服务价格", "诊疗项目", "医保支付", "报销", "门诊统筹", "慢特病", "支付类别"]):
        score += 20
    if any(k in blob for k in ["定点医药机构", "定点医疗机构", "协议管理", "定点管理"]):
        score += 12
    if any(k in blob for k in ["药品目录", "医用耗材", "集采"]):
        score += 8
    if any(k in blob for k in ["长期护理", "生育", "医疗救助", "异地就医", "个人账户"]):
        score += 8
    if any(k in blob for k in ["基金监管", "智能审核", "智能监管"]):
        score += 8
    if any(k in blob for k in LOW_RELEVANCE):
        score -= 35
    return max(0, min(100, score))


def _rule_matrix(text):
    """规则粗判 8 维度：命中关键词记“中”，否则显式标未涉及。"""
    matrix, hit = [], 0
    for dim, kws in IMPACT_DIMENSIONS:
        if not kws:
            matrix.append({"dimension": dim, "level": "未涉及", "note": "该维度未提及"})
            continue
        if any(k in text for k in kws):
            matrix.append({"dimension": dim, "level": "中", "note": ""})
            hit += 1
        else:
            matrix.append({"dimension": dim, "level": "未涉及", "note": "该维度未提及"})
    return matrix, hit


def _rule_parent_basis(level, title):
    if level == "national":
        return "顶层政策文件，作为全省、全市医保执行的上位依据。"
    if level == "provincial":
        return "省级政策文件，承接国家顶层制度，指导市级落地执行。"
    if level == "municipal":
        return "市级落地执行文件，承接国家、省级政策要求。"
    return "政策层级待核验，未建立明确上位关联。"


def _extract_key_data(text):
    """抽原文含数字与单位的关键数据短句（比例/金额/日期/数量等）。"""
    out = []
    for s in re.split(r"[。；;\n]", text):
        s = s.strip()
        if 4 <= len(s) <= 60 and _STD_NUM.search(s):
            if s not in out:
                out.append(s)
        if len(out) >= 5:
            break
    return out


def _rule_analyze(title, doc_no, publish_date, content, level=None):
    blob = f"{title}\n{content}"
    topics = _match_topics(blob)
    applicable = _match_applicable(blob)
    eff = _extract_effective_date(content)
    points = _extract_points(content)
    rel = _relevance(title, content, topics)

    # 规则摘要：取首段目的句 + 要点；剥掉“各省/各州…：”呼告前缀
    first = re.split(r"[。；\n]", content)
    purpose = next((s.strip() for s in first if len(s.strip()) > 15), "")
    purpose = re.sub(r"^[^：:，,；;]{2,30}[：:]", "", purpose).strip()
    summary = purpose[:160]
    if points:
        summary += " " + "；".join(points[:2])[:160]

    if rel >= 70:
        note = "与乡镇卫生院业务高度相关，建议重点研读并对照执行。"
    elif rel >= 45:
        note = "与基层医保经办、诊疗或结算有一定关联，建议了解掌握。"
    else:
        note = "多为宏观/专项事项或内部事务，作为背景了解即可。"

    matrix, hit = _rule_matrix(blob)
    if hit == 0:
        impact_level = "未涉及"
    elif rel >= 70:
        impact_level = "高"
    elif rel >= 45:
        impact_level = "中"
    else:
        impact_level = "低"

    return {
        "keywords": [k for _, kws in TOPIC_DICT for k in kws if k in blob][:12],
        "topic_tags": topics,
        "applicable_to": applicable,
        "effective_date": eff,
        "relevance": rel,
        "relevance_note": note,
        "key_points": points,
        "ai_summary": summary[:300],
        "ai_type": "rule",
        "policy_type": _policy_type(title, content),
        "validity": _validity(title, content),
        "core_elements": [],
        "actions": [],
        "risks": _extract_risks(content),
        "standards": _extract_standards(content),
        "impact_level": impact_level,
        "impact_matrix": matrix,
        "parent_basis": _rule_parent_basis(level, title),
        "city_impact": "",
        "key_data": _extract_key_data(content),
    }


# ------------------------------------------------------------ 大模型预留
def _dedup(seq):
    out = []
    for x in seq:
        if x and x not in out:
            out.append(x)
    return out


def _dict_to_text(e):
    """把模型偶发返回的对象/数组元素转成干净中文文本，避免出现 Python repr。"""
    if e is None:
        return ""
    if isinstance(e, str):
        return e.strip()
    if isinstance(e, (list, tuple)):
        return "；".join(
            text for item in e
            if (text := _dict_to_text(item))
        )
    if not isinstance(e, dict):
        return str(e).strip()
    single = next((e[k] for k in ("text", "内容", "value", "what", "事项", "动作", "风险", "标准", "说明", "摘要") if e.get(k)), None)
    if single is not None:
        return str(single).strip()
    who = next((e[k] for k in ("who", "主体", "对象", "适用对象") if e.get(k)), None)
    what = next((e[k] for k in ("what", "事项", "动作", "内容", "要求", "标准") if e.get(k)), None)
    if who and what:
        return f"{who}：{what}".strip("：")
    parts = [f"{k}：{v}" for k, v in e.items() if v]
    return "；".join(parts).strip()


def _match_dim(name):
    name = str(name or "").strip()
    for dim, _ in IMPACT_DIMENSIONS:
        if name == dim or name in dim or dim in name:
            return dim
    return None


def _norm_matrix(parsed):
    """把模型输出归一到固定 8 维度；分级枚举校验，未涉及显式标注；缺维度补齐。"""
    by_dim = {}
    raw = parsed.get("impact_matrix")
    if isinstance(raw, list):
        for e in raw:
            if not isinstance(e, dict):
                continue
            dim = _match_dim(e.get("dimension"))
            if not dim or dim in by_dim:
                continue
            lv = str(e.get("level") or "").strip()
            note = str(e.get("note") or "").strip()
            if lv not in IMPACT_LEVELS:
                lv = "未涉及"
            if lv == "未涉及":
                note = "该维度未提及"
            by_dim[dim] = {"dimension": dim, "level": lv, "note": note}
    matrix = []
    for dim, _ in IMPACT_DIMENSIONS:
        matrix.append(by_dim.get(dim, {"dimension": dim, "level": "未涉及", "note": "该维度未提及"}))
    parsed["impact_matrix"] = matrix

    lv = str(parsed.get("impact_level") or "").strip()
    parsed["impact_level"] = lv if lv in IMPACT_LEVELS else "未涉及"
    parsed["parent_basis"] = str(parsed.get("parent_basis") or "").strip()
    parsed["city_impact"] = str(parsed.get("city_impact") or "").strip()
    kd = parsed.get("key_data")
    if not isinstance(kd, list):
        kd = []
    parsed["key_data"] = [t for t in (_dict_to_text(x) for x in kd) if t]
    return parsed


def _sanitize_llm(parsed, content):
    """对大模型输出做质量兜底：剔除占位要素、口号动作、泛化风险、无数字标准与过短要点。"""
    def keep_std(s):
        return len(s) >= 6 and bool(_STD_NUM.search(s))

    def keep_risk(s):
        if len(s) < 8:
            return False
        penalty = bool(_RISK_PENALTY.search(s))
        forbid = bool(_RISK_FORBID.search(s))
        vague = bool(_RISK_VAGUE.search(s))
        # 只有泛化担忧、没有具体处罚/处理动作 → 不算红线
        if vague and not penalty:
            return False
        return penalty or forbid

    def keep_action(s):
        return len(s) >= 8 and not _ACTION_SLOGAN.match(s.strip())

    def keep_point(s):
        return len(s) >= _POINT_MIN and not _ACTION_SLOGAN.match(s.strip())

    parsed["standards"] = [s for s in parsed.get("standards", []) if keep_std(str(s))]
    parsed["risks"] = [s for s in parsed.get("risks", []) if keep_risk(str(s))]
    parsed["actions"] = _dedup([s for s in parsed.get("actions", []) if keep_action(str(s))])
    parsed["key_points"] = _dedup([s for s in parsed.get("key_points", []) if keep_point(str(s))])

    elems = []
    for e in parsed.get("core_elements", []):
        if not isinstance(e, dict):
            continue
        label, value = str(e.get("label") or "").strip(), str(e.get("value") or "").strip()
        if label and value and len(value) >= 2 and not _PLACEHOLDER_VAL.match(value):
            elems.append({"label": label, "value": value})
    parsed["core_elements"] = elems

    parsed["topic_tags"] = _dedup(parsed.get("topic_tags", []))
    parsed["applicable_to"] = _dedup(parsed.get("applicable_to", []))

    # 摘要过短/空泛时置空，交由 analyze 用规则目的句兜底
    summary = str(parsed.get("ai_summary") or parsed.get("summary") or "").strip()
    if len(summary) < 25:
        summary = ""
    parsed["ai_summary"] = summary
    _norm_matrix(parsed)
    return parsed


# 旧版无日期别名统一升级；带日期的历史模型 ID（如 glm-4-flash-250414）保持不变。
LEGACY_LLM_MODELS = {
    "glm-4-flash": "glm-4.7-flash",
}


class LLMCallError(RuntimeError):
    def __init__(self, message, status=None, code=None, retryable=False, body=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable
        self.body = body


def _normalize_model(model):
    model = (model or "").strip()
    return LEGACY_LLM_MODELS.get(model, model)


def _model_candidates(model):
    """主模型优先；备用模型保留原始 ID，避免旧别名归一后把备用模型也映射成同一型号。"""
    primary = _normalize_model(model)
    candidates = [primary] if primary else []
    raw = getattr(config, "LLM_FALLBACK_MODELS", "") or ""
    for item in raw.split(","):
        candidate = item.strip()
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    return candidates


def _llm_creds():
    return (
        (database.get_setting("llm_base_url", "") or config.LLM_BASE_URL).strip(),
        (database.get_setting("llm_api_key", "") or config.LLM_API_KEY).strip(),
        _normalize_model(database.get_setting("llm_model", "") or config.LLM_MODEL),
    )


def _record_llm_error(stage, exc):
    global _last_llm_error
    _last_llm_error = {
        "at": time.time(),
        "stage": stage,
        "error": str(exc)[:500],
        "status": getattr(exc, "status", None),
        "code": getattr(exc, "code", None),
    }


def get_last_llm_error():
    return dict(_last_llm_error) if _last_llm_error else None


def _model_is_available(model, now=None):
    now = time.time() if now is None else now
    return _model_cooldown_until.get(model, 0) <= now


def _mark_model_unavailable(model, cooldown=None):
    seconds = config.LLM_MODEL_COOLDOWN if cooldown is None else cooldown
    if seconds > 0:
        _model_cooldown_until[model] = time.time() + seconds


def _clear_model_cooldown(model):
    _model_cooldown_until.pop(model, None)


def _parse_error_response(r):
    status = getattr(r, "status_code", None)
    code = None
    message = ""
    try:
        data = r.json()
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            code = err.get("code")
            message = str(err.get("message") or "")
        elif isinstance(data, dict):
            message = str(data.get("message") or data.get("detail") or "")
    except Exception:
        message = getattr(r, "text", "") or ""
    message = message.strip()[:500]
    if not message:
        message = f"HTTP {status}"
    return status, code, message


def _is_retryable_status(status):
    return status in {408, 409, 429} or (isinstance(status, int) and status >= 500)


def _post_chat(url, headers, payload, retries=2, timeout=None):
    """聊天接口请求：仅对网络错误、超时、408/409/429/5xx 退避重试；401/400/404 等不重复打接口。"""
    last = None
    for attempt in range(max(1, retries)):
        try:
            r = requests.post(
                url, headers=headers, json=payload,
                timeout=timeout or config.LLM_TIMEOUT,
            )
            if r.status_code >= 400:
                status, code, message = _parse_error_response(r)
                raise LLMCallError(
                    f"HTTP {status} {code or ''} {message}".strip(),
                    status=status,
                    code=code,
                    retryable=_is_retryable_status(status),
                    body=message,
                )
            return r
        except LLMCallError as e:
            last = e
            if not e.retryable or attempt == retries - 1:
                raise
        except requests.RequestException as e:
            last = e
            if attempt == retries - 1:
                raise
        time.sleep(1.5 * (attempt + 1))
    raise last


def _chat_payload(model, messages, temperature, json_mode, max_tokens=None):
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens or config.LLM_MAX_TOKENS,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    return payload


def _is_json_mode_unsupported(exc):
    if not isinstance(exc, LLMCallError) or exc.status != 400:
        return False
    text = (exc.body or str(exc)).lower()
    return any(token in text for token in (
        "response_format", "json_object", "json mode", "json 模式", "结构化输出"
    ))


def _should_try_next_model(exc):
    """限流、超时、服务端错误、模型不存在/无权限时切换备用模型；401 等密钥错误不切换。"""
    if isinstance(exc, requests.RequestException):
        return True
    if not isinstance(exc, LLMCallError):
        return False
    if exc.status in {408, 409, 429} or (isinstance(exc.status, int) and exc.status >= 500):
        return True
    if exc.status in {403, 404}:
        return True
    if exc.status == 400:
        text = (exc.body or str(exc)).lower()
        return any(token in text for token in (
            "model", "模型", "not found", "不存在", "无权", "无权限",
            "访问量过大", "rate limit", "too many requests",
        ))
    return False


def test_llm_connection(base_url=None, api_key=None, model=None, timeout=None):
    """供后台“测试连接”使用：不抛异常，不回显密钥；先测 JSON 模式，参数不支持时降级普通文本。"""
    base = (base_url or database.get_setting("llm_base_url", "") or config.LLM_BASE_URL).strip().rstrip("/")
    key = (api_key or database.get_setting("llm_api_key", "") or config.LLM_API_KEY).strip()
    requested_model = _normalize_model(model or database.get_setting("llm_model", "") or config.LLM_MODEL)
    candidates = _model_candidates(requested_model)
    if not base or not key:
        return {
            "ok": False,
            "code": "missing_config",
            "message": "未配置接口地址或 API Key",
            "model": requested_model,
        }

    url = f"{base}/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    messages = [
        {"role": "system", "content": "你是连通性测试助手，只输出 JSON。"},
        {"role": "user", "content": '请返回 {"ok":true,"message":"pong"}，不要输出其他内容。'},
    ]
    started = time.time()
    last_error = None
    used_json_mode = False
    used_model = requested_model

    for candidate in candidates:
        used_model = candidate
        try_next_model = False
        for json_mode in (True, False):
            used_json_mode = json_mode
            payload = _chat_payload(candidate, messages, 0, json_mode, max_tokens=256)
            try:
                r = _post_chat(url, headers, payload, retries=1, timeout=timeout)
                elapsed_ms = round((time.time() - started) * 1000)
                data = r.json()
                content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
                return {
                    "ok": True,
                    "status": r.status_code,
                    "model": data.get("model") or candidate,
                    "requested_model": requested_model,
                    "fallback_used": candidate != requested_model,
                    "reply": str(content or "")[:300],
                    "elapsed_ms": elapsed_ms,
                    "json_mode": json_mode,
                    "usage": data.get("usage") or {},
                }
            except Exception as e:
                last_error = e
                if json_mode and _is_json_mode_unsupported(e):
                    continue
                if _should_try_next_model(e):
                    try_next_model = True
                    break
                break
        if not try_next_model:
            break

    elapsed_ms = round((time.time() - started) * 1000)
    status = getattr(last_error, "status", None)
    code = getattr(last_error, "code", None)
    message = str(last_error)[:500] if last_error else "未知错误"
    _record_llm_error("connection_test", last_error)
    return {
        "ok": False,
        "status": status,
        "code": code,
        "message": message,
        "model": used_model,
        "requested_model": requested_model,
        "fallback_used": used_model != requested_model,
        "elapsed_ms": elapsed_ms,
        "json_mode": used_json_mode,
        "retryable": getattr(last_error, "retryable", False),
    }


def _chat_json_with_fallback(messages, temperature=0.2, max_tokens=None, stage="chat_json"):
    """按主模型、备用模型和 JSON 模式依次尝试；成功返回 (dict, model)，失败返回 (None, None)。"""
    base, key, primary_model = _llm_creds()
    if not base or not key:
        return None, None
    url = f"{base.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    last_error = None
    skipped_cooldown = False

    for candidate in _model_candidates(primary_model):
        if not _model_is_available(candidate):
            skipped_cooldown = True
            print(f"[LLM] 模型 {candidate} 处于冷却期，本次直接尝试备用模型")
            continue
        for use_json in (True, False):
            payload = _chat_payload(candidate, messages, temperature, use_json, max_tokens=max_tokens)
            try:
                r = _post_chat(url, headers, payload)
                data = r.json()["choices"][0]["message"]["content"]
                _clear_model_cooldown(candidate)
                return json.loads(data), candidate
            except Exception as e:
                last_error = e
                if use_json and (
                    _is_json_mode_unsupported(e)
                    or isinstance(e, (json.JSONDecodeError, KeyError))
                ):
                    continue
                if _should_try_next_model(e):
                    _mark_model_unavailable(candidate)
                    print(f"[LLM] 模型 {candidate} 暂不可用，尝试备用模型：{e!r}")
                    break
                _record_llm_error(stage, e)
                print(f"[LLM] 调用失败，回退规则：{e!r}")
                return None, candidate

    if last_error is not None:
        _record_llm_error(stage, last_error)
        print(f"[LLM] 所有模型均调用失败，回退规则：{last_error!r}")
    elif skipped_cooldown:
        print("[LLM] 所有候选模型均在冷却期，本次回退规则解读")
    return None, None


def llm_chat_json(system, user, temperature=0.2):
    """通用 OpenAI 兼容 JSON 调用（供政策问答等复用）；失败返回 None，由调用方回退。"""
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    data, _model = _chat_json_with_fallback(messages, temperature=temperature, stage="chat_json")
    return data


def _llm_analyze(title, doc_no, publish_date, content):
    base, key, model = _llm_creds()
    if not base or not key:
        return None
    org = database.get_setting("site_org", config.SITE_CONTEXT.get("org", "乡镇卫生院"))
    sys_prompt = (
        f"你是资深医保政策解读专家，服务对象为{org}（基层医疗机构）。"
        "先通读政策原文，只依据原文事实输出，不得编造原文没有的数字、比例、日期或结论。"
        "用中文输出严格 JSON（不要 markdown、不要解释性文字），字段与要求如下：\n"
        "1. summary：3 句通俗解读，依次说明【这份政策是什么】【主要变化或关键安排（尽量带上原文数字/比例/时间）】【对乡镇卫生院或参保群众意味着什么】；禁止无信息空话，原文无数字不要硬凑。\n"
        "2. topic_tags：数组，从医保经办、参保缴费、异地就医、门诊统筹/慢特病、定点机构管理、基金监管、药品目录、医用耗材、医疗服务价格、DRG/DIP、长期护理、生育、医疗救助、个人账户共济、基层医疗卫生、数字医保等标准主题中选取最贴合的。\n"
        "3. applicable_to：数组，面向基层机构/人员（乡镇卫生院、定点医疗机构、定点零售药店、参保人员、困难群体、医保经办机构等）。\n"
        "4. effective_date：YYYY-MM-DD 或 null。\n"
        "5. key_points：3-5 条完整句子，每条讲清一个具体事项或动作（≥10 字）；禁止标签词、口号词。\n"
        "6. relevance：0-100，结合基层是否涉及报销结算、诊疗项目、定点管理、经办服务、药品耗材等来评；与基层无关的宏观/内部事项给低分。\n"
        "7. relevance_note：一句话写明相关性理由与执行提示。\n"
        "8. policy_type：管理办法/实施细则/规范性文件/政策解读/目录清单/公示公告 之一。\n"
        "9. validity：现行有效/试行中/征求意见/已废止/未知 之一。\n"
        "10. risks：数组，仅收录原文明确写出的禁止性规定、违规处理（追回/拒付/处罚/解除协议等）红线；无明确红线则空数组。\n"
        "11. impact_level：对乡镇卫生院（基层）的整体影响程度，取值 高/中/低/未涉及 之一。\n"
        "12. key_data：数组，提炼原文出现的关键数据（比例、金额、限额、日期、数量、批次等），每条保留数字与单位；无则空数组。"
    )
    user = (
        f"标题：{title}\n文号：{doc_no or '无'}\n发布日期：{publish_date or '无'}\n"
        f"正文：{_prep_content(content)}\n请按上述要求输出 JSON。"
    )
    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user},
    ]
    # 主模型限流/无权限时自动切换备用模型；JSON 模式不支持时由公共调用链降级普通文本。
    parsed, used_model = _chat_json_with_fallback(
        messages, temperature=0.2, stage="policy_analysis"
    )
    if parsed is None:
        return None
    try:
        parsed["ai_type"] = "llm"
        parsed["llm_model"] = used_model
        # 模型字段 summary 对齐到前端/规则使用的 ai_summary（兼容 {text:...} 对象）
        parsed["ai_summary"] = _dict_to_text(parsed.get("ai_summary") or parsed.get("summary") or "")
        for f in ("topic_tags", "applicable_to", "key_points", "keywords", "actions", "risks", "standards"):
            if not isinstance(parsed.get(f), list):
                parsed[f] = []
            else:
                parsed[f] = [t for t in (_dict_to_text(e) for e in parsed[f]) if t]
        # 核心要素：归一为 [{label,value}]
        elems = parsed.get("core_elements")
        if not isinstance(elems, list):
            elems = []
        norm_elems = []
        for e in elems:
            if isinstance(e, dict):
                label = str(e.get("label") or e.get("名称") or "").strip()
                value = str(e.get("value") or e.get("内容") or "").strip()
                if label and value:
                    norm_elems.append({"label": label, "value": value})
            elif isinstance(e, str) and e.strip():
                norm_elems.append({"label": "要素", "value": e.strip()})
        parsed["core_elements"] = norm_elems
        parsed["policy_type"] = str(parsed.get("policy_type") or "规范性文件").strip() or "规范性文件"
        parsed["validity"] = str(parsed.get("validity") or "现行有效").strip() or "现行有效"
        try:
            parsed["relevance"] = max(0, min(100, int(float(parsed.get("relevance", 50)))))
        except (TypeError, ValueError):
            parsed["relevance"] = 50
        parsed.setdefault("relevance_note", "")
        parsed.setdefault("effective_date", None)
        parsed = _sanitize_llm(parsed, content)
        return parsed
    except Exception as e:
        _record_llm_error("policy_normalize", e)
        print(f"[LLM] 解读结果清洗失败，回退规则解读：{e!r}")
        return None


def analyze(title, doc_no, publish_date, content, level=None):
    global _llm_called, _llm_attempted
    # 环境显式关闭时不读库内旧开关；环境未设置时再回退数据库设置，兼容本地后台配置。
    env_enabled = os.environ.get("LLM_ENABLED")
    if env_enabled is not None:
        use_llm = env_enabled == "1"
    else:
        use_llm = database.get_setting("llm_enabled", "0") == "1"
    result = None
    lv = level or "national"
    quota = config.LLM_QUOTA_BY_LEVEL.get(lv, config.LLM_QUOTA_BY_LEVEL.get("national", 0))
    level_cap = quota <= 0 or _llm_called_by_level.get(lv, 0) < quota
    success_cap = config.LLM_MAX_PER_RUN <= 0 or _llm_called < config.LLM_MAX_PER_RUN
    attempt_cap = config.LLM_MAX_ATTEMPTS <= 0 or _llm_attempted < config.LLM_MAX_ATTEMPTS
    allow_llm = use_llm and level_cap and success_cap and attempt_cap
    if allow_llm:
        _llm_attempted += 1
        result = _llm_analyze(title, doc_no, publish_date, content)
        if result is not None:
            _llm_called += 1
            _llm_called_by_level[lv] = _llm_called_by_level.get(lv, 0) + 1
    if result is None:
        result = _rule_analyze(title, doc_no, publish_date, content, level)

    # 主题标签 / 适用对象归一到标准词典，保证与前端主题筛选、facets 一致；
    # 大模型的摘要、要点、相关度保留，仅在标准词典命中时覆盖标签与对象。
    blob = f"{title}\n{content}"
    std_topics = _match_topics(blob)
    if std_topics:
        result["topic_tags"] = std_topics[:5]
    else:
        result["topic_tags"] = _align_topics(result.get("topic_tags", []))
    std_app = _match_applicable(blob)
    if std_app:
        result["applicable_to"] = std_app[:4]
    if not result.get("keywords"):
        result["keywords"] = [k for _, kws in TOPIC_DICT for k in kws if k in blob][:12]
    # 新维度字段兜底，保证前端分区可安全读取
    result.setdefault("policy_type", "规范性文件")
    result.setdefault("validity", "现行有效")
    for f in ("core_elements", "actions", "risks", "standards", "impact_matrix", "key_data"):
        if not isinstance(result.get(f), list):
            result[f] = []
    result.setdefault("impact_level", "未涉及")
    result.setdefault("parent_basis", "")
    result.setdefault("city_impact", "")

    # LLM 清洗后摘要/要点过空时，用规则抽取兜底，避免出现空分区
    rule = _rule_analyze(title, doc_no, publish_date, content, level)
    if len(str(result.get("ai_summary") or "")) < 25:
        result["ai_summary"] = rule["ai_summary"]
    if not result.get("key_points"):
        result["key_points"] = rule["key_points"]
    if not result.get("impact_matrix"):
        result["impact_matrix"] = rule["impact_matrix"]
    if result.get("impact_level") not in IMPACT_LEVELS:
        result["impact_level"] = rule["impact_level"]
    if not result.get("parent_basis"):
        result["parent_basis"] = rule["parent_basis"]
    if not result.get("relevance_note"):
        rel = result.get("relevance", rule["relevance"])
        if rel >= 70:
            result["relevance_note"] = "与乡镇卫生院业务高度相关，建议重点研读并对照执行。"
        elif rel >= 45:
            result["relevance_note"] = "与基层医保经办、诊疗或结算有一定关联，建议了解掌握。"
        else:
            result["relevance_note"] = "多为宏观/专项事项或内部事务，作为背景了解即可。"
    return result


def save_analysis(conn, policy_id, analysis):
    """将解读结果写入 analysis 表（插入或更新），供抓取入库与批量重解读复用。"""
    dumps = lambda obj: json.dumps(obj or [], ensure_ascii=False)
    conn.execute(
        """INSERT INTO analysis(policy_id, keywords, topic_tags, applicable_to, effective_date,
               relevance, relevance_note, key_points, ai_summary, ai_type,
               policy_type, validity, core_elements, actions, risks, standards,
               impact_level, impact_matrix, parent_basis, city_impact, key_data)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(policy_id) DO UPDATE SET
             keywords=excluded.keywords, topic_tags=excluded.topic_tags,
             applicable_to=excluded.applicable_to, effective_date=excluded.effective_date,
             relevance=excluded.relevance, relevance_note=excluded.relevance_note,
             key_points=excluded.key_points, ai_summary=excluded.ai_summary, ai_type=excluded.ai_type,
             policy_type=excluded.policy_type, validity=excluded.validity,
             core_elements=excluded.core_elements, actions=excluded.actions,
             risks=excluded.risks, standards=excluded.standards,
             impact_level=excluded.impact_level, impact_matrix=excluded.impact_matrix,
             parent_basis=excluded.parent_basis, city_impact=excluded.city_impact,
             key_data=excluded.key_data,
             created_at=datetime('now','localtime')""",
        (
            policy_id,
            dumps(analysis.get("keywords")), dumps(analysis.get("topic_tags")),
            dumps(analysis.get("applicable_to")), analysis.get("effective_date"),
            analysis.get("relevance"), analysis.get("relevance_note"),
            dumps(analysis.get("key_points")), analysis.get("ai_summary"), analysis.get("ai_type"),
            analysis.get("policy_type"), analysis.get("validity"),
            dumps(analysis.get("core_elements")), dumps(analysis.get("actions")),
            dumps(analysis.get("risks")), dumps(analysis.get("standards")),
            analysis.get("impact_level"), dumps(analysis.get("impact_matrix")),
            analysis.get("parent_basis"), analysis.get("city_impact"),
            dumps(analysis.get("key_data")),
        ),
    )
