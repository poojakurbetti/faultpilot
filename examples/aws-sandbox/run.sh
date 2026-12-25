#!/usr/bin/env bash
# Usage: ./run.sh up | test | down      (uses your current AWS CLI login)
set -euo pipefail
cd "$(dirname "$0")"
STACK=faultpilot-sandbox
export AWS_PAGER=""
AWS_REGION="${AWS_REGION:-$(aws configure get region || true)}"
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"   # AWS CLI v1 only reads the second
[ -n "$AWS_REGION" ] || { echo "Set AWS_REGION first, e.g. export AWS_REGION=ap-south-1"; exit 2; }
AWS_ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
export AWS_ACCOUNT_ID

out() { aws cloudformation describe-stacks --stack-name "$STACK" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

case "${1:-}" in
  up)
    vpc="${VPC_ID:-$(aws ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId' --output text)}"
    [ "$vpc" != None ] || { echo "No default VPC here. Set VPC_ID and SUBNETS (two public subnets, comma separated)."; exit 2; }
    subnets="${SUBNETS:-$(aws ec2 describe-subnets --filters "Name=vpc-id,Values=$vpc" Name=default-for-az,Values=true \
      --query 'Subnets[:2].SubnetId' --output text | tr '\t' ',')}"
    ip="${MY_IP:-$(curl -fsS https://checkip.amazonaws.com)}"
    echo "Account $AWS_ACCOUNT_ID, region $AWS_REGION: creating 2 t3.micro servers and a load balancer, open to $ip only."
    echo "This costs money until you run: ./run.sh down"
    if [ "${YES:-}" != 1 ]; then read -rp "Create it? [y/N] " a; [ "$a" = y ] || exit 1; fi
    aws cloudformation deploy --stack-name "$STACK" --template-file template.yaml --capabilities CAPABILITY_IAM \
      --parameter-overrides "VpcId=$vpc" "Subnets=$subnets" "MyIp=$ip/32"
    echo "Ready: http://$(out Host)  (servers may need another minute)" ;;
  test)
    SANDBOX_HOST="$(out Host)"
    SANDBOX_GROUP="$(out Group)"
    case "$SANDBOX_HOST" in ""|None) echo "The sandbox is not ready. Run ./run.sh up first."; exit 2 ;; esac
    export SANDBOX_HOST SANDBOX_GROUP
    faultpilot preflight
    faultpilot run "${@:2}" ;;
  down)
    aws cloudformation delete-stack --stack-name "$STACK"
    aws cloudformation wait stack-delete-complete --stack-name "$STACK"
    echo "Deleted." ;;
  *) echo "Usage: ./run.sh up | test | down"; exit 2 ;;
esac
