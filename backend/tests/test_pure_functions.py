# -*- coding: utf-8 -*-
"""纯函数回归测试（标准库 unittest，不引入第三方依赖）。

运行方式（在 backend 目录下）：
    python -m unittest discover -s tests -v

覆盖：周几归一、快照缺口统计、规则词典匹配、日期/类型/效力判定、标准句与正文清洗。
不连接数据库、不发起网络 / 大模型请求。
"""
import os
import sys
import unittest

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _BACKEND_DIR)

from app import scheduler, analyzer, exposure  # noqa: E402


class TestNormWeekday(unittest.TestCase):
    """P0-1：前端 1=周一…7=周日 → 调度器 0=周一…6=周日。"""

    def test_ui_mapping(self):
        self.assertEqual(scheduler._norm_weekday(1), 0)   # 周一
        self.assertEqual(scheduler._norm_weekday(2), 1)
        self.assertEqual(scheduler._norm_weekday(7), 6)    # 周日

    def test_legacy_zero_kept(self):
        self.assertEqual(scheduler._norm_weekday(0), 0)    # 旧库 0 按调度器语义保留

    def test_invalid_fallback(self):
        self.assertEqual(scheduler._norm_weekday("x"), 0)
        self.assertEqual(scheduler._norm_weekday(None), 0)
        self.assertEqual(scheduler._norm_weekday(""), 0)

    def test_clamp(self):
        self.assertEqual(scheduler._norm_weekday(9), 6)
        self.assertEqual(scheduler._norm_weekday(8), 6)
        self.assertEqual(scheduler._norm_weekday("-1"), 0)

    def test_string_digits(self):
        self.assertEqual(scheduler._norm_weekday("3"), 2)


class TestTopicMatching(unittest.TestCase):
    def test_match_topics(self):
        tags = analyzer._match_topics("职工医保参保缴费，个人账户家庭共济")
        self.assertIn("参保缴费", tags)
        self.assertIn("个人账户共济", tags)

    def test_match_applicable(self):
        out = analyzer._match_applicable("乡镇卫生院与村卫生室执行")
        self.assertIn("基层医疗卫生机构", out)

    def test_align_topics_keeps_standard(self):
        aligned = analyzer._align_topics(["参保缴费", "异地就医"])
        self.assertEqual(aligned, ["参保缴费", "异地就医"])

    def test_align_topics_drops_blank_and_unknown(self):
        aligned = analyzer._align_topics(["", "完全无关的自造标签xyz"])
        self.assertEqual(aligned, [])

    def test_align_topics_cap_five(self):
        tags = [t for t, _ in analyzer.TOPIC_DICT]
        aligned = analyzer._align_topics(tags)
        self.assertLessEqual(len(aligned), 5)


class TestRuleJudgement(unittest.TestCase):
    def test_effective_date(self):
        self.assertEqual(analyzer._extract_effective_date("自2025年1月1日起施行"), "2025-01-01")
        self.assertIsNone(analyzer._extract_effective_date("没有生效日期表述"))

    def test_policy_type(self):
        self.assertEqual(analyzer._policy_type("XX管理办法", ""), "管理办法")
        self.assertEqual(analyzer._policy_type("关于开展XX的通知", ""), "实施细则")
        self.assertEqual(analyzer._policy_type("XX公示名单", ""), "公示公告")

    def test_validity(self):
        self.assertEqual(analyzer._validity("该文件已废止", ""), "已废止")
        self.assertEqual(analyzer._validity("试行期间", ""), "试行中")
        self.assertEqual(analyzer._validity("现行有效文件", ""), "现行有效")

    def test_extract_standards_requires_number_and_unit(self):
        out = analyzer._extract_standards("报销比例不低于50%。加强日常管理。")
        self.assertEqual(len(out), 1)
        self.assertIn("50%", out[0])

    def test_prep_content_strips_tail_noise(self):
        text = "正文第一条内容。\n附件一：清单明细\n电子邮箱：a@b.com"
        cleaned = analyzer._prep_content(text)
        self.assertIn("正文第一条内容", cleaned)
        self.assertNotIn("附件一", cleaned)
        self.assertNotIn("电子邮箱", cleaned)


