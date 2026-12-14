"""Healthcheck do contêiner web (usado pelo Dockerfile e pelo docker-compose).

Chama GET /healthz direto no gunicorn (127.0.0.1:8000). Dois cuidados que faziam
o healthcheck antigo falhar sempre em produção (DEBUG=False):

- Host: o Django só aceita os hosts de ALLOWED_HOSTS (ex.: irp.ct.ufpb.br);
  "localhost" gerava 400 (DisallowedHost). Aqui usamos o primeiro host permitido.
- HTTPS: com SECURE_SSL_REDIRECT=True o Django responde 301 para https:// a
  qualquer requisição HTTP. Enviamos X-Forwarded-Proto: https, como o nginx faz,
  já que SECURE_PROXY_SSL_HEADER confia nesse cabeçalho.

Sai com código 0 se a resposta for 200; 1 caso contrário. Usa só a biblioteca
padrão (a imagem slim não tem curl nem wget).
"""
import os
import sys
import urllib.error
import urllib.request

URL = os.environ.get('HEALTHCHECK_URL', 'http://127.0.0.1:8000/healthz')


def _host_permitido():
    for host in os.environ.get('ALLOWED_HOSTS', '').split(','):
        host = host.strip()
        if not host:
            continue
        if host == '*':
            return 'localhost'
        # ".dominio" (curinga de subdomínios) também aceita o próprio domínio.
        return host.lstrip('.')
    return 'localhost'


class _SemRedirecionamento(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # um 301/302 é falha, não deve ser seguido


def main():
    req = urllib.request.Request(URL, headers={
        'Host': os.environ.get('HEALTHCHECK_HOST') or _host_permitido(),
        'X-Forwarded-Proto': 'https',
        'User-Agent': 'docker-healthcheck',
    })
    opener = urllib.request.build_opener(_SemRedirecionamento)
    try:
        with opener.open(req, timeout=5) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except Exception as exc:  # conexão recusada, timeout...
        print(f'healthcheck: falha ao conectar em {URL}: {exc}')
        return 1
    if status != 200:
        print(f'healthcheck: {URL} respondeu HTTP {status}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
