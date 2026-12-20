"""降级重搜低置信措辞回归（2026-12-20 VPN 编造事故）。

源头三处失守让低置信结果被当权威：
1. rag_fallback 的 fallback_block 写「请优先参考」
2. rag_inject 的 preamble 留「主题不符则忽略本区块正常回答」口子
3. system_prompt 的「第1级直接基于该区块回答」

这些措辞是软约束但方向性极强，反向改回去会直接诱发编造。
本测试锁定关键措辞，防止后续「优化文案」时把防编造语义抹掉。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT / 'src' / 'llm'


def _read(name: str) -> str:
    return (_SRC / name).read_text(encoding='utf-8')


class TestFallbackLowConfidenceWording:
    def test_降级块标注低置信且禁止补全(self):
        src = _read('agent_steps/rag_fallback.py')
        assert '降级重搜结果·低置信' in src
        assert '仅供参考，不可当作权威依据' in src
        assert '一律不得补充、推断或凭常识补全' in src
        assert '知识库未收录相关信息' in src

    def test_降级命中同步到接地校验来源(self):
        src = _read('agent_steps/rag_fallback.py')
        assert 'agent._last_kb_relevant_knowledge' in src

    def test_preamble堵住主题不符正常回答的口子(self):
        src = _read('rag_inject.py')
        assert '按「知识库中未找到相关信息」自然回应' in src
        assert '「正常回答」不等于「可以自由发挥细节」' in src
        assert '严禁凭通用常识/训练记忆编造或补全任何具体事实' in src

    def test_system_prompt第1级改为低置信(self):
        src = _read('system_prompt.py')
        assert '第1级（降级重搜）' in src
        assert '相关度低、主题可能不符' in src
        assert '严禁据此推断或补全未写明的电话/邮箱/审批名/网址/路径' in src
