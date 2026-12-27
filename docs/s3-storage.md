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

## Browse the files

*Services → S3 files* on the landing page (`/files/`) opens a file browser ([s3manager](https://github.com/cloudlena/s3manager)): list, search, upload, download, delete and share files. It has no login of its own: everyone signed in to the appliance can use it, also from outside (*Continue with Google*).

- **Other buckets:** it shows `go-euc` and the buckets you make in it. For a bucket made elsewhere, give the key `file-browser` access to it in `/ui/`.
- **Share links** open one file without signing in, until they expire. They use the appliance's public address, where only the bucket `go-euc` answers; without a public address they use port 3900, on your own network. An HTML file opened through one can't run scripts.
- **Large uploads from outside:** Cloudflare refuses a request above its size limit (100 MB on most plans), so use an S3 client or the local network for those.

## From GitHub (benchmarkle)

*Setup → Set up environment* also writes what a workflow needs to upload files into your GitHub environment:

| Kind | Name | Value |
|---|---|---|
| Secrets | `S3_ACCESS_KEY`, `S3_SECRET_KEY` | a key of its own for this environment (`benchmarkle <environment>` in `/ui/`): reads and writes the bucket `go-euc`, can't make buckets |
| Variables | `S3_ENDPOINT`, `S3_BUCKET`, `S3_REGION` | the appliance's public address, `go-euc`, `go-euc-lab` |

GitHub's runners don't reach port 3900, so the bucket `go-euc` (only that one) also answers on the web port, at `https://<public-name>/go-euc/<key>`, through the GO-EUC tunnel too. A workflow has to pass the values to its step:

```yaml
- run: aws s3 cp results.zip "s3://$S3_BUCKET/$GITHUB_RUN_ID/"
  env:
    AWS_ENDPOINT_URL: ${{ vars.S3_ENDPOINT }}
    AWS_DEFAULT_REGION: ${{ vars.S3_REGION }}
    AWS_ACCESS_KEY_ID: ${{ secrets.S3_ACCESS_KEY }}
    AWS_SECRET_ACCESS_KEY: ${{ secrets.S3_SECRET_KEY }}
    S3_BUCKET: ${{ vars.S3_BUCKET }}
```

Set these on the upload step only: in a job that also uses AWS they would replace its AWS sign-in. On the web port, object metadata names can't contain an underscore, a reverse proxy in front must pass the `Host` header unchanged, and Cloudflare limits the size of one request (the AWS CLI uploads large files in small parts). To replace the key, delete it in `/ui/` and run *Set up environment* again.

## Buckets and keys

*Services → S3 storage* on the landing page opens Garage's web interface (`/ui/`): sign in to the appliance, then with `AdminToken` from `config.txt`. Give each tool its own key, with only the buckets it needs. You can replace the key the appliance made too; `config.txt` keeps showing the first one. On the appliance itself: `sudo docker exec garage /garage help`.

## Good to know

- **Not in backups.** Objects can be far larger than everything else on the appliance, so restore points, exports and `go-euc-migrate` leave them out. Back up the whole VM, or copy what you want to keep with an S3 client (also before moving to a new appliance). Updating or recreating the container keeps everything: the data is on the appliance's disk, not in the container.
- **It shares the appliance's disk** with InfluxDB: a full disk stops both. There's no limit by default; set one per bucket with `sudo docker exec garage /garage bucket set-quotas --max-size 50GiB go-euc`.
- **From outside, only the bucket `go-euc`**, on the web port, and only with an access key (every request is signed). Port 3900, with every bucket, doesn't go through the GO-EUC tunnel; don't forward it. From outside, `/ui/` needs *Continue with Google* like the other web interfaces.
- **Updates:** Garage follows the newest 2.x release ([Containers](updates.md#containers)). A version that doesn't start is rolled back.
- **Files:** `/opt/influx-grafana/stack/garage/` (`garage.toml`, `garage.env` and `files.env` with the secrets, `meta/`, `data/`), managed by `go-euc-s3.py`.
- **Not working?** `sudo go-euc-status`, then `sudo docker logs garage` (the file browser: `s3manager`). `sudo go-euc-s3.py apply` sets up whatever is missing.
