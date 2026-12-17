# OpenAerialMap Global Mosaic

A job that runs every 15 minutes and, if the catalog changed, rebuilds:

- the coverage maps, as two PMTiles files
- the catalog statistics, as JSON

Both are uploaded to S3. [`scripts/README.md`](scripts/README.md) explains how
the job works, and [MADR 0002](../../docs/decisions/0002-global-mosaic.md) why
it exists. For clients that can't read PMTiles, `backend/global-tms` serves the
density map as raster tiles.

## Development

Install the dependencies with [uv](https://docs.astral.sh/uv/):

```bash
uv sync --all-groups
```

Run the tests from the repo root:

```bash
just test global-mosaic
```

To run the job against a copy of the prod catalog:

1. [Back up the prod pgSTAC](../../docs/dev/backup-prod-pgstac.md) to
   `pgstac-backup.dump` in this directory.
2. Run `docker compose run --rm mosaicker`. The files are written to `output/`.

> [!WARNING]
> Don't set `S3_ACCESS_KEY` and `S3_SECRET_KEY` to the prod keys. The job
> uploads to `oin-hotosm-prod` by default, so a local run would overwrite the
> live files. Without keys, the upload is skipped.

## S3 permissions

The job uploads as the IAM user `hotosm-oam-global-mosaic-upload`, through the
`oam-bucket-upload` policy. The policy needs `s3:PutObjectAcl`, because each
file is made public on upload.

We use an access key rather than an EKS role so the job isn't tied to AWS.
