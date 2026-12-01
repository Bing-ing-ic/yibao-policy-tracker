# -*- coding: utf-8 -*-
"""曝光台：违规案例机构抽取 + 退出协议机构公告解析。"""
import json
import re

from . import sources

ORG_SUFFIX_MED = ["社区卫生服务中心", "保健院", "医院", "卫生院", "卫生所", "卫生室", "医务室", "门诊部", "诊所", "活动中心"]
ORG_SUFFIX_DRUG = ["药店", "大药房", "药房", "店", "药业", "连锁"]

ORG_NAME_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9（）()·、]{4,40}?"
    r"(?:社区卫生服务中心|门诊部|医务室|卫生室|卫生所|卫生院|保健院|活动中心|大药房|药店|药房|药业|医院|诊所|连锁|公司|中心))"
)
AMOUNT_RE = re.compile(r"\d+\.?\d*\s*(?:万元|元)")
# 编号分段：一、 二、 … / ## 一、；编号前可为行首、空白或句号分号（正文常以“。一、”衔接）
SEG_RE = re.compile(r"(?:^|[\s。；;])\s*(?:##\s*)?[一二三四五六七八九十]+、")

# 期次：（第七期）/ 2022年第一期 / 第二期 ……
ISSUE_RE = re.compile(r"第\s*([一二三四五六七八九十百零两\d]+)\s*期")
_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(s):
    """中文/阿拉伯数字期号转 int；无法解析返回 None。"""
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if "十" in s:
        left, _, right = s.partition("十")
        tens = _CN_DIGIT.get(left, 1) if left else 1
        ones = _CN_DIGIT.get(right, 0) if right else 0
        return tens * 10 + ones
    val = 0
    hit = False
    for ch in s:
        if ch in _CN_DIGIT:
            val = val * 10 + _CN_DIGIT[ch]
            hit = True
    return val if hit else None


def _series(title, level, kind, source_name):
    """按标题/层级归类通报系列，便于按期次分组与筛选。"""
    t = title or ""
    if kind == "exit":
        return "退出协议公告"
    if "百日行动" in t:
        return "百日行动专项"
    if "生育" in t:
        return "生育保险专项"
    if level == "national":
        return "国家典型案例"
    if level == "municipal" and "典型案例" in t:
        return "玉溪市典型案例"
    if "案例通报" in t or "典型案例" in t:
        return "省级案例通报"
    return "其他通报"


def parse_issue(title, level, kind, source_name):
    """从标题解析期次与系列。

    返回 {"issue_no": int|None, "issue_label": str|None, "series": str}；
    标题中无“第X期”时 issue 字段留空，不硬造期号。
    """
    series = _series(title, level, kind, source_name)
    m = ISSUE_RE.search(title or "")
    if not m:
        return {"issue_no": None, "issue_label": None, "series": series}
    num = _cn_to_int(m.group(1))
    if num is None:
        return {"issue_no": None, "issue_label": None, "series": series}
    return {"issue_no": num, "issue_label": f"第{m.group(1)}期", "series": series}


def backfill_issues(conn):
    """按标题回填存量记录的期次/系列字段（幂等，可重复执行）。"""
    rows = conn.execute(
        "SELECT id, title, level, kind, source_name FROM exposures"
    ).fetchall()
    for r in rows:
        f = parse_issue(r["title"], r["level"], r["kind"], r["source_name"])
        conn.execute(
            "UPDATE exposures SET issue_no=?, issue_label=?, series=? WHERE id=?",
            (f["issue_no"], f["issue_label"], f["series"], r["id"]),
        )
    conn.commit()


def org_type(name):
    # 医疗机构后缀优先（“XX药房…诊所”这类混排应判医疗机构）
    if any(k in name for k in ORG_SUFFIX_MED):
        return "医疗机构"
    if any(k in name for k in ORG_SUFFIX_DRUG):
        return "零售药店"
    return "其他机构"


