#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ $# != 4 || $EUID != 0 ]]; then
    echo 'Usage: sudo bash deploy/azure/bootstrap.sh HOST CONFIG_DIR WEB_ROOT PROVIDERS_ENV' >&2
    exit 2
fi
public_host=$1
config_dir=$2
web_root=$3
providers_file=$4

if [[ ! $public_host =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]]; then
    echo 'HOST must be a fully qualified lowercase DNS name.' >&2
    exit 2
fi
for path in "$config_dir" "$web_root"; do
    if [[ ! $path =~ ^/[a-zA-Z0-9._/-]+$ || $path =~ (^|/)\.\.?(/|$) ]]; then
        echo 'Use absolute configuration and web paths without spaces or dot segments.' >&2
        exit 2
    fi
done
if [[ ! -r $providers_file ]]; then
    echo 'Provide a readable provider environment file.' >&2
    exit 2
fi

# Read raw settings without shell expansion. The generated credentials cannot be overridden.
declare -A providers
while IFS= read -r line || [[ -n $line ]]; do
    line=${line%$'\r'}
    [[ -z $line || $line == \#* ]] && continue
    if [[ ! $line =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]]; then
        echo 'Provider settings must use raw KEY=value syntax.' >&2
        exit 2
    fi
    key=${BASH_REMATCH[1]}
    value=${BASH_REMATCH[2]}
    case $key in
        CLERK_ISSUER|CLERK_JWKS_URL|CLERK_SECRET_KEY|CLERK_WEBHOOK_SECRET|\
        GEMINI_API_KEY|GEMINI_API_KEY_FALL_BACK|GEMINI_MODEL_NAME|GEMINI_QUESTION_MODEL_NAME|\
        GEMINI_EVALUATION_MODEL_NAME|GEMINI_QUESTION_FALLBACK_MODEL_NAME|GEMINI_EVALUATION_FALLBACK_MODEL_NAME|\
        RETELL_API_KEY|RETELL_AGENT_ID|RETELL_WEBHOOK_SECRET|RETELL_CONVERSATION_GUARD_ENABLED|\
        SMTP_KEY|EMAIL_HOST|EMAIL_HOST_USER|EMAIL_HOST_PASSWORD|DEFAULT_FROM_EMAIL|\
        ANDROID_APP_LINKS_SHA256_FINGERPRINTS) ;;
        *) echo "Unsupported provider setting: $key" >&2; exit 2 ;;
    esac
    if [[ -n ${providers[$key]+x} ]]; then
        echo "Duplicate provider setting: $key" >&2
        exit 2
    fi
    providers[$key]=$value
done < "$providers_file"

required=(CLERK_ISSUER CLERK_JWKS_URL CLERK_SECRET_KEY CLERK_WEBHOOK_SECRET GEMINI_API_KEY
          RETELL_API_KEY RETELL_AGENT_ID RETELL_WEBHOOK_SECRET EMAIL_HOST_USER DEFAULT_FROM_EMAIL)
for key in "${required[@]}"; do
    if [[ -z ${providers[$key]:-} ]]; then
        echo "Required provider setting: $key" >&2
        exit 2
    fi
done
if [[ ${providers[CLERK_JWKS_URL]} != "${providers[CLERK_ISSUER]}/.well-known/jwks.json" ]]; then
    echo 'Clerk JWKS URL must match the configured issuer.' >&2
    exit 2
fi
if [[ -z ${providers[SMTP_KEY]:-} && ( -z ${providers[EMAIL_HOST]:-} || -z ${providers[EMAIL_HOST_PASSWORD]:-} ) ]]; then
    echo 'Provide a Brevo SMTP key or a custom SMTP host and password.' >&2
    exit 2
fi

