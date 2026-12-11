# 多来源业务异常检测

`holmes checks run` 可以用阈值判断 Prometheus 指标和 Loki 日志聚合，也可以直接探测 HTTP 状态码、JSON 字段和响应时间。规则给出 `pass`、`fail`、`no_data` 或 `error`。查询结果为空、非有限数值或数据覆盖不足时返回 `no_data`，数据源查询失败时返回 `error`。

阈值规则用 `expression` 查询单个数值，用 `operator` 和 `threshold` 指定异常条件。可选的 `required_query` 用同一时间点验证数据覆盖，返回正数后再评估异常条件。若数据源需要请求头，在其 `headers_from_env` 中填写请求头与环境变量名，例如 `Authorization: PROMETHEUS_AUTHORIZATION`。

规则检测无需模型。配置好调查所需工具集后，可为重点规则启用 `investigate_on_failure: true`。同一异常持续期间最多启动一次模型调查。缺数据或查询失败会保留已发现的异常，下一次明确探测到健康才结束这一轮。这个状态保存在当前监控进程内。

## Agent 端故障分析

配置了 `runbooks` 的规则会等本轮观测汇总后，再读取当前错误码和 `related_statuses` 指定的关联检查。Agent 按配置顺序应用第一个匹配项，在报告里给出 `analysis`，包括确认程度、关联观测和下一步核查。缺样本、数据源错误和相关检查本轮未执行都会保留各自状态。`confirmed` 表示证据确认了报告中的故障类别，`suspected` 表示存在需要核实的关联，`insufficient_evidence` 表示还缺证据。

示例中，5xx 超过阈值且依赖探测失败时，Agent 建议先按组件检查主库、日志库和 Redis。5xx 超过阈值且状态接口、依赖均通过，同时错误日志上升时，Agent 建议按追踪 ID 排查业务路径和上游。规则已确认故障类别时直接生成报告。启用 `investigate_on_failure` 时，仍需补证的异常可交给 HolmesGPT 查询配置好的数据源。处置步骤随报告交给值班人员，Agent 用后续观测确认恢复。

## 独立 Agent 的调查成本方案

以下是 `holmes checks` 的接入设计。当前规则检测和 Runbook 已可运行，事件持久化、预算执行和模型升级是本方案的实现项。模型账户、凭证和端点由 Agent 独立配置，取证复用被监控站点的现有接口和遥测源。

### 何时请模型调查

| 事件证据 | Agent 行为 | 模型调用 |
| --- | --- | --- |
| 规则证据已能确认故障类别并给出核查步骤，例如 Intbook 明确报告上游容量耗尽 | 立即出规则报告，附请求 ID、影响范围和复验条件 | 0 次 |
| 关键数据源失联或样本不足 | 报告当前可见现象、缺失证据和应检查的数据源。严重事件直接交给值班人员 | 0 次 |
| 已观察到业务异常，原因待核实，且还有可查的相关证据 | 用 `gpt-5.4-mini-2026-03-17` 做有限的跨来源补查 | 最多 2 次分析请求 |
| 高优先级业务故障经轻量调查后仍存在证据冲突，或影响范围与候选原因未能用现有证据核实 | 把精简后的证据包交给 `gpt-5.4-2026-03-05` 做一次复核 | 额外最多 1 次 |

严重度来自业务探测、用户影响或值班标记。Agent 校验每条关键结论引用的证据 ID、项目归属和时间窗，再决定接受报告还是继续调查。模型输出包括影响、已确认事实、候选原因、待验证项和下一步。首份告警和规则证据随检测结果发出，模型分析在后台补写到同一事件。

### 额度和上下文

