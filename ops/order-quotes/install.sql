-- Run against Dujiao's SQLite database, after backup. No historical backfill.
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS stellar_order_quotes (
    item_id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL,
    sku_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    unit_eur TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stellar_quotes_order ON stellar_order_quotes(order_id);
DROP TRIGGER IF EXISTS stellar_capture_order_quote;
CREATE TRIGGER stellar_capture_order_quote AFTER INSERT ON order_items
WHEN NEW.deleted_at IS NULL AND NEW.quantity > 0
BEGIN
    -- Require the order's local unit cost to agree with the mapping in this
    -- transaction. A stale or ambiguous mapping yields no usable quote.
    INSERT INTO stellar_order_quotes(item_id, order_id, sku_id, quantity, unit_eur)
    SELECT NEW.id, NEW.order_id, sm.upstream_sku_id, NEW.quantity, printf('%.2f',sm.upstream_price)
    FROM sku_mappings sm
    JOIN product_mappings pm ON pm.id=sm.product_mapping_id
    JOIN site_connections sc ON sc.id=pm.connection_id
    WHERE sm.local_sku_id=NEW.sku_id AND pm.local_product_id=NEW.product_id
      AND pm.upstream_product_id=900000001 AND pm.is_active=1
      AND pm.deleted_at IS NULL AND sm.deleted_at IS NULL AND sc.deleted_at IS NULL
      AND sm.upstream_price>0 AND sc.exchange_rate>0
      -- Round half up in integer cents. The mapping has two decimals and
      -- the rate six. Floating point would round 4.70 * 1.15 down to 5.40.
      AND (CAST(round(sm.upstream_price * 100) AS INTEGER)
           * CAST(round(sc.exchange_rate * 1000000) AS INTEGER) + 500000)
          / 1000000 = round(NEW.cost_price * 100)
      AND NOT EXISTS (SELECT 1 FROM stellar_order_quotes WHERE item_id=NEW.id)
    GROUP BY NEW.id HAVING count(*)=1;
END;
COMMIT;
