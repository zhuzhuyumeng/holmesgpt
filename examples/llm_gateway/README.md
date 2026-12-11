# 大模型网关运维示例

监控进程扫描网关的请求与上游尝试记录并触发告警。调查进程优先用带请求证据的规则完成可判定事件，再把混合信号和缺少证据的事件交给 HolmesGPT。HolmesGPT 通过内置 HTTP 连接器读取路由指标和请求链路，返回的诊断需要通过证据校验。

## 多项目演示

两个项目的路由都叫 `shared-route`，首条请求的 ID 也相同。`project-a` 的客户端全成功，但有上游重试。`project-b` 的 429 来自网关本地限流。SQLite 以项目和请求 ID 关联上游尝试，以项目和路由去重。旧版数据库会在初始化时迁到 `default` 项目，已有请求、尝试和事件编号都能继续查询。

```bash
poetry install --with dev
gateway_ops_dir=$(mktemp -d)
gateway_ops_db="$gateway_ops_dir/gateway.sqlite"
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" seed --multi-project --at 1800000000
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" monitor --once --at 1800000000
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" notify --once
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" notify --once
```

首次通知输出两条 `oncall_alert`，第二次没有新通知。此时可以先检查告警，再启动 HolmesGPT。删除 `--once` 可持续扫描或投递。`notify --webhook-url` 可接值班接收器，重试携带相同的 `Idempotency-Key`，接收端可据此去重。

准备一个支持工具调用和 JSON Schema 的模型，按现有 HolmesGPT 配置方式提供 `MODEL` 和模型凭证。下面为 `project-a` 设置单次模型调用额度，用于演练规则降级。

```bash
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" set-budget --project project-a --incident-calls 1
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" serve &
cp examples/llm_gateway/holmes.yaml "$gateway_ops_dir/config.yaml"
HOLMES_CONFIGPATH_DIR="$gateway_ops_dir" \
  HOLMES_HOST=127.0.0.1 HOLMES_PORT=5050 \
  HOLMES_MODEL_BUDGET_URL=http://127.0.0.1:8765/ops/model-budget \
  OVERRIDE_MAX_OUTPUT_TOKEN=512 poetry run python server.py &
```

两个服务就绪后，运行调查 Worker 并查看报告和用量。

```bash
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" worker --once --holmes-first
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" incidents
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" usage
```

启用预算的 HolmesGPT 实例处理携带事件租约的非流式调查。默认工具集是 `llm_gateway`，由 `HOLMES_MODEL_BUDGET_TOOLSETS` 配置。取证接口从租约确定项目、路由和窗口，模型只提交查询参数。预算也从租约确定归属，每个上游模型尝试都要预占额度，成功响应按返回的实际 tokens 结算。没有用量回执的尝试保留预占额，在 `usage` 中可见。默认每个事件 15,000 tokens、4 次模型调用、90 秒，每个项目每天 150,000 tokens，日额度按 UTC 计算。预算被拒绝时，Worker 会存带请求证据的规则报告。HolmesGPT 不可用时，两次重试失败后也会生成规则报告，值班通知和监控扫描各自运行。

在新建的演练库省略 `--holmes-first` 可验证默认策略。两条 429 示例都能从记录直接判断，`worker --once` 输出 `investigations_rule_based`，`usage` 为空。`--holmes-first` 用于演练模型取证和降级。预算模式下，`default` 项目收到服务端的租约要求后会带当前租约继续调查，真正的模型调用照常计入项目额度。

## 接收 Alertmanager 告警

Alertmanager 可把 `GatewayRateLimit` 发给 `/ops/alerts/alertmanager`，同时把 `severity="critical"` 的告警发给独立值班接收器。示例配置中的两个接收地址应指向各自的服务，调查接收器的 bearer 凭证与取证服务的 `GATEWAY_ALERTMANAGER_TOKEN` 一致。告警需带 `project_id` 和 `route_id` 标签。调查入口按项目、路由、fingerprint 和 `startsAt` 去重，重复收到已恢复的告警也会保留原结束状态。 [Alertmanager 示例配置](alertmanager.example.yaml)

```text
Alertmanager → 值班接收器
            → 调查事件入口 → Worker → HolmesGPT
```

## 1. 复现告警

