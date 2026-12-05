---
id: rb-orders-memory-leak
title: Orders service memory leak / heap exhaustion
service: orders
metric: memory_pct
action: restart
tags: [memory, heap, oom, gc, leak]
source: seed
---
Symptoms: orders memory_pct climbs steadily, GC pauses increase, logs show heap usage warnings and
`OutOfMemoryError` approaching limit.

Fix: rolling restart of the orders pods to reclaim heap. Verify memory_pct drops below 60% and latency
normalises. Open a follow-up ticket to capture a heap dump for the leak.
