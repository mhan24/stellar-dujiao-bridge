#!/usr/bin/env bash
# Run from the repository root with Docker Compose v2.24.4 or newer.
set -euo pipefail
export DUJIAO_DB_UID=10986 DUJIAO_DB_GID=10986 SORT_PRODUCT_ID=107
project="stellar-smoke-$$"
stack() {
  docker compose --env-file /dev/null -p "$project" --profile sku-sort \
    -f docker-compose.yml -f docker-compose.quotes.yml -f docker-compose.sync.yml \
    -f tests/compose-smoke.yml "$@"
}
cleanup() {
  stack logs --tail 10
  stack down -v --rmi local
}
trap cleanup EXIT
stack build
stack run --rm --no-deps -T --user 0:0 --cap-add CHOWN quote-init python - <<'PY'
import os, sqlite3
db = sqlite3.connect('/shop/dujiao.db')
db.executescript("""
CREATE TABLE orders(id INTEGER PRIMARY KEY,order_no TEXT,deleted_at TEXT);
CREATE TABLE order_items(id INTEGER PRIMARY KEY,order_id INTEGER,product_id INTEGER,sku_id INTEGER,quantity INTEGER,cost_price NUMERIC,deleted_at TEXT);
CREATE TABLE sku_mappings(local_sku_id INTEGER,product_mapping_id INTEGER,upstream_sku_id INTEGER,upstream_price NUMERIC,deleted_at TEXT);
CREATE TABLE product_mappings(id INTEGER,local_product_id INTEGER,connection_id INTEGER,upstream_product_id INTEGER,is_active INTEGER,deleted_at TEXT);
CREATE TABLE site_connections(id INTEGER,exchange_rate NUMERIC,deleted_at TEXT);
CREATE TABLE product_skus(id INTEGER PRIMARY KEY,product_id INTEGER,price_amount NUMERIC,sort_order INTEGER,is_active INTEGER,deleted_at TEXT);
INSERT INTO site_connections VALUES(5,1.15,NULL);
INSERT INTO product_mappings VALUES(2,107,5,900000001,1,NULL);
INSERT INTO sku_mappings VALUES(22,2,1,8.57,NULL);
INSERT INTO orders VALUES(42,'demo',NULL);
INSERT INTO product_skus VALUES(22,107,8.57,0,1,NULL),(23,107,10.00,0,1,NULL);
""")
db.close()
for path, mode in [('/shop/dujiao.db',0o640),('/shop',0o710)]:
    os.chmod(path, mode)
    os.chown(path, 10986, 10986)
PY
stack up -d --wait --wait-timeout 60
stack run --rm --no-deps -T quote-init
stack exec -T sku-sort python - <<'PY'
import sqlite3
with sqlite3.connect('/shop/dujiao.db') as db:
    db.execute("INSERT INTO order_items VALUES(123,42,107,22,2,9.86,NULL)")
    assert db.execute("SELECT sort_order FROM product_skus WHERE id=22").fetchone() == (1,)
PY
stack exec -T stellar-dujiao-bridge python - <<'PY'
import os, urllib.request
from app import quotes
assert os.getuid() == 10001
assert os.statvfs('/dujiao-readonly').f_flag & os.ST_RDONLY
assert quotes.checkout_price("demo",1,2,None) == "8.57"
assert urllib.request.urlopen("http://127.0.0.1:8080/health").status == 200
PY
stack run --rm --no-deps -T minute-sync -watch=false
test "$(stack exec -T test-redis redis-cli -n 1 LLEN asynq:{default}:pending)" = 1
