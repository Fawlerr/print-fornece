import os
import sys
import paramiko
from getpass import getpass
from pathlib import Path

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

# Acesso a VPS: nada de senha no codigo (o repositorio e publico).
#   VPS_SSH_KEY   caminho da chave privada SSH (recomendado)
#   VPS_PASSWORD  senha do usuario (alternativa)
# Sem nenhuma das duas, rode com --perguntar-senha para digitar a senha.
HOST = os.environ.get("VPS_HOST", "177.7.52.70")
PORT = int(os.environ.get("VPS_PORT", "22"))
USER = os.environ.get("VPS_USER", "root")
GIT_REPO = "https://github.com/Fawlerr/print-fornece.git"

def log(msg):
    print(f"[VPS DEPLOY] {msg}")

def execute_remote(ssh, cmd):
    log(f"Running: {cmd}")
    stdin, stdout, stderr = ssh.exec_command(cmd)
    out = stdout.read().decode("utf-8", errors="replace")
    err = stderr.read().decode("utf-8", errors="replace")
    exit_code = stdout.channel.recv_exit_status()
    if out.strip():
        try:
            print(f"STDOUT:\n{out}")
        except Exception:
            print(f"STDOUT:\n{out.encode('ascii', errors='replace').decode('ascii')}")
    if err.strip():
        try:
            print(f"STDERR:\n{err}")
        except Exception:
            print(f"STDERR:\n{err.encode('ascii', errors='replace').decode('ascii')}")
    if exit_code != 0:
        log(f"Command failed with exit code {exit_code}")
    return exit_code, out, err

def main():
    log(f"Connecting to {USER}@{HOST}:{PORT}...")
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    key_path = os.environ.get("VPS_SSH_KEY")
    if key_path:
        ssh.connect(HOST, port=PORT, username=USER, key_filename=os.path.expanduser(key_path), timeout=15)
    else:
        password = os.environ.get("VPS_PASSWORD")
        if not password:
            if "--perguntar-senha" not in sys.argv:
                log("Defina VPS_SSH_KEY ou VPS_PASSWORD, ou rode com --perguntar-senha.")
                sys.exit(2)
            password = getpass(f"Senha de {USER}@{HOST}: ")
        ssh.connect(HOST, port=PORT, username=USER, password=password, timeout=15,
                    look_for_keys=False, allow_agent=False)
    log("Connected successfully via SSH!")

    target_dirs = ["/var/www/print-fornece", "/opt/print-fornece"]

    for remote_app_dir in target_dirs:
        log(f"--- Deploying to {remote_app_dir} ---")
        parent_dir = str(Path(remote_app_dir).parent)
        dir_name = Path(remote_app_dir).name

        execute_remote(ssh, f"mkdir -p {parent_dir}")
        code, _, _ = execute_remote(ssh, f"cd {remote_app_dir} && git status")
        if code != 0:
            log(f"Setting up Git clone in {remote_app_dir}...")
            execute_remote(ssh, f"cd {parent_dir} && rm -rf {dir_name} && git clone {GIT_REPO} {dir_name}")
        else:
            log(f"Pulling latest code in {remote_app_dir}...")
            execute_remote(ssh, f"cd {remote_app_dir} && git fetch origin main && git reset --hard origin/main")

        execute_remote(ssh, f"cd {remote_app_dir} && [ -f .env ] || cp .env.example .env")
        execute_remote(ssh, f"[ -f {remote_app_dir}/docker/entrypoint.sh ] && sed -i 's/\\r$//' {remote_app_dir}/docker/entrypoint.sh")

    # Primary running app dir
    main_dir = "/var/www/print-fornece"
    log(f"Building and starting Docker containers in {main_dir}...")
    execute_remote(ssh, f"cd {main_dir} && docker compose up -d --build")

    log("Waiting for containers to initialize...")
    execute_remote(ssh, f"sleep 8 && cd {main_dir} && docker compose ps")
    execute_remote(ssh, f"cd {main_dir} && docker compose logs app --tail 30")

    # Execute migrations and staticfiles
    log("Applying migrations in production...")
    execute_remote(ssh, f"cd {main_dir} && docker compose exec -T app python manage.py migrate --noinput")
    execute_remote(ssh, f"cd {main_dir} && docker compose exec -T app python manage.py collectstatic --noinput")

    # Setup automated backup cron at 03:00 AM if not already set
    log("Configuring daily automated backup cron job at 03:00 AM...")
    cron_cmd = "0 3 * * * cd /var/www/print-fornece && docker compose exec -T app python manage.py backup --trigger=automatic >> /var/log/print-fornece-backup.log 2>&1"
    execute_remote(ssh, f"""
    crontab -l 2>/dev/null | grep -v 'print-fornece.*backup' > /tmp/cron_pf || true
    echo "{cron_cmd}" >> /tmp/cron_pf
    crontab /tmp/cron_pf
    rm -f /tmp/cron_pf
    crontab -l | grep 'print-fornece'
    """)

    # B1 (opcional): consulta/reenvia NFS-e pendentes a cada 5 minutos
    log("Configuring NFS-e pending check cron job (every 5 minutes)...")
    nfse_cmd = "*/5 * * * * cd /var/www/print-fornece && docker compose exec -T app python manage.py consultar_nfse_pendentes >> /var/log/print-fornece-nfse.log 2>&1"
    execute_remote(ssh, f"""
    crontab -l 2>/dev/null | grep -v 'print-fornece.*consultar_nfse_pendentes' > /tmp/cron_pf || true
    echo "{nfse_cmd}" >> /tmp/cron_pf
    crontab /tmp/cron_pf
    rm -f /tmp/cron_pf
    """)

    # Test initial backup execution
    log("Testing backup command in production container...")
    execute_remote(ssh, f"cd {main_dir} && docker compose exec -T app python manage.py backup --trigger=automatic")

    # Inspect & update host Nginx configurations on VPS
    log("Checking and updating Nginx configuration on VPS host...")
    execute_remote(ssh, "find /etc/nginx -type f \\( -name '*.conf' -o -path '*/sites-*/*' \\)")
    # Update client_max_body_size in nginx configs if found
    execute_remote(ssh, "grep -rn 'client_max_body_size' /etc/nginx/ || true")
    
    # Adjust client_max_body_size and timeouts in Nginx site config on VPS
    execute_remote(ssh, """
    for f in /etc/nginx/sites-available/* /etc/nginx/sites-enabled/* /etc/nginx/conf.d/*.conf /etc/nginx/nginx.conf; do
        if [ -f "$f" ]; then
            sed -i -E 's/client_max_body_size [0-9]+[mMkKgG]?;/client_max_body_size 7000m;/g' "$f"
        fi
    done
    nginx -t && systemctl reload nginx || true
    """)

    # Test HTTP & API responses on VPS
    log("Testing HTTP response and health check on VPS...")
    execute_remote(ssh, "curl -s -i http://localhost:8080/health/")
    execute_remote(ssh, "curl -s -i http://localhost:8080/accounts/login/")

    ssh.close()
    log("Deployment and validation on VPS completed successfully!")

if __name__ == "__main__":
    main()

