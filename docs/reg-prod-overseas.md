# Regulations and products on the overseas site

The news site owns the header, the market globe and the OpenAI credential. The US repository owns the market portal, PostgreSQL release and per-IP and daily spending limits. No business payload or API key belongs in the frontend build.

Enable `REG_PROD_ENABLED=1` in the overseas Compose build only. Supply the same randomly generated `REG_PROD_INTERNAL_TOKEN` to the API and the internal US process through protected runtime settings. Keep the existing chatbot database binding on OpenAI `gpt-6-luna`. The globe's Explore link opens the canonical `/reg_prod/us` portal. Local Vite proxy settings are separate.

## Internal model calls

The existing US short-answer caller can continue using `http://api:5000/_internal/reg-prod/answer`. Its request and response formats, 256 KiB request limit and 32-second provider timeout still apply. The full US engine in issue [#62](https://github.com/ferryhe/US-actuarial-regulations/issues/62) uses `POST http://api:5000/_internal/reg-prod/generate` once per plan, draft or review step. Keep both paths on the private app network. The public gateway routes only `/api/*` to the API and the US portal routes listed below to the US service.

Send `Authorization: Bearer <REG_PROD_INTERNAL_TOKEN>` and `Content-Type: application/json`. The JSON object must contain exactly these five fields.

| Field | Value |
| --- | --- |
| `step` | `plan`, `draft` or `review` |
| `system` | System instructions as a string |
| `input` | Model input as a string. For structured prompts, serialize the inner JSON first. |
| `max_output_tokens` | Integer between 1 and 8,192 inclusive, including reasoning tokens |
| `reasoning_effort` | `low`, `medium` or `high` |

The whole serialized UTF-8 request body may be at most **1,048,576 bytes**. Measure the encoded outer JSON, including field names, escaping and whitespace. Keep the full evidence in the US engine and select what to send within both this byte limit and the model's context window. The adapter forwards the system, input and generation options verbatim. The [OpenAI Responses API](https://developers.openai.com/api/reference/python/resources/responses/methods/create) documents a provider minimum of 16 output tokens. Use at least 16 in the US caller. Values from 1 through 15 pass local validation and are forwarded as requested. A provider rejection returns 503.

The API attempts one Responses request with storage disabled. It treats upstream redirects as failures and sends no request to the redirect destination. After the credential lookup, the Responses call has a **180-second** deadline per step. Give the US client's request timeout additional time for connection, body transfer, credential lookup and response handling. Set the overall question deadline for a sequence of steps.

A 200 response contains exactly `text`, `input_tokens` and `output_tokens`. The response must be completed and contain nonblank text. Text is returned verbatim, including whitespace and any JSON formatting. The two usage counts are nonnegative integers from the provider.

| Status | Cause |
| --- | --- |
| 404 | Internal token is unconfigured |
| 401 | Bearer token is missing or incorrect |
| 422 | Wrong media type, malformed JSON, invalid fields or body over the byte limit |
| 503 | Binding unavailable, provider redirect, error or timeout, incomplete or blank response, or missing or invalid usage |

The 404, 401 and 422 responses occur before an upstream attempt. A 503 has the same generic body for failures before and after an upstream attempt. A caller timeout, disconnect or cancellation also leaves the provider outcome uncertain. Before every step, reserve enough budget for the input and maximum output. Settle successful steps using the reported counts, including those completed before a later failure. For uncertain attempts, retain the reservation or settle conservatively until the outcome can be reconciled. Avoid automatic replay after an uncertain attempt. The US service owns that accounting and charges a single question against the IP quota. The main-site adapter has no ledger.

## Overseas routing and rollout

Start the US service as `reg-prod` on the app network with access to the PG network. It listens on 5192 without a host port. In the existing overseas site block add the following before the general API and SPA handlers. Keep the other host blocks, headers and TLS settings. Validate and reload the current Caddy container.

```caddy
@regProd path /reg_prod/us /reg_prod/us/ /reg_prod/assets/* /reg_prod/markets /api/v1/reg-prod /api/v1/reg-prod/*
handle @regProd {
    header X-Robots-Tag "noindex, noarchive"
    encode zstd gzip
    reverse_proxy reg-prod:5192 {
        header_up X-Reg-Prod-IP {remote_host}
        header_up -Cookie
        header_up -Authorization
    }
}
```

Deploy the compatible main-site API before switching the US service to `/generate`. Check the main build SHA, news globe, market counts, the canonical US link and the versioned US library. Test a cited answer after the US budget checks pass. Roll back in reverse order. Restore the US service's previous caller before reverting the main-site API, so requests can still reach `/answer`. If needed, disable the module and reload the previous routes. Roll back market content separately using a higher sequence. Preserve user and spending records and keep the database container and volumes in place.
