#!/usr/bin/env bash
# Despliega Mandarina Rinde en la cuenta actual (o en un perfil de AWS CLI).
#
#   ./deploy.sh demo  correo@equipo.com            # cuenta A (estable, para el jurado)
#   ./deploy.sh dev   correo@equipo.com            # cuenta B (desarrollo y respaldo)
#   PROFILE=cuenta-b ./deploy.sh dev correo@x.com  # desde una sola terminal con perfiles
#
# Variables opcionales: REGION (us-east-2), COMPANY_RUC (11 dígitos), BUDGET_USD (15), DAILY_LIMIT (60)
set -euo pipefail

ENV_NAME="${1:-demo}"
ALERT_EMAIL="${2:-}"
REGION="${REGION:-us-east-2}"
STACK="gastostech-${ENV_NAME}"
COMPANY_RUC="${COMPANY_RUC:-}"
PROFILE_ARGS=()
[ -n "${PROFILE:-}" ] && PROFILE_ARGS=(--profile "$PROFILE")

ACCOUNT=$(aws sts get-caller-identity "${PROFILE_ARGS[@]}" --query Account --output text)
echo "==> Cuenta ${ACCOUNT} · región ${REGION} · stack ${STACK}"
[ -z "$ALERT_EMAIL" ] && echo "AVISO: sin correo no se crea el presupuesto con alertas. Uso: ./deploy.sh ${ENV_NAME} tu@correo.com"

sam deploy \
  --template-file template.yaml \
  --stack-name "$STACK" \
  --resolve-s3 \
  --capabilities CAPABILITY_IAM \
  --region "$REGION" \
  --no-confirm-changeset \
  --no-fail-on-empty-changeset \
  --tags proyecto=mandarina entorno="$ENV_NAME" \
  --parameter-overrides \
    EnvName="$ENV_NAME" \
    AlertEmail="$ALERT_EMAIL" \
    CompanyRuc="${COMPANY_RUC:-}" \
    MonthlyBudgetUsd="${BUDGET_USD:-15}" \
    DailyExtractLimit="${DAILY_LIMIT:-60}" \
  "${PROFILE_ARGS[@]}"

out() { aws cloudformation describe-stacks --stack-name "$STACK" --region "$REGION" "${PROFILE_ARGS[@]}" \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
URL=$(out AppUrl)

echo "==> Probando ${URL}health"
curl -fsS "${URL}health" && echo
echo
echo "Listo. Abre: ${URL}"
echo "Crea usuarios con:  ./usuario.sh ${ENV_NAME} colaborador@empresa.com \"Ana Torres\""
echo "                    ./usuario.sh ${ENV_NAME} jefe@empresa.com \"Luis Rojas\" aprobador"
