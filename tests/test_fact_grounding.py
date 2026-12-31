"""精确事实接地校验单测（2026-12-20 VPN 编造事故回归）。

事故：某同事问「在家连不上 VPN」，分身编造出服务台电话 8000、
helpdesk@example.com、审批名「VPN账号申请」和伪造引用《Windows共享访问教程》——
这些在知识库和档案里都不存在。本测试确保这类精确事实被代码层剥离。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.llm.fact_grounding import strip_ungrounded_facts


# 事故里真实注入的知识库片段（不含服务台电话/邮箱/VPN账号申请）
TRUSTED_KB = (
    "公司内网 VPN 远程访问使用指南\n"
    "访问钉钉工作台OA审批账号权限申请。\n"
    "服务器地址：office.i.example.com:5444\n"
    "VPN 客户端：Anyconnect 或 Openconnect-GUI\n"
)


class TestStripUngroundedFacts:
    def test_编造的服务台电话邮箱被剥离(self):
        reply = (
            "如果还是不行，直接打公司 IT 服务台更快：\n"
            "- 服务台电话（内线）：8000\n"
            "- 邮箱：helpdesk@example.com\n"
            "说明你前半个月没上班、现在在家连不上 VPN。"
        )
        cleaned, dropped = strip_ungrounded_facts(reply, TRUSTED_KB)
        assert "8000" not in cleaned
        assert "helpdesk@example.com" not in cleaned
        # 正常陈述保留
        assert "连不上 VPN" in cleaned
        assert any("8000" in d for d in dropped)
        assert any("helpdesk@example.com" in d for d in dropped)

    def test_编造的审批名被剥离(self):
        reply = "重新开通就行：钉钉工作台 → OA审批 → VPN账号申请，提交后等开通邮件。"
        cleaned, dropped = strip_ungrounded_facts(reply, TRUSTED_KB)
        assert "VPN账号申请" not in cleaned
        assert any("VPN账号申请" == d for d in dropped)

    def test_来源里真实存在的审批名不被误伤(self):
        # KB 里明确写了「账号权限申请」
        reply = "走钉钉 OA审批 → 账号权限申请，提交后等邮件。"
        cleaned, dropped = strip_ungrounded_facts(reply, TRUSTED_KB)
        assert "账号权限申请" in cleaned
        assert dropped == []

    def test_动宾短语不被当成流程名剥离(self):
        """「得走审批」是动作描述，误删会让句子变成「高权限，这个我做不了主」。"""
        trusted = TRUSTED_KB + "\n导出调拨单属于高权限。\n"
        reply = "导出调拨单属于高权限，得走审批，这个我做不了主。"
        cleaned, dropped = strip_ungrounded_facts(reply, trusted)
        assert "得走审批" in cleaned
        assert dropped == []

    def test_流程动作短语提交后走审批不被剥离(self):
        """「提交后走审批」是流程描述不是审批名，不能剥掉后留下残句。"""
        reply = "1. 访问钉钉工作台 → OA审批 → 账号权限申请\n2. 提交后走审批，审批通过即生效"
        cleaned, dropped = strip_ungrounded_facts(reply, TRUSTED_KB)
        assert "提交后走审批" in cleaned
        assert "审批通过即生效" in cleaned
        assert dropped == []

    def test_来源里真实存在的邮箱不被误伤(self):
        trusted = TRUSTED_KB + "\n对方邮箱：user@example.com\n"
        reply = "我发邮件到 user@example.com 给你确认。"
        cleaned, dropped = strip_ungrounded_facts(reply, trusted)
        assert "user@example.com" in cleaned
        assert dropped == []

    def test_伪造参考来源引用被剥离(self):
        reply = "开通后再连，一般就能上。 —— 参考来源：《Windows共享访问教程》"
        cleaned, dropped = strip_ungrounded_facts(reply, TRUSTED_KB)
        assert "Windows共享访问教程" not in cleaned
        assert "参考来源" not in cleaned
        assert "开通后再连" in cleaned

    def test_来源里的URL和IP不被误伤(self):
        reply = "服务器填 office.i.example.com:5444，或打开 https://www.infradead.org/openconnect-gui。"
        trusted = TRUSTED_KB + "\nhttps://www.infradead.org/openconnect-gui\n"
        cleaned, dropped = strip_ungrounded_facts(reply, trusted)
        assert "office.i.example.com:5444" in cleaned
        assert "https://www.infradead.org/openconnect-gui" in cleaned
        assert dropped == []

    def test_编造的URL和IP被剥离(self):
        reply = (
            "服务器填 10.99.88.77:9999\n"
            "下载 https://evil.example.com/vpn.exe\n"
        )
        cleaned, dropped = strip_ungrounded_facts(reply, TRUSTED_KB)
        assert "10.99.88.77" not in cleaned
        assert "evil.example.com" not in cleaned
        assert len(dropped) == 2

    def test_用户消息里的邮箱视为可信(self):
        # 用户自己说「发到 foo@bar.com」，分身复述不算编造
        trusted = TRUSTED_KB + "\n用户说：发到 foo@bar.com\n"
        reply = "好的，发到 foo@bar.com。"
        cleaned, dropped = strip_ungrounded_facts(reply, trusted)
        assert "foo@bar.com" in cleaned
        assert dropped == []

    def test_无可信来源时不启用(self):
        reply = "服务台电话（内线）：8000，邮箱 helpdesk@example.com"
        cleaned, dropped = strip_ungrounded_facts(reply, "")
        assert cleaned == reply
        assert dropped == []

    def test_完整事故回复端到端剥离(self):
        """事故里那条完整回复，剥离后不得残留任何编造的联系方式/审批名。"""
        reply = (
            "某同事，你在家连不上 VPN，常见原因有这么几个，你自己先按顺序排查：\n"
            "1. VPN 账号密码：确认用的是工号 80001234 对应域账号，密码近期有没有被改过、是否已过期。\n"
            "2. 网络环境：家庭宽带有没有开代理/多拨；试试手机热点连一下。\n"
            "如果还是不行，直接打公司 IT 服务台更快：\n"
            "- 服务台电话（内线）：8000\n"
            "- 邮箱：helpdesk@example.com\n"
            "说明你前半个月没上班、现在在家连不上 VPN。"
        )
        # 工号来自联系人档案，放进 trusted
        trusted = TRUSTED_KB + "\n工号：80001234\n"
        cleaned, dropped = strip_ungrounded_facts(reply, trusted)
        assert "helpdesk@example.com" not in cleaned
        assert "服务台电话（内线）：8000" not in cleaned
        assert "服务台电话" not in cleaned
        # 工号和正常排查步骤保留（工号 80001234 含 8000 子串，不能误删）
        assert "80001234" in cleaned
        assert "手机热点" in cleaned
        assert len(dropped) == 2
