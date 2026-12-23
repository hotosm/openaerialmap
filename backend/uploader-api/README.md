# OAM Uploader API

Backend and server-rendered UI for uploading imagery to OpenAerialMap, hosted at
`upload.imagery.hotosm.org`.

This started as a UC Berkeley "Code for Good" cohort coding challenge, and was
built out from there.

It's a **Litestar + htmx + psycopg (raw SQL)** service, following the same pattern
as [field-tm](https://github.com/hotosm/field-tm), with shared **HOT auth**
(Hanko). Large GeoTIFFs upload straight from the browser to S3 with presigned
multipart URLs. When an upload finishes, the API submits an **Argo Workflow** (in
the `oam` namespace) that validates the file, converts it to a COG, extracts
metadata, and registers it with the existing `stac-api`.

## Architecture

```text
browser ──multipart PUT──▶ S3 / rustfs
   │                          ▲
   │ presign / complete       │ fetch
   ▼                          │
uploader-api ──submit──▶ Argo workflow:
   fetch → validate → COG → metadata → register ──▶ stac-api
   ▲                                                    │
   └──── status callback (X-Internal-Token) ◀───────────┘
```

Browser uploads go directly to S3; remote uploads provide a `source_url` that
the pipeline fetches, either pasted into the form (see
[Importing from a link](#importing-from-a-link)) or handed over by a partner
system (see [Integrating an external system](#integrating-an-external-system)).

- **`app/uploads/`**: upload lifecycle, storage/catalogue clients, Argo trigger,
  and workflow callbacks.
- **`app/htmx/`**: the server-rendered pages (upload, profile).
- **`app/db/`**: psycopg pool plus `users` / `uploads` models (raw SQL).
- **`app/auth/`**: thin wrappers over `hotosm-auth[litestar]`.
- **`pipeline/`**: the five Argo step images (fetch, validate, convert, metadata,
  register), sharing one uv lockfile so GDAL/rasterio match across them.
- **`migrations/`**: plain SQL applied by `migrate-entrypoint.sh` (psql), run once
  before the app. Baseline in `migrations/init/0-main.sql`, tracked in a
  `_migrations` table.

State lives in a dedicated `oam_uploader` Postgres database, separate from the
pgstac catalogue. A `users` table mirrors the auth `sub`, and an `uploads` table
holds per-job status. Status only moves forward, and each upload has a callback
token that stops working once the job finishes.

## Local development

The `compose.yaml` here is a self-contained stack (API, migrations, Postgres, and
an S3 via rustfs), so you can test an upload end to end without the rest of OAM.
The repo-root `compose.yaml` extends these services and repoints them at the
shared rustfs and stac-api.

```bash
# Standalone stack (easiest for working on the uploader):
docker compose up --build
# open http://localhost:8090  (AUTH_PROVIDER=disabled gives you a local-admin user)

# Push a real multipart upload through it (no browser, so no S3 CORS needed):
python scripts/test-upload.py path/to/image.tif
# then check http://localhost:8090/imagery
```

With `ARGO_ENABLED=false` (the compose default), uploads land in S3 and get
recorded, but no workflow runs, since there's no cluster. The upload shows as
`Uploaded`. To run the real pipeline, use the Talos harness below.

## End-to-end testing (Talos + Argo)

The repo-root `just` recipes spin up a local Talos-in-Docker cluster with Argo,
apply the `WorkflowTemplate`, and run an upload through the whole pipeline. Run
these from the **repo root** (needs docker; talosctl / kubectl / jq install on
demand):

```bash
just test cluster-init      # Talos cluster + Argo + template + secret
just test uploader-e2e      # start services, push an upload, wait for register
#   just test uploader-e2e path/to/image.tif   # your own GeoTIFF (else a sample)
just k8s cluster-destroy    # tear down
```

Two ways to drive the same setup:

- `just test uploader-e2e` runs it headless: push an upload, poll until
  `Succeeded`, tear down. This is the CI-style path.
- `just test dev-cluster` brings the stack up and leaves it running, so you can
  upload through the **UI** at <http://localhost:8090> and watch it go from
  Processing to Succeeded. Stop it with `docker compose ... down`.

The overlay (`compose.e2e.yaml`) runs the API with `ARGO_ENABLED=true` and host
networking so it can reach the Talos API. Workflow pods reach S3, STAC, and the
status callback via the Talos gateway IP (the recipe sets this). Both recipes
build the four `pipeline/` images locally, so you always test your current code,
not the published `ghcr.io` images.

Dependencies use [uv](https://docs.astral.sh/uv/):

```bash
uv sync --all-groups
# Migrations don't run on app startup. Apply them once before running outside compose:
MIGRATIONS_DIR=./migrations DB_HOST=localhost DB_USER=oam \
  DB_PASSWORD=oam DB_NAME=oam_uploader \
  ./migrate-entrypoint.sh
uv run uvicorn app.main:app --reload --port 8080
```

Config is via environment variables. See `.env.example`.

## Importing from a link

The upload form takes either a GeoTIFF from the computer or a link we fetch it
from. The second exists because the imagery is usually already on a server, and
downloading it only to upload it again is the expensive part for anyone on a thin
connection.

A link has to be reachable over public HTTPS and has to return the GeoTIFF
itself. `app/uploads/source_links.py` rewrites the share links that have a direct
equivalent and rejects the rest with a message naming the fix; whatever comes out
goes through `url_guard` like any other URL.

- **Object storage**: paste presigned or public URLs as they are. S3 and
  S3-compatible (MinIO, R2, B2, Wasabi, Spaces), Google Cloud Storage and Azure
  Blob all serve bytes directly, so nothing is rewritten. This is the ScaleODM
  path.
- **NodeODM**: `https://your-node/task/<uuid>/download/all.zip`, with `?token=…`
  if the node has one. NodeODM 2 removed direct asset downloads, so the fetch
  step reads only `odm_orthophoto/odm_orthophoto.tif` from the archive. Legacy
  `orthophoto.tif` links are rewritten to `all.zip`.
- **WebODM**: a public task's `orthophoto.tif` or `all.zip` download URL. Private
  tasks still require the JWT header we deliberately do not collect.
- **OneDrive / SharePoint**: the file's share link as it came. A
  `*.sharepoint.com` link gets `download=1`; a consumer `1drv.ms` or
  `onedrive.live.com` link is resolved through `api.onedrive.com/v1.0/shares`.
- **Dropbox**: the file's share link as it came; we force `dl=1`.
- **Google Drive**: the file's share link as it came; we rewrite it to
  `drive.usercontent.google.com/download?…&confirm=t`.

One shape we handle narrowly and one we refuse on purpose:

- **ODM archives.** NodeODM exposes only `all.zip`, so fetch streams that archive
  under the normal size ceiling and reads one exact member without extracting
  paths or sidecars. Arbitrary archive URLs and unrelated ODM assets are refused.
- **Anything needing a login credential.** Private WebODM tasks, and Drive or
  OneDrive files that are not shared publicly, need an `Authorization` header we
  do not send: a capability URL that expires is a very different thing to store
  than a partner's login token.

And four we cannot support at all, so the form says so rather than failing
obscurely: MEGA (client-side decryption), WeTransfer and similar (ephemeral,
POST-gated), iCloud Drive (JavaScript share pages), and chat apps (no stable
URL). All of them mean downloading the file and uploading it as a file.

Two rewrites are undocumented and have moved before, so treat a failure as the
recipe going stale rather than user error - the fetch step's TIFF sniff catches
it and tells the user to link straight to the file:

- Drive's `confirm=t`, which suppresses the "can't scan this file" page. A
  `resourcekey` carried by the shared link is retained.
- The unauthenticated `api.onedrive.com` shares endpoint. Both it and SharePoint's
  `download=1` want checking against a live tenant.

A platform that holds its own auth should use the prefill handoff below instead:
it mints the presigned URL and fills in the metadata it already knows, so we
never store its credentials.

## Anonymous uploads

Select "Upload anonymously" in the form, or send `anonymous: true` to
`POST /api/v1/s3/createmultipart` or `POST /api/v1/uploads`. The upload is stored
under the shared `custom|anonymous` account, uses an
`anonymous/<upload-id>/…` object key, omits `contact`, and does not appear in
the Manage tab. The uploader cannot manage it later.

The page keeps the ids of the 20 most recent anonymous uploads in this browser
and shows their status after reloads or login expiry. Multipart tracking starts
before data transfer; remote-source tracking starts when its request returns.
Clearing site data removes the list.

`GET /uploads/anonymous?ids=…` is unauthenticated, uses `no-store`, and only
returns rows owned by `custom|anonymous`. Each id is shown as a support reference
and becomes public as the STAC item id after publication.

Uploading still requires authentication and requests may be logged. Other
published metadata, including `provider` and `external_url`, may identify the
source, so this makes the published upload account-anonymous rather than hiding
the submission itself.

Anonymous uploads share the `MAX_ACTIVE_UPLOADS_PER_USER` limit as a pool.

## Publishing for an organisation

Send `owner: "hotosm-org|<id>"` to `POST /api/v1/s3/createmultipart` or
`POST /api/v1/uploads`, where `<id>` is a HOT Login organisation the caller
belongs to. The uploader forwards the session to Login's `GET /api/groups` and
refuses a non-member or a pending organisation (403), and an anonymous upload
that names one (400). If Login cannot be reached the request fails with 503
rather than publishing for the wrong owner. Answers are cached for 60 s per
account.

The upload stays the caller's (`uploads.user_sub`, the Manage tab); only the
published `oam:owner_id` names the organisation, while `oam:uploader_id` still
names the account. Organisations come from Login's API at `LOGIN_API_URL`,
which defaults to `HANKO_API_URL`. Set it only for local development. With
neither set, every upload is owned by the uploading account.

## Transferring imagery

Imagery is managed from the list at `/imagery`; My imagery in Browse links
to it, and `/imagery/{item_id}` opens it with one image's edit dialog. It
shows the last 3 uploads that failed or were abandoned; `/imagery?show=failed`
lists them all. The
transfer form posts to `/imagery/{item_id}/owner` through HTMX and moves the
imagery to the caller (`hotosm|<sub>`) or to an organisation they belong to
(`hotosm-org|<id>`). The caller must own the
Item, or be an owner or manager of the organisation that does; members can
only view it. The change is written straight into pgstac and recorded in
`imagery_changes` with who made it. A post without the `HX-Request` header
is refused, so another site cannot submit the form for a signed-in user.

## Editing imagery

The edit dialog at `/imagery/{item_id}` corrects published metadata: title,
provider, contact, platform, sensor and licence, with the same limits as the
upload form. It posts to `/imagery/{item_id}/details` through HTMX, with the
values the page showed in hidden `seen_*` fields.
Only fields that differ from them change, so a legacy value nobody touched
is not rewritten. The licence can only change to one of the three the form
offers that allows at least as much: CC BY-NC or CC BY-SA can open up to CC
BY, never the other way, since people already rely on the current terms
(discussion #332). An Item without a licence can get any of the three; one
under a licence outside the CC BY family, such as CC0 or ODbL, keeps it, and
the page shows it without a choice. Each changed field gets its own
`imagery_changes` row, and the same people who can transfer imagery can
edit it. The Item's `metadata.json` asset is not rewritten; it stays the
record of the Item at ingest, as it does after a transfer.

A changed field that no longer holds the value the page showed answers 409,
so an edit made since is not overwritten. The `imagery_changes` rows are
inserted before the write, so a refused write leaves no rows and a failed
insert leaves the Item as it was. As with transfers, a post without the
`HX-Request` header is refused.

## Deleting and purging imagery

Manage deletes imagery in a dialog, through `/imagery/{item_id}/delete`, for
the same people who can transfer it. Imagery with no owner needs an admin.
Only imagery uploaded here can be deleted. Deleted imagery keeps its Item,
marked with `expires` at the end of a 30-day grace period (ADR 0012), and the
change is recorded in `imagery_changes`. Owners cannot undo it: they ask the
OAM team through `SUPPORT_URL`, and an admin opens `/imagery/<item id>` and
restores it there, until its purge begins. Admins are the accounts whose
verified email is in `ADMIN_EMAILS` (comma-separated); left empty, nobody is
one. With `AUTH_PROVIDER=disabled`, the local user is an admin.
Manage and My imagery leave deleted imagery out, and the anonymous uploads list
leaves purged ones out.

A purge then removes the Item from pgstac and every file under the upload's
own folder, and records it on the upload row.

```bash
# What the chart's daily CronJob runs: everything whose grace period ended.
python -m app.imagery.purge expired

# An admin purge of one upload, before its grace period ends.
UPLOAD_ID=<upload id> PURGED_BY='hotosm|<admin sub>' PURGE_REASON='<why>' \
  python -m app.imagery.purge upload
```

With the Compose stack there is no CronJob, so run it by hand:
`docker compose exec uploader-api python -m app.imagery.purge expired`.
The daily run also finishes any purge that stopped part-way, such as one the
bucket refused; running `upload` again does the same for one upload.

## Integrating an external system

A partner can prefill the upload form without exchanging API tokens: send the
signed-in user to `/` with values in the URL fragment, for example
`/#title=Ward+5&source_url=…`. Supported fields are `title`, `provider`,
`platform`, `license`, `acquisition_start`, `acquisition_end`, `sensor`,
`contact`, `product_type`, `source_url`, `external_id`, and `external_url`.

Use a fragment rather than a query string so a presigned URL never reaches
server or ingress logs. The page removes prefill data from the address bar after
reading it.

A prefill link works even if the shared login session has expired: the form is
withheld until sign-in, so the fragment is still in the address bar, and the
auth component returns to the URL the user arrived at rather than the bare
origin. Setting `redirect-after-login` on it would discard the handoff.

`source_url` must be a public HTTPS URL whose expiry covers queueing and
transfer. After the user confirms, the pipeline downloads the TIFF and clears
the URL from the database.

Remote fetching is guarded against SSRF and unsafe content:

- every resolved address and redirect must be public;
- embedded credentials, non-HTTPS URLs, non-TIFF content, and oversized files
  are rejected;
- production should enable `workflowNetworkPolicy` as a second layer;
- `FETCH_ALLOW_PRIVATE_HOSTS=true` is only for local and e2e testing.

`external_id` is an opaque idempotency key, conventionally `<source>:<id>`.
Active and successful uploads reserve it; failed uploads may be retried, and
purged imagery may be uploaded again. Resolve it with
`GET /api/v1/uploads/lookup?external_id=…`. `external_url` becomes the published
STAC `via` link, while `source_url` is never published. The upload ID is also
the STAC item ID.

The pipeline warns, but does not reject, when the original file's checksum is
already published.

## What's done

- The Litestar service: DB layer, auth deps, S3 multipart and Argo routes, upload
  and profile pages.
- Both ingest paths in the form: a file picker and a link box, with share links
  normalised in `app/uploads/source_links.py`.
- `pipeline/`: the `WorkflowTemplate` and five step images. Metadata uses
  `stactools-hotosm` from `backend/stactools-hotosm`, the same source tree as
  `backend/stac-ingester`.
- `chart/`: Helm chart with namespace-scoped Argo RBAC (a Role, no ClusterRole),
  Deployment, Service, and Ingress for `upload.imagery.hotosm.org`.
- CI runs `just test uploader`; pre-commit.ci handles linting.
- The chart can create the pipeline S3 secret with `s3Secret.create`.

## Production bucket setup

Configure these bucket-wide settings outside the application:

- CORS must allow the uploader origin and expose `ETag` for multipart uploads.
- A lifecycle rule should abort incomplete multipart uploads after seven days.
- Catalogue assets must be anonymously readable. A bucket policy does not cover
  objects owned by a writer in another account, so for cross-account buckets
  like prod's `oin-hotosm-prod`, set `S3_OBJECT_ACL=public-read` and grant
  writers `s3:PutObjectAcl`.

When updating lifecycle configuration, preserve existing retention and tiering
rules: `PutBucketLifecycleConfiguration` replaces the complete configuration.

None of this applies to a bundled in-cluster store (`s3.rustfs.enabled` in the
chart): `scripts/init_bucket.py` sets the bucket up on every deploy, and the
store's volume goes when the environment does, so there is nothing to expire. The
same script backs `rustfs-init` in `compose.yaml`, so local, CI and cluster
installs agree on what a ready bucket looks like.

## Follow-ups

- **Immutable deploy**: set `PIPELINE_IMAGE_TAG` to the built git SHA in prod. The
  `WorkflowTemplate` already reads it via the `image-tag` parameter; the template
  is still applied separately by the deploy pipeline. CI must publish SHA tags.
- **Global workflow concurrency**: set Argo `namespaceParallelism` and a storage
  `ResourceQuota`; each active workflow can hold a 300Gi volume.
- **Workflow-pod hardening**: evaluate `readOnlyRootFilesystem` and a sandboxed
  runtime such as gVisor.
- **Strict STAC validation**: publish an OAM extension schema for the `oam:*`
  fields, then turn on `STAC_STRICT_EXTENSIONS`.
- **Integration gate**: run the Talos/Argo/S3/pgstac e2e in CI. It's manual for
  now (`just test uploader-e2e`).
