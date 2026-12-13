# 独角订单原始报价保护

选择一种报价来源。独角 SQLite 模式适用于与桥接同机的标准独角部署。自定义下游可直接在签名请求中提供报价。两种模式均只支持每单一个 SKU。

## 独角 SQLite 模式

独角订单行的 `cost_price` 已按连接汇率折算。用之后的汇率倒推原始 EUR 成本可能出错。`install.sql` 在独角插入订单行的同一事务中，按本地商品和 SKU 匹配上游商品 `900000001`，校验当时的价格映射、汇率和订单行成本。只有唯一匹配时才保存订单行 ID、订单 ID、上游 SKU、数量和 EUR 单价。后续同步不会覆盖这条记录。映射不一致时独角仍可记录订单，桥接拒绝采购，需人工核对。

### 用 Docker Compose 上线

适用于 Linux 上使用本地 SQLite 数据库的独角。桥接和独角共用同一台 Docker 主机。独角程序和已有数据库保持原位。不要把 SQLite 目录复制到镜像或挂到网络文件系统。

1. 升级前暂停新订单，处理完待采购订单，备份桥接数据卷。保留原 Compose 项目名和目录，以便继续使用原来的 `bridge-data` 卷。历史订单不回填，未发起采购且缺原始报价的旧订单会被拦截。已发起采购的订单继续使用原幂等键核对。
2. 检查文件所有者、属组和权限。若目录为 700、文件为 640，且属组仅供独角使用，可对目录执行 `chmod g+x /opt/dujiao-next/db`。桥接的附加组需能遍历目录并读取数据库及 WAL、SHM 文件。容器只读挂载整个目录，受信任的桥接进程可以读取库内其他数据。
3. 将下列设置填入项目 `.env`，UID 和 GID 按实际输出填写。不要把备份卷挂给桥接。已有独角应保持运行以维护 WAL 和 SHM 文件。

```bash
stat -c '%u %g %a %n' /opt/dujiao-next/db /opt/dujiao-next/db/dujiao.db*
```

```dotenv
COMPOSE_FILE=docker-compose.yml:docker-compose.quotes.yml
DUJIAO_DB_DIR=/opt/dujiao-next/db
DUJIAO_DB_UID=<数据库文件的数字 UID>
DUJIAO_DB_GID=<数据库文件的数字 GID>
TOP_PLAN_LIMIT=30
```

在桥接项目根目录执行以下命令。首次启动会写入独角库。确保磁盘空间足够保存整库备份。

```bash
docker compose config -q
docker compose up -d --build
docker compose ps -a
docker compose logs --tail=30 quote-init stellar-dujiao-bridge
curl --fail http://127.0.0.1:8091/health
```

- `quote-init` 使用独角数据库所属用户运行，禁用网络。新装或触发器定义发生变化时先用 SQLite 在线备份把独角库保存到 `quote-backups` 命名卷，文件权限为 0600。通过完整性检查后才安装触发器，提交前编译检查订单插入语句。已安装相同版本时只检查，不重复备份或重建。
- 初始化成功显示 `Exited (0)`。数据库缺失、表结构不兼容或备份失败时新服务不会启动。查阅初始化日志，修正后重新执行 `docker compose up -d --build`。桥接使用只读挂载，启动时检查报价表和触发器。
- 恢复接单前，确认签名接口 `/api/v1/upstream/status` 中 `orders.quote_source` 为 `dujiao_sqlite`。缺失、重复或不匹配的订单报价返回 409，数据库暂时不可读返回 503。若同时传入签名报价，两者必须相同。

### 备份与停用

查找备份并按日志中的实际文件名导出。备份包含完整独角数据，需要妥善保管。不要执行 `docker compose down -v`，该参数会删除桥接数据和报价备份卷。

```bash
docker compose run --rm --no-deps quote-init ls -l /backups
umask 077
docker compose run --rm --no-deps -T quote-init cat /backups/dujiao-before-quotes-实际文件名.db > dujiao-backup.db
```

停用前先暂停接单，切换到可用的签名报价来源，确认后再移除 Compose 覆盖文件。若需要移除触发器，先备份再在独角库执行 `DROP TRIGGER IF EXISTS stellar_capture_order_quote`，保留报价表供核账。日常升级继续使用同一份 `.env`。

## 签名请求模式

不配置 `DUJIAO_QUOTE_DB_PATH` 时，下游必须在创建订单时保存原始 EUR 单价，并随采购请求 JSON 一起签名。字段为 `"quoted_unit_price": "8.57"` 和 `"quote_currency": "EUR"`。金额为一张卡整个销售期的采购价，最多两位小数。下游应从可信订单记录读取，不能使用客户端传价或重试时的最新映射。未提供报价返回 409，格式错误返回 400。

## 上游扣款核对

采购前复核单价、规格和余额。Stellar 仍可能在校验后以不同价格结算。若触发 `charge_review=1`，用保存的上游订单号核对实扣、原始报价、数量和交付状态。先确认是否已经扣款，再处理取消、退款或交付。不要通过新建订单或更换幂等键重试。
