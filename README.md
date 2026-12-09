# ascend-rsi — vLLM-Ascend 离线 Profiling 分析 Skill 包（Preview）

基于设计文档 [vllm-ascend-profiling-design-v1.md](<docs/vllm-ascend-profiling-design-v1.md>) 实现的独立、纯 CPU、证据优先（evidence-first）离线 Profiling 分析工具。仓库顶层提供总路由 [SKILL.md](<SKILL.md>) 与 Agent 协作规范 [AGENTS.md](<AGENTS.md>)，`skills/` 下提供 8 个平级 Skill（总控 + 7 个专题）。

## 核心边界

- **仅离线分析已有产物**：输入目录默认只读；不执行采集、SSH、NPU/设备访问、服务启停、依赖安装、代码修改或 benchmark，不声称已运行 NPU 或已证优化收益。
- **隐私与出站控制**：默认 `strict_offline`；CLI `--facts-only` 路径不连接网络、不调用模型，但 CLI 离线不代表宿主云 LLM 全链路无出站。若需由云 LLM 消费脱敏摘要，须显式授权 `external_llm_authorized`（指定 `provider`、`authorization_ref`、`allowed_fields`）。
- **确定性事实与推理分离**：所有数值来自共享解析与区间计量引擎生成的 `observations.json`，采用半开整数纳秒区间与 Type-7 完整调用分布；专题推理输出结构化 `Findings` 并经 `validate-topic` 门禁校验后，由 `finalize` 在输出根目录同级原子发布 `summary.md`（大白话核心解读）、`report.md`（完整工程审计报告）与 `result.json`（结构化结果与提交校验）。
- **Preview 实现范围**：本版本实现零第三方依赖的标准库离线引擎（SQLite 只读无 WAL/侧车、CSV/聚合热点、`trace_view.json` 有界 Trace-only 回退与流式 Host↔Device/调用链关联、多流 Event DAG 双口径关键路径、显存与 `msMemScope`/P0–P4 跨源对账（含 TP 切分换算与 `memory` 结构化 Findings）及 `.safetensors` 8 字节头与 `config.json` 权重参考、HCCL/通信域与只读 `cluster_analysis.db` 带宽/矩阵及跨卡快慢卡/慢链路正交归因、同机单调时钟起跑偏移与 `clock_relation` 联动、语义块归类与“端到端 → 阶段 → 稳态 Step”拆解、AICPU/FP64/动态Shape/BlockDim 扫描、`mstt_advisor_*.xlsx` 耗时排序与 opt-in `--chip`（内置型号及 `CUSTOM:<fp16>:<hbm>[:<int8>]`）GEMM/GroupedMatmul/Attention 标称 Roofline/MFU、多源 `supported` Findings 门禁、`--hash-sources` SHA-256 源内容校验、变体级双次 Run `compare --strict`）、统一 CLI 协议与顶层总路由 + 8 个平级 Skill；不包含真实 NPU 实测基线、未实现 `--format-version` 选项，也不做无公共时钟的跨机因果归因。

## 顶层入口与目录结构

| 路径 | 说明 |
|---|---|
| [SKILL.md](<SKILL.md>) | **顶层总路由 Skill**（`name: ascend-rsi`），覆盖全部 7 个专题、`correlate`、`dag`、`--chip` Roofline 与 `compare` 的意图路由与执行入口 |
| [AGENTS.md](<AGENTS.md>) | **仓库级 Agent 与开发协作规范**（离线只读红线、路由入口、模块职责、不变量与验证命令） |
| [package-manifest.json](<package-manifest.json>) | Skill 包清单与版本元数据（声明 `root_skill`、`agents_guide` 与 8 个平级 Skill，供 cwd 无关定位与完整性检查） |
| [ascend_rsi/](<ascend_rsi/>) | 纯 Python 标准库离线引擎（`intervals.py`、`engine.py`、`correlate.py`、`clock_phase.py`、`memory.py`、`comm_detail.py`、`patterns.py`、`breakdown.py`、`advisor_roofline.py`、`dag.py`、`compare.py`、`worker.py`、`cli.py`） |
| [shared/scripts/analyze.py](<shared/scripts/analyze.py>) | 唯一确定性 CLI 入口（不依赖当前工作目录） |
| [shared/references/](<shared/references/>) | 7 份共享规程与专题 Playbook（输入、指标、结果、诊断规则、三专题） |
| [skills/](<skills/>) | 8 个平级 Skill：`vllm-ascend-profile`（总控）、`-validate`、`-overview`、`-compute`、`-communication`、`-schedule`、`-memory`、`-compare` |
| [docs/vllm-ascend-profiling-design-v1.md](<docs/vllm-ascend-profiling-design-v1.md>) | RFC 版架构与契约设计文档 |
| [third_party/](<third_party/>) | 第三方许可证与许可核验材料（不作为运行指令） |
| [THIRD_PARTY_NOTICES.md](<THIRD_PARTY_NOTICES.md>) / [upstream-lock.json](<upstream-lock.json>) | 第三方归属、许可证边界、修改说明与来源/文件哈希 |
| [tests/](<tests/>) | 离线 CPU 单元测试（引擎、区间数学、Host↔Device 关联、DAG/显存/通信/对比扩展、CLI 协议与安全约束） |

## 许可

本项目原创代码与文档采用 [Apache-2.0](<LICENSE>)；第三方内容保留各自版权与许可。必要的归属、修改声明和来源记录集中在 [THIRD_PARTY_NOTICES.md](<THIRD_PARTY_NOTICES.md>) 与 [upstream-lock.json](<upstream-lock.json>)。

## 快速使用（纯离线 CPU）

要求 Python >= 3.11，无第三方 Python 依赖。

```bash
# 1. 环境与包完整性自检
python shared/scripts/analyze.py doctor

# 2. 仅盘点已有离线产物（只读）
python shared/scripts/analyze.py inspect --input /path/to/profile_dir --output /path/to/run_inspect

# 3. 不经模型的确定性总览事实分析（需要独立的新输出目录与显式窗口确认）
python shared/scripts/analyze.py analyze --request request.json --facts-only

# 4. 分阶段总控/专题分析流程（支持 --chip 标称 Roofline、--hash-sources 强内容哈希、correlate 下钻、dag 关键路径、memory 专题与双次 compare）
python shared/scripts/analyze.py prepare --request request.json [--chip 910B3] [--hash-sources]
python shared/scripts/analyze.py correlate --run-dir /path/to/run_dir --rank 1
python shared/scripts/analyze.py dag --run-dir /path/to/run_dir --rank 0
python shared/scripts/analyze.py topic --run-dir /path/to/run_dir --name overview
python shared/scripts/analyze.py topic --run-dir /path/to/run_dir --name memory
python shared/scripts/analyze.py validate-topic --run-dir /path/to/run_dir --result topic_draft.json
python shared/scripts/analyze.py finalize --run-dir /path/to/run_dir

# 5. 优化前/优化后双次离线对比（同级输出 summary.md / report.md / result.json；--strict 启用严格可比性门禁）
python shared/scripts/analyze.py compare --baseline /path/to/run_before --candidate /path/to/run_after --output /path/to/compare_out [--strict]
```

`request.json` 最小示例：

```json
{
  "input_roots": ["/path/to/profile_dir"],
  "output_root": "/path/to/new_run_dir",
  "goal": "overview",
  "window_selection": { "kind": "full_range", "confirmation": "explicit" },
  "privacy": { "mode": "strict_offline" }
}
```

## 运行离线测试

```bash
python -m unittest discover -s tests -v
```
