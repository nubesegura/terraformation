# Gitflow

> 🇪🇸 Versión en español: [docs-es/GITFLOW.md](../docs-es/GITFLOW.md)

| Branch | Purpose | Created from | Merged into |
|---|---|---|---|
| `main` | Production. Every merge is deployable (`prod`, manually). | — | — |
| `develop` | Continuous integration (integration; `dev` is deployed manually). | `main` | `main` (PR) |
| `feature/<topic>` | New work. | `develop` | `develop` (PR) |

Recommended rules (configure them in *Settings → Branches*):

* `main` and `develop`: PR required, CI (`backend`, `infra`, `frontend`) required, no direct pushes.
* `main`: at least 1 approval.
* Commits follow [Conventional Commits](https://www.conventionalcommits.org) (`feat:`, `fix:`, `docs:`, `chore:`, `infra:`).

## GitHub environments

Deployment is **manual only**: *Actions → Deploy → Run workflow*, choosing `dev` or `prod` (no push trigger).
Create the `dev` (branch `develop`) and `prod` (branch `main`) environments, named exactly `dev` and `prod` (the OIDC trust subject ends in `:environment:<env>`) (*Settings → Environments*). On `prod`, enable
**Required reviewers**. Each environment holds:

| Type | Name | Example / description |
|---|---|---|
| secret | `ROLE_ARN` | IAM role assumable through OIDC (GitHub → AWS) with CloudFormation permissions |
| variable | `AWS_REGION` | Region of the states bucket (the stack must be deployed there) |
| variable | `STATE_BUCKET` | Existing S3 bucket that holds the states |
| variable | `ARTIFACT_BUCKET` | (optional) Artifacts bucket. If omitted it is derived from the standard `bckt-<region>-terraformation-artifacts-<account>-<env>` and created if missing. If set, it is treated as externally owned: it is used but never created or reconfigured |
| variable | `EXTRA_PARAMS` | Extra parameters, e.g. `EnablePlansApi=true`. On `prod`, attach the shared WAF Web ACL with `EXTRA_PARAMS=WebAclArn=arn:aws:wafv2:us-east-1:<account-id>:global/webacl/<name>/<id>` (read the ARN from SSM `/addons/org/waf/web-acl-arn` in `us-east-1`; the validation regex of `deploy.yml` accepts ARNs) |
| variable | `BOUNDARY_POLICY_NAME` | (optional) Name of the IAM permissions boundary policy; the ARN is derived from the account. Empty = no boundary |

The workflow always deploys with `ManageBucketNotifications=false` (the states bucket owner enables EventBridge). Artifacts go under the prefix `terraformation/<env>/` of `ARTIFACT_BUCKET`.

Commands (`gh` CLI, run them yourself):

```bash
gh api -X PUT repos/<owner>/<repo>/environments/dev
gh api -X PUT repos/<owner>/<repo>/environments/prod
gh secret set ROLE_ARN --env dev  --body "arn:aws:iam::<account>:role/<github-oidc-role>"
gh variable set AWS_REGION     --env dev --body "us-east-1"
gh variable set STATE_BUCKET   --env dev --body "<states-bucket>"
```