# 玉溪本地区县（自治县用简称别名兜底），按机构名首段匹配；省外机构留空
_YUXI_DISTRICTS = ["红塔区", "江川区", "澄江市", "通海县", "易门县", "华宁县",
                   "峨山彝族自治县", "新平彝族傣族自治县", "元江哈尼族彝族傣族自治县",
                   "元江县", "峨山县", "新平县"]


def _region(name):
    if not name:
        return None
    for d in _YUXI_DISTRICTS:
        if d in name:
            return d
    return None


def _balance_parens(name):
    """未闭合左括号（无对应右括号）说明括号内是混排的第二机构，截断到左括号前保留主机构。"""
    if not name:
        return name
    opens = [i for i, ch in enumerate(name) if ch in "（("]
    closes = name.count("）") + name.count(")")
    if len(opens) > closes and opens:
        name = name[:opens[0]]
    return name


def _clean_org(name):
    name = re.sub(r"^[一二三四五六七八九十]+、", "", name)
    name = re.sub(r"^第?\d+号?", "", name)
    # 剔除日期时间段（2026年7月13日起至2026年12月31日止）
    name = re.sub(r"\d{4}年\d{1,2}月\d{1,2}日(?:起|至)?(?:\d{1,2}月\d{1,2}日)?(?:止|起)?", "", name)
    # 剔除搬迁 / 装修等原因词
    name = re.sub(r"经营地址搬迁|店面装修升级|地址搬迁|搬迁|装修升级", "", name)
    name = name.replace("行政相对人名称", "")
    name = _balance_parens(name)
    name = re.sub(r"^[：:、\s]+", "", name)
    return name.strip("，。、； ")


# 机构名前需要剥离的监管方 / 连接 / 动作词（取最后一段为真正机构主体）
_ORG_PREFIX_RE = re.compile(
    r"医保中心|医疗保障中心|医保局|医疗保障局|关于|解除|中止|终止|暂停|自愿|主动|与|因|根据|以及|和|"
    r"定点医药机构|定点医疗机构|机构名称|机构地址|地址|序号|编码|国家编码|名称|"
    r"起止时间|协议起止时间|中止原因|解除原因|医保服务协议|服务协议|医保协议"
)

# 强地址特征：出现在机构名内通常意味着多机构/地址混排的脏行；
# 仅认门牌/住址类词，行政区划（街道、社区、村、乡）属于合法机构名，不参与剔除。
_ADDR_RE = re.compile(r"小区|幢|商铺|号|花苑|社区居民委员会|门牌|铺面|门面")


def _strip_prefix(name):
    if not name:
        return name
    parts = _ORG_PREFIX_RE.split(name)
    tail = next((p for p in reversed(parts) if p and p.strip()), name)
    return _clean_org(tail)


def _extract_org(text):
    """从文本末尾方向取最后一个机构后缀，返回完整机构名（避免被“医院”提前截断到“门诊部”前）。"""
    if not text:
        return None
    suffixes = sorted(ORG_SUFFIX_MED + ORG_SUFFIX_DRUG + ["公司"], key=len, reverse=True)
    best = None
    for suf in suffixes:
        i = text.rfind(suf)
        if i >= 0 and (best is None or i + len(suf) > best[1]):
            best = (suf, i + len(suf))
    if not best:
        return None
    return _clean_org(text[:best[1]])


# 机构名必须命中的后缀 / 需排除的监管方与泛指词
_ORG_SUFFIX_ALL = ORG_SUFFIX_MED + ORG_SUFFIX_DRUG + ["公司", "中心", "门诊部"]
_ORG_STOP = ("医保局", "医保中心", "医疗保障局", "医疗保险中心", "医疗保险基金管理中心", "基金管理中心",
             "零售药店", "医药机构", "医疗机构", "定点医药机构", "定点医疗机构",
             "部分", "若干", "相关机构", "某机构",
             "某药店", "某公司", "某医院", "职业开药人", "参保人", "个人")

