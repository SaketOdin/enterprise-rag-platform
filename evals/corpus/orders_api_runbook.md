# Orders API Runbook
## Error Code ORD-3107
ORD-3107 means that the inventory service rejected the reservation because stock data is stale. Trigger a stock refresh with `inventoryctl refresh --region <region>` and retry the order.
## Error Code ORD-3110
ORD-3110 means that the customer's address failed validation. No action is needed from the on-call engineer: the shop asks the customer to correct it.
## High latency
If p95 latency is above 800 ms, first look at the connection pool dashboard. Raise the pool size from 50 to 100 with the setting `orders.db.pool.max`.
## Rollback
Roll back with `deployctl rollback orders-api --to previous`. A rollback takes about 4 minutes. Tell the release channel before you start.
