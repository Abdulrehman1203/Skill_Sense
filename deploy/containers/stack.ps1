param([ValidateSet('config','build','up','down','migrate','shell','worker','logs','smoke')][string]$Action='config')
$ErrorActionPreference='Stop'
Push-Location (Join-Path $PSScriptRoot '../..')
try {
    $composeArgs = @('compose','--env-file','deploy/containers/stack.env')
    switch ($Action) {
        config { & docker @composeArgs config --quiet }
        build { & docker @composeArgs build web general-worker vision-worker }
        up { & docker @composeArgs up -d --build --wait }
        down { & docker @composeArgs down }
        migrate { & docker @composeArgs run --rm initialize python manage.py migrate --noinput }
        shell { & docker @composeArgs exec web python manage.py shell }
        worker { & docker @composeArgs logs -f general-worker vision-worker }
        logs { & docker @composeArgs logs -f --tail=100 }
        smoke { & docker @composeArgs exec -e ALLOW_DISPOSABLE_STACK_SMOKE=1 web python deploy/containers/smoke.py }
    }
    if ($LASTEXITCODE -ne 0) { throw "Docker command failed with exit $LASTEXITCODE" }
} finally { Pop-Location }
