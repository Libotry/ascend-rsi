---
name: vllm-ascend-profile-memory
description: 只读离线分析既有 Ascend/vLLM-Ascend profiling 的显存峰值、预留碎片率、模块占用、Top 显存分配算子与未释放内存；自动识别 profile_memory=false，不采集、不连接设备、不改代码。
---

# 显存剖析专题（Memory）

## 独立装配与安全门禁

先显式加载[输入/隐私/包根约定](<../../shared/references/input-contract.md>)、[统一指标](<../../shared/references/metrics-contract.md>)与[结果约定](<../../shared/references/result-contract.md>)。包根 `P` 从显式根或当前 Skill 实际路径向上最多四层 [package-manifest.json](<../../package-manifest.json>) 定位，不依赖 cwd 或父 Skill。

默认输入只读，仅分析本地既有导出产物；禁止采集、SSH、安装、访问 NPU、改配置或重跑模型。云端 LLM 消费摘要前须事先取得 `external_llm_authorized` 显式授权；未知策略转独立终端 `analyze --facts-only`。

## 离线显存检查步骤

1. 复用已有 Run（先验 `context_hash` 与源指纹）或通过公共入口 `python <P>/shared/scripts/analyze.py prepare --request FILE` 冻结上下文。
2. 调公共入口 `python <P>/shared/scripts/analyze.py topic --run-dir RUN --name memory`。引擎只读解析以下离线产物：
   - `memory_record.csv` / SQLite `MEMORY_RECORD`：峰值 Allocated / Reserved / Active (MB) 及峰值碎片率 `(Reserved - Allocated) / Reserved`；
   - `operator_memory.csv`：Top 显存分配算子、单次最大分配与未释放（持久/KV Cache/疑似泄漏）分配统计；
   - `npu_module_mem.csv`：PTA / GE / HCCL / APP 模块级峰值预留；
   - `memscope_dump_*.csv` / SQLite `MEMSCOPE_DUMP`、`LEAKS_DUMP`：msMemScope `MALLOC`/`FREE` 配对未释放归属、曲线趋势（`rising_step` / `sawtooth_or_plateau`）与 `OOM` 事件；
   - `*.safetensors`（仅读 8 字节头长 + JSON 元数据，零张量读取）与 `config.json`（P3/P4 模型结构静态权重参考）：与 P0/P1 运行时指标执行非重叠对账（`PTA Allocated + 碎片 + 非 PTA 模块(HCCL/GE/APP)`，避免容器与子模块双计；仅当 `group_mapping` 存在明确 TP 组映射时才自动推算单卡参考权重，否则标明 `global_unsharded_reference`）；`topic --name memory` 对 OOM / 泄漏上升趋势、高碎片与持续未释放分配生成结构化 `Findings`（多源交叉验证时标为 `supported`）。
3. **正向不适用与缺项区分**：
   - 若 `profiler_info_*.json` 明确记录 `profile_memory=false` 且无显存导出表，回执 `topic_status=not_applicable`（原因 `PROFILE_MEMORY_DISABLED`），清晰说明下次如需排查显存/KV Cache 需由用户另行开启 `profile_memory=True`；
   - 若既无显存表也无配置证明，回执 `insufficient_data`（原因 `MEMORY_ARTIFACTS_ABSENT`），绝不以 0 MB 替代未知。
4. **反证与边界**：
   - 高 Reserved 但低 Allocated 提示缓存分配器预留/碎片候选，不直接等同于真实张量泄漏；
   - 未释放分配在推理稳态中常对应权重或预分配 KV Cache 池，需结合生命周期与多步趋势（或 [compare](<../vllm-ascend-profile-compare/SKILL.md>) 前后对比）交叉确认，不凭单步下泄漏定论。

## 交付

草案经 `validate-topic` 校验后调用 `finalize`，在运行根目录同级发布 `summary.md`（大白话显存摘要表）、`report.md` 与 `result.json`。不声称已做 OOM 复现或显存优化实测收益。
