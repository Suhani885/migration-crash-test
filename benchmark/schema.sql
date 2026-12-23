CREATE TABLE customers (
  id         bigserial PRIMARY KEY,
  email      text NOT NULL,
  name       text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE orders (
  id          bigserial PRIMARY KEY,
  customer_id integer NOT NULL,
  status      varchar(20) NOT NULL,
  total       numeric(10, 2) NOT NULL,
  note        text,
  created_at  timestamptz NOT NULL DEFAULT now()
);
