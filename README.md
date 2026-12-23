# ProvisionGuard

A GitHub Action that reviews Terraform pull requests **before anyone approves them**. It runs `terraform plan`, checks the result, and posts one comment on the pull request that answers "is this safe to merge?".

The comment starts with a **verdict** (🔴 not ready, 🟡 review first, 🟢 looks good) decided by fixed rules, and a scorecard with one line per check:

| Check | What it tells you |
|---|---|
| 🔒 Security | Findings from Checkov, Trivy and/or KICS, grouped and ranked high/medium/low by built-in rules, or assessed in context by AI if you turn it on |
| 💥 Existing infrastructure | Names already taken in AWS, and changes that would update, replace or delete existing resources, with what depends on them |
| 📊 Service quotas | Current account usage plus this change, against the AWS limits |
| 📏 Right-sizing | Resources larger than their environment allows, with the monthly saving |
| 🏷️ Tagging | Missing or invalid required tags, with suggested values |
| 📐 Design | Regions, naming and required settings that differ from your approved design (only if you add a design policy) |
| 💰 Cost | Estimated monthly cost per resource, from AWS list prices |
| 🗺️ Architecture | A diagram of what the change builds or modifies |

Every push to the pull request updates the same comment. ProvisionGuard only **reads** from AWS; it never runs `terraform apply`.

**Using Azure Repos and Azure Pipelines?** See [ProvisionGuard on Azure DevOps](docs/azure-devops.md) for the setup and the checks available for Azure.

## How it works

1. A pull request is opened or updated in your Terraform repository.
2. Your workflow calls this action. GitHub starts a temporary machine, checks out your code and downloads this action.
3. If the pull request changes nothing under your Terraform folder, `policy/` or `provisionguard.yaml`, it stops there.
4. Otherwise it logs in to AWS with a read-only role, runs `terraform plan`, runs the security scanners, and runs each check on the plan.
5. Built-in rules rank the security findings. If you turn AI on (Claude on GitHub; Claude or Azure OpenAI on Azure DevOps), it assesses them in the context of your code instead, and draws the diagram (for Azure plans ProvisionGuard draws the diagram from the plan when AI is off). The verdict is always decided by fixed rules.
6. It posts the review as a comment. The machine is then deleted.

Nothing is copied into your repository: the only thing you add is one workflow file.

## Repository structure

```
provisionguard/
├── action.yml                  The action: its inputs, outputs and the steps it runs
├── pyproject.toml              Python package: dependencies (boto3, pyyaml), Python 3.9+, bundled policies
├── provisionguard/             The Python code: aws_ files are for AWS, azure_ for Azure, the rest is shared
│   ├── main.py                 Entry point: runs every check and posts the review
│   ├── changes.py              Skips pull requests that don't touch Terraform
│   ├── config.py               Reads provisionguard.yaml and the policies
│   ├── plan_parser.py          Reads the terraform plan
│   ├── security.py             Security section (with scanners.py, which reads each scanner's output)
│   ├── security_rules.py       Ranks security findings without AI
│   ├── existing.py             Existing infrastructure section
│   ├── tagging.py              Tagging section
│   ├── design.py               Design section: regions, naming, required settings
│   ├── diagram.py              Architecture section: checks the diagram against the plan, draws it
│   ├── ai.py                   The only file that talks to the AI model
│   ├── report.py               Builds the comment: verdict, scorecard, sections
│   ├── github_comment.py       Creates or updates the comment on a GitHub pull request
│   ├── aws_quotas.py           Service quotas section
│   ├── aws_rightsizing.py      Right-sizing section
│   ├── aws_cost.py             Cost section
│   ├── aws_pricing.py          Looks up AWS prices
│   ├── aws_clients.py          Shared helpers for the read-only AWS calls
│   ├── azure_devops.py         Creates or updates the comment on an Azure DevOps pull request
│   ├── azure_diagram.py        Builds the Azure diagram from the plan, without AI
│   ├── azure_cost.py           Azure cost section (with azure_pricing.py, which reads Azure's list prices)
│   ├── azure_quotas.py         Azure quotas and VM size availability
│   └── policies/               Default right-sizing and tagging policies
├── tests/                      Unit tests, with sample plans and fake AWS responses
├── azure-pipelines/
│   └── terraform-review.yml    The review steps for Azure Pipelines
├── docs/
│   └── azure-devops.md         Setup for Azure DevOps
├── examples/
│   ├── aws-github-actions.yml  AWS on GitHub: workflow to copy into your repository
│   ├── design.yaml             Sample design policy
│   └── azure-pipelines.yml     Azure on Azure DevOps: pipeline to copy into your repository
└── .github/workflows/
    └── test.yml                Runs the tests on every change to this repository
```

