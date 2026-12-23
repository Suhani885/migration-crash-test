# Benchmark

14 common migrations, each run on a fresh copy of the database with 2,000,000 rows per table while simulated users made 200 requests a second. A request waiting over 200 ms counts as blocked. Run on 23 December 2026; reproduce with `python benchmark/run.py --rows 2000000 --fix`.

- **Caught:** 8 of 10 dangerous migrations.
- **False alarms:** 0 of 4 safe migrations were flagged.
- **AI fixes:** made 7 of 8 flagged migrations safer, 6 of them to zero blocked requests. Blocked requests fell from 3,493 to 277 (92% fewer).
  Every fix was run under the same traffic and leaves the same final schema and data.

| Migration | Expected | Your migration: blocked (worst wait) | AI rewrite: blocked (worst wait) |
|---|---|---|---|
| Add index | 🔴 dangerous | 179 of 315 (1.6 s) | 0 of 300 (0 ms) ✅ |
| Add unique index | 🔴 dangerous | 596 of 659 (3.3 s) | 0 of 438 (0 ms) ✅ |
| Index on expression | 🔴 dangerous | 542 of 619 (3.1 s) | 0 of 452 (0 ms) ✅ |
| Widen int to bigint | 🔴 dangerous | 761 of 805 (4.0 s) | 1 of 1,678 (201 ms) ✅ |
| Set not null | 🔴 dangerous | 0 of 42 (0 ms) | – |
| Add check constraint | 🔴 dangerous | 0 of 38 (0 ms) | – |
| Add foreign key | 🔴 dangerous | 120 of 180 (887 ms) | 0 of 193 (0 ms) ✅ |
| Add unique constraint | 🔴 dangerous | 401 of 450 (2.2 s) | 0 of 412 (0 ms) ✅ |
| Backfill update | 🔴 dangerous | 618 of 955 (4.4 s) | 0 of 917 (0 ms) ✅ |
| Combined | 🔴 dangerous | 276 of 318 (1.6 s) | no safer version found |
| Add column constant default | 🟢 safe | 0 of 0 (0 ms) | – |
| Create index concurrently | 🟢 safe | 0 of 136 (0 ms) | – |
| Widen varchar | 🟢 safe | 0 of 3 (0 ms) | – |
| Rename column | 🟢 safe | 0 of 1 (0 ms) | – |

## The AI's rewrites

### Add index

use CREATE INDEX CONCURRENTLY to avoid long exclusive locks on the orders table

```sql
-- why: use CREATE INDEX CONCURRENTLY to avoid long exclusive locks on the orders table
-- no-transaction
CREATE INDEX CONCURRENTLY orders_customer_id_idx ON orders (customer_id);
```

### Add unique index

use CREATE UNIQUE INDEX CONCURRENTLY to avoid long exclusive lock while building the unique index

```sql
-- why: use CREATE UNIQUE INDEX CONCURRENTLY to avoid long exclusive lock while building the unique index
-- no-transaction
CREATE UNIQUE INDEX CONCURRENTLY customers_email_idx ON customers (email);
```

### Index on expression

Build the lower‑email index concurrently and outside a transaction to avoid long‑lasting locks

```sql
-- why: Build the lower‑email index concurrently and outside a transaction to avoid long‑lasting locks
-- no-transaction
CREATE INDEX CONCURRENTLY customers_lower_email_idx ON customers (lower(email));
```

### Widen int to bigint

replace the blocking type change with a new bigint column that is backfilled in small batches and swapped in a fast rename

