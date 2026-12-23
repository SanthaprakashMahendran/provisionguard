# ProvisionGuard on Azure DevOps

Reviews pull requests in Azure Repos with Azure Pipelines, for Terraform that builds Azure. The review is one comment on the pull request, updated on every push.

| Check | On Azure plans |
|---|---|
| 🔒 Security | Yes: Checkov, Trivy or both, ranked by built-in rules. Assessed by AI only if you turn it on (see [AI](#ai-optional)) |
| 💥 Existing infrastructure | Updates, replacements and deletions, with what depends on them. Not yet: names already taken |
| 🏷️ Tagging | Yes |
| 📐 Design | Yes: allowed regions, naming and required settings (e.g. geo-redundant backup), from `policy/design.yaml`. See [`examples/design.yaml`](../examples/design.yaml) |
| 📊 Service quotas | Yes: vCPUs (per family and in total), VMs, networks, public IPs and NSGs against the subscription's limits, and whether each VM size is available to the subscription in that region and zone. Read live through the service connection |
| 💰 Cost | Yes: monthly estimate from Azure's public list prices for VMs, managed disks, Firewall, Bastion, VPN gateways and public IPs. Usage-based resources (Log Analytics, Key Vault, backup) are listed, not priced. Set the currency in `provisionguard.yaml` (`cost: {currency: GBP}`) |
| 📏 Right-sizing | Not yet, so it is left out of the review |
| 🗺️ Architecture | Yes: an Azure architecture picture drawn from the plan, attached to the pull request. Resource groups, each network with its subnets inside, peering, NSGs and the other resources, with Azure icons. With AI on, the model adds a one-line summary and the outside connections, e.g. the internet reaching a subnet on RDP (drawn dashed) |

## Setup

You need an Azure DevOps project, an Azure subscription and permission to create a service connection.

A new Azure DevOps organization can't use Microsoft-hosted agents until Microsoft grants the free tier. [Request it](https://aka.ms/azpipelines-parallelism-request) first, because it can take several business days.

### 1. Import ProvisionGuard

*Repos* → the repository menu → *Import repository*, with the clone URL `https://github.com/SanthaprakashMahendran/provisionguard.git` and the name `provisionguard`. The pipeline then uses your own copy, and you decide when to update it.

### 2. Create a read-only service connection

1. *Project settings* → *Service connections* → *New* → *Azure Resource Manager* → *App registration (automatic)* with *Workload identity federation*. Choose the subscription and name it `provisionguard-reader`.
2. In the Azure portal, open the subscription → *Access control (IAM)*. Azure DevOps gives a new connection the **Contributor** role: add **Reader** for it, then remove Contributor.

If your Terraform state is in a storage account, also give the connection **Storage Blob Data Reader** on that account.

### 3. Add the pipeline

Copy [`azure-pipelines.yml`](../examples/azure-pipelines.yml) to the root of your Terraform repository and set `terraformDir`. Then *Pipelines* → *New pipeline* → *Azure Repos Git* → your repository → *Existing Azure Pipelines YAML file*, and save it. The first run asks for permission to use the service connection and the `provisionguard` repository: choose *Permit*.

### 4. Let it comment

*Project settings* → *Repositories* → your repository → *Security* → `<Project> Build Service (<Organization>)` → *Contribute to pull requests*: **Allow**. This also lets it attach the diagram picture.

### 5. Run it on pull requests

*Project settings* → *Repositories* → your repository → *Policies* → *Branch policies* → `main` → *Build validation* → **+**:

- *Build pipeline*: the one from step 3
- *Path filter*: `/infra/*;/policy/*;/provisionguard.yaml`, so other pull requests are skipped
- *Policy requirement*: Optional while you try it out

## Options

Set these under `parameters:` in your pipeline.

| Parameter | Default | Purpose |
|---|---|---|
| `serviceConnection` | | Required. The service connection's name |
| `terraformDir` | `infra` | Folder with the Terraform code |
| `terraformVersion` | `1.17.3` | Version used for the plan. Older versions may not support this login for state in a storage account |
| `terraformInitArgs` | | Extra `terraform init` arguments, e.g. backend settings |
| `terraformPlanArgs` | | Extra `terraform plan` arguments, e.g. `-var-file=prod.tfvars` |
| `scanners` | | `checkov`, `trivy`. Overrides `provisionguard.yaml` |
| `failOn` | `never` | Fail the check on `caution` (red) or `warning` (yellow or red) |
| `ai` | `none` | `none`, `azure-openai` or `claude`. See [AI](#ai-optional) |
| `aiEndpoint` | | For `azure-openai`: the resource's endpoint, e.g. `https://my-ai.openai.azure.com` |
| `aiModel` | | For `azure-openai`: the deployment name, e.g. `gpt-4.1-mini` |
| `aiServiceConnection` | `serviceConnection` | For `azure-openai`: the connection used to sign in to the model |

## AI (optional)

The review is complete without AI. Built-in rules rank the security findings by their check titles: 🔴 high for things exposed now (open to the internet, public data, secrets in code, administrator rights), 🟠 medium for data that could be exposed or lost, 🟡 low for good practice. A high finding makes the verdict red. The architecture diagram is drawn from the plan.

With AI on, the model reads the findings together with your Terraform code and policy. It explains each risk in context, can mark a finding as not applicable, and adds a summary and the outside connections (internet, on-premises, ports) to the diagram. The diagram's layout always comes from the plan. The verdict is still decided by fixed rules, and every box in the diagram is checked against the plan. If the model can't be reached, the review falls back to the built-in rules.

It is one setting in your pipeline:

```yaml
      ai: azure-openai
      aiEndpoint: https://my-ai.openai.azure.com
      aiModel: gpt-4.1-mini
```

**Azure OpenAI** keeps the code in your own Azure tenant. Setup:

1. In the Azure portal, create an *Azure AI Foundry* (or Azure OpenAI) resource and deploy a model that supports structured outputs, e.g. `gpt-4.1-mini` or `gpt-4.1`. The deployment name goes in `aiModel`; the endpoint (*Keys and Endpoint*, `https://<name>.openai.azure.com`) in `aiEndpoint`.
2. On that resource, *Access control (IAM)* → *Add role assignment* → **Cognitive Services OpenAI User** → the service connection's identity. This role can call models but can't change the resource. No key is used: the pipeline signs in through the service connection.

**Claude** (`ai: claude`) uses a Claude Pro or Max subscription: add the token from `claude setup-token` as the secret pipeline variable `CLAUDE_CODE_OAUTH_TOKEN`. The older `useClaude: true` still works and means the same.

## Safety

- The pipeline only runs `terraform plan`, with a read-only connection and no stored keys.
- The plan is never published as an artifact, because it can contain passwords in plain text.
- Nothing is sent to an AI model unless you set `ai`.

## Troubleshooting

| Problem | Fix |
|---|---|
| "No hosted parallelism has been purchased or granted" | The free tier isn't granted yet; see the start of [Setup](#setup) |
| The pull request doesn't start the pipeline | Check the branch policy and its path filter. Draft pull requests don't start it |
| 403 when posting the review | Step 4 is missing, or was set on another repository |
| 403 while reading the state | Give the connection *Storage Blob Data Reader* on the storage account |
| 403 on `listKeys` or a secret during the plan | Reader can't read keys or secrets. Give the connection a read role for that resource |
| "AI request failed (azure-openai): HTTP 401" or "403" in the Review log | Give the connection *Cognitive Services OpenAI User* on the AI resource; a new role can take a few minutes to apply. The review still posts, using the built-in rules |
| "AI request failed (azure-openai): HTTP 404" | `aiModel` must be the deployment name, and `aiEndpoint` the resource's endpoint |
