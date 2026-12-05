---
id: rb-orders-db-pool
title: Orders DB connection pool exhaustion
service: orders
metric: latency_p99
action: increase_pool
tags: [database, connection, pool, hikari, timeout, latency]
source: seed
---
Symptoms: orders latency_p99 spikes, error rate rises, logs show `Connection is not available, request
timed out` from HikariPool (connection pool exhausted).

Fix: increase the orders connection pool size (e.g. 20 -> 60) and recycle idle connections. Verify
latency_p99 returns under 300 ms.