从仓库根目录运行，使用项目支持的 Python 3.10–3.13 和 Poetry。

```bash
poetry install --with dev
gateway_demo_dir=$(mktemp -d)
poetry run python -m examples.llm_gateway --db "$gateway_demo_dir/gateway.sqlite" seed --at 1800000000
poetry run python -m examples.llm_gateway --db "$gateway_demo_dir/gateway.sqlite" monitor --once --at 1800000000
poetry run python -m examples.llm_gateway --db "$gateway_demo_dir/gateway.sqlite" monitor --once --at 1800000000
```

首次扫描输出 `{"incidents_created":[1,2]}`，第二次输出空列表。三个路由各有 100 次客户端请求。

| 路由 | 客户端成功 | 上游调用 | 上游 429 | 网关本地 429 |
|---|---:|---:|---:|---:|
| `route-a` | 100 | 130 | 30 | 0 |
| `route-b` | 70 | 70 | 0 | 30 |
| `route-c` | 100 | 100 | 0 | 0 |

使用 `monitor` 持续运行时，每 30 秒检查最近 5 分钟。上游规则要求该窗口至少有 100 次访问上游的客户端请求、平均尝试次数至少 1.2，并出现上游 `429`。本地规则用至少 100 次客户端请求和 10% 的本地限流占比。满足样本量的正常窗口会关闭相应的活跃告警。

## 2. 让 HolmesGPT 调查

为 HolmesGPT 配置一个支持工具调用和 JSON Schema 响应的模型及其凭证。沿用上一步的 `gateway_demo_dir`，在同一个终端执行。

```bash
poetry run python -m examples.llm_gateway --db "$gateway_demo_dir/gateway.sqlite" serve &
cp examples/llm_gateway/holmes.yaml "$gateway_demo_dir/config.yaml"
HOLMES_CONFIGPATH_DIR="$gateway_demo_dir" HOLMES_HOST=127.0.0.1 HOLMES_PORT=5050 poetry run python server.py &
```

两个服务就绪后，可以先独立检查一条链路，再让监控进程提交之前存下的两条告警。

```bash
curl -fsS 'http://127.0.0.1:8765/ops/request-trace?request_id=route-a-000'
poetry run python -m examples.llm_gateway --db "$gateway_demo_dir/gateway.sqlite" worker --once --holmes-first --holmes-url http://127.0.0.1:5050
poetry run python -m examples.llm_gateway --db "$gateway_demo_dir/gateway.sqlite" incidents
```

`route-a-000` 的客户端收到 200，链路中是上游 A 的 `429` 和上游 B 的 200。`route-b-000` 带有网关本地限流标记，链路中有零次上游调用。报告预期分别给出 `upstream_rate_limit` 和 `gateway_rate_limit`，附上本路由、同一告警时间窗内的请求 ID。报告证据不匹配时，事件保留失败原因，30 秒后可重试。

分别启动 `monitor` 和 `worker` 即可持续处理当前流量。调查进程按项目轮转，每个项目最多同时持有两个有效调查租约。过期任务可由其他进程领取，保存诊断或重试时会同时核验领取令牌、租约有效期和事件状态。结束示例时可通过当前 shell 的 `jobs` 查看并停止后台服务。

## 3. 回放候选路由

模拟器将同一批 100 个请求分别送入原路由和候选路由。两个模拟上游的容量、耗时和费用固定，筛选结果供值班人员评审。

```bash
poetry run python -m examples.llm_gateway replay --weight-a 0
poetry run python -m examples.llm_gateway replay --weight-a 40
poetry run python -m examples.llm_gateway replay --weight-a 40 --cost-budget 155
```

全切到 B 会超出预留容量。40/60 方案的上游调用从 130 次降至 100 次，成功请求的模拟 P95 从 210 ms 降至 160 ms，费用从 150 增至 160 个模拟单位。把预算降至 155 时，同一候选方案会被门禁拦下。

## 4. 灰度发布与自动回滚

用本地测试网关和模拟流量演练整条链路。每条命令独立创建测试网关库和运维库，无需模型或供应商凭证。

```bash
poetry run python -m examples.llm_gateway rollout demo --scenario healthy
poetry run python -m examples.llm_gateway rollout demo --scenario regression
poetry run python -m examples.llm_gateway rollout demo --scenario timeout
```

