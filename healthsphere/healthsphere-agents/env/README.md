# Per-store environment profiles

One file per policy store. `HS_ENV` picks one:

```bash
HS_ENV=preview ./deploy.sh
HS_ENV=quickstart ./deploy.sh   # the profile connect-stack.sh writes
```

`deploy.sh` sources `env/$HS_ENV.env` before anything else, so every value in it
becomes a normal environment variable and the usual overrides still work:

```bash
HS_ENV=preview RTG_AUTH_TOKEN='eyJ...' ./deploy.sh   # profile, one value overridden
```

## These files hold secrets and are gitignored

`env/*.env` is ignored; `env/*.env.example` is committed. Copy the example,
fill in the token, and never commit the result. A token pasted into a chat, a
ticket, or a commit message should be rotated.

## Why the whole set moves together

A policy store is not just an id. Switching stores changes five things, and
getting any one wrong fails silently rather than loudly:

| | why it is per-store |
| --- | --- |
| `RTG_URL` | the API origin for that environment |
| `POLICYSTORE_ID` | the store itself |
| `RTG_AUTH_TOKEN` | scoped to that store; the wrong one is a 401 that reads as a deny |
| `HITL_ATTR_PREFIX` | **derived from the store's NAME.** Cedar matches context keys by exact name and a missing key is not an error, it fails the `has` guard — so a stale prefix means every attribute and HITL policy publishes and never fires |
| `REVA_BASE` / `REVA_ORIGIN` | ingestion API origin and the console it expects as `Origin`; a mismatched pair authenticates and then rejects |

Entity type ids are also per-tenant. A wrong or out-of-scope id answers
**401, not 404**, so "Unauthorized" there usually means the id, not the token.
