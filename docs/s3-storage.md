# S3 storage

The appliance runs [Garage](https://garagehq.deuxfleurs.fr), an open-source S3-compatible object store from the French collective Deuxfleurs, for files that belong with your tests: installers, logs, exports, results. It's one node on the appliance's own disk, without copies elsewhere: **don't make it the only place something important lives.**

## Connect

The endpoint, the bucket and the keys are in `https://<appliance>/config.txt` (section `S3`, local subnet only) and in the install summary.

| Setting | Value |
|---|---|
| Endpoint | `https://<appliance-ip>:3900` |
| Region | `go-euc-lab` (only a name that S3 requires: the data stays on the appliance; set it in your client) |
| Bucket | `go-euc` (made on the first start; the key may create more) |
| Addressing | path-style (`https://<appliance-ip>:3900/<bucket>/<key>`) |
| Certificate | the appliance's: self-signed until you use Let's Encrypt, so clients must skip verification or trust it |

AWS CLI:

```bash
export AWS_ACCESS_KEY_ID='<AccessKey>' AWS_SECRET_ACCESS_KEY='<SecretKey>'
export AWS_DEFAULT_REGION=go-euc-lab AWS_ENDPOINT_URL='https://<appliance-ip>:3900'
aws --no-verify-ssl s3 cp results.zip s3://go-euc/
aws --no-verify-ssl s3 ls s3://go-euc/
```

rclone, WinSCP, Cyberduck and the S3 libraries work too, with path-style addressing. Garage has no bucket policies, ACLs or object versioning ([what it supports](https://garagehq.deuxfleurs.fr/documentation/reference-manual/s3-compatibility/)).

## Buckets and keys

*Services → S3 storage* on the landing page opens Garage's web interface (`/ui/`): sign in to the appliance, then with `AdminToken` from `config.txt`. Give each tool its own key, with only the buckets it needs. You can replace the key the appliance made too; `config.txt` keeps showing the first one. On the appliance itself: `sudo docker exec garage /garage help`.

## Good to know

- **Not in backups.** Objects can be far larger than everything else on the appliance, so restore points, exports and `go-euc-migrate` leave them out. Back up the whole VM, or copy what you want to keep with an S3 client (also before moving to a new appliance). Updating or recreating the container keeps everything: the data is on the appliance's disk, not in the container.
- **It shares the appliance's disk** with InfluxDB: a full disk stops both. There's no limit by default; set one per bucket with `sudo docker exec garage /garage bucket set-quotas --max-size 50GiB go-euc`.
- **Local network only.** Port 3900 doesn't go through the GO-EUC tunnel; don't forward it. From outside, `/ui/` needs *Continue with Google* like the other web interfaces.
- **Updates:** Garage follows the newest 2.x release ([Containers](updates.md#containers)). A version that doesn't start is rolled back.
- **Files:** `/opt/influx-grafana/stack/garage/` (`garage.toml`, `garage.env` with the secrets, `meta/`, `data/`), managed by `go-euc-s3.py`.
- **Not working?** `sudo go-euc-status`, then `sudo docker logs garage`. `sudo go-euc-s3.py apply` sets up whatever is missing.