install -d -m 0700 "$config_dir"
install -d -m 0755 "$config_dir/ca-public" "$web_root"
install -d -m 0700 "$config_dir/secrets"
secrets=$config_dir/secrets
exec 9>"$secrets/bootstrap.lock"
flock 9
work=$(mktemp -d "$secrets/setup.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT

make_secret() {
    local name=$1
    if [[ ! -s $secrets/$name ]]; then
        openssl rand -hex 32 > "$work/$name"
        install -m 0600 "$work/$name" "$secrets/$name"
    fi
}

ca_key=$secrets/ca.key
ca_cert=$config_dir/ca-public/ca.crt
if [[ ! -s $ca_cert ]]; then
    openssl req -x509 -newkey rsa:3072 -nodes -days 1825 -sha256 -subj '/CN=SkillSense internal CA' \
        -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
        -keyout "$work/ca.key" -out "$work/ca.crt" 2>"$work/openssl.log" || { cat "$work/openssl.log" >&2; exit 1; }
    install -m 0600 "$work/ca.key" "$ca_key"
    install -m 0644 "$work/ca.crt" "$ca_cert"
fi
cat /etc/ssl/certs/ca-certificates.crt "$ca_cert" > "$work/ca-bundle.crt"
install -m 0644 "$work/ca-bundle.crt" "$config_dir/ca-public/ca-bundle.crt"

make_endpoint() {
    local endpoint=$1
    local directory=$config_dir/$endpoint
    install -d -m 0750 -g 999 "$directory"
    if [[ ! -s $directory/server.key || ! -s $directory/server.crt ]] ||
       ! openssl verify -CAfile "$ca_cert" -verify_hostname "$endpoint" "$directory/server.crt" >/dev/null 2>&1 ||
       ! openssl x509 -checkend 2592000 -noout -in "$directory/server.crt" >/dev/null 2>&1; then
        openssl req -new -newkey rsa:2048 -nodes -subj "/CN=$endpoint" -keyout "$work/server.key" \
            -out "$work/server.csr" 2>"$work/openssl.log" || { cat "$work/openssl.log" >&2; exit 1; }
        printf 'subjectAltName=DNS:%s,DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n' "$endpoint" > "$work/server.ext"
        openssl x509 -req -in "$work/server.csr" -CA "$ca_cert" -CAkey "$ca_key" -days 365 -sha256 \
            -extfile "$work/server.ext" -out "$work/server.crt"
        install -m 0600 -o 999 -g 999 "$work/server.key" "$directory/server.key"
        install -m 0644 "$work/server.crt" "$directory/server.crt"
    fi
    install -m 0644 "$ca_cert" "$directory/ca.crt"
}

make_secret django
make_secret retell-encryption
make_secret metrics
make_secret postgres
make_endpoint postgres
cat > "$work/pg_hba.conf" <<'EOF'
local   all all                     trust
hostssl all all 0.0.0.0/0           scram-sha-256
hostssl all all ::/0                scram-sha-256
EOF
install -m 0644 "$work/pg_hba.conf" "$config_dir/postgres/pg_hba.conf"
printf 'POSTGRES_PASSWORD=%s\n' "$(<"$secrets/postgres")" > "$work/postgres.env"

cat > "$work/runtime.env" <<EOF
DJANGO_SECRET_KEY=$(<"$secrets/django")
RETELL_CREDENTIAL_ENCRYPTION_KEY=$(<"$secrets/retell-encryption")
METRICS_TOKEN=$(<"$secrets/metrics")
DB_PASSWORD=$(<"$secrets/postgres")
INTERVIEW_ANALYSIS_VISION_ENABLED=True
RETELL_CONVERSATION_CONTROL_URL=https://$public_host/api/webhooks/retell/interview-control/
EOF

for role in broker results cache channels guard payload; do
    endpoint=redis-$role
    make_secret "$endpoint"
    make_endpoint "$endpoint"
    install -m 0640 -g 999 "$secrets/$endpoint" "$config_dir/$endpoint/password"
    memory=128mb policy=noeviction persistence=no setting=${role^^}_REDIS_URL
    case $role in
        broker) memory=256mb; persistence=yes ;;
        results) policy=allkeys-lru; setting=RESULT_REDIS_URL ;;
        cache) policy=allkeys-lru ;;
        channels) setting=CHANNEL_REDIS_URL ;;
        payload) memory=256mb ;;
    esac
    cat > "$work/redis.conf" <<EOF
bind 0.0.0.0
protected-mode yes
port 0
tls-port 6379
tls-cert-file /run/skillsense/server.crt
tls-key-file /run/skillsense/server.key
tls-ca-cert-file /run/skillsense/ca.crt
tls-auth-clients no
requirepass $(<"$secrets/$endpoint")
dir /data
maxmemory $memory
maxmemory-policy $policy
appendonly $persistence
appendfsync everysec
save ""
EOF
    install -m 0640 -g 999 "$work/redis.conf" "$config_dir/$endpoint/redis.conf"
    printf '%s=rediss://:%s@%s:6379/0\n' "$setting" "$(<"$secrets/$endpoint")" "$endpoint" >> "$work/runtime.env"
done

for key in "${!providers[@]}"; do
    [[ -n ${providers[$key]} ]] && printf '%s=%s\n' "$key" "${providers[$key]}" >> "$work/runtime.env"
done

cat > "$work/compose.env" <<EOF
PUBLIC_HOST=$public_host
SKILLSENSE_CONFIG_DIR=$config_dir
SKILLSENSE_WEB_ROOT=$web_root
VISION_MODEL_DIR=$config_dir/models
EOF
install -d -m 0755 "$config_dir/models"
install -m 0600 "$work/postgres.env" "$config_dir/postgres.env"
install -m 0600 "$work/runtime.env" "$config_dir/runtime.env"
install -m 0600 "$work/compose.env" "$config_dir/compose.env"
echo 'Runtime configuration prepared. Install the verified vision files into the models directory.'
