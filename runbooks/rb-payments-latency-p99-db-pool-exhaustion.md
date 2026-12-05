---
id: rb-payments-latency-p99-db-pool-exhaustion
title: 'payments latency_p99: db pool exhaustion'
service: payments
metric: latency_p99
action: increase_pool
tags:
- db_pool_exhaustion
- latency_p99
source: human
---
Increase the DB connection pool size and recycle idle connections.

Prevention: Alert on pool wait time; Load-test pool sizing
