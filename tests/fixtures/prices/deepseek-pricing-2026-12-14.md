# Recorded page — DeepSeek API Docs: Models & Pricing
Page: https://api-docs.deepseek.com/quick_start/pricing
Fetched: 2026-12-14

Banner: DeepSeek V4.1 Flash has been updated to version V4.1-Flash-1214, with comprehensive
enhancement of agent capabilities, focusing on long-horizon complex tasks.

## Model Details

| MODEL | deepseek-flash | deepseek-v4-pro |
| 1M INPUT TOKENS (CACHE HIT) | OFF-PEAK | $0.003 | $0.022 |
| 1M INPUT TOKENS (CACHE HIT) | PEAK | $0.006 | $0.044 |
| 1M INPUT TOKENS (CACHE MISS) | OFF-PEAK | $0.15 | $0.66 |
| 1M INPUT TOKENS (CACHE MISS) | PEAK | $0.3 | $1.32 |
| 1M OUTPUT TOKENS | OFF-PEAK | $0.6 | $1.98 |
| 1M OUTPUT TOKENS | PEAK | $1.2 | $3.96 |

(1) Use `deepseek-flash` as the model name. It is now served by DeepSeek-V4.1-Flash-1214, and
the calling method remains unchanged. The legacy names `deepseek-v4-flash` and
`deepseek-v4-flash-vision-exp` are still accepted, but the corresponding models have been
retired, their requests are served by the DeepSeek-V4.1-Flash-1214 model and billed at the
Flash price.

(2) Off-peak rates are half of the peak rates. Peak hours are 01:00 - 04:00 and
06:00 - 10:00 UTC, Monday through Friday, excluding Chinese public holidays. All other hours
are off-peak, including weekends and Chinese public holidays in full.
