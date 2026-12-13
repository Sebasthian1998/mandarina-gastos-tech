#!/usr/bin/env bash
# Crea un usuario (no hay registro abierto). Imprime una contraseña segura generada al azar.
#
#   ./usuario.sh demo ana@empresa.com "Ana Torres"
#   ./usuario.sh demo luis@empresa.com "Luis Rojas" aprobador
set -euo pipefail

ENV_NAME="${1:?entorno: demo o dev}"
EMAIL="${2:?correo}"
NOMBRE="${3:?nombre}"
ROL="${4:-colaborador}"
REGION="${REGION:-us-east-2}"
STACK="gastostech-${ENV_NAME}"
PROFILE_ARGS=()
[ -n "${PROFILE:-}" ] && PROFILE_ARGS=(--profile "$PROFILE")

POOL=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$REGION" "${PROFILE_ARGS[@]}" \
  --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text)
# 16 caracteres aleatorios + mayúscula, minúscula, número y símbolo para cumplir la política
PASS="$(python3 -c 'import secrets,string; print("".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16)))')Aa9!"

aws cognito-idp admin-create-user --user-pool-id "$POOL" --username "$EMAIL" --region "$REGION" "${PROFILE_ARGS[@]}" \
  --user-attributes Name=email,Value="$EMAIL" Name=email_verified,Value=true Name=name,Value="$NOMBRE" \
  --message-action SUPPRESS >/dev/null
aws cognito-idp admin-set-user-password --user-pool-id "$POOL" --username "$EMAIL" --password "$PASS" --permanent \
  --region "$REGION" "${PROFILE_ARGS[@]}"
if [ "$ROL" = "aprobador" ]; then
  aws cognito-idp admin-add-user-to-group --user-pool-id "$POOL" --username "$EMAIL" --group-name aprobadores \
    --region "$REGION" "${PROFILE_ARGS[@]}"
fi
echo "Usuario: ${EMAIL} (${ROL})"
echo "Contraseña: ${PASS}"
echo "Entrégala por un canal privado (no por el chat del equipo)."