# 叙述句 / 自然人主体碎片特征：命中即不是规范机构名（刑事判例、参保人骗保案的句子被误当机构）
_ORG_BAD_RE = re.compile(
    r"被告人|某某|潘某|毛某|程某|赵某|刘某|史某|周某|杨某|刘某某|王某某|杨某某|"
    r"职工|村医|医务人员|工作人员|法定代表人|法人代表|"
    r"先后两次到|先后四次到|先后两次|发现该|实际控制|合伙出资|承包|发放至|"
    r"属地医保部门|医保部门将|门诊开具|开具处方|就诊|冒名|"
    r"某卫生院|某医院|某药店|某公司|某机构|两家公司|3家公司|三家公司|该公司"
)


def _valid_org(name):
    if not name or len(name) < 4:
        return False
    if any(k in name for k in _ORG_STOP):
        return False
    if _ORG_BAD_RE.search(name):
        return False
    if _ADDR_RE.search(name):
        return False
    return any(name.endswith(s) for s in _ORG_SUFFIX_ALL)


def _extract_related_orgs(content):
    """从通报正文提取编号案名中点名的机构，去重保序，供卡片“涉及机构”标签展示。

    只认“一、XX机构违规使用…案”这类编号案名，避免宽松后缀把句子碎片误判为机构；
    同篇机构清单的兜底聚合由前端按 URL 汇总各记录机构名完成。
    """
    if not content:
        return []
    orgs, seen = [], set()

    def add(name):
        org = _strip_prefix(name) if name else None
        if _valid_org(org) and org not in seen:
            seen.add(org)
            orgs.append(org)

    case_re = re.compile(
        r"[一二三四五六七八九十]+、?\s*([\u4e00-\u9fa5A-Za-z0-9（）()·、]{4,40}?"
        r"(?:社区卫生服务中心|门诊部|医务室|卫生室|卫生所|卫生院|保健院|活动中心|大药房|药店|药房|药业|医院|诊所|连锁|公司|中心))"
    )
    for m in case_re.finditer(content):
        add(m.group(1))
    return orgs


def _exit_state(text):
    """返回 (exit_status, exit_type)；含主动/自愿即判主动申请。"""
    active = bool(re.search(r"主动|自愿", text))
    if re.search(r"解除|终止", text):
        return "解除协议", "主动" if active else "被动"
    if re.search(r"中止|暂停", text):
        return "中止/暂停协议", "主动" if active else "被动"
    if active:
        return "主动退出", "主动"
    return "未退出协议", "—"


def _org_from_text(text):
    """从标题/正文抽取机构名：多句式正则优先，后缀抽取兜底。"""
    if not text:
        return None
    patterns = [
        r"与(.+?)(?:等?(?:医药机构|医疗机构))?(?:中止|终止|解除|退出)",  # 基金中心与XX机构…
        r"关于(.+?)(?:解除|中止|终止|暂停)",                              # 关于XX机构解除…
        r"^(.+?)关于(?:解除|中止|终止|暂停)",                              # XX机构关于解除…
    ]
    for p in patterns:
        m = re.search(p, text)
        if m:
            org = _strip_prefix(m.group(1))
            if _valid_org(org):
                return org
    org = _strip_prefix(_extract_org(text) or "")
    return org if _valid_org(org) else None


def _exit_row(status_text, reason):
    """表格行：按原因判定状态与主动/被动。"""
    if re.search(r"解除|终止", status_text):
        status = "解除协议"
    elif re.search(r"中止|暂停", status_text):
        status = "中止/暂停协议"
    else:
        status, _ = _exit_state(status_text)
    active = bool(re.search(r"主动|自愿", reason))
    etype = "主动" if active else "被动"
    if active and re.search(r"退出", reason):
        status = "主动退出"
    return status, etype


def _dedup_amounts(seg):
    """提取金额段并按“数值+单位”去重，剔除问题段与处理段重复出现的同一金额。"""
    seen = []
    for a in AMOUNT_RE.findall(seg):
        key = re.sub(r"\s+", "", a)
        if key not in seen:
            seen.append(key)
    return seen


