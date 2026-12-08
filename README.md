# Gateway do WhatsApp

[![testes](https://github.com/llousss/gateway-whatsapp/actions/workflows/testes.yml/badge.svg)](https://github.com/llousss/gateway-whatsapp/actions/workflows/testes.yml)

Porta única de entrada do WhatsApp oficial (Cloud API da Meta): recebe o webhook, registra, deduplica e entrega cada
mensagem ao tratador certo; a resposta do motorista vai a uma procedure do ERP, que decide o efeito.

> Cópia anonimizada de um sistema em produção numa transportadora: nomes, dados e endereços foram trocados; a lógica
> é a original.

## O problema

A plataforma oficial do WhatsApp entrega as mensagens de um aplicativo em um único endereço de webhook, mas vários
robôs da empresa falam pelo mesmo número. Sem um ponto central, a resposta de um motorista chegava onde ninguém
escutava. Faltavam também um registro de tudo o que entra e sai, um jeito de transformar a resposta do motorista em
dado no ERP e uma tela para a equipe acompanhar as conversas.

## Como funciona

```mermaid
flowchart LR
    ERP[(ERP<br/>procedures)] -->|pergunta pendente| ENV[Laço de envio]
    ENV -->|template com botões| META[WhatsApp Cloud API]
    META -->|webhook assinado,<br/>via túnel| WH[POST /webhook]
    WH --> REG[(Registro SQLite<br/>deduplicação)]
    REG --> ROT[Roteador de tratadores]
    ROT -->|PERG:id:SIM/NAO| ERP
```

- O uso atual é uma **pergunta ao motorista com prazo**: quando o veículo completa 1, 2 e 3 horas parado no cliente,
  uma rotina do ERP grava uma pergunta ("você já foi chamado para a descarga/coleta?"). A cada `INTERVALO_ENVIO`
  segundos o serviço lê as pendentes (`sp_perguntas_pendentes`), manda um template com dois botões e grava o
  resultado do envio (`sp_pergunta_enviada`).
- Cada chamada do webhook tem a assinatura HMAC-SHA256 (`X-Hub-Signature-256`) conferida antes de qualquer coisa.
- A mensagem é reservada no registro local pela chave `m:<wamid>`; repetida, é ignorada. Se a gravação falhar, o
  webhook responde 500 e a Meta entrega de novo.
- O roteador escolhe o tratador pelo prefixo do payload do botão; texto livre ("já fui chamado", "ainda não") é
  oferecido, em ordem, aos tratadores que aceitam texto. O que ninguém assume fica como `CAIXA_ENTRADA`.
- O tratador da pergunta chama `sp_pergunta_resposta`, que confere prazo e duplicidade e devolve `REGISTRADA`,
  `JA_RESPONDIDA`, `EXPIRADA`, `PRAZO_ENCERRADO`, `NAO_ENCONTRADA` ou `INVALIDA`; o gateway só responde ao motorista
  conforme esse resultado.
- Uma API interna (`/interno/*`, só da própria máquina e com token) alimenta as telas de conversa dos painéis: eventos,
  conversas com texto, áudio, foto e vídeo, resposta manual à pergunta e texto livre dentro da janela de 24 h.

## Mapa da arquitetura

Mapa interativo com as camadas, os fluxos passo a passo e os gargalos, cada um apontando a linha do código: [abrir o mapa](https://matheusggl.pages.dev/arquitetura/gateway-whatsapp). A fonte está em [`docs/arquitetura/`](docs/arquitetura/) (`arquitetura.json` e `metricas.json` geram o `painel.html`).

## Decisões técnicas

- **Deduplicação no registro em disco, não em memória** — a Meta às vezes entrega a mesma mensagem duas vezes; com a
  chave única no SQLite, uma resposta repetida nunca vira duas decisões, mesmo que o serviço reinicie no meio.
- **Responder 500 de propósito quando a gravação falha** — a Meta reenvia mais tarde; receber duas vezes é resolvido
  pela deduplicação, perder uma resposta não teria conserto.
- **Telefone identificado por DDD + 8 últimos dígitos** — o mesmo celular aparece com e sem o nono dígito; a chave
  curta evita que a resposta se perca por um cadastro antigo.
- **Acesso mínimo ao ERP** — o serviço só executa 4 procedures, sempre com parâmetros (`?`); não faz SELECT nem UPDATE
  em tabela. A regra de negócio fica no banco, num lugar só, e vale igual venha a resposta pelo WhatsApp ou pelo painel.
- **Superfície pequena** — o serviço escuta em `127.0.0.1`; o túnel reverso expõe só o caminho `/webhook`. A API
  interna recusa pedidos que passaram por proxy e usa um token por cliente (painel, operacional, bots), revogáveis em
  separado. Assinatura inválida é só contada por minuto, para um ataque não encher o disco.
- **Modo validação por padrão** — sem `MODO_VALIDACAO=0`, toda pergunta vai para um número interno, nunca para o
  motorista.

## Stack

Python 3.13, Flask, Waitress, requests, SQLite (WAL), pyodbc + SQL Server (ERP, só procedures), python-dotenv,
WhatsApp Cloud API, Cloudflare Tunnel, pytest e GitHub Actions.

## Como rodar

O fluxo completo depende da conta do WhatsApp Business (token, app secret, templates aprovados), do túnel e das
procedures no banco do ERP, que não fazem parte deste repositório. Sem isso dá para rodar os testes (nada neles fala
com a Meta ou com o banco) e subir o serviço com valores fictícios para ver `/saude` e a API interna de eventos e
conversas; o envio de perguntas e a gravação de respostas falham sem o banco.

```bash
python -m venv .venv
.venv/Scripts/activate          # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # preencher os valores
python app.py                   # sobe em http://127.0.0.1:PORT (padrão 8000)
python app.py enviar-teste 3    # manda a pergunta de exemplo para WA_TELEFONE_VALIDACAO e sai
```

Com `DRY_RUN=1` o serviço não manda pergunta nem mensagem do chat. O acesso de fora é por um túnel reverso apontado
para `http://localhost:PORT`, liberando só o caminho `/webhook`; a URL pública é cadastrada como callback do webhook no
app da Meta, com o mesmo `WHATSAPP_VERIFY_TOKEN`.

## Testes

```bash
pip install pytest
python -m pytest -q
```

Os testes usam clientes falsos da Meta e do banco e cobrem: assinatura do webhook, leitura de todos os tipos de
mensagem e status, deduplicação (também entre reinícios e com falha de gravação), roteamento por prefixo e texto
livre, interpretação de sim/não escrito, normalização de telefone, montagem dos templates por hora, lembretes,
download de mídia (só de hosts da Meta, tamanho e sha256), conversas e janela de 24 h, permissões de cada token da
API interna, aviso de envio dos bots e a garantia de que o banco só é acessado pelas procedures, com parâmetros.

## Estrutura

```
app.py           webhook, laços de envio e de mídia, tratador da pergunta, API interna
banco.py         único acesso ao ERP: as 4 procedures
eventos.py       registro local (SQLite): eventos, deduplicação, conversas, lembretes
roteador.py      registro de tratadores por prefixo de payload e texto livre
whatsapp.py      cliente da Cloud API, leitura do webhook, templates, telefone
configuracao.py  carga do .env e do arquivo de configuração comum
tests/           pytest
```

---

Código publicado para avaliação técnica. Sem licença de uso. Portfólio: https://matheusggl.pages.dev