| 场景 | `states` 中的状态 | `final_route` 中 A/B 权重 |
|---|---|---:|
| 正常 | `pending → observing → promoting → promoted` | 40/60 |
| 客户端错误率和 P95 恶化 | `pending → observing → rolling_back → rolled_back` | 80/20 |
| 等不到有效样本 | `pending → observing → rolling_back → rolled_back` | 80/20 |

处置 Worker 核验活跃告警中的请求链路和窗口指标后，为有明确授权的上游 429 路由建立候选变更。规划和首次写入前都重新检查最近 5 分钟的遥测。要求窗口内仍满足上游 429 的门槛，最近一次上游 429 在 60 秒以内。窗口内出现本地限流或达到上游 5xx、超时告警门槛时，自动处置会停在首次写入前。回放检查容量余量、成功数、费用和上游尝试次数。通过后，按项目、路由和请求 ID 哈希，将约 10% 的请求分给候选配置。演练输出记录了配置版本，初始为 1，灰度为 2，放量或回滚为 3。

灰度需要两组各至少 50 个样本，最新观测需在 30 秒内。候选组的客户端错误率最多比对照组高 1 个百分点，且上限为 5%。成功请求的 P95 最多升高 10%，每百请求费用需在预算内，每请求的上游 429 次数需下降。判定所用样本写入 `change.observation`，最后一次处置原因写入 `change.reason`。放量时会再次校验配置版本、样本时效和灰度期限。如果 Worker 掉线，测试网关的路由选择仍会在灰度开始 120 秒后自行恢复原权重。

要保留两份数据库并逐步检查，可沿用「多项目演示」中已完成调查的 `$gateway_ops_db`。这里使用可重复的演练时钟。

```bash
gateway_control_db="$gateway_ops_dir/control.sqlite"
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" rollout --control-db "$gateway_control_db" init --project project-a --route shared-route
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" rollout --control-db "$gateway_control_db" run --once --at 1800000000
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" rollout --control-db "$gateway_control_db" probe --project project-a --route shared-route --at 1800000001
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" rollout --control-db "$gateway_control_db" run --once --at 1800000001
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" rollout --control-db "$gateway_control_db" run --once --at 1800000002
poetry run python -m examples.llm_gateway --db "$gateway_ops_db" rollout --control-db "$gateway_control_db" show --project project-a --route shared-route
```

三次 `run --once` 分别推到 `observing`、`promoting`、`promoted`。在 `probe` 加 `--regression`，后两次会进入 `rolling_back`、`rolled_back`。使用 `run` 可每 5 秒执行一次，`probe` 默认以当前时间登记模拟样本。测试在灰度、放量和回滚写入配置后用 `SIGKILL` 终止 Worker，接管进程以原操作 ID 找到网关回执并补写运维状态，配置版本只推进一次。未写入的操作会在 Worker 租约到期后失效。

`run --once` 返回本轮新增或推进的变更。历史由 `show --limit 20 --offset 0` 按项目和路由分页读取。要验证旧告警门禁，在一轮新的两库演练中将首次 `run` 的 `--at` 改为 `1800086400`。预期无新变更且网关版本为 1。

## 5. 监控 Agent 与故障接管

扫描、调查、通知和处置进程可以各自开放 `/metrics`。指标记录距离上次成功轮询或处理一项任务已经过了多久，Prometheus 同时检查端口可达性。独立 `watchdog` 只读运维库，按项目导出调查和通知积压、等待补记账的过期灰度、当天已结算及预占的模型 tokens。库缺失或被锁住时，看门狗仍会响应抓取并返回 `gateway_ops_store_up 0`。这条监控链路无需调用模型。

| 故障或资源状态 | 预期告警 |
|---|---|
| 一个副本掉线或在 120 秒内没有进展，同组仍有可用副本 | `GatewayAgentReplicaUnavailable` |
| 某角色的全部副本掉线或停滞 | `GatewayAgentPoolUnavailable` |
| 看门狗抓取失败，或看门狗仍在线但运维库不可读 | `GatewayWatchdogUnreachable` 或 `GatewayOpsStoreUnavailable` |
| 某项目最早一项未完成调查或通知超过 3 分钟 | `GatewayProjectBacklog`，带项目和队列标签 |
| 灰度到期后仍有待补记账的变更 | `GatewayCanaryReconcileOverdue` |
| 某项目 UTC 当天已结算和预占用量合计达到日预算的 90% | `GatewayModelBudgetNearLimit` |

