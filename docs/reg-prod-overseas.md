# Regulations and products on the overseas site

The news site owns the header, the market globe and the OpenAI credential. The US repository owns the market portal, PostgreSQL release and per-IP and daily spending limits. No business payload or API key belongs in the frontend build.

Enable `REG_PROD_ENABLED=1` in the overseas Compose build only. Supply the same randomly generated `REG_PROD_INTERNAL_TOKEN` to the API and the internal US process through protected runtime settings. Keep the existing chatbot binding on OpenAI `gpt-6-luna`. The US process sends selected evidence to `http://api:5000/_internal/reg-prod/answer`. Never forward this path externally. Without a binding or token, paid questions fail closed. Local Vite proxy settings are separate.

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

Check the main build SHA, news globe, market counts and versioned US library through the canonical hostname. Test a cited answer only after the budget checks pass. If the release is unhealthy, disable the module, revert the affected app images and reload the previous routes. Roll back market content separately using a higher sequence. Preserve user and spending records and keep the database container and volumes in place.
