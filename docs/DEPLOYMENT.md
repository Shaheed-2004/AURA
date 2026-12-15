# AURA deployment and recovery

The [hosted coursework demo](https://studywithaura.vercel.app) uses [FastAPI in Central India](https://aura-api.wonderfulwave-f3626e03.centralindia.azurecontainerapps.io/api/health). This is an academic preview. The public workspace has two synthetic PDFs and a read-only audit. The production origin for Neon Auth and API CORS is `https://studywithaura.vercel.app`. The previous host redirects to this domain. Keep the redirect host out of the authentication allowlist.

## Release verification on 15 December 2026

- Vercel production deployment `dpl_8QPAFKnhpPsKwuLUyz55MfraUeGd` serves the new hostname. The former homepage and a nested path returned 308 redirects. API preflight accepted the new origin and rejected the former origin.
- Azure served image `sha256:8a61b4e57d9b439738c486f590d311d97a04d1ec47df7b03c91c2e26891659c8`. The running revision reported healthy with 100% traffic. The API accepted a newly issued JWT for the same test user. Browser checks covered signup, reload, sign-out, a fresh sign-in and saved conversations.
- A synthetic digital PDF yielded 23 tasks and a scanned PDF yielded 17 milliseconds via OCR. Each answer opened its correct page. Both PDF endpoints passed range, ETag, anonymous access and deletion checks. A 202 deletion can briefly report `deleting` before returning 404. The final UI check also verified that cancelling removal kept the file and confirming removal reset its quota.
- The public question about Belady’s anomaly and the read-only curriculum audit both opened page 2. Test spaces, documents and synthetic accounts were removed. These checks cover a small preview workload. They do not establish capacity under sustained traffic.

## Operating limits

Checked 15 December 2026. Check each provider's dashboard before a team demo. Keep spending limits on, avoid paid upgrades and switch to the offline build if the remaining allowance is uncertain.

| Service | Current boundary and action |
| --- | --- |
| [Vercel Hobby](https://vercel.com/pricing) | Static frontend only, 100 GB monthly fast data transfer. PDF traffic goes through Azure. |
| [Neon Free](https://neon.com/docs/introduction/plans) | Per project, 1 GB Postgres, 5 GB object storage and 5 GB monthly public transfer shared by Postgres, storage and functions. Exceeding transfer can suspend compute. Check total usage daily during previews. Pause access by 4 GB combined transfer or earlier if growth is rapid. |
| [Azure Container Apps Consumption](https://learn.microsoft.com/en-us/azure/container-apps/billing) | Per subscription each month, 180,000 vCPU-seconds, 360,000 GiB-seconds and 2 million HTTP requests included. One 1 vCPU, 2 GiB replica running continuously at active rates would consume the compute allowance in 50 hours. Registry, networking and other services can use student credit separately. |
| [Azure for Students](https://azure.microsoft.com/en-us/free/students) | The offer includes USD 100 for 12 months. Spending limit was on. May 2027 is the owner's planning date. Confirm the exact expiry and remaining balance in Azure Education and Cost Management before relying on it. Move or stop early if credit runs low. |
| [Groq](https://console.groq.com/docs/rate-limits) and [Gemini](https://ai.google.dev/gemini-api/docs/rate-limits) | Groq Free lists 10 requests/minute, 100/day, 8,000 tokens/minute and 200,000/day for openai/gpt-oss-120b. Check actual organization limits and AI Studio model quotas, including embeddings. Web search is disabled in this deployment. |

The app reserves 3,000 MiB per UTC calendar month for PDF reads from storage, including ingestion, retries and ranges. It does not count SQL results, other clients or network overhead. A 304 costs no PDF reservation. A failed stream can consume its reservation. Two demo downloads measured 1,591 and 2,360 bytes, far smaller than a student upload. On `PDF_TRANSFER_LIMIT_REACHED` check provider usage before retrying next month. Never reset the counter to bypass the limit.

Defaults allow 40 MiB, 500 pages and 40 OCR pages per file, 10 sources and 100 MiB per user, 4,500 MiB global objects and 850 MiB database usage. Live throttles allow 20 requests/minute by IP on demo routes, 40/minute per signed-in user and 10 uploads/hour. They reset with the process. Keep one worker and zero to one replicas. Scale-to-zero and sleeping Neon compute can delay the first request. Open the demo ahead of a presentation. In-process background work can be interrupted. After 300 seconds without progress the watchdog can flag stale work on startup or while running. Check source status before retrying.

## Release

1. Use the [configuration contract](../CONTRACTS.md) and [backend template](../backend/.env.example). Set production mode, disable offline mode, set `FRONTEND_ORIGINS` to the exact HTTPS frontend origin and configure Neon issuer, audience, JWKS, private S3 bucket and model IDs. Store database credentials, storage keys and provider keys only as backend secrets. Keep `WEB_SEARCH_PROVIDER=none`. Set `TRUSTED_PROXY_HOSTS=azure-container-apps` only behind mandatory [Azure ingress](https://learn.microsoft.com/en-us/azure/container-apps/ingress). Keep Uvicorn proxy-header rewriting disabled.
2. From backend with the intended Neon database configured, run `alembic upgrade head`. Migration `20261215_0005` adds the shared transfer counter. Run `python -m app.services.demo_seed` explicitly for the public fixtures. It calls the embedding service when seeding is necessary. Never run integration tests against the live database.
3. Build the [Dockerfile](../backend/Dockerfile) for Linux amd64. Use a new tag for every release. The build checks [Tesseract 5.5.5](https://github.com/tesseract-ocr/tesseract/releases/tag/5.5.5), English OCR data and [PyMuPDF 2.2](https://pypi.org/project/pymupdf/2.2/). From the repository root with the registry authenticated and a unique TAG set, run

   ```sh
   az acr login --name auracourseworkad26
   docker buildx build --platform linux/amd64 --provenance=false \
     --output "type=image,name=auracourseworkad26.azurecr.io/aura-api:${TAG:?},push=true,oci-mediatypes=true" backend
   ```

4. Record the previous digest. Update `aura-api` in `rg-aura-coursework` to the new digest. Keep registry admin disabled and use the `aura-pull` managed identity with AcrPull. Use external HTTPS ingress, target port 8000, readiness path `/api/health` and single revision mode. Verify the served responses in addition to the provisioning state.
5. Deploy only `frontend/` to Vercel project `aura-coursework` with Vite output `dist`. Set `VITE_OFFLINE_DEMO_MODE=false`, `VITE_API_BASE_URL=https://aura-api.wonderfulwave-f3626e03.centralindia.azurecontainerapps.io/api` and `VITE_NEON_AUTH_URL` to the public Neon Auth endpoint at build time. The initial deployment supplied these as build inputs. Supply them again on each release. Never copy backend environment files into Vercel. For sign-in, trust only the approved exact origin in Neon Auth, without wildcards.
6. Verify the public demo question about Belady's anomaly opens lecture page 2. Check the audit and PDF range, ETag and private cache headers. Verify anonymous session requests fail. With an approved test account, check sign-in, refreshed token, private workspace, digital and image-only PDF upload, ready status, streamed citations, page navigation, owner isolation, deletion and logout. Use only synthetic material. Google receives text and queries for embedding. Generation providers receive questions and selected excerpts. Follow-up rewriting can use recent history. Private PDF responses can remain in browser cache for up to a day.

## Rollback, shutdown and offline presentation

Restore the previous compatible image digest and Vercel deployment if a release fails. Preserve the transfer counter through rollback. Avoid downgrading the live database. For a quota incident stop the Container App in Azure, verify that the API no longer serves traffic and switch the frontend to offline fixtures. Scaling the minimum to zero alone still allows requests to restart it. Review registry and other continuing costs. Preserve Neon data and a recoverable image before retiring any infrastructure.

Before credit expiry, verify a no-card host can run the image and handle OCR within memory limits. [Render Free](https://render.com/docs/free) sleeps after 15 idle minutes. Recreate backend secrets, adjust proxy trust for the new ingress, update the frontend API URL and repeat the smoke tests. Neon can remain in place. Retire Azure resources only after verifying the replacement and reviewing the group for unrelated resources.

For a local viva run `npm ci` ahead of time in frontend, then `VITE_OFFLINE_DEMO_MODE=true npm run build` and `npm run preview -- --host 127.0.0.1`. Check the offline label and a fixture citation with the network disconnected. Rebuild with live values before publishing online again.
