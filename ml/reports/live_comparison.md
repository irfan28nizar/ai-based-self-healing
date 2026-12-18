| Fault | Rules detected | Rules MTTD (s) | Learned detected | Learned MTTD (s) |
| --- | --- | --- | --- | --- |
| crash | 3/3 | [24.1, 28.2, 30.2] | 3/3 | [28.2, 26.2, 28.2] |
| error | 3/3 | [34.2, 28.2, 30.2] | 1/3 | [None, None, 68.4] |
| dependency_unavailable | 3/3 | [26.2, 26.2, 30.2] | 0/3 | [None, None, None] |
| latency_severe | 3/3 | [66.4, 66.5, 66.6] | 3/3 | [62.4, 70.5, 34.4] |
| latency_mild | 0/3 | [None, None, None] | 3/3 | [36.3, 28.2, 26.2] |
| cpu | 0/3 | [None, None, None] | 2/3 | [None, 26.1, 28.2] |
| memory | 0/3 | [None, None, None] | 3/3 | [28.2, 28.2, 28.2] |

Healthy soak (600 s, polled every 5 s): {'rules': 0, 'learned': 0}
