# AWS infrastructure for app updates (Terraform)

Creates, in account `137018192036` / region `us-east-2`:

| Resource | Purpose |
|---|---|
| Private S3 bucket `firmware-uploader-releases-137018192036` | Stores installers and `latest.json`. Versioned, encrypted, no public access. |
| CloudFront distribution | The HTTPS address the app uses. `latest.json` is never cached; installers are cached. |
| IAM role `firmware-uploader-release-publisher` | Used by GitHub Actions (no stored AWS keys). Only `v*` tags of this repo can assume it. It can upload under `releases/` and refresh the cache, nothing else. |

Cost for this use is normally a few cents a month.

## One-time setup (Windows PowerShell)

1. Install the tools, then open a **new** PowerShell window:
   ```powershell
   winget install --id Hashicorp.Terraform -e
   winget install --id Amazon.AWSCLI -e
   ```
2. Sign the AWS CLI in to account `137018192036`. Do **not** use root-account keys.
   Create an IAM user (or use IAM Identity Center) with permission to manage S3, CloudFront and IAM, then:
   ```powershell
   aws configure
   aws sts get-caller-identity
   ```
   The `Account` shown must be `137018192036`. Terraform refuses to run against any other account.
   If you created an access key just for this, delete it after the setup.
3. Create everything:
   ```powershell
   cd infra\terraform
   terraform init
   terraform plan
   terraform apply
   ```
   `plan` lists 12 resources to create. Type `yes` at `apply`. CloudFront takes about 5-15 minutes.
   - If apply fails with `EntityAlreadyExists` for the OIDC provider, your account already has a GitHub provider. Run `terraform apply -var create_github_oidc_provider=false`.
4. Commit the file `infra/terraform/.terraform.lock.hcl` that `init` created. Never commit `*.tfstate` files (they are git-ignored). Keep a backup of the state file, because Terraform needs it to change or remove these resources later.

## Check that it works

```powershell
terraform output
$o = terraform output -json | ConvertFrom-Json
aws s3 cp C:\update-test\latest.json "s3://$($o.bucket_name.value)/releases/latest.json" --cache-control "no-cache"
Invoke-RestMethod $o.manifest_url.value
```
The last command should print the manifest. The bucket itself must NOT be readable directly:
```powershell
curl.exe -s -o NUL -w "%{http_code}`n" "https://$($o.bucket_name.value).s3.us-east-2.amazonaws.com/releases/latest.json"
```
This must print `403`.

## Hooking up the app and the pipeline

- Put `terraform output manifest_url` into `DEFAULT_MANIFEST_URL` in `updater.py`. Installed apps then check for updates on their own.
- The pipeline needs these four values as GitHub repository **variables** (Settings, Secrets and variables, Actions, Variables). They are not secret.

  | GitHub variable | Terraform output |
  |---|---|
  | `AWS_ROLE_ARN` | `publisher_role_arn` |
  | `RELEASE_BUCKET` | `bucket_name` |
  | `CF_DIST_ID` | `cloudfront_distribution_id` |
  | `AWS_REGION` | `aws_region` |

## Rolling back a bad release
Bucket versioning keeps old copies of `latest.json` for 90 days. Restore the previous version of `releases/latest.json` (S3 console, Show versions) and apps stop seeing the bad release. Apps never downgrade, so ship a fix as a higher version number.

## Removing everything
`terraform destroy` (the bucket must be emptied first, including old versions).