## Setup

You need a GitHub repository with Terraform for AWS. Setup takes three steps.

### 1. Give GitHub Actions read-only access to AWS

Once per AWS account, in the IAM console:

1. **Identity provider:** if *Identity providers* doesn't already list `token.actions.githubusercontent.com`, add it: *Add provider* → *OpenID Connect*, provider URL `https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.
2. **Role:** *Roles* → *Create role* → *Web identity*. Choose that provider, audience `sts.amazonaws.com`, and your GitHub organization and repository. Attach `ReadOnlyAccess` and name the role, e.g. `provisionguard-ci`.
3. **Trust policy:** open the role → *Trust relationships* → *Edit trust policy*, and replace it with the policy below. The one the console creates doesn't include GitHub's numeric IDs, so the login would be refused.

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": { "Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com" },
    "Action": "sts:AssumeRoleWithWebIdentity",
    "Condition": {
      "StringEquals": {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub": "repo:<OWNER>@<OWNER_ID>/<REPO>@<REPO_ID>:pull_request"
      }
    }
  }]
}
```

Get `<OWNER_ID>` and `<REPO_ID>` with `gh api repos/<OWNER>/<REPO> --jq '.owner.id, .id'`. For a public repository, `https://api.github.com/repos/<OWNER>/<REPO>` in a browser shows them too.

### 2. Add repository secrets

In your repository: *Settings* → *Secrets and variables* → *Actions*:

| Secret | Value |
|---|---|
| `AWS_ROLE_ARN` | The role's ARN |
| `CLAUDE_CODE_OAUTH_TOKEN` | Optional. From `claude setup-token` with a Claude Pro or Max account; enables the AI assessment and the diagram |

### 3. Add the workflow

Save this as `.github/workflows/terraform-review.yml` (a commented copy is in [`examples/`](examples/aws-github-actions.yml)):

```yaml
name: Terraform review
on: pull_request

permissions:
  contents: read
  pull-requests: write # post the review comment
  id-token: write      # log in to AWS without stored keys

jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - uses: SanthaprakashMahendran/provisionguard@v1
        with:
          terraform-dir: infra # your Terraform folder
          aws-role-arn: ${{ secrets.AWS_ROLE_ARN }}
          claude-code-oauth-token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
```

Open a pull request that changes the Terraform, and the review appears as a comment.

## Configuration

Everything below is optional.

### Inputs

| Input | Default | Purpose |
|---|---|---|
| `terraform-dir` | `infra` | Folder with the Terraform code |
| `aws-role-arn` | | Role to assume. Leave empty if an earlier step already set up AWS credentials |
| `aws-region` | `us-east-1` | Region for AWS calls when the code doesn't set `aws_region` |
| `terraform-version` | `1.9.8` | Terraform version for the plan |
| `terraform-init-args` | | Extra `terraform init` arguments, e.g. backend settings. `{account_id}` is replaced with the AWS account ID |
| `terraform-plan-args` | | Extra `terraform plan` arguments, e.g. `-var-file=prod.tfvars` |
| `scanners` | | `checkov`, `trivy`, `kics`, comma-separated. Overrides `provisionguard.yaml` |
| `config` | `provisionguard.yaml` | Path to the settings file |
| `claude-code-oauth-token` | | Enables the AI assessment and the diagram |
| `github-token` | `github.token` | Token used to post the comment |
| `skip-unchanged` | `true` | Skip pull requests that change nothing relevant. `false` reviews every one |
| `upload-review-inputs` | `false` | Save the plan and scanner results on the run for one day, for troubleshooting. The plan can contain passwords in plain text |
| `fail-on` | `never` | Fail the check on `caution` (red) or `warning` (yellow or red). With branch protection, this blocks merging |

