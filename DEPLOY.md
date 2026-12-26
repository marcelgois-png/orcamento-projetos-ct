# IRP App — Guia de Implantação para a Equipe de TI

Este documento descreve o que precisa ser feito **no servidor** para colocar o
sistema em produção. O código já vem preparado — basta seguir os passos abaixo.

---

## 1. Pré-requisitos no servidor

- Linux (Ubuntu 22.04+ recomendado)
- Docker Engine 24+ e Docker Compose v2
- `git` instalado (`sudo apt install git`)
- Domínio público apontando para o servidor (`irp.ct.ufpb.br` ou outro definido pela TI)
- Portas 80 e 443 liberadas no firewall
- Pelo menos 2 GB de RAM e 20 GB de disco
- Acesso de leitura ao repositório privado no GitHub (chave SSH cadastrada **ou** Personal Access Token)

---

## 2. Clonar o repositório

O código está em um repositório **privado no GitHub**. A TI precisará de credenciais de acesso (chave SSH cadastrada na conta do servidor ou PAT — Personal Access Token).

```bash
sudo mkdir -p /opt
sudo chown $USER:$USER /opt
git clone git@github.com:USUARIO/irp-app.git /opt/irp-app
cd /opt/irp-app
```

Para atualizações futuras, ver **7. Operação contínua → Atualizar o sistema**
(fazer backup antes) e as **notas de versão** na seção 10.

---

## 3. Variáveis de ambiente (`.env`)

```bash
cp .env.example .env
nano .env
```

**Obrigatórias** (sem essas o sistema não sobe ou fica inseguro):

| Variável | Como obter |
|---|---|
| `SECRET_KEY` | Gerar com: `python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"` |
| `DEBUG` | Manter `False` |
| `ALLOWED_HOSTS` | Domínio(s) separados por vírgula, ex.: `irp.ct.ufpb.br` |
| `CSRF_TRUSTED_ORIGINS` | URLs HTTPS, ex.: `https://irp.ct.ufpb.br` |
| `DB_PASSWORD` | Senha forte do usuário `irp_user` (gerar com `openssl rand -base64 32`) |
| `DB_ROOT_PASSWORD` | Senha forte do root MySQL (gerar idem) |
| `EMAIL_HOST_PASSWORD` | Credencial da conta SMTP institucional |

**Opcionais mas recomendadas:**