| 对象 | 试运行上限 |
| --- | --- |
| 单事件 | 15,000 tokens、4 次上游模型尝试、估算 **0.06 美元**。从首次领取调查起 90 秒，末尾 10 秒留给整理报告 |
| 每项目 UTC 自然日 | 150,000 tokens、估算 **0.60 美元**。任一额度达到 80% 后，余量留给高优先级事件 |
| 轻量调查 | 两次输入分别最多 2,500、3,500 tokens，输出分别最多 700、800 tokens |
| 升级复核 | 最多 4,000 输入 tokens、1,200 输出 tokens。第 4 个尝试名额只在余额充足时用于一次必要的重试或压缩 |
| 取证 | 每事件最多 3 次额外只读查询。单个工具结果压到 800 tokens 以内，合并后仍计入下一轮输入上限 |

输入上限包含系统提示、工具定义和结构化输出约束，输出上限也计入供应商使用量里的推理 tokens。首轮给模型固定时间窗、请求与错误计数、受影响路由、少量代表样本和证据 ID。后续优先聚合、去重和裁剪，保留异常与正常对照。取证范围由 Agent 根据事件的项目、服务和原时间窗约束。完整证据留在 Agent 的持久化存储，模型获得脱敏片段和引用 ID。

### 记账、恢复与降级

在 Agent 端按项目、目标和故障类别归并同一次异常，首版用 Agent 自己的 SQLite 持久卷保存事件 ID、原观察窗口、证据、预算和报告。取证 Worker 领取租约后调用模型。进程恢复后沿用原事件、期限及剩余额度，从原窗口重建证据。连续两轮样本充足且判为正常，可关闭事件。

复用 `model_budget_scope` 接入预占和结算。每次上游尝试前，用估算输入和最大输出同时原子预占事件及项目日额度，保守按无缓存费率估算。重试、升级和模型压缩共用账本。按 `attempt_id` 结算实际用量，缺回执时保留预占。生产计价需要在总 tokens 之外记录输入、输出和可用的缓存用量，并保存当次费率版本。用量超过预占时照实记账、暂停该事件后续调用并记录差额。

预算拒绝、模型不可用或证据冲突仍未消除时，写回规则报告、现有证据、降级原因和人工核查步骤。告警、检测和恢复判定继续按各自的观测执行。

### 成本测算和验收

