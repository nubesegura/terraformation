# Gitflow
> 🇬🇧 English version (primary): [../docs/GITFLOW.md](../docs/GITFLOW.md)

| Rama | Propósito | Se crea desde | Se integra en |
|---|---|---|---|
| `main` | Producción. Cada merge es desplegable (`prod`, a mano). | — | — |
| `develop` | Integración continua (integración; `dev` se despliega a mano). | `main` | `main` (PR) |
| `feature/<tema>` | Trabajo nuevo. | `develop` | `develop` (PR) |

Reglas recomendadas (configúralas en *Settings → Branches*):

* `main` y `develop`: PR obligatorio, CI (`backend`, `infra`, `frontend`) requerido, sin push directo.
* `main`: al menos 1 aprobación.
* Commits con [Conventional Commits](https://www.conventionalcommits.org) (`feat:`, `fix:`, `docs:`, `chore:`, `infra:`).

## Environments de GitHub

El despliegue es **solo manual**: *Actions → Deploy → Run workflow*, eligiendo `dev` o `prod` (sin disparo por push).
Crea los environments `dev` (rama `develop`) y `prod` (rama `main`), con los nombres exactos `dev` y `prod` (el subject de confianza OIDC termina en `:environment:<env>`) (*Settings → Environments*). En `prod`, activa
**Required reviewers**. Cada environment lleva:

| Tipo | Nombre | Ejemplo / descripción |
|---|---|---|
| secret | `ROLE_ARN` | Rol IAM asumible por OIDC (GitHub → AWS) con permisos de CloudFormation |
| variable | `AWS_REGION` | Región del bucket de states (el stack debe desplegarse ahí) |
| variable | `STATE_BUCKET` | Bucket S3 existente con los states |
| variable | `ARTIFACT_BUCKET` | (opcional) Bucket de artefactos. Si se omite se deriva del estándar `bckt-<region>-terraformation-artifacts-<cuenta>-<env>` y se crea si no existe. Si se indica, se trata como externo: se usa pero nunca se crea ni se reconfigura |
| variable | `EXTRA_PARAMS` | Parámetros extra, p. ej. `EnablePlansApi=true`. En `prod`, se asocia el Web ACL WAF compartido con `EXTRA_PARAMS=WebAclArn=arn:aws:wafv2:us-east-1:<account-id>:global/webacl/<name>/<id>` (el ARN se lee de SSM `/addons/org/waf/web-acl-arn` en `us-east-1`; la regex de validación de `deploy.yml` acepta ARN) |
| variable | `BOUNDARY_POLICY_NAME` | (opcional) Nombre de la política boundary de IAM; el ARN se deriva de la cuenta. Vacío = sin boundary |

El workflow siempre despliega con `ManageBucketNotifications=false` (el dueño del bucket de states habilita EventBridge). Los artefactos van bajo el prefijo `terraformation/<env>/` de `ARTIFACT_BUCKET`.

Comandos (`gh` CLI, ejecútalos tú):

```bash
gh api -X PUT repos/<owner>/<repo>/environments/dev
gh api -X PUT repos/<owner>/<repo>/environments/prod
gh secret set ROLE_ARN --env dev  --body "arn:aws:iam::<cuenta>:role/<rol-github-oidc>"
gh variable set AWS_REGION     --env dev --body "us-east-1"
gh variable set STATE_BUCKET   --env dev --body "<bucket-de-states>"
```
