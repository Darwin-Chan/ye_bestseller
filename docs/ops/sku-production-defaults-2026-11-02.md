# 正式 SKU 同款默认配置变更

日期：2026-11-02

## 变更

正式分析入口的默认同款判别配置统一为：

| 参数 | 变更前 | 变更后 | 语义 |
| --- | ---: | ---: | --- |
| `matching.candidates` | 6 | 4 | 每个 SKU 最多保留 4 个候选 |
| `matching.min_score` | 4 | 4 | 分数低于 4 的新关系不交模型判断，保持未判断 |

正式程序从 `AnalysisConfig.from_file()` 读取 `config/analysis.toml` 的 `[matching]`，缺失键时由 `MatchingConfig` 的代码默认和解析器回退共同保证 `4/4`。公开示例配置也与正式默认值一致。

## 缓存与数据保护

判断缓存键仍是证据版本对与模型/规则署名，不包含候选上限或分数下限。已有同署名判断继续可读；本次没有删除、迁移或重写正式缓存，没有修改生产数据库中的历史分组结果，也没有发起模型请求。

## 业务规则

同码优先直接归组、异码默认分开、模型不能修改商家编码规则、人工依据优先、证据不足保持未判断、低置信度不解释为不同款等规则不变。

## 非生产旧值

第七步研究材料和 `tools/examples/sku_baseline/analysis.toml` 是历史实验/离线夹具，仍可能显式写 `candidates=6`，不属于正式程序默认入口，本次不修改。

## 实施验收

- 正式 `config/analysis.toml` 实际加载：`candidates=4`、`min_score=4`。
- `config/analysis.example.toml` 实际加载：`candidates=4`、`min_score=4`。
- `tests/test_matching_usage.py`：5 项通过；进度断言已改为读取当前配置的候选上限。
- 配置、分数下限、缓存签名和分析复用回归：36 项通过；其中包含候选上限从 6 改为 4 后旧判断零新增模型调用、仍命中缓存的回归。
- 同码、异码和 SKU 核心规则回归：38 项通过；相关 Python 文件语法检查通过。
- 浏览器 SKU 测试进程在当前沙盒环境中无输出并挂起，已中止；未产生生产写入。
- 分段全量测试未通过，证据见 `.scratch/logs/tickets/sku-production-defaults/01/20261102-04/summary.txt`：隔离副本中的 Git 仓库夹具因 Windows/MSYS 权限错误导致多个重段失败，其余段又在既有真实浏览器测试超时；最终计数对账为 294/2242，结论为环境性 FAILED，不是本次参数测试失败。
- `git diff --check` 通过；正式配置和示例配置的实际加载校验通过。

## 变更文件

- `bestseller_monitor/matching.py`
- `bestseller_monitor/analysis.py`
- `config/analysis.toml`
- `config/analysis.example.toml`
- `README.md`
- `tests/test_matching_floor.py`
- `tests/test_matching_signature.py`
- `tests/test_matching_usage.py`
- `docs/ops/sku-production-defaults-2026-11-02.md`

正式本机配置文件 `config/analysis.toml` 受 `.gitignore` 忽略，不出现在 Git 工作区状态中，但已确认其内容和实际加载值为 `candidates=4`、`min_score=4`。