# 违规动作关键词：主句式未命中时兜底抽取问题描述，避免把处罚/移交句当问题
_PROBLEM_ACTION_RE = re.compile(
    r"违规使用医疗保障基金|骗取生育津贴|骗取医保基金|骗取医疗保险基金|串换药品|串换为医保药品|"
    r"虚构劳动关系|虚假入职|虚假申报|虚假诊断|虚开处方|隐瞒第三方责任人|隐瞒因工受伤|"
    r"分解收费|超标准收费|重复收费|套取|套现|冒名|挂靠|扩大医保个人账户适用范围|医保个人账户|"
    r"超医保支付范围|纳入医保基金结算|超范围结算"
)


def _problem(seg):
    m = re.search(r"存在(.{4,120}?)(?:行为|问题|情形)", seg)
    if m:
        return m.group(1).strip("，。、； ")
    m = re.search(r"涉嫌(.{4,80}?)(?:行为|问题|情形)", seg)
    if m:
        return m.group(1).strip("，。、； ")
    # 兜底：命中违规动作词后取紧随的描述短句（截至句读）
    m = _PROBLEM_ACTION_RE.search(seg)
    if m:
        tail = re.split(r"[。；;，,]", seg[m.end():], maxsplit=1)[0]
        # 案名在“案”字收尾，其后黏连的叙述/日期不纳入问题描述
        case_idx = tail.find("案")
        if case_idx >= 0:
            tail = tail[:case_idx]
        desc = (m.group(0) + tail).strip("，。、； 案")
        desc = re.sub(r"\d{4}年\d{1,2}月\d{1,2}日?.*$", "", desc).strip("，。、； ")
        if len(desc) >= 4:
            return desc[:80]
    return None


_CASE_NAME_RE = re.compile(
    r"^[\u4e00-\u9fa5A-Za-z0-9（）()·、]{4,40}?"
    r"(?:社区卫生服务中心|门诊部|医务室|卫生室|卫生所|卫生院|保健院|活动中心|大药房|药店|药房|药业|医院|诊所|连锁|公司|中心)"
    r"违规使用医疗保障基金案"
)


def _strip_case_name(sent):
    """剥掉分句开头黏连的“XX机构违规使用医疗保障基金案”案名前缀。"""
    if not sent:
        return sent
    return _CASE_NAME_RE.sub("", sent, count=1).strip("，。； ")


def _penalty(seg):
    # 两轮匹配：先取实质处罚动作句（退回/罚款/违约金/解除/中止/暂停/追回），移交句兜底
    sentences = [s.strip("，。； ") for s in re.split(r"[。；;\n]", seg) if s.strip()]
    for kw_group in (
        ("责令退回", "退回违规", "罚款", "违约金", "解除", "中止", "暂停", "追回", "行政罚款"),
        ("移交",),
    ):
        for sent in sentences:
            if any(k in sent for k in kw_group):
                if not re.search(r"电话[:：]|地址|备注|未经允许", sent):
                    return _strip_case_name(sent)[:300]
    # 取“处理如下/处理结果/依据…：”之后
    m = re.search(r"(?:处理如下|处理结果|处罚如下|依据《[^》]+》[^：]*[:：])(.{20,300})", seg)
    if m and not re.search(r"电话[:：]|地址|备注", m.group(1)):
        return m.group(1).strip("，。； ")[:300]
    return None


