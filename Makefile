# Terraformation - development tasks and PREPARED deployment commands.
# No development target touches AWS. The targets in the "deployment" section are run by YOU.

SHELL := /bin/bash
VENV ?= .venv
PY := $(VENV)/bin/python
BIN := $(VENV)/bin
FLUTTER ?= flutter
SAM ?= $(BIN)/sam

# ---- deployment parameters (override: make deploy ENV=prod STATE_BUCKET=...) ----
APP_NAME        ?= terraformation
ENV             ?= dev
REGION          ?= us-east-1
STATE_BUCKET    ?=
# Artifacts bucket: if not given, it is derived from the naming standard
# bckt-<region>-<context>-artifacts-<account>-<env-type> and created if it does not exist.
# If given, the bucket is externally owned: it is only used, never created or reconfigured.
ARTIFACT_BUCKET ?=
CONTEXT         ?= terraformation
ENV_TYPE        := $(ENV)
AWS_PROFILE_ARG := $(if $(PROFILE),--profile $(PROFILE),)
STACK           ?= $(APP_NAME)-$(ENV)
EXTRA_PARAMS    ?=
# Key prefix inside the artifacts bucket (default: <app>/<env>/, e.g. terraformation/dev/).
S3_PREFIX       ?= $(APP_NAME)/$(ENV)
# ManageBucketNotifications: `true` (default, standalone use) lets the stack enable EventBridge on the states
# bucket; use `false` when the bucket owner already enabled it (our accounts: the add-ons stack owns it).
MANAGE_NOTIFICATIONS ?= true
# Optional IAM permissions boundary: name of a policy that exists in the target account. The ARN is derived from
# the caller account, so no account ID is stored in the repository. Empty = no boundary.
BOUNDARY_POLICY_NAME ?=
BOUNDARY_PARAM   = $(if $(BOUNDARY_POLICY_NAME),PermissionsBoundaryArn=arn:aws:iam::$(ACCOUNT_ID):policy/$(BOUNDARY_POLICY_NAME),)
# Mandatory stack-level tags (CloudFormation propagates them to every taggable resource, nested stacks included).
TEAM_OWNER      ?= nube-segura
REPO_NAME       ?= terraformation
TAGS             = 'project-name=$(APP_NAME)' 'repo-name=$(REPO_NAME)' 'app-name=$(APP_NAME)' 'team-owner=$(TEAM_OWNER)' 'env-type=$(ENV_TYPE)'
AWS             := aws --region $(REGION) $(AWS_PROFILE_ARG)
ACCOUNT_ID       = $(shell $(AWS) sts get-caller-identity --query Account --output text)
ARTIFACT_BUCKET_NAME = $(or $(ARTIFACT_BUCKET),bckt-$(subst -,,$(REGION))-$(CONTEXT)-artifacts-$(ACCOUNT_ID)-$(ENV_TYPE))

.DEFAULT_GOAL := help
.PHONY: help
help: ## Show this help
	@grep -E '^[a-zA-Z0-9_.-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-22s\033[0m %s\n",$$1,$$2}'

# ----------------------------------------------------------------------------- development
.PHONY: install
install: ## Create the venv (Python 3.13) and install development dependencies
	uv venv --python 3.13 $(VENV)
	uv pip install --python $(PY) -e backend -e "aws/backend[dev]" cfn-lint checkov aws-sam-cli

.PHONY: lint
lint: ## ruff (lint + format) and mypy
	$(BIN)/ruff check backend aws/backend scripts aws/scripts
	$(BIN)/ruff format --check backend aws/backend scripts aws/scripts
	cd backend && ../$(BIN)/mypy src
	cd aws/backend && ../../$(BIN)/mypy src

.PHONY: fmt
fmt: ## Format the Python code
	$(BIN)/ruff check --fix backend aws/backend scripts aws/scripts
	$(BIN)/ruff format backend aws/backend scripts aws/scripts

.PHONY: test
test: ## Backend tests (moto, no real AWS)
	cd backend && ../$(BIN)/pytest --cov=terraformation_core --cov-report=term-missing:skip-covered
	cd aws/backend && ../../$(BIN)/pytest --cov=terraformation --cov=terraformation_core --cov-report=term-missing:skip-covered

.PHONY: test-core
test-core: ## Core tests in an environment with only the core installed (no cloud library)
	uv venv --clear --python 3.13 backend/build/core-venv
	uv pip install --python backend/build/core-venv/bin/python -e "backend[dev]"
	cd backend && build/core-venv/bin/pytest