**Outputs:** `verdict` (`caution`, `warning` or `ok`) and `reviewed` (`true` or `false`).

### Settings file

`provisionguard.yaml` in the root of your repository:

```yaml
security:
  scanners: [checkov, trivy]   # any of: checkov, trivy, kics (default: checkov)

policies:                      # only if your policies aren't in policy/
  rightsizing: rules/sizes.yaml
  tagging: rules/tags.yaml
  design: rules/design.yaml
```

### Policies

Right-sizing, tagging and design each follow a YAML file. ProvisionGuard uses the first it finds:

1. the paths under `policies:` in `provisionguard.yaml`
2. `policy/rightsizing.yaml`, `policy/tagging.yaml` and `policy/design.yaml` in your repository
3. the defaults in [`provisionguard/policies/`](provisionguard/policies/); copy them as a starting point

Right-sizing sets the largest allowed size per environment (taken from each resource's `environment` tag). Tagging lists the required tags and their allowed values. Design lists the allowed regions, a naming pattern per resource type and settings resources must have; it has no default, so the Design section only appears once you add one. Start from [`examples/design.yaml`](examples/design.yaml). A resource outside the allowed regions makes the verdict red; other differences make it yellow.

### Terraform state

To see what already exists, the plan needs your Terraform state. With an S3 bucket (block public access on, versioning on), leave the bucket name out of the code:

```hcl
terraform {
  backend "s3" {
    key     = "infra/terraform.tfstate"
    encrypt = true
  }
}
```

and pass it in the workflow:

```yaml
          terraform-init-args: >-
            -backend-config=bucket=tfstate-{account_id}
            -backend-config=region=us-east-1
```

Without state, every resource looks new, and the existing-infrastructure section reports nothing affected.

## Versions

| You write | You get |
|---|---|
| `@v1` | The latest 1.x release; fixes arrive automatically |
| `@v1.2.0` | Exactly that release, until you change it |

Changes that could break existing workflows get a new major version (`v2`).

## Run it locally

```bash
pip install "git+https://github.com/SanthaprakashMahendran/provisionguard"
cd your-terraform
terraform init && terraform plan -out=tfplan && terraform show -json tfplan > plan.json
TF_DIR=. provisionguard --plan plan.json --dry-run
```

`--dry-run` prints the review instead of posting it, using your local AWS credentials.

## Safety

- Read-only: only describe, list and get calls to AWS; nothing is applied.
- No stored AWS keys: GitHub gets short-lived credentials for each run, and only for repositories your role trusts.
- The AI model gets no tools, treats pull request content as data, and never decides the verdict.
- The raw scanner findings are always included, so nothing depends on the AI alone.

## Troubleshooting

| Problem | Fix |
|---|---|
| "Not authorized to perform sts:AssumeRoleWithWebIdentity" | The trust policy's `sub` doesn't match. Check the numeric IDs; if your repository's token has none, use `repo:<OWNER>/<REPO>:pull_request` |
| No comment on a pull request | It changed nothing under `terraform-dir`, `policy/` or `provisionguard.yaml`; the run's summary page says so. Set `skip-unchanged: false` to review every pull request |
| "Nothing existing affected", although resources exist | The plan can't read your state; see [Terraform state](#terraform-state) |
| The role or bucket disappears | If your AWS account deletes untagged resources, add the tag it exempts to the identity provider, the role and the bucket |

## Development

```bash
pip install -e .
python -m unittest discover tests
```

The tests use sample plans and fake AWS responses, so they need no AWS account, Terraform or Claude. On GitHub, [`test.yml`](.github/workflows/test.yml) runs them on every pull request with Python 3.9 and 3.12. They cover the Python code; to try a change to `action.yml`, point a test repository at your branch (`uses: SanthaprakashMahendran/provisionguard@my-branch`).

To release, tag the merged commit and move the major tag:

```bash
git tag v1.0.1 && git tag -f v1
git push origin v1.0.1 && git push -f origin v1
```