示例每 5 秒抓取和评估，条件持续 30 秒进入 `firing`。Prometheus 按 `pool` 和 `role` 汇总副本，Alertmanager 把 `component=gateway-ops` 直接送给值班接收器。调查中的任务在 120 秒租约过期后可被其他副本领取，各副本共享项目预算。 [抓取配置](prometheus.example.yaml) · [告警规则](gateway_ops.rules.yaml) · [Alertmanager 配置](alertmanager.example.yaml)

1. 从仓库根目录启动一组使用临时库的进程。空队列演练无需启动 HolmesGPT 或提供模型凭证。

   ```bash
   gateway_health_dir=$(mktemp -d)
   gateway_health_db="$gateway_health_dir/ops.sqlite"
   gateway_health_control="$gateway_health_dir/control.sqlite"
   gateway_python=$(poetry env info --executable)
   "$gateway_python" -m examples.llm_gateway --db "$gateway_health_db" watchdog &
   "$gateway_python" -m examples.llm_gateway --db "$gateway_health_db" worker --metrics-port 9461 &
   gateway_worker_a=$!
   "$gateway_python" -m examples.llm_gateway --db "$gateway_health_db" worker --metrics-port 9462 &
   gateway_worker_b=$!
   "$gateway_python" -m examples.llm_gateway --db "$gateway_health_db" monitor --metrics-port 9463 &
   "$gateway_python" -m examples.llm_gateway --db "$gateway_health_db" notify --metrics-port 9464 &
   "$gateway_python" -m examples.llm_gateway --db "$gateway_health_db" rollout --control-db "$gateway_health_control" run --metrics-port 9465 &
   prometheus --config.file=examples/llm_gateway/prometheus.example.yaml \
     --storage.tsdb.path="$gateway_health_dir/prometheus" --web.listen-address=127.0.0.1:9090 &
   curl -fsS http://127.0.0.1:9460/metrics
   ```

   等服务就绪后，`gateway_ops_store_up` 应为 `1`。Prometheus 的 `gateway_agent_available{role="diagnosis"}` 应有两个值为 `1` 的时间序列。验证送达时，启动 Alertmanager 并将配置中的接收器地址和凭证文件改为演练环境的值。

2. 用 `kill -KILL "$gateway_worker_a"` 终止第一个演练副本。在 `curl -fsS http://127.0.0.1:9090/api/v1/alerts` 中检查单副本告警。再用 `kill -KILL "$gateway_worker_b"` 终止第二个，确认产生整组告警。用原参数重新启动任一个副本，确认整组告警恢复。

3. 运行规则测试和 Python 故障演练。Python 测试会在一个项目正等待 Holmes 响应时终止 Worker，确认接管进程先完成另一个项目，再领取过期任务。还会模拟运维库被锁和灰度到期。

   ```bash
   promtool check config examples/llm_gateway/prometheus.example.yaml
   promtool test rules examples/llm_gateway/gateway_ops.rules.test.yaml
   LITELLM_LOCAL_MODEL_COST_MAP=True poetry run pytest --noconftest -o addopts= -q tests/test_llm_gateway_watchdog.py
   ```

