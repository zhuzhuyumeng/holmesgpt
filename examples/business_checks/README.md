# 多来源业务异常检测

`holmes checks run` 可以用阈值判断 Prometheus 指标和 Loki 日志聚合，也可以直接探测 HTTP 状态码、JSON 字段和响应时间。规则给出 `pass`、`fail`、`no_data` 或 `error`。查询结果为空、非有限数值或数据覆盖不足时返回 `no_data`，数据源查询失败时返回 `error`。

阈值规则用 `expression` 查询单个数值，用 `operator` 和 `threshold` 指定异常条件。可选的 `required_query` 用同一时间点验证数据覆盖，返回正数后再评估异常条件。若数据源需要请求头，在其 `headers_from_env` 中填写请求头与环境变量名，例如 `Authorization: PROMETHEUS_AUTHORIZATION`。

规则检测无需模型。配置好调查所需工具集后，可为重点规则启用 `investigate_on_failure: true`。同一异常持续期间最多启动一次模型调查。缺数据或查询失败会保留已发现的异常，下一次明确探测到健康才结束这一轮。这个状态保存在当前监控进程内。

## Agent 端故障分析

配置了 `runbooks` 的规则会等本轮观测汇总后，再读取当前错误码和 `related_statuses` 指定的关联检查。Agent 按配置顺序应用第一个匹配项，在报告里给出 `analysis`，包括确认程度、关联观测和下一步核查。缺样本、数据源错误和相关检查本轮未执行都会保留各自状态。`confirmed` 表示证据确认了报告中的故障类别，`suspected` 表示存在需要核实的关联，`insufficient_evidence` 表示还缺证据。

示例中，5xx 超过阈值且依赖探测失败时，Agent 建议先按组件检查主库、日志库和 Redis。5xx 超过阈值且状态接口、依赖均通过，同时错误日志上升时，Agent 建议按追踪 ID 排查业务路径和上游。规则已确认故障类别时直接生成报告。启用 `investigate_on_failure` 时，仍需补证的异常可交给 HolmesGPT 查询配置好的数据源。处置步骤随报告交给值班人员，Agent 用后续观测确认恢复。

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