.PHONY: openapi
openapi: ## Regenerate docs/openapi.yaml from FastAPI
	$(PY) scripts/export_openapi.py

.PHONY: cfn-lint
cfn-lint: ## Validate the templates with cfn-lint (W3002: local paths from `sam package`; W1028: false positive with !If inside conditional resources)
	$(BIN)/cfn-lint aws/infra/template.yaml aws/infra/nested/*.yaml --ignore-checks W3002 W1028

.PHONY: aws-map-check
aws-map-check: ## Check the Terraform -> AWS resources map (docs/AWS_MAP.md)
	$(PY) aws/scripts/check_aws_map.py

.PHONY: sam-validate
sam-validate: ## Validate the templates with SAM CLI (expands the Transform; does not touch AWS)
	for t in aws/infra/template.yaml aws/infra/nested/*.yaml; do \
	  AWS_DEFAULT_REGION=$(REGION) AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x $(SAM) validate -t $$t || exit 1; \
	done

.PHONY: checkov
checkov: ## Scan the templates with checkov (no external downloads)
	$(BIN)/checkov -d aws/infra --framework cloudformation --compact --quiet --skip-download

.PHONY: guard
guard: ## Scan the templates with cfn-guard (requires the cfn-guard binary)
	for f in aws/infra/nested/*.yaml; do cfn-guard validate -d $$f -r aws/infra/guard/terraformation.guard --show-summary fail || exit 1; done

.PHONY: web-analyze web-test web-build
web-analyze: ## flutter analyze
	cd frontend && $(FLUTTER) pub get && $(FLUTTER) analyze
web-test: ## flutter test
	cd frontend && $(FLUTTER) test
web-build: ## Build Flutter web (local resources, no CDN)
	cd frontend && $(FLUTTER) build web --release --no-web-resources-cdn

.PHONY: check
check: lint test test-core openapi cfn-lint sam-validate aws-map-check checkov ## Everything verifiable locally (backend + templates)
	git diff --exit-code docs/openapi.yaml

.PHONY: build-backend
build-backend: ## Build the Lambda package (arm64) in aws/backend/build/package
	./aws/scripts/build_lambda.sh

# ----------------------------------------------------------------------------- deployment (you run it)
.PHONY: require-deploy-vars
require-deploy-vars:
	@test -n "$(STATE_BUCKET)" || (echo "Missing STATE_BUCKET=<states bucket>"; exit 1)

.PHONY: ensure-artifact-bucket
ensure-artifact-bucket: require-deploy-vars ## Create the artifacts bucket (name derived from the standard) if it does not exist
	bash aws/scripts/ensure-artifact-bucket.sh $(ARTIFACT_BUCKET_NAME) $(REGION) $(ENV_TYPE) $(AWS_PROFILE_ARG)

.PHONY: package
package: $(if $(ARTIFACT_BUCKET),require-deploy-vars,ensure-artifact-bucket) build-backend ## Package and upload the code/nested templates to the artifacts bucket
	$(SAM) package --template-file aws/infra/template.yaml \
	  --s3-bucket $(ARTIFACT_BUCKET_NAME) --s3-prefix $(S3_PREFIX) \
	  --output-template-file aws/infra/packaged-$(ENV).yaml --region $(REGION) $(AWS_PROFILE_ARG)

.PHONY: deploy
deploy: package ## Create/update the stack (MANAGE_NOTIFICATIONS=true enables EventBridge on the bucket; BOUNDARY_POLICY_NAME sets the IAM boundary)
	$(SAM) deploy --template-file aws/infra/packaged-$(ENV).yaml --stack-name $(STACK) \
	  --s3-bucket $(ARTIFACT_BUCKET_NAME) --s3-prefix $(S3_PREFIX) --region $(REGION) $(AWS_PROFILE_ARG) \
	  --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND --no-fail-on-empty-changeset --no-confirm-changeset \
	  --parameter-overrides AppName=$(APP_NAME) Environment=$(ENV) StateBucketName=$(STATE_BUCKET) \
	    StateBucketRegion=$(REGION) \
	    ManageBucketNotifications=$(MANAGE_NOTIFICATIONS) $(BOUNDARY_PARAM) $(EXTRA_PARAMS) \
	  --tags $(TAGS)

.PHONY: changeset
changeset: package ## Only create a change set for review (applies no changes)
	$(SAM) deploy --template-file aws/infra/packaged-$(ENV).yaml --stack-name $(STACK) \
	  --s3-bucket $(ARTIFACT_BUCKET_NAME) --s3-prefix $(S3_PREFIX) --region $(REGION) $(AWS_PROFILE_ARG) \
	  --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND --no-execute-changeset --no-confirm-changeset \
	  --parameter-overrides AppName=$(APP_NAME) Environment=$(ENV) StateBucketName=$(STATE_BUCKET) \
	    StateBucketRegion=$(REGION) \
	    ManageBucketNotifications=$(MANAGE_NOTIFICATIONS) $(BOUNDARY_PARAM) $(EXTRA_PARAMS) \
	  --tags $(TAGS)

define stack_output
$$($(AWS) cloudformation describe-stacks --stack-name $(STACK) --query "Stacks[0].Outputs[?OutputKey=='$(1)'].OutputValue" --output text)
endef

.PHONY: backfill
backfill: ## Launch the initial backfill (asynchronous; self-reinvokes until done)
	$(AWS) lambda invoke --function-name $(call stack_output,BackfillFunctionName) \
	  --invocation-type Event --cli-binary-format raw-in-base64-out --payload '{}' /dev/stdout

.PHONY: reconcile-now
reconcile-now: ## Run the reconciliation manually
	$(AWS) lambda invoke --function-name $(call stack_output,ReconcileFunctionName) \
	  --invocation-type Event --cli-binary-format raw-in-base64-out --payload '{}' /dev/stdout

.PHONY: enable-eventbridge-manual
enable-eventbridge-manual: ## (ManageBucketNotifications=false) show the config to apply; add APPLY=1 to apply it
	./aws/scripts/enable-eventbridge.sh $(STATE_BUCKET) $(if $(APPLY),--apply,) $(AWS_PROFILE_ARG)

.PHONY: lifecycle-rules
lifecycle-rules: ## Generate lifecycle rules (JSON) to expire non-current .tflock versions (DAYS=30)
	@$(AWS) s3api list-objects-v2 --bucket $(STATE_BUCKET) --query 'Contents[].Key' --output text \
	  | tr '\t' '\n' | $(PY) aws/scripts/lifecycle_tflock.py --days $(or $(DAYS),30)

.PHONY: create-user
create-user: ## Create a Cognito user: make create-user EMAIL=ana@example.com
	@test -n "$(EMAIL)" || (echo "Missing EMAIL="; exit 1)
	$(AWS) cognito-idp admin-create-user --user-pool-id $(call stack_output,UserPoolId) \
	  --username $(EMAIL) --user-attributes Name=email,Value=$(EMAIL) Name=email_verified,Value=true \
	  --desired-delivery-mediums EMAIL

.PHONY: web-config
web-config: ## Generate frontend/build/web/config.json from the stack outputs
	@mkdir -p frontend/build/web
	@printf '{"apiBaseUrl":"%s","cognitoDomain":"%s","clientId":"%s","redirectUri":"%s/"}\n' \
	  "$(call stack_output,ApiUrl)" "$(call stack_output,CognitoDomain)" \
	  "$(call stack_output,SpaClientId)" "$(call stack_output,WebUrl)" > frontend/build/web/config.json
	@cat frontend/build/web/config.json

.PHONY: web-deploy
web-deploy: web-build web-config ## Upload the frontend to the private bucket and invalidate CloudFront
	$(AWS) s3 sync frontend/build/web s3://$(call stack_output,WebBucketName) --delete \
	  --exclude index.html --exclude config.json --exclude flutter_bootstrap.js --exclude 'main.dart.js' --exclude flutter_service_worker.js \
	  --cache-control "public,max-age=31536000,immutable"
	$(AWS) s3 cp frontend/build/web s3://$(call stack_output,WebBucketName) --recursive \
	  --exclude '*' --include index.html --include config.json --include flutter_bootstrap.js --include main.dart.js --include flutter_service_worker.js \
	  --cache-control "no-cache"
	$(AWS) cloudfront create-invalidation --distribution-id $(call stack_output,DistributionId) --paths '/*'

.PHONY: dlq-peek
dlq-peek: ## Read (without deleting) the DLQ messages
	$(AWS) sqs receive-message --queue-url $(call stack_output,DlqUrl) --max-number-of-messages 10 \
	  --visibility-timeout 0 --attribute-names All --message-attribute-names All

.PHONY: clean
clean: ## Clean local artifacts
	rm -rf backend/build aws/backend/build aws/infra/packaged-*.yaml .pytest_cache .mypy_cache .ruff_cache