class TestExposureParsing(unittest.TestCase):
    """曝光台解析纯函数基线：机构归类/地区/合法性、问题与处罚抽取、案名剥离、期次。"""

    def test_org_type(self):
        self.assertEqual(exposure.org_type("江川区中医医院"), "医疗机构")
        self.assertEqual(exposure.org_type("澄江利康贝贝大药房"), "零售药店")

    def test_region(self):
        self.assertEqual(exposure._region("江川区中医医院"), "江川区")
        self.assertIsNone(exposure._region("昆明某医药有限公司"))

    def test_valid_org(self):
        self.assertTrue(exposure._valid_org("江川区中医医院"))
        self.assertFalse(exposure._valid_org("被告人潘某"))
        self.assertFalse(exposure._valid_org("发现该3家公司"))

    def test_problem_extracts_action(self):
        out = exposure._problem("存在虚构劳动关系的行为，情节较重。")
        self.assertIsNotNone(out)
        self.assertIn("虚构劳动关系", out)

    def test_penalty_prefers_action_sentence(self):
        out = exposure._penalty("责令退回违规使用的基金。并处罚款500元。")
        self.assertIsNotNone(out)
        self.assertTrue("退回" in out or "罚款" in out)

    def test_parse_issue(self):
        f = exposure.parse_issue("2025年玉溪市典型案例（第三期）", "municipal", "case", "玉溪")
        self.assertEqual(f["issue_no"], 3)
        self.assertEqual(f["issue_label"], "第三期")


class TestLLMHelpers(unittest.TestCase):
    def test_legacy_model_alias_is_upgraded(self):
        self.assertEqual(analyzer._normalize_model("glm-4-flash"), "glm-4.7-flash")
        self.assertEqual(analyzer._normalize_model(" glm-4-flash "), "glm-4.7-flash")
        # 显式带日期的历史模型 ID 不自动覆盖。
        self.assertEqual(analyzer._normalize_model("glm-4-flash-250414"), "glm-4-flash-250414")

    def test_chat_payload_includes_json_mode_and_token_limit(self):
        payload = analyzer._chat_payload("glm-4.7-flash", [{"role": "user", "content": "x"}], 0.2, True)
        self.assertEqual(payload["model"], "glm-4.7-flash")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertGreaterEqual(payload["max_tokens"], 1024)

    def test_list_summary_is_joined_into_text(self):
        self.assertEqual(
            analyzer._dict_to_text(["第一句", "第二句"]),
            "第一句；第二句",
        )

    def test_auth_error_is_not_json_mode_unsupported(self):
        err = analyzer.LLMCallError(
            "HTTP 401 1000 身份验证失败", status=401, code="1000",
            retryable=False, body="身份验证失败",
        )
        self.assertFalse(analyzer._is_json_mode_unsupported(err))
        self.assertFalse(analyzer._is_retryable_status(401))

    def test_response_format_error_is_json_mode_unsupported(self):
        err = analyzer.LLMCallError(
            "HTTP 400 response_format is not supported", status=400, code="1210",
            retryable=False, body="response_format is not supported",
        )
        self.assertTrue(analyzer._is_json_mode_unsupported(err))
        self.assertTrue(analyzer._is_retryable_status(429))
        self.assertTrue(analyzer._is_retryable_status(503))

    def test_fallback_candidates_keep_legacy_model_id(self):
        candidates = analyzer._model_candidates("glm-4.7-flash")
        self.assertEqual(candidates[0], "glm-4.7-flash")
        self.assertIn("glm-4.5-flash", candidates)
        # 备用模型必须保留真实 ID，不能被旧别名归一逻辑再次映射成主模型。
        self.assertIn("glm-4-flash", candidates)

    def test_rate_limit_and_model_access_trigger_fallback(self):
        rate_limited = analyzer.LLMCallError(
            "HTTP 429 1305 该模型当前访问量过大", status=429, code="1305",
            retryable=True, body="该模型当前访问量过大",
        )
        no_access = analyzer.LLMCallError(
            "HTTP 403 1220 您无权访问glm-4.6-flash", status=403, code="1220",
            retryable=False, body="您无权访问glm-4.6-flash",
        )
        auth_failed = analyzer.LLMCallError(
            "HTTP 401 1000 身份验证失败", status=401, code="1000",
            retryable=False, body="身份验证失败",
        )
        self.assertTrue(analyzer._should_try_next_model(rate_limited))
        self.assertTrue(analyzer._should_try_next_model(no_access))
        self.assertFalse(analyzer._should_try_next_model(auth_failed))

    def test_model_cooldown_skips_repeated_overloaded_model(self):
        analyzer._clear_model_cooldown("glm-4.7-flash")
        self.assertTrue(analyzer._model_is_available("glm-4.7-flash"))
        analyzer._mark_model_unavailable("glm-4.7-flash", cooldown=300)
        self.assertFalse(analyzer._model_is_available("glm-4.7-flash"))
        analyzer._clear_model_cooldown("glm-4.7-flash")
        self.assertTrue(analyzer._model_is_available("glm-4.7-flash"))


if __name__ == "__main__":
    unittest.main()