- `SENTRY_DSN` — para monitoramento de erros (criar projeto Django gratuito em <https://sentry.io>)
- `GUNICORN_WORKERS` — recomendado: `(2 × nº CPUs) + 1`

---

## 4. Certificados SSL

Colocar em `nginx/certs/`:

- `fullchain.pem`
- `privkey.pem`

### Opção A — Let's Encrypt (recomendado, gratuito, renovação automática)

```bash
sudo apt install certbot
sudo certbot certonly --standalone -d irp.ct.ufpb.br
sudo cp /etc/letsencrypt/live/irp.ct.ufpb.br/fullchain.pem nginx/certs/
sudo cp /etc/letsencrypt/live/irp.ct.ufpb.br/privkey.pem  nginx/certs/
sudo chown $USER:$USER nginx/certs/*.pem
```

Configurar cron para renovação (a cada 60 dias):

```bash
echo "0 3 * * * certbot renew --quiet --post-hook 'docker compose -f /caminho/para/projeto/docker-compose.yml restart nginx'" | sudo crontab -
```

### Opção B — Certificado institucional UFPB

Solicitar à TI da UFPB e copiar os arquivos para `nginx/certs/`.

---

## 5. Subir o sistema

```bash
bash deploy.sh
```

Esse script:
- Verifica `.env` e certificados SSL
- Faz `docker compose build --no-cache`
- Sobe os containers (`db`, `web`, `nginx`, `db-backup`)

O `entrypoint` do `web` automaticamente:
- Espera o MySQL ficar pronto
- Roda `migrate` (aplica automaticamente as migrações pendentes)
- Roda `collectstatic`
- Carrega setores do CT (se a tabela estiver vazia)
- Roda `manage.py check --deploy` para validar configuração
- Inicia gunicorn

---

## 6. Pós-deploy (primeira vez)

### Criar usuário administrador

```bash
docker compose exec web python manage.py createsuperuser
```

### Conferir que tudo subiu

```bash
docker compose ps
docker compose logs web --tail 50
curl -I https://irp.ct.ufpb.br/healthz
```

Resposta esperada: `HTTP/2 200` com JSON `{"status": "ok", "db": true}`.

---

## 7. Operação contínua

### Backups

O serviço `db-backup` já gera dumps diários em `./backups/` (mantém os 7 mais recentes).

**Recomendação adicional:** sincronizar `./backups/` para storage externo (S3, NFS da UFPB, etc.) com cron:

```bash
0 4 * * * rsync -a /caminho/projeto/backups/ usuario@backup-server:/backups/irp/
```

### Logs

- Logs da aplicação (rotativos): volume `app_logs` (ou `./logs/` se montado)
- Logs do gunicorn/nginx: `docker compose logs -f web` / `nginx`

### Monitoramento

- Healthcheck Docker: `docker compose ps` mostra status `healthy`
- Sentry (se configurado): erros aparecem no dashboard automaticamente

### Atualizar o sistema

Antes de qualquer atualização, ler a nota da versão na **seção 10**.

```bash
cd /opt/irp-app

# 1. Backup do banco ANTES de atualizar (não entra no rodízio dos 7 dumps diários)
docker compose exec -T db sh -c 'mysqldump -u root -p"$MYSQL_ROOT_PASSWORD" --single-transaction --quick irp_db' \
  | gzip > backups/pre-atualizacao_$(date +%Y%m%d_%H%M%S).sql.gz
ls -lh backups/pre-atualizacao_*   # conferir que o arquivo não está vazio

# 2. Anotar a versão atual (para eventual retorno) e baixar a nova
git log --oneline -1
git pull

# 3. Reconstruir e subir (o entrypoint aplica migrações e collectstatic sozinho)
docker compose build --no-cache web
docker compose up -d web
docker compose logs web --tail 50   # conferir "Applying core.00xx... OK" e ausência de erros
```

> ⚠️ **Nunca** usar `docker compose down -v` numa atualização: o `-v` apaga os
> volumes, incluindo o banco de dados (`mysql_data`) e as fotos (`media_files`).
> Para reiniciar tudo, usar `docker compose down` (sem `-v`) seguido de `docker compose up -d`.

### Restaurar backup

```bash
gunzip < backups/irp_YYYYMMDD_HHMMSS.sql.gz | docker compose exec -T db sh -c 'mysql -u root -p"$MYSQL_ROOT_PASSWORD" irp_db'
```

### Rotacionar `SECRET_KEY`

1. Gerar nova chave (mesmo comando do passo 3)
2. Substituir em `.env`
3. `docker compose up -d web` (sessões dos usuários serão invalidadas — eles farão login de novo)

---

## 8. Diagnóstico de problemas

| Sintoma | Onde olhar |
|---|---|
| 502 Bad Gateway | `docker compose logs web` (gunicorn caiu?) |
| 504 Gateway Timeout | `GUNICORN_TIMEOUT` no `.env` (relatórios pesados?) |
| CSRF verification failed | `CSRF_TRUSTED_ORIGINS` no `.env` está com a URL HTTPS? |
| Login falha em loop | Cookie de sessão. Conferir `SESSION_COOKIE_SECURE` (precisa de HTTPS válido) |
| Erro de conexão MySQL | `docker compose logs db` (containers rodando? volume cheio?) |
| Estáticos quebrados | `docker compose exec web python manage.py collectstatic --noinput` |

---

## 9. Checklist final pré go-live

- [ ] `.env` preenchido com `SECRET_KEY`, `DEBUG=False`, `ALLOWED_HOSTS` e `CSRF_TRUSTED_ORIGINS`
- [ ] Certificados SSL válidos em `nginx/certs/`
- [ ] DNS apontando para o servidor
- [ ] Firewall liberando 80 e 443
- [ ] `bash deploy.sh` executado sem erros
- [ ] `https://dominio/healthz` retorna 200
- [ ] Login com superusuário funciona
- [ ] `docker compose ps` mostra todos os serviços `healthy`
- [ ] Backup automático rodando (`ls backups/` mostra arquivo recente após 24h)
- [ ] Cron de renovação SSL configurado
- [ ] Cron de sincronização de backup externo configurado (se aplicável)
- [ ] (Opcional) `SENTRY_DSN` configurado e testado

---

## 10. Notas de versão

### Dezembro/2026 — Identidade visual do CT, correções de segurança e Direção de Centro

**Tipo de atualização:** código + migrações + **comandos de correção de dados** (abaixo).
Não há variável nova no `.env`, e nada muda no `docker-compose.yml` nem nos
certificados (o `nginx.conf` ganhou dois cabeçalhos em `/healthz`).

**Procedimento:** o de *Atualizar o sistema* (seção 7), **com o backup do passo 1**,
e depois o passo extra abaixo.

**Passo extra: importar setores e servidores do inventário**

Há 6 migrações novas, aplicadas pelo entrypoint: `core.0031_perfil_trocar_senha`,
`core.0032_importacao_controle` (tipo de setor "Projeto ou unidade externa"),
`orcamento.0019_pdi_por_exercicio`, `orcamento.0020_pdi_vincula_existentes`
(as perspectivas de PDI já cadastradas passam a pertencer a um "PDI UFPB 2024–2028";
metas repetidas do mesmo indicador e ano são removidas),
`orcamento.0021_registro_preco_status` (status e motivo do SIPAC em cada item de licitação) e
`orcamento.0022_importacao_controle` (correspondências usadas na importação).

**Passo extra: importar a execução orçamentária desde 2021**

Faça depois de importar os setores (passo abaixo), pela tela: **Execução Orçamentária →
Despesas → Importar**, enviando a planilha de controle da execução como está. O sistema
mostra a conferência (totais por ano, erros, setores e situações) e só grava ao confirmar.
Tire um backup antes; se 2026 já tiver lançamentos no sistema, confira na tela o aviso
de despesas que existem no sistema e não aparecem na planilha.
Depois do deploy, copie a planilha "01 Inventário dos Espaços Físicos do CT.xlsx"
para o servidor (ex.: `/tmp/inventario.xlsx`) e rode, primeiro em simulação:

```bash
docker compose cp /tmp/inventario.xlsx web:/tmp/inventario.xlsx
docker compose exec web python manage.py importar_inventario /tmp/inventario.xlsx --simular
docker compose exec web python manage.py importar_inventario /tmp/inventario.xlsx
docker compose exec web rm /tmp/inventario.xlsx
```

Leva uns 5 minutos (cada senha inicial é criptografada). Cria uma conta por
servidor (menos aposentados e estagiários) com usuário = SIAPE e senha inicial
= SIAPE + primeiro nome, troca obrigatória no primeiro acesso; cada pessoa
responde pelo setor de localização; os responsáveis dos departamentos viram
Chefia Setorial. Contas existentes não têm senha nem perfil alterados. Pode ser
executado de novo sem duplicar contas.

**Passo extra: unificar a Direção de Centro**

O cadastro de setores pode ter duas "Direção de Centro" (códigos 11.01.17.01 e
11.01.17.07, uma delas com o tipo errado). O comando deixa só a 11.01.17.01,
move para ela usuários, subsetores, respostas, homologações, recursos e despesas
da outra e desativa a duplicada. Pode ser executado mais de uma vez sem efeito.

```bash
docker compose exec web python manage.py corrigir_direcao --simular   # só mostra
docker compose exec web python manage.py corrigir_direcao             # aplica
```

**O que muda para os usuários**

- Visual: todas as telas na identidade do CT (barra petróleo com a logo, menu
  lateral claro, fonte Source Sans 3). No celular o menu vira gaveta.
- **Segurança (prioritário):** quem gerencia usuários não pode mais definir
  senha de terceiros, atribuir o perfil Administrador, alterar o próprio perfil
  nem editar, desativar ou apagar contas de administrador e de superusuário.
  Contas desativadas não se reativam mais pelo link de recuperação de senha, e
  as senhas definidas por link seguem as regras do sistema (10 caracteres, não
  comum, não só números).
- Usuários que já enviaram respostas de IRP não podem ser apagados (só desativados).
- O Diretor de Centro passa a acessar a homologação; o Ordenador de Despesa
  passa a entrar no módulo de Execução Orçamentária.
- Planilhas exportadas (resultados e licitação): os totais de quantidade
  intencionada e homologada não saem mais multiplicados.
- Licitação: preço, situação e dados do pregão voltam a ser salvos em produção
  (antes davam erro 403 sem aviso) e a tela avisa se um salvamento falhar.
- Orçamento: valores negativos são recusados; é possível editar uma transferência
  maior que o saldo restante; um recurso com transferências não pode ser excluído.
- Setores: o filtro de tipos inclui Centro e Direção; a recusa de exclusão diz
  quais subsetores ou usuários impedem apagar.
- **Todos os servidores cadastrados:** entram com o SIAPE (e a senha inicial)
  e respondem pelo setor onde estão localizados. Departamentos e a Direção
  passam a poder responder IRP. Se alguém do setor já enviou, a tela de resposta
  avisa e mostra o que foi pedido.
- Login aceita o SIAPE e bloqueia por 15 minutos após 8 tentativas erradas.
- Homologação: só na fase de homologação; quantidade em branco aprova o
  intencionado (antes aprovava zero); quantidade negativa é recusada; abrir a
  tela de resposta sem enviar não conta como resposta; laboratórios sob o Centro,
  a Direção ou uma pós-graduação passam a ser homologados pela Direção.
- Licitação: grupos que rejeitaram a homologação não entram nas quantidades.
- Itens que já receberam intenções não podem ser apagados nem ter preço ou
  unidade alterados (podem ser desativados).
- Orçamento: cancelar transferência não deixa o destino negativo; editar
  despesa com vários itens salva todos; importações leem "50.000" como 50 mil,
  não duplicam na reimportação e avisam linhas repetidas; o painel público não
  quebra com endereço malformado e saldo = orçado − comprometido.
- Healthcheck do Docker passa a funcionar (script `healthcheck.py`; o nginx
  repassa Host e protocolo em `/healthz`). Foto de perfil é conferida pelo conteúdo.
- **Novo módulo de Gestão** (terceiro cartão no Menu de Módulos, em `/gestao/sistema/`):
  Visão geral (contas por situação e por perfil, pendências do cadastro),
  Usuários, Setores, Perfis (o que cada um faz e a matriz perfil × tipo de setor)
  e Senhas e acesso (reenviar ativação, enviar link de senha, reativar conta).
  Entram Administrador, Assessor, Diretor e Gestor Financeiro. O Assessor e o
  Diretor cuidam das contas do módulo IRP e dos setores; o Gestor Financeiro,
  só das contas financeiras. As telas antigas de usuários do Orçamento
  redirecionam para a Gestão.

- **Tela de login** em duas colunas: acesso à esquerda (petróleo) e os painéis
  públicos de IRP e de Execução Orçamentária à direita, com números atualizados a
  cada 5 minutos; não rola no computador. Ícone da aba com a marca do CT em todas
  as páginas.
- **Página inicial:** depois do login todos vão para o Menu de Módulos (`/modulos/`);
  a casinha do menu lateral leva até ele. O início do IRP mudou de `/` para `/irp/`.
- **Visão geral** no início do IRP (o que espera o usuário: responder, homologar,
  liberar; fases das IRPs) e da Execução Orçamentária (orçado, comprometido, saldo,
  execução por setor, saldos negativos, despesas por situação).
- **PDI no módulo de Gestão** (Gestão › PDI), um PDI por vigência: cada exercício
  (ano fiscal) tem um único PDI, com perspectivas, objetivos, indicadores e meta de
  cada ano. Os PDIs oficiais 2019–2023 e 2024–2028 da UFPB podem ser cadastrados com
  um clique a partir dos documentos publicados (botão "Cadastrar este PDI"); também
  há importação e exportação por planilha e cópia da estrutura de um PDI para outro.
  No formulário de despesa, os vínculos usam o PDI do ano fiscal da despesa. O menu
  PDI saiu do módulo de Execução Orçamentária (`/orcamento/pdi/` redireciona).
- **PDI em planilha:** o botão "Exportar planilha", na página de cada PDI, baixa os
  itens cadastrados no mesmo formato aceito pela importação.
- **Telas padronizadas:** todas com o mesmo cabeçalho (título igual ao nome no menu,
  uma frase de explicação e botões à direita), as cores do CT e os mesmos cartões de
  número. No menu do Orçamento, "Executar Recurso" passou a se chamar "Despesas". O
  endereço `/gestao/` leva à Visão geral do IRP. No celular, as tabelas largas rolam
  para o lado e os formulários empilham as colunas.
- **Filtros recolhíveis** nas listas e nos dois Painéis de Controle: aparecem recolhidos
  na primeira visita, com uma etiqueta para cada filtro ativo (o × tira só aquele) e
  "Limpar filtros". Cada página lembra se o painel ficou aberto.
- **Desempenho:** as páginas que consultavam o banco linha por linha foram reescritas
  (painel e listas de IRPs, homologações, licitação, recursos, transferências, despesas).
  Despesas, transferências, recursos e registros de preço mostram 100 linhas por página;
  filtros e ordenação continuam valendo ao trocar de página, menos nos registros de
  preço, em que clicar no título da coluna ordena só a página aberta. Sem migração nova.

**Passo extra: cadastrar os PDIs oficiais**

Depois do deploy, entre em Gestão › PDI e clique em "Cadastrar este PDI" no
2024–2028 e no 2019–2023. Se a migração já criou um "PDI UFPB 2024–2028" com o
cadastro antigo, o botão do 2024–2028 não aparece: abra esse PDI e use a importação
por planilha, ou apague-o (se não houver despesas vinculadas) e cadastre o oficial.

**Configuração:** `DEBUG` passa a ser **desligado** quando a variável não existe.
O `.env` de produção já traz `DEBUG=False`, então nada muda no servidor; em
desenvolvimento o `iniciar.bat` liga o modo de depuração.

### Setembro/2026 — Melhorias na resposta de IRPs e correções de segurança

**Tipo de atualização:** código + **1 migração de banco** (`core.0030`), aplicada
automaticamente pelo entrypoint. Não há variável nova no `.env`, nem mudança no
`docker-compose.yml`, no `nginx.conf` ou nos certificados.

**Procedimento:** o de *Atualizar o sistema* (seção 7), **com o backup do passo 1**.

**O que muda para os usuários**

- **Segurança (prioritário):** a tela "Meu Perfil" permitia que qualquer usuário
  logado alterasse o próprio perfil de acesso (inclusive para Administrador) com
  uma requisição manipulada. Corrigido.
- Tela de resposta da IRP: exibe o setor do respondente; indica itens incompletos
  (verde = quantidade e justificativa; laranja = falta um dos dois); o servidor
  passa a exigir justificativa para itens com quantidade; mostra se o item é de
  **consumo** ou **permanente**, com totais separados.
- Gestão de itens: ação "Definir Rubrica" em lote (funciona também com a IRP em andamento).
- Gestão de usuários: um servidor pode ser vinculado a **mais de um setor**
  (ex.: dois laboratórios) e responde a IRP separadamente por cada um.
- Correção: o cadastro de usuários com perfil Diretor de Centro, Gestor
  Financeiro ou Ordenador de Despesa voltou a funcionar.
- Arquivos estáticos (CSS) passam a ser referenciados com hash de versão, então
  o navegador dos usuários carrega o CSS novo logo após o deploy, apesar do cache de 30 dias do nginx.

**Migração `core.0030_perfil_setores_adicionais_resposta_por_setor`**

- Cria a tabela `core_perfilusuario_setores_adicionais` (vazia).
- Troca a restrição de unicidade de `core_resposta` de `(irp, usuario)` para
  `(irp, usuario, setor)`. Os dados existentes já atendem à nova regra; nenhum
  registro é alterado ou apagado.
- Execução esperada: poucos segundos.

**Conferência após o deploy**

1. `docker compose ps` → `web` com status `healthy`.
2. `docker compose logs web --tail 100` → contém `Applying core.0030_perfil_setores_adicionais_resposta_por_setor... OK`.
3. `curl -I https://<domínio>/healthz` → `HTTP/2 200`.
4. No navegador: login funciona, a lista de IRPs abre e a página tem o estilo normal
   (se aparecer sem formatação, rodar `docker compose exec web python manage.py collectstatic --noinput`).

**Retorno à versão anterior (somente se necessário)**

Como a migração altera o banco, o retorno é feito restaurando o backup do passo 1:

```bash
git checkout e0a654b            # versão anterior a esta atualização
docker compose build --no-cache web
docker compose stop web
# A tabela criada pela migração não existe no backup: removê-la antes de restaurar,
# senão uma futura reaplicação da migração falha com "table already exists"
docker compose exec -T db sh -c 'mysql -u root -p"$MYSQL_ROOT_PASSWORD" irp_db -e "DROP TABLE IF EXISTS core_perfilusuario_setores_adicionais;"'
gunzip < backups/pre-atualizacao_AAAAMMDD_HHMMSS.sql.gz | docker compose exec -T db sh -c 'mysql -u root -p"$MYSQL_ROOT_PASSWORD" irp_db'
docker compose up -d web
```

Respostas registradas entre a atualização e o retorno serão perdidas. Para
voltar depois à versão atual: `git checkout main && git pull` e repetir o procedimento de atualização.