4. 验证自动重启时，先通过当前 shell 的 `jobs` 停止手动启动的进程，再用 Supervisor 管理这些进程。状态变回 `RUNNING` 且 PID 改变，表示替换副本已经拉起。 [Supervisor 配置](supervisord.example.conf) · [Supervisor 配置文档](https://supervisord.org/configuration.html)

   ```bash
   GATEWAY_HEALTH_DIR=$(mktemp -d)
   GATEWAY_HEALTH_ROOT="$PWD"
   GATEWAY_HEALTH_PYTHON=$(poetry env info --executable)
   export GATEWAY_HEALTH_DIR GATEWAY_HEALTH_ROOT GATEWAY_HEALTH_PYTHON
   "$GATEWAY_HEALTH_PYTHON" -m examples.llm_gateway --db "$GATEWAY_HEALTH_DIR/ops.sqlite" \
     rollout --control-db "$GATEWAY_HEALTH_DIR/control.sqlite" run --once
   gateway_supervisor_config=examples/llm_gateway/supervisord.example.conf
   uvx --from supervisor==4.3.0 supervisord -c "$gateway_supervisor_config" &
   uvx --from supervisor==4.3.0 supervisorctl -c "$gateway_supervisor_config" status
   uvx --from supervisor==4.3.0 supervisorctl -c "$gateway_supervisor_config" signal KILL diagnosis:diagnosis-9461
   uvx --from supervisor==4.3.0 supervisorctl -c "$gateway_supervisor_config" status
   uvx --from supervisor==4.3.0 supervisorctl -c "$gateway_supervisor_config" shutdown
   ```

本地演示的所有副本共享同一份 SQLite 运维库。Supervisor 以 `--existing-db` 启动 Worker，数据文件缺失时保留故障信号，恢复后的进程沿用原库的队列。Prometheus 和 Alertmanager 可以独立运行，在 Supervisor 或工作进程停摆时继续告警。

## 接入实际网关

网关可在请求完成后向 `/ops/telemetry/requests` 批量提交脱敏遥测。每批最多 500 条，使用 `GATEWAY_TELEMETRY_TOKEN` 的 Bearer 凭证。事件包括项目、路由、请求 ID、Unix 秒级完成时间、客户端状态、可选的首 token 耗时和有序的上游尝试。同项目同请求的相同批次可重发。已记录请求的字段或尝试发生冲突时，整批返回 `409`。

本地可把 100 个 `503` 请求通过 HTTP 送入，再运行扫描和调查。

```bash
gateway_feed_dir=$(mktemp -d)
gateway_feed_db="$gateway_feed_dir/ops.sqlite"
GATEWAY_TELEMETRY_TOKEN=local-fixture-token \
  poetry run python -m examples.llm_gateway --db "$gateway_feed_db" serve --port 8870 &
gateway_feed_at=$(date +%s)
python3 - "$gateway_feed_at" <<'PY' > "$gateway_feed_dir/requests.json"
import json
import sys

end = int(sys.argv[1])
print(json.dumps({"requests": [
    {"project_id": "demo", "route_id": "chat", "request_id": f"request-{i}",
     "finished_at": end - 1 - i, "client_status": 503,
     "attempts": [{"provider": "demo-upstream", "status": 503}]}
    for i in range(100)
]}))
PY
curl -fsS --retry 5 --retry-connrefused --retry-delay 1 http://127.0.0.1:8870/ops/telemetry/requests \
  -H 'Authorization: Bearer local-fixture-token' -H 'Content-Type: application/json' \
  --data-binary "@$gateway_feed_dir/requests.json"
poetry run python -m examples.llm_gateway --db "$gateway_feed_db" monitor --once --at "$gateway_feed_at"
poetry run python -m examples.llm_gateway --db "$gateway_feed_db" worker --once
poetry run python -m examples.llm_gateway --db "$gateway_feed_db" incidents
```

成功时会看到 `requests_added` 为 100、一条 `upstream_5xx` 事件及保存的请求证据。上游 `5xx` 和显式 `timeout` 按经过上游的逻辑请求统计，达到 100 个样本且受影响比例不少于 10% 时触发。首 token 指标使用 `ttft_ms`，100 个有效样本中至少 10% 达到 2 秒时触发。重试放大在同窗口暂未触发限流、上游 5xx 或超时规则时检查，100 次经过上游的请求平均尝试数达到 1.2 即触发。

实际网关接入使用遥测接口完成取证和诊断。生产灰度还需要网关管理端提供按项目和路由隔离的版本校验与持久化回执，转发端执行灰度期限，并用配置版本来区分候选和对照组的实际观测。 [工具配置](toolsets.yaml)

```bash
LITELLM_LOCAL_MODEL_COST_MAP=True poetry run pytest --noconftest -o addopts= -q \
  tests/test_llm_gateway_example.py tests/test_llm_gateway_multi_project.py \
  tests/test_llm_gateway_holmes.py tests/test_llm_gateway_rollout.py tests/test_llm_gateway_watchdog.py \
  tests/test_llm_gateway_telemetry.py
```
