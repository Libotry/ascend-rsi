---
name: vllm-ascend-profile-validate
description: 只读校验既有 vLLM-Ascend profiling 数据的格式、字段、单位、Rank 覆盖、窗口和可分析能力；可独立调用，不采集、导出或安装依赖。
---

# 输入与能力校验

## 独立入口与安全门禁

可直接调用，不依赖总控继承。先加载[输入/隐私/包根约定](<../../shared/references/input-contract.md>)、[指标约定](<../../shared/references/metrics-contract.md>)和[结果约定](<../../shared/references/result-contract.md>)。根 P 从显式根或当前 Skill 实际路径向上最多四层 manifest 定位，验证共享资产，不依赖 cwd。

默认输入只读，仅本地既有导出。禁止采集、SSH、安装、NPU、服务启停、改码、benchmark。先确认宿主离线策略；provider 未知不得读取事实进入模型，转独立终端 facts-only；云 LLM 消费脱敏摘要须**事先显式授权**指定 provider/字段/范围，原始数据不传。CLI 离线不等于宿主全链路无出站。

## 校验步骤

1. 先 doctor 确认资产/本地后端能力；缺项如实报告，不安装。公共入口 `python <P>/shared/scripts/analyze.py`。
2. 用 `inspect --input PATH --output OUT` 只读盘点。核对输入/输出无嵌套、链接逃逸和网络盘；拒绝 pickle/压缩包/未导出二进制。WAL/侧车不修复，要求包外稳定导出。
3. 区分 DB、明细 CSV、聚合 CSV、Trace-only；逐 source/Rank/check 记录 available/missing/ambiguous/incompatible，核验时间单位/measurement_layer，不能按扩展名认全能力。
4. 建 source/capture 身份；DB/CSV 同源不双计。多 DB/框架元数据冲突不覆盖、不按 mtime 任取。框架未知只允许标为通用事实，非 vLLM-Ascend 不作框架专项。
5. `(node_id,rank_id)` 与 expected/observed/missing 分开；缺期望拓扑就是 unknown。PP/TP/DP/EP 角色与 Step 可比性、公共时钟证据独立检查，不把同名 Step 或本地序号当全局对齐。
6. **只校验不强制窗口**。若后续需要区间分析，检查用户窗口/可靠 Step 边界；没有就回 NEEDS_WINDOW，用户明确 full-range 才继续，且不称稳态。
7. 有既有 Run 时核验 context/源指纹；没有且要分析则复用 prepare。冻结后不修改范围；扫描超限明确未覆盖，不只取 Rank0/前 N 行宣称完整。

## 返回与路由

返回格式/源身份、字段能力、Rank/角色/时钟覆盖、候选窗口、可做/不可做 checks 与原因；校验成功不是所有专题完成，空表不是零耗时。

- 用户只要校验：在运行目录同级发布 `summary.md`、`report.md`、`result.json` 并返回三轴回执后停止。
- 全面分析：显式转[总控](<../vllm-ascend-profile/SKILL.md>)或[overview](<../vllm-ascend-profile-overview/SKILL.md>)。
- 用户指定专题：只转[compute](<../vllm-ascend-profile-compute/SKILL.md>)、[communication](<../vllm-ascend-profile-communication/SKILL.md>)、[schedule](<../vllm-ascend-profile-schedule/SKILL.md>)、[memory](<../vllm-ascend-profile-memory/SKILL.md>)或[compare](<../vllm-ascend-profile-compare/SKILL.md>)所需检查，不强制跑全套。

不宣布已做实机验证；所有数值来自公共底座且有 Observation/定位引用。溯源见[来源清单](<../../shared/references/upstream-provenance.md>)。