```sql
-- why: replace the blocking type change with a new bigint column that is backfilled in small batches and swapped in a fast rename

-- no-transaction

/* 1. add a new bigint column that will become the final customer_id */
ALTER TABLE orders ADD COLUMN customer_id_bigint bigint;

/* 2. keep the two columns in sync for new writes while back‑filling */
CREATE OR REPLACE FUNCTION orders_sync_customer_id() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.customer_id_bigint := NEW.customer_id;
    RETURN NEW;
END;
$$;

CREATE TRIGGER orders_sync_customer_id_trg
BEFORE INSERT OR UPDATE OF customer_id ON orders
FOR EACH ROW EXECUTE FUNCTION orders_sync_customer_id();

/* 3. back‑fill the new column in tiny batches – each UPDATE runs and commits on its own */
DO $$
DECLARE
    batch_size   integer := 10000;
    rows_updated integer;
BEGIN
    LOOP
        /* update at most batch_size rows that are still NULL */
        UPDATE orders
        SET    customer_id_bigint = customer_id
        WHERE  customer_id_bigint IS NULL
        AND    ctid IN (
                 SELECT ctid
                 FROM   orders
                 WHERE  customer_id_bigint IS NULL
                 LIMIT  batch_size
               );
        GET DIAGNOSTICS rows_updated = ROW_COUNT;

        /* exit when no more rows need updating */
        IF rows_updated = 0 THEN
            EXIT;
        END IF;

        /* commit the batch so the lock is released quickly */
        COMMIT;
    END LOOP;
END;
$$;

/* 4. make the new column NOT NULL (fast because it is already fully populated) */
ALTER TABLE orders ALTER COLUMN customer_id_bigint SET NOT NULL;

/* 5. drop the trigger – writes are now safe on the original column alone */
DROP TRIGGER orders_sync_customer_id_trg ON orders;
DROP FUNCTION orders_sync_customer_id();

/* 6. drop the old integer column and rename the new one to the original name */
ALTER TABLE orders DROP COLUMN customer_id;
ALTER TABLE orders RENAME COLUMN customer_id_bigint TO customer_id;

/* 7. (optional) recreate any foreign‑key that referenced orders.customer_id */
-- example, if there was a FK from other_table(customer_id) to orders(customer_id):
-- ALTER TABLE other_table
--   ADD CONSTRAINT other_table_customer_id_fkey
--   FOREIGN KEY (customer_id) REFERENCES orders(id);

/* 8. clean up – nothing else to keep */
-- migration complete; the table now has customer_id as bigint with no prolonged locks.
```

### Add foreign key

add the foreign key using NOT VALID and a temporary concurrent index, then validate and drop the helper index to avoid long exclusive locks and leave the schema identical to the original

```sql
-- why: add the foreign key using NOT VALID and a temporary concurrent index, then validate and drop the helper index to avoid long exclusive locks and leave the schema identical to the original

-- no-transaction
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_customer_id_helper ON orders(customer_id);

-- no-transaction
ALTER TABLE orders
  ADD CONSTRAINT orders_customer_fk
  FOREIGN KEY (customer_id) REFERENCES customers(id) NOT VALID;

-- no-transaction
ALTER TABLE orders
  VALIDATE CONSTRAINT orders_customer_fk;

-- no-transaction
DROP INDEX CONCURRENTLY IF EXISTS idx_orders_customer_id_helper;
```

### Add unique constraint

create the unique index concurrently then attach the constraint, avoiding long exclusive locks

```sql
-- why: create the unique index concurrently then attach the constraint, avoiding long exclusive locks
-- no-transaction
CREATE UNIQUE INDEX CONCURRENTLY idx_customers_email_unique ON customers (email);
ALTER TABLE customers ADD CONSTRAINT customers_email_unique UNIQUE USING INDEX idx_customers_email_unique;
```

### Backfill update

create a partial index to target only rows needing change and update them in small SKIP LOCKED batches that commit after each batch, eliminating long exclusive locks

```sql
-- why: create a partial index to target only rows needing change and update them in small SKIP LOCKED batches that commit after each batch, eliminating long exclusive locks  

-- no-transaction
CREATE INDEX CONCURRENTLY idx_orders_even_unarchived ON orders (id) WHERE (id % 2 = 0 AND status <> 'archived');

-- no-transaction
CREATE OR REPLACE PROCEDURE batch_update_orders()
LANGUAGE plpgsql
AS $$
DECLARE
    batch_size   integer := 5000;
    rows_updated integer;
BEGIN
    LOOP
        UPDATE orders o
        SET    status = 'archived'
        FROM  (
                 SELECT id
                 FROM   orders
                 WHERE  id % 2 = 0
                 AND    status <> 'archived'
                 LIMIT  batch_size
                 FOR UPDATE SKIP LOCKED
               ) s
        WHERE  o.id = s.id;

        GET DIAGNOSTICS rows_updated = ROW_COUNT;
        IF rows_updated = 0 THEN
            EXIT;
        END IF;

        COMMIT;  -- finish this batch before starting the next
    END LOOP;
END;
$$;

CALL batch_update_orders();

DROP PROCEDURE IF EXISTS batch_update_orders();

-- no-transaction
DROP INDEX CONCURRENTLY IF EXISTS idx_orders_even_unarchived;
```

