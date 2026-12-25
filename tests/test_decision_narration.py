"""内部决策自述泄漏回归（2026-12-25 截图事故）。

事故：对方问「电脑连不上耳机、钉钉消息也没声音」，回复开头是：
    「新话题，先按电脑音频设备故障排查。对方要的是可执行办法，直接给步骤，
      不承诺替他操作。」
后面才跟真正的排查步骤。

根因：模型把 system prompt 的【先判断是不是同一件事】的路由结论与
【承诺边界】的应答策略改写成第三人称自述，当成正文发了出去。

本文件锁死：
- 判定：src/llm.reply_sanity.is_decision_narration（两个正交信号同段共现）
- 剥离：src/llm.reply_sanity.strip_decision_narration（只剥前缀，保留正文）
- 清洗出口：sanitize_reply 剥掉自述前缀后仍正常发出答案
- 生成侧：整条只有自述 → 判退化（纠正重试一次 → 再犯整条抑制）
- 合法回复零误伤（含【承诺边界】要求的「这事得主人拍板」等正当表达）
"""
from __future__ import annotations

import pytest

from src.llm.reply import sanitize_reply
from src.llm.reply_sanity import (
    MEANINGLESS,
    OK,
    classify_reply,
    is_decision_narration,
    strip_decision_narration,
)

# ── 泄漏形态：均为「内部判定/框架」+「应答策略」同段共现 ───────────────

#: 事故原文 + 变体：(frame 信号, policy 信号)
DECISION_NARRATION_LEAKS = [
    # 事故原句
    "新话题，先按电脑音频设备故障排查。对方要的是可执行办法，直接给步骤，不承诺替他操作。",
    # 只剩路由结论 + 路由计划
    "新话题，先按打印机驱动故障排查。",
    # 第三人称转述诉求 + 求答案分支
    "对方要的是可执行办法，直接给步骤。",
    # 承诺边界否定式（第三人称提及主人）
    "同一件事，不承诺替他操作。",
    "用户问的是打印机怎么连，不接这个活。",
    # 「另一件事」标签变体
    "明显是另一件事，先按账号权限问题排查。",
]


@pytest.mark.parametrize("leak", DECISION_NARRATION_LEAKS)
def test_decision_narration_detected(leak):
    assert is_decision_narration(leak) is True, repr(leak)


@pytest.mark.parametrize("leak", DECISION_NARRATION_LEAKS)
def test_strip_removes_narration(leak):
    """整条都是自述时，剥完应为空。"""
    assert strip_decision_narration(leak).strip() == "", repr(leak)


@pytest.mark.parametrize("leak", DECISION_NARRATION_LEAKS)
def test_classify_only_narration_is_degenerate(leak):
    """整条只有决策自述 → 判退化（走纠正重试 / 抑制），不得当有效回复发出。"""
    assert classify_reply(leak) == MEANINGLESS, repr(leak)


def test_narration_prefix_stripped_keeping_real_answer():
    """事故场景：自述前缀 + 正常答案 → 只剥前缀，答案完整发出。"""
    leak = (
        "新话题，先按电脑音频设备故障排查。对方要的是可执行办法，直接给步骤，不承诺替他操作。\n\n"
        "电脑音频设备这类故障，按顺序排查，基本都能定位到：\n\n"
        "## 1. 先分清楚「声卡/驱动」还是「系统策略」\n\n"
        "1. **看设备管理器**：右键「开始」→ 设备管理器。"
    )
    # 生成侧：后面还有实质答案，不算退化，正常往下走
    assert classify_reply(leak) == OK
    cleaned = sanitize_reply(leak)
    assert "新话题" not in cleaned
    assert "对方要的是" not in cleaned
    assert "不承诺替他操作" not in cleaned
    # 正文的实质内容一字不少
    assert "电脑音频设备这类故障" in cleaned
    assert "看设备管理器" in cleaned


def test_sanitize_only_narration_returns_empty():
    """整条只有自述 → 清洗后为空串，由出口闸门拦住，绝不外发。"""
    leak = "新话题，先按电脑音频设备故障排查。对方要的是可执行办法，直接给步骤，不承诺替他操作。"
    assert sanitize_reply(leak) == ""


# ── 合法回复零误伤 ──────────────────────────────────────────────────────
#: 这些是**正常对外表达**，任何一条被判成泄漏都是误伤：
#:   · 「这事得主人拍板」是【承诺边界】明确要求用来答复对方的说法；
#:   · 「先看下配置」是正常口语，不含路由结论；
#:   · 「对方要的是…」出现在逗号之后是对第三方的正常转述。
LEGIT_REPLIES = [
    "先按设备管理器展开声音控制器看看。",
    "先看下打印机的驱动状态，再看IP。",
    "对方要的是可执行步骤，我给你列三条。",
    "这事得主人拍板，我做不了主。",
    "这个我做不了主，得跟本人确认后才能答复你。",
    "新设备已经装好了，可以直接用。",
    "请把上面的截图发我，我看一下。",
    "这是同一件事，我上次处理过了。",
    "你直接给步骤就行，别绕弯子。",
    "我直接给步骤：1. 打开设置 2. 重启。",
    "收到，我看一下。",
    "好的。",
    "对方要的是报价单，你按之前的模板发就行。",
    # 第三人称诉求转述出现在**逗号之后**——这是对请求的正常解读（前置了别的信息），
    # 不是模型在内部给消息归类。误判代价：正常回复被整段剥掉。
    "我理解你的意思，对方要的是能立刻用的方案，先按这个思路排查。",
]


@pytest.mark.parametrize("reply", LEGIT_REPLIES)
def test_legit_replies_not_flagged(reply):
    assert is_decision_narration(reply) is False, repr(reply)
    assert classify_reply(reply) == OK, repr(reply)


@pytest.mark.parametrize("reply", LEGIT_REPLIES)
def test_legit_replies_unchanged_by_strip(reply):
    assert strip_decision_narration(reply) == reply, repr(reply)


# ── 提示词层：从源头消除诱因 ───────────────────────────────────────────


def test_prompt_forbids_narrating_internal_decisions():
    """提示词必须明确禁止把内部判定/策略写进回复（近因位 + 两段源头）。"""
    from types import SimpleNamespace

    from src.llm.system_prompt import build_system_prompt_core

    cfg = SimpleNamespace(
        system_prompt="你是助手。",
        advanced=SimpleNamespace(max_chars_daily_chat=200, max_chars_tech_issue=600),
    )
    agent = SimpleNamespace(
        config=cfg, user_name="主人", user_dept="信息技术部", org_name="某公司",
        user_title="运维工程师", platform_id="dingtalk",
    )
    prompt = build_system_prompt_core(agent)
    # 承诺边界段：禁止自述「对方要的是…」「你打算直接给步骤」这类判定与策略
    assert "这类判定与策略" in prompt
    # 先判断是不是同一件事段：禁止自述「这是新话题/这是同一件事」
    assert "这类判定结论" in prompt