def extract_cases(title, content, level, url, publish_date, source_name):
    """从案例通报正文切分多条机构记录。"""
    out = []
    if not content:
        return out
    parts = [p.strip() for p in SEG_RE.split(content) if p and len(p.strip()) > 20]
    related = _extract_related_orgs(content)
    seen_orgs = set()
    for seg in parts:
        m = ORG_NAME_RE.search(seg)
        if not m:
            continue
        org = _extract_org(m.group(1))
        if not _valid_org(org):
            continue
        if org in seen_orgs:
            continue
        seen_orgs.add(org)
        problem = _problem(seg)
        if problem:
            problem = problem.lstrip("的，。、； ")
        penalty = _penalty(seg)
        amounts = _dedup_amounts(seg)
        exit_status, exit_type = _exit_state(seg)
        out.append(
            {
                "level": level,
                "source_name": source_name,
                "kind": "case",
                "org_name": org,
                "org_type": org_type(org),
                "region": _region(org),
                "problem": problem,
                "penalty": penalty,
                "exit_status": exit_status,
                "exit_type": "—",
                "amount": "；".join(amounts[:3]) or None,
                "publish_date": publish_date,
                "title": title,
                "url": url,
                "summary": (problem or penalty or seg[:120])[:160],
                "content": content,
                "related_orgs": json.dumps(related, ensure_ascii=False),
                **parse_issue(title, level, "case", source_name),
            }
        )
    return out


def _row_record(org, reason, title, level, url, date, name, summary, content=None, related_orgs=None):
    status, etype = _exit_row(reason or title, reason)
    return {
        "level": level,
        "source_name": name,
        "kind": "exit",
        "org_name": org,
        "org_type": org_type(org),
        "region": _region(org),
        "problem": None,
        "penalty": status,
        "exit_status": status,
        "exit_type": etype,
        "amount": None,
        "publish_date": date,
        "title": title,
        "url": url,
        "summary": summary or title,
        "content": content,
        "related_orgs": json.dumps(related_orgs or [], ensure_ascii=False),
        **parse_issue(title, level, "exit", name),
    }


def _exit_from_html(html, title, level, url, date, name, content=None, related=None):
    """解析公告正文表格：机构名列 + 原因列（主动/被动、解除/中止）。"""
    out = []
    if not html:
        return out
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    for tr in soup.select("tr"):
        cells = [re.sub(r"\s+", "", c.get_text()) for c in tr.find_all(["td", "th"])]
        cells = [c for c in cells if c]
        # 跳过把整段正文包进单个 td 的布局行（非名单表）
        if len(cells) == 1 and len(cells[0]) > 30:
            continue
        org, reason = None, ""
        for c in cells:
            cand = _strip_prefix(_extract_org(c) or "")
            if cand and not org:
                if _valid_org(cand):
                    org = cand
            if re.search(r"主动|自愿|违规|解除|中止|终止|暂停", c):
                reason += c + " "
        if org:
            out.append(_row_record(org, reason, title, level, url, date, name, title, content, related))
    return out


def extract_exit_notice(title, content, level, url, publish_date, source_name, html=None):
    """退出协议公告：优先正文表格名单，回退标题/正文机构抽取；无具名机构记“未列明具体机构”。"""
    related = _extract_related_orgs(content)
    # 1) HTML 表格名单（玉溪 / 红塔等城市公告名单表）
    records = _exit_from_html(html, title, level, url, publish_date, source_name, content, related)
    # 2) 标题 / 正文回退抽机构（标题缺失时表格优先）
    if not records:
        org = _org_from_text(title) or _org_from_text(content)
        if not org:
            org = "未列明具体机构"
        exit_status, exit_type = _exit_state((title or "") + " " + (content or ""))
        records = [
            {
                "level": level,
                "source_name": source_name,
                "kind": "exit",
                "org_name": org,
                "org_type": org_type(org),
                "region": _region(org),
                "problem": None,
                "penalty": exit_status,
                "exit_status": exit_status,
                "exit_type": exit_type,
                "amount": None,
                "publish_date": publish_date,
                "title": title,
                "url": url,
                "summary": title,
                "content": content,
                "related_orgs": json.dumps(related, ensure_ascii=False),
                **parse_issue(title, level, "exit", source_name),
            }
        ]
    # 同公告同机构去重（噪声表格行 / 表格与标题回退可能重复）
    seen = set()
    dedup = []
    for r in records:
        key = (r["org_name"], r["url"])
        if key in seen:
            continue
        seen.add(key)
        dedup.append(r)
    return dedup
