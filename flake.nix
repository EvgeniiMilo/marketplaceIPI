{
  description = "Run the PolyClothes API and frontend without containers";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-parts = {
      url = "github:hercules-ci/flake-parts";
      inputs.nixpkgs-lib.follows = "nixpkgs";
    };
    systems = {
      url = "github:nix-systems/default-linux";
      flake = false;
    };
  };

  outputs = inputs@{ flake-parts, systems, ... }:
    flake-parts.lib.mkFlake { inherit inputs; } {
      systems = import systems;

      perSystem = { pkgs, lib, ... }:
        let
          backend = pkgs.buildGo126Module {
            pname = "polyclothes-backend";
            version = "0.1.0";
            src = lib.fileset.toSource {
              root = ./.;
              fileset = lib.fileset.unions [ ./go.mod ./go.sum ./cmd ./internal ];
            };
            vendorHash = "sha256-tEl67R3sEyWGw3A/Snyds7+aJOTzyKZkzt0gOpnPd8c=";
            subPackages = [ "cmd/api" "cmd/seed" ];
            env.CGO_ENABLED = 0;
          };

          frontend = pkgs.buildNpmPackage {
            pname = "polyclothes-frontend-assets";
            version = "0.1.0";
            src = ./frontend;
            nodejs = pkgs.nodejs_24;
            npmDepsHash = "sha256-YAax2vD2YgkDC7rCHQg9aUa/v2bIS7TanEKgARYDy9o=";
            env.VITE_API_URL = "/api";
            installPhase = ''
              runHook preInstall
              mkdir -p "$out"
              cp -R dist/. "$out/"
              runHook postInstall
            '';
          };

          caddyfile = pkgs.writeText "polyclothes.Caddyfile" ''
            {
              admin off
              auto_https off
            }

            http://:5173 {
              bind 127.0.0.1

              handle /api/* {
                reverse_proxy 127.0.0.1:8080
              }

              handle {
                root * ${frontend}
                try_files {path} /index.html
                file_server
              }
            }
          '';
        in
        {
          packages.server = pkgs.writeShellApplication {
            name = "polyclothes-server";
            runtimeInputs = with pkgs; [
              backend
              coreutils
              curl
              go-migrate
              openssl
              postgresql_18
              redis
              seaweedfs
              util-linux
            ];
            text = ''
              seed_data=false
              case "$*" in
                "") ;;
                --seed) seed_data=true ;;
                --help|-h) echo "Usage: nix run .#server -- [--seed]"; exit ;;
                *) echo "Usage: nix run .#server -- [--seed]" >&2; exit 2 ;;
              esac

              umask 077
              data="''${POLYCLOTHES_DATA_DIR:-''${XDG_DATA_HOME:-$HOME/.local/share}/polyclothes/nix}"
              mkdir -p "$data"
              data="$(realpath "$data")"
              mkdir -p "$data/redis" "$data/s3"
              exec 9>"$data/server.lock"
              if ! flock -n 9; then
                echo "The PolyClothes server is already using $data." >&2
                exit 1
              fi

              if [[ ! -s "$data/postgres-password" ]]; then
                openssl rand -hex 24 > "$data/postgres-password"
              fi
              if [[ ! -s "$data/s3-password" ]]; then
                openssl rand -hex 24 > "$data/s3-password"
              fi

              pids=()
              cleanup() {
                if (( ''${#pids[@]} > 0 )); then
                  kill "''${pids[@]}" 2>/dev/null || true
                  wait "''${pids[@]}" 2>/dev/null || true
                fi
              }
              trap cleanup EXIT
              trap 'exit 130' INT
              trap 'exit 143' TERM

              wait_for() {
                local service=$1 pid=$2
                shift 2
                for (( attempt = 0; attempt < 60; attempt++ )); do
                  if ! kill -0 "$pid" 2>/dev/null; then
                    break
                  fi
                  if "$@" >/dev/null 2>&1; then
                    return 0
                  fi
                  sleep 1
                done
                printf '%s did not become ready.\n' "$service" >&2
                return 1
              }

              if [[ ! -f "$data/postgres/PG_VERSION" ]]; then
                initdb -D "$data/postgres" -U app -A scram-sha-256 \
                  --encoding=UTF8 --no-locale --pwfile="$data/postgres-password"
              fi

              postgres -D "$data/postgres" -h 127.0.0.1 -p 15432 -k "" &
              pg_pid=$!
              pids+=("$pg_pid")
              export PGHOST=127.0.0.1 PGPORT=15432 PGUSER=app
              PGPASSWORD="$(<"$data/postgres-password")"
              export PGPASSWORD
              wait_for PostgreSQL "$pg_pid" pg_isready -d postgres
              if [[ "$(psql -XAt -v ON_ERROR_STOP=1 -d postgres -c "SELECT 1 FROM pg_database WHERE datname = 'vintage'")" != 1 ]]; then
                createdb vintage
              fi

              redis-server --bind 127.0.0.1 --port 16379 --dir "$data/redis" --appendonly yes &
              redis_pid=$!
              pids+=("$redis_pid")
              wait_for Redis "$redis_pid" redis-cli -p 16379 ping

              export MINIO_ENDPOINT=localhost:19000 MINIO_BUCKET=polyclothes MINIO_USE_SSL=false
              export MINIO_PUBLIC_URL=http://localhost:19000/polyclothes MINIO_ACCESS_KEY=polyclothes
              MINIO_SECRET_KEY="$(<"$data/s3-password")"
              export MINIO_SECRET_KEY
              AWS_ACCESS_KEY_ID="$MINIO_ACCESS_KEY" AWS_SECRET_ACCESS_KEY="$MINIO_SECRET_KEY" \
                S3_BUCKET="$MINIO_BUCKET" weed mini -dir="$data/s3" \
                  -ip=127.0.0.1 -ip.bind=127.0.0.1 -s3.port=19000 &
              s3_pid=$!
              pids+=("$s3_pid")
              wait_for SeaweedFS "$s3_pid" curl -s --max-time 2 http://127.0.0.1:19000/

              export DATABASE_URL="postgres://app:$PGPASSWORD@127.0.0.1:15432/vintage?sslmode=disable"
              export REDIS_ADDR=127.0.0.1:16379 HTTP_ADDR=127.0.0.1:8080
              migrate -path ${./migrations} -database "$DATABASE_URL" up
              if "$seed_data"; then
                seed
              fi

              api &
              api_pid=$!
              pids+=("$api_pid")
              wait_for API "$api_pid" curl -fsS --max-time 2 http://127.0.0.1:8080/api/health
              echo "PolyClothes API: http://localhost:8080/api"
              wait -n "''${pids[@]}"
            '';
          };

          packages.frontend = pkgs.writeShellApplication {
            name = "polyclothes-frontend";
            runtimeInputs = [ pkgs.caddy ];
            text = ''
              exec caddy run --config ${caddyfile} --adapter caddyfile
            '';
          };
          devShells.default = pkgs.mkShell {
            packages = with pkgs; [
              go_1_26
              nodejs_24
              gnumake
              postgresql_18
              redis
              go-migrate
              seaweedfs
              curl
            ];
          };
        };
    };
}
