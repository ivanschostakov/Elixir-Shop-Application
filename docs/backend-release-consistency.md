# Backend release consistency

The API and all seven Python workers share one Docker image. Build it once with
`docker compose build backend-api`; the other backend services reference the same
`elixir-shop-backend:production` image by default. The admin SPA and Redis are
separate images.

For an immutable release, set `SHOP_BACKEND_IMAGE` to the same versioned image
for build and deployment. Keep the previous image available for rollback.
Use the existing production override files as well as `docker-compose.yml`:
they can preserve service-specific environment settings. Do not commit resolved
Compose configuration or overrides containing credentials.

Recreate the API and workers from the same release, verify API readiness at
`/api/v1/health/ready`, and verify each worker stays running without restarts.
Persistent media, logs, database data and secrets must remain outside the image.

## MoySklad access block

The API and workers using the same MoySklad credential and Redis share pacing,
the `429` cooldown and the `403/1061` access block. The block has no TTL or
automatic probe. A configured but unavailable Redis defers MoySklad traffic.
An HTTP `401` puts the same credential on a temporary five-minute cooldown.

Check the affected `moysklad:rate:{credential-digest}:blocked` key in the same
Redis database as the service. It holds `1061`; the digest is printed in the
`MoySklad API access blocked` log entry (not the credential). Do not delete the
key until MoySklad support confirms the account was unblocked. Then delete only
that exact `:blocked` key, not the shared cooldown or other services' keys.

## CDEK shipping prices

Before starting the API, set `CDEK_PRICING_ACCOUNT` and
`CDEK_PRICING_SECURE_PASSWORD` to the CDEK contract used for storefront prices.
The account used to create shipments can differ. Keep both credentials in the
backend environment outside Git. Review the sender, parcel, tariff and markup
settings in `backend/.env.example` against the pricing policy before rollout.

Verify a live pickup quote before switching traffic. The BRN2 comparison for
the standard parcel returned 423.55 RUB and 4–5 days when the contract tariff
was 352.96 RUB. CDEK can update the contract tariff over time, so compare with
the current contract rate and the configured markup at release time.
