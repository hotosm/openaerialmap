# Delete imagery in two steps: hide, then purge

## Context and Problem Statement

Contributors need to delete imagery they uploaded, and admins need to take
imagery down (discussion
[#332](https://github.com/hotosm/openaerialmap/discussions/332)). The
discussion asks for a policy rather than a button: a soft delete with a grace
period, a hard delete on request, and an answer for imagery that is already in
use in a response.

That last point shapes the design. Editors and the Tasking Manager load
imagery through TiTiler URLs that name the Item, such as
`/collections/openaerialmap/items/<id>/tiles/...`. TiTiler finds the COG
through pgstac, so once an Item leaves pgstac, every mapping project using it
loses its imagery at once. OAM cannot tell which Items are in use.

Some other facts constrain the options:

- pgstac has no built-in way to hide a stored Item, so the STAC API lists
  everything it holds.
- Everything that lists imagery reads pgstac, not the uploader database. Browse
  has no server of its own ([0004](./0004-frontend-stack.md)) and draws the map
  from the coverage PMTiles, which a CronJob builds from pgstac
  ([0002](./0002-global-mosaic.md)). The global TMS, tilepack and the duplicate
  check at upload read pgstac too.
- Uploaded and legacy Items share the `openaerialmap` collection. The legacy
  sync inserts any legacy Item that pgstac does not have, so a legacy Item
  removed from pgstac comes back within 30 minutes.
- The production bucket is shared and ACL-based. An asset `href` can point
  anywhere, so deleting files by `href` could remove someone else's objects.
- The uploader keeps each upload's files under one prefix,
  `<owner prefix>/<upload id>/`: the original, the COG, the metadata, the
  thumbnail and any tilepack archives.

We need to decide:

- What a soft delete does to the Item, the map and existing links.
- Where the mark lives, and how the purge runs.
- How long the grace period is and what happens when it ends.
- Who can delete, undo a deletion and purge.

## Considered Options

- **Remove the Item from pgstac and keep a copy in the uploader database.**
  Deleted imagery disappears from every client at once, and restoring means
  inserting the copy again. However, links in use stop working immediately,
  and the copy is a second store of Items, which `AGENTS.md` rules out.
- **Move the Item to a hidden collection.** Collections are public, so the
  Item would still be listed. Its tile URLs name the old collection, so links
  in use would break anyway.
- **Keep the mark in the uploader database only.** The Item stays untouched.
  However, every reader above would then need a second source: the coverage
  job, the global TMS and tilepack would each ask the uploader, and decide
  what to do when it does not answer. Keeping the date in both places instead
  means two databases to keep in step without a shared transaction.
- **Mark the Item with a new `oam:deleted_at` field.** The Item stays in
  pgstac, so links keep working during the grace period. It needs a release of
  the OAM extension, and only clients that know OAM would understand the
  field.
- **Mark the Item with `expires` from the STAC
  [Timestamps extension](https://github.com/stac-extensions/timestamps).**
  This works like the option above, but with a field STAC already defines for
  "valid until". It is one more property in the stored Item, like
  `oam:owner_id`: pgstac's schema, its migrations and the eoAPI deployment do
  not change. It needs no OAM extension release either, because the OAM schema
  only constrains `oam:` fields. The extension is at Pilot maturity.

Either mark on the Item leaves it visible in the STAC API. Hiding it there too
is a separate step that builds on the mark: a default filter in our STAC API
app, or in a proxy in front of it. TiTiler reads pgstac directly, so links
would keep working. It depends on how the API is deployed, so it is left for a
follow-up.

For the purge we considered a loop inside the API, like the upload reconciler,
cron inside the container (such as
[supercronic](https://github.com/aptible/supercronic)), and a Kubernetes
CronJob. A loop runs on every replica and needs a lock so only one sweeps.
Cron in the container suits plain Docker deployments, but the Helm chart is
the only deployment definition ([0010](./0010-helm-deployment-parity.md)).

## Decision Outcome

We will mark deleted Items in pgstac with `expires`, set to the end of their
grace period, and declare Timestamps v1.1.0 in their `stac_extensions`. OAM
treats an Item that has `expires` as deleted. After that time, a daily
Kubernetes CronJob purges the Item from pgstac and removes its files.

The uploader database keeps no copy of the date. It records who deleted,
restored or purged and when (`imagery_changes`), and whether an upload was
purged (`uploads.purged_at`).

We do not set `unpublished`. The Item stays published until the purge, and
after it there is no Item left to carry the field.

### Deleting

The rule for who can delete is the same as for transfers: the Item's owner,
or an owner or manager of the organisation that owns it. Anonymous uploads
have no owner, so only an admin can delete them. Nobody who deletes can undo
it; see "Undoing a deletion" below.

Deleting happens in a dialog over the uploader's Manage list, as an HTMX form
like the transfer ([0007](./0007-uploader-stack.md)). The uploader sets
`expires` on the stored Item and records the change.

Only uploaded Items can be deleted this way, meaning those with a row in
`uploads`. The legacy sync would bring back a purged legacy Item, and its files
are not in our bucket. Legacy imagery is out of scope until the legacy
migration.

While an Item has `expires`:

- The coverage PMTiles skip it, so it leaves the Browse map at the next
  rebuild, within 15 minutes.
- My imagery in Browse leaves it out, and so do the uploader's lists and
  their counts. Its owners can do nothing with it, so there is no list of
  deleted imagery. A saved link to the Item's dialog still opens it, says
  when the Item goes and how to ask for it back, and offers them no actions.
- The global TMS skips it: the mosaic search it registers with TiTiler gets
  the filter `expires IS NULL`.
- The duplicate check at upload ignores it, so the same file can be uploaded
  again.
- The tilepack API refuses to build archives for it.
- The uploader refuses to transfer or edit it.
- The STAC API and TiTiler's Item endpoints still serve it, so a project
  using it keeps working. STAC clients can leave it out with the CQL2 filter
  `expires IS NULL`.

The delete form explains that existing links stop working when the grace
period ends, and that only the OAM team can undo it.

### Grace period and purge

The grace period is 30 days. Each Item carries its own date, so changing the
length later only affects new deletions.

The uploader-api Helm chart runs the purge as a CronJob, once a day, with the
uploader image and `concurrencyPolicy: Forbid`. The API runs no purge loop.
The CronJob is off by default: each environment turns it on once its bucket has
been checked (see Consequences), because a purge cannot be undone.
Each run looks in pgstac for Items whose `expires` has passed and purges those
with a row in `uploads`. A purge:

1. Records on the upload row that it began. Once the Item is gone, pgstac no
   longer lists it, so this is how the next run finds a purge that stopped
   part-way and finishes it.
2. Deletes the Item from pgstac, if its `expires` has still passed, so imagery
   an admin restored meanwhile stays. A crash after this point leaves
   orphaned files rather than an Item that points at missing ones.
3. Deletes every object under the upload's own prefix, taken from
   `uploads.s3_key` and never from asset `href`s.
4. Records the purge on the upload row and in the history, together. "Your
   uploads" leaves purged uploads out rather than linking to a missing Item.

With the Compose stack, a maintainer runs the same command by hand.

### Admins

HOT Login has no admin role. Each tool names its own admins by email in
`ADMIN_EMAILS`, which HOT's auth library reads, and the uploader does the
same. An address only counts once Login has verified it, because anyone can
sign up with someone else's. With an empty list, nobody is an admin. With
authentication disabled for local development, the local user is one.

### Undoing a deletion

Only an admin can undo a deletion, and only until its purge begins. The owner
asks the OAM team through the support contact that the delete dialog shows.
An admin then opens the Item's dialog in the uploader, which lets them
restore it, whoever owns it. Restoring removes `expires` and the Timestamps
extension from the stored Item and records the change.

Deleted imagery is in no list, so the admin needs the Item's link or id from
the request. A list of deleted imagery is left for the admin panel.

### Purging before the grace period ends

Only admins can purge immediately. This covers takedowns, such as imagery
showing people, sensitive sites or content without the rights to publish
it, and an owner's request for their own imagery. Owners cannot skip the grace
period themselves, so a mistaken deletion never breaks a mapping project at
once.

The admin panel will use the same purge. Until it exists, a maintainer runs
the purge command for one upload, giving their account and a reason.

### History

Every delete, restore and purge is recorded with the account that made it,
in the same history table as transfers (`imagery_changes`). For admin purges,
the record also includes a reason.

## Consequences

Deleting imagery no longer breaks the projects that use it without warning, and
the OAM team can undo a mistake for 30 days. pgstac remains the only place where
Items are stored, and any STAC client can read when an Item will go.

There are a few costs:

- Deleted imagery stays public through the STAC API and its file URLs until it
  is purged, up to a day after `expires`. The same goes for the STAC browsers
  we package (stac-map and STAC Browser), which list whatever the API returns.
  Anything that must disappear at once goes through an admin takedown.
- Every consumer that lists or counts imagery has to skip Items with
  `expires`. In this repository, those are Browse, the uploader's imagery
  lists, the coverage generator and catalogue statistics, the global TMS, the
  duplicate check and tilepack.
- Owners have no record of what they deleted in the UI. When one manager of
  an organisation deletes its imagery, it disappears for the others too;
  `imagery_changes` says who did it, for support to read.
- Admins are a list of emails in each deployment's configuration, so adding
  or removing one means redeploying the uploader.
- The rule applies to every collection. A provider collection that set
  `expires` on live imagery would be hidden too, and we would then limit the
  rule to `openaerialmap`.
- As with the owner, the mark only survives writers that patch the stored
  Item. One that rebuilds the Item would undo a deletion (see
  `docs/dev/ingest/backfill.md`).
- In production, the purge needs `s3:ListBucket` and `s3:DeleteObject` on the
  bucket, limited to the uploader's own prefixes if the bucket policy allows
  it. Until it has them, purges fail and are retried every day.
- Before the first purge in production, we need to check three things about
  the bucket: whether it keeps object versions, whether a CDN caches the
  files, and whether older uploads were copied when it was renamed. A purge
  only removes the current objects under the upload's prefix.
- A tilepack job that is running when the Item is purged can still write an
  archive. To catch it, each run clears again the prefixes of uploads purged
  in the previous two days.
