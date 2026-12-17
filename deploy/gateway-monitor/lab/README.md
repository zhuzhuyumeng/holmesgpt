# 多节点故障演练

在装有 Docker Compose、Python 3.9+ 和 OpenSSL 的机器上，从本目录执行。需要上级目录的 monitor.py 和 policy.py 已支持 collect_remote_targets 和 save_target。脚本优先复用本机已有的 aigw-upstream:1.113.0rc2，否则构建 Dockerfile。仅通过 lab.sh 操作，保留首次生成的数据库密码和容器配置。

```bash
./lab.sh up
./lab.sh status
./lab.sh fail db
./lab.sh recover
python3 smoke.py
```

打开 http://127.0.0.1:15071/ 查看最近一次采集与历史告警。端口冲突时先执行 `export LAB_PORT=15072`。每次手动操作后等待面板刷新，先确认全部正常再运行 smoke.py。自动测试依次停止数据库、缓存、两者，每次检查 HTTP 状态后恢复。中断时运行 recover。

| fail 参数 | 网关 | 订单服务 | 库存服务 |
|---|---|---|---|
| db | 502 | 503 | 200 |
| cache | 502 | 200 | 503 |
| both | 502 | 503 | 503 |

还可以单独停止 orders、inventory 或 gateway。网关会真实请求两个服务，订单服务查询 PostgreSQL，库存服务执行 Redis PING。采集器每轮完成后等待 3 秒，串行采集可能跨越故障切换时间。历史告警保留在演练卷中，不代表当前故障。面板只展示探测数据，不调用模型或发送通知。

运行 `./lab.sh down` 删除本演练容器、网络和数据卷，包含历史告警。修改挂载脚本后可用 down 和 up 重建。单机容器共享宿主机，不能据此推断跨主机网络分区或高可用表现。
