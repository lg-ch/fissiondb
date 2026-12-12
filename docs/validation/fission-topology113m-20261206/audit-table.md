# Measured local 113M reader topology

All six cases passed the raw-result audit. Each case contains 128 requests over the same 64 validation queries, under a total 4 GB cgroup, with no swap or OOM. Immutable data and metadata cache are shared between the local reader banks.

| CPUs | Reader banks | Clients | QPS | Median ms | p95 ms | Dense recall@10 | Peak RSS MB | Peak cgroup MB |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 1 | 3.293 | 299.805 | 345.720 | 98.90625% | 376.271 | 1422.160 |
| 2 | 1 | 2 | 4.254 | 462.589 | 551.890 | 98.90625% | 460.317 | 1509.409 |
| 2 | 2 | 2 | 4.726 | 420.817 | 470.020 | 98.90625% | 699.548 | 1749.426 |
| 4 | 1 | 4 | 5.028 | 782.012 | 918.559 | 98.90625% | 613.360 | 1669.489 |
| 4 | 2 | 4 | 4.754 | 831.621 | 923.208 | 98.90625% | 837.091 | 1893.482 |
| 4 | 4 | 4 | 5.120 | 760.977 | 944.905 | 98.90625% | 1327.882 | 2385.347 |

MB and GB are decimal. Opening, cache eviction and warmup are excluded from served latency, included in total cgroup memory. QPS includes client processing between requests. The original unqualified first case is preserved and excluded. No performance projection is made.
