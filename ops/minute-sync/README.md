# 独角每分钟价格／库存同步

此工具向 Dujiao-Next 使用的 Asynq Redis 队列投递 `upstream:sync_stock`，由独角原生 worker 执行。依赖独角当前版本仍使用该任务名、`default` 队列和相应 Redis 数据库；升级独角后应核对兼容性。

任务去重时间 55 秒、超时 45 秒、失败最多重试 1 次，完成记录保留 2 分钟。timer 在每分钟第 15 秒运行；独角内置 5 分钟任务可以保留。此工具不刷新 Stellar 目录、不采购、不退款，也不维护 SKU 排序。

## Docker Compose

在项目根目录的 `.env` 中追加同步覆盖文件并指定单独的 Redis 配置文件。已有独角 SQLite 报价保护时使用以下设置。

```dotenv
COMPOSE_FILE=docker-compose.yml:docker-compose.quotes.yml:docker-compose.sync.yml
MINUTE_SYNC_ENV_FILE=/opt/dujiao-next/minute-sync.env
```

使用签名请求报价时，移除中间的 `docker-compose.quotes.yml`。Redis 配置文件沿用下文格式，仅提供给同步容器。Linux 默认使用主机网络，可继续使用独角的本机 Redis 地址。若 Redis 位于现有 Docker 网络，将 `MINUTE_SYNC_NETWORK_MODE` 设为网络名称，并将 `REDIS_ADDR` 改为该网络中的服务名和端口。

若已启用宿主机的 `dujiao-minute-sync.timer`，先停止它。在根目录执行 `docker compose up -d --build`，然后用 `docker compose logs -f minute-sync` 检查日志。容器每分钟第 15 秒运行，Redis 连接失败时记录错误，下一分钟继续尝试。移除覆盖文件前可用 `docker compose stop minute-sync` 停止该容器。

## 宿主机构建和安装（可选）

需要 Go 1.24 或兼容版本。以下示例假设独角部署在 `/opt/dujiao-next`，服务名为 `dujiao-next.service`；路径或服务名不同需同时修改 systemd 配置。

```bash
cd ops/minute-sync
go build -o /tmp/dujiao-minute-sync .
sudo install -m 0755 /tmp/dujiao-minute-sync /opt/dujiao-next/dujiao-minute-sync
sudo install -m 0644 dujiao-minute-sync.service /etc/systemd/system/
sudo install -m 0644 dujiao-minute-sync.timer /etc/systemd/system/
```

创建 `/opt/dujiao-next/minute-sync.env`，使用与独角 Asynq worker 完全相同的 Redis 地址、密码和数据库编号。下面只是示例，不能直接假定独角使用数据库 1：

```dotenv
REDIS_ADDR=127.0.0.1:6380
REDIS_DB=1
REDIS_PASSWORD=
```

```bash
sudo chmod 600 /opt/dujiao-next/minute-sync.env
sudo systemctl daemon-reload
sudo systemctl start dujiao-minute-sync.service
sudo journalctl -u dujiao-minute-sync.service -n 20 --no-pager
sudo systemctl enable --now dujiao-minute-sync.timer
sudo systemctl list-timers dujiao-minute-sync.timer
```

`price and inventory sync queued` 只表示成功入队；还需要检查独角 worker 日志和商店价格／库存，确认任务实际执行。`sync already queued` 表示去重生效，不是失败。

## 检查与停用

```bash
go test ./...
go vet ./...
sudo systemctl disable --now dujiao-minute-sync.timer
```

停用辅助 timer 后，独角内置同步任务继续按自身配置运行。