按 2026-12-03 查询的 OpenAI 标准文本费率、无缓存输入估算。轻量模型每百万输入／输出 tokens 为 0.75／4.50 美元，复核模型为 2.50／15 美元。[GPT-5.4 mini 费率](https://developers.openai.com/api/docs/models/gpt-5.4-mini) · [GPT-5.4 费率](https://developers.openai.com/api/docs/models/gpt-5.4)

- 两轮轻量调查使用 6,000 输入和 1,500 输出 tokens，约 **0.01125 美元**。追加一次复核约 **0.028 美元**，该事件共约 **0.03925 美元**、12,700 tokens。
- 假设一个项目每天有 100 个去重后的事件，85 个出规则报告，15 个做轻量调查，其中 2 个再升级。模型费约 **0.225 美元/天**，约 **6.74 美元/30 天**，每日约 122,900 tokens。上线后用实际事件分布与用量重新估算。
- 先用历史事件回放验证规则结案、有限补查、证据冲突、模型限流、超预算和 Worker 重启。验收同时记录报告时延、结论证据有效率、降级原因、每事件用量和升级率。已经确认的规则事件应保持零模型调用，重试和接管应沿用原预算。
- 先接入事件存储和预算，再试运行轻量调查。使用同一批高优故障回放评估升级模型，按可核验结论的增量及额外用量决定何时启用升级。

## Intbook Docker 演练

1. 从 Docker 宿主机访问 Intbook 映射的 `/api/status`。在容器内运行 Holmes 时，将它和 Intbook 接入同一个 Docker 网络，并用 Intbook 的服务名、容器端口填写地址。
2. 在 Prometheus 中创建 `job_name: intbook`，抓取 Intbook 的 `/metrics`。有 `METRICS_BEARER_TOKEN` 的部署需要在抓取配置中使用相同的 token，并允许抓取方访问指标端口。
3. 用日志采集器把 Intbook 容器的输出送到 Loki，并加 `service="intbook"` 标签。按部署地址填写示例的 Prometheus 和 Loki URL。

Agent 独立部署时，把 `sources` 的 URL 填成从 Agent 所在网络可达的服务地址。

```bash
holmes checks run --checks-file examples/business_checks/intbook.yaml --watch --interval 15 --parallel
```

可以用隔离的测试账号和测试渠道定期调用 `/v1/chat/completions`，用可控的模拟上游返回正常、延迟或 `503`。探测脚本记录响应状态、首 token 时间、流式响应是否完整和请求 ID。先确认正常请求能返回内容，再跑下面几项验收。样例 HTTP 错误率和延迟规则需要五分钟内至少 20 个请求。延迟规则读取 Intbook 进程的整体 P95，单一测试渠道的延迟看业务探测记录。

要由 Agent 自己发送非流式业务探针，可给同一份配置加一个指向测试 `/v1/chat/completions` 的 HTTP 源，在它的 `headers_from_env` 中配置测试令牌。在该检查上沿用 Intbook 的请求头和错误码映射，并引用现有 HTTP runbook。下面的片段放在 `checks` 列表里，`intbook-business` 对应新加的源。

```yaml
- name: intbook-completion
  query: Inspect the failed test completion and identify the affected channel.
  rule:
    type: http
    source: intbook-business
    method: POST
    request_json:
      model: test-model
      messages:
        - role: user
          content: Respond with OK.
      max_tokens: 8
      stream: false
    expected_json:
      object: chat.completion
    detect_application_errors: true
  runbooks: *intbook-http-runbooks
```

| 演练动作 | 预期结果 |
| --- | --- |
| 停止测试 Intbook 容器 | HTTP 探测 `fail`，Prometheus 抓取检查在下一轮发现失败 |
| 给测试上游增加延迟 | 业务探测记录到首 token 变慢，延迟超过门槛时相应规则 `fail` |
| 让测试上游持续返回 `503` | 状态接口可继续通过，实际调用、HTTP 错误率和日志规则能反映异常 |
| 暂停 Intbook 日志采集 | Loki 在窗口中收不到日志时标为 `no_data` |
| 恢复测试上游和采集 | 有足量的新数据后，相关规则回到 `pass` |

## 错误码和请求追踪

HTTP 探测失败时，`--output json` 给出归类后的 `error_code`，并在 `evidence` 里记录 HTTP 状态、可用的原始业务错误码和请求 ID。Intbook 示例从 `X-Intbook-Trace-Id` 提取请求 ID。业务码归类可通过 HTTP 源的 `error_code_map` 配置。探测还可以开启 `detect_application_errors`，识别成功 HTTP 状态里的 JSON 失败响应。

| 观测结果 | `error_code` |
| --- | --- |
| `401` 且业务码为空 | `authentication_required` |
| `403` 带 `insufficient_user_quota` | `quota_exhausted` |
| `429` 或已知 `rate_limit_exceeded` | `rate_limited` |
| `503` 带 `model_not_found` | `model_unavailable` |
| `503` 带 `upstream_capacity_exhausted` | `upstream_capacity_exhausted` |
| `502` 带 `upstream_connection_error` | `upstream_connection_error` |
| `504` 或已知 `upstream_timeout` | `upstream_timeout` |
| 探测本身超时 | `probe_timeout` |
| Prometheus 或 Loki 返回 `401` | `source_authentication_required` |

Intbook 的 `ai_gateway_http_errors_total` 计数口径是 HTTP `5xx`。鉴权、配额和限流等 `4xx` 可通过对应 API 探测或关联请求日志定位。比对 API 响应时可将示例 HTTP 源指向 `/v1/models`，完成带测试凭证的业务检测时，通过 `headers_from_env` 加载 `Authorization` 请求头。
