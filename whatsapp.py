"""WhatsApp Cloud API (Meta): envio da pergunta, confirmação e leitura do webhook. Não toca no banco.

Mesma API e mesmas chaves (WHATSAPP_TOKEN / WHATSAPP_PHONE_ID) dos bots BOT_PROGRAMACAO e BOT_DESLOCAMENTO.
A pergunta sai a cada hora contada no cliente (HORA 1, 2 e 3, cada uma com ID próprio). Templates: categoria
Utilidade, pt_BR, botões de resposta rápida 0 = "Sim, já fui chamado", 1 = "Não, ainda aguardando".

Formato curto (nome, operação e cliente; sem placa nem horas), o preferido quando a chave está no .env:
  WHATSAPP_TEMPLATE_PERGUNTA (HORA 1 e 2), ex. pergunta_curta:
    "Olá, {{1}}! Você já foi chamado para a {{2}} no cliente {{3}}? Responda pelos botões abaixo."
  WHATSAPP_TEMPLATE_PERGUNTA_3H (HORA 3), na Meta pergunta_curta_3h:
    "Olá, {{1}}! Você já foi chamado para a {{2}} no cliente {{3}}? O prazo para responder é de {{4}} minutos."
  {{1}} = nome, {{2}} = descarga/coleta, {{3}} = cliente, {{4}} = MINUTOS_PRAZO da pergunta.
Lembrete para quem não respondeu (só sai com a chave da hora; HORA 1 nunca tem):
  WHATSAPP_TEMPLATE_LEMBRETE (HORA 2), ex. lembrete_pergunta:
    "Olá, {{1}}! Ainda estou aguardando a sua resposta: você já foi chamado para a {{2}} no cliente {{3}}? Responda
     pelos botões abaixo."
  WHATSAPP_TEMPLATE_LEMBRETE_3H (HORA 3), na Meta lembrete_pergunta_3h (3 parâmetros, sem os minutos):
    "Olá, {{1}}! Ainda estou aguardando a sua resposta: você já foi chamado para a {{2}} no cliente {{3}}?"
     (rodapé "Responda pelos botões abaixo.")

Formato anterior (com placa e horas), usado quando a chave do formato curto daquela hora não está no .env:
  WHATSAPP_TEMPLATE_HORA (HORA 1 e 2), ex. alerta_tempo_cliente_hora:
    "Olá, {{1}}! O veículo {{2}} está há {{3}} no cliente {{4}}. Você já foi chamado para a {{5}}? Responda pelos botões abaixo."
  WHATSAPP_TEMPLATE_3H (HORA 3), ex. alerta_tempo_cliente_3h:
    "Olá, {{1}}! O veículo {{2}} está há {{3}} no cliente {{4}}. Você já foi chamado para a {{5}}? Responda em até
     {{6}} minutos: depois disso a resposta não será mais aceita."
  {{3}} = "1 hora" / "2 horas" / "3 horas"; {{5}} = descarga/coleta; {{6}} = MINUTOS_PRAZO da pergunta.
Sem nenhum deles vale o template antigo (WHATSAPP_TEMPLATE, padrão alerta_tempo_cliente), só para a HORA 3:
  "Olá, {{1}}! O veículo {{2}} está há 3 horas no cliente {{3}}. A {{4}} já foi realizada?"
Pergunta de 1 h/2 h sem WHATSAPP_TEMPLATE_PERGUNTA nem WHATSAPP_TEMPLATE_HORA não sai (o template antigo diz
"3 horas"): TemplateNaoConfigurado.
O payload de cada botão é definido no envio ("PERG:<id>:SIM" / "PERG:<id>:NAO"), então a resposta volta com o ID
da pergunta, sem depender do texto do botão. O lembrete leva os mesmos payloads da pergunta que lembra.
"""
import hashlib
import hmac
import re
import unicodedata
from datetime import datetime
from urllib.parse import urlparse

import requests

GRAPH = 'https://graph.facebook.com/v22.0'
TIMEOUT = 15
TIMEOUT_MIDIA = 60
_PAYLOAD = re.compile(r'^PERG:(\d{1,10}):(SIM|NAO)$')
TIPOS_MIDIA = ('audio', 'image', 'video', 'document', 'sticker')
# o endereço do arquivo vem na resposta da Meta e o download leva o token: só para servidores da própria Meta
_HOSTS_MIDIA = ('.fbsbx.com', '.facebook.com', '.fbcdn.net', '.whatsapp.net')

# texto livre: "não" vence "sim" ("ainda não fui chamado", "sim, mas não terminei", "ninguém chamou" → NAO).
# A pergunta é "já foi chamado para a descarga/coleta?"; quem já terminou também já foi chamado (SIM).
_PALAVRAS_NAO = {'nao', 'n', 'ainda', 'aguardando', 'aguardo', 'esperando', 'no', 'ninguem', 'nada'}
_PALAVRAS_SIM = {'sim', 's', 'ja', 'yes', 'feito', 'feita', 'pronto', 'pronta', 'carreguei', 'descarreguei',
                 'carregado', 'descarregado', 'carregada', 'descarregada', 'finalizado', 'finalizada', 'finalizei',
                 'terminei', 'terminado', 'terminada', 'concluido', 'concluida',
                 'chamado', 'chamada', 'chamados', 'chamadas', 'chamaram', 'chamou', 'liberado', 'liberada',
                 'liberados', 'liberadas', 'liberaram', 'liberou'}
HORAS = (1, 2, 3)
MINUTOS_PRAZO_PADRAO = 30  # banco antigo (sem a coluna MINUTOS_PRAZO) ou valor estranho


class ErroEnvio(Exception):
    pass


class TemplateNaoConfigurado(ErroEnvio):
    """Pergunta de 1 h/2 h sem WHATSAPP_TEMPLATE_PERGUNTA nem WHATSAPP_TEMPLATE_HORA (não sai com o template antigo,
    que diz "3 horas"), ou lembrete sem o template da hora."""


def hora_da_pergunta(valor):
    """HORA da pergunta (1, 2 ou 3). Banco antigo (sem a coluna), NULL ou valor estranho = 3 (a pergunta de sempre)."""
    try:
        hora = int(valor)
    except (TypeError, ValueError):
        return 3
    return hora if hora in HORAS else 3


def minutos_prazo(valor):
    """MINUTOS_PRAZO da pergunta; banco antigo (sem a coluna), NULL ou fora de 1..600 = 30."""
    try:
        minutos = int(valor)
    except (TypeError, ValueError):
        return MINUTOS_PRAZO_PADRAO
    return minutos if 1 <= minutos <= 600 else MINUTOS_PRAZO_PADRAO


def texto_horas(hora):
    return '1 hora' if hora == 1 else f'{hora} horas'


def montar_pergunta(hora, prazo, nome, placa, cliente, operacao, template, template_hora=None, template_3h=None,
                    template_pergunta=None, template_pergunta_3h=None):
    """Template e parâmetros do corpo da pergunta de uma HORA: (nome do template, [textos]).
    Precedência por hora: formato curto (template_pergunta / template_pergunta_3h: 3 e 4 parâmetros) > formato com
    placa e horas (template_hora / template_3h: 5 e 6 parâmetros) > o antigo (4 parâmetros), que só serve para a
    HORA 3. HORA 1/2 sem nenhum dos dois → TemplateNaoConfigurado (nada vai para a Meta)."""
    hora, prazo = hora_da_pergunta(hora), minutos_prazo(prazo)
    nome, placa, cliente = nome or 'motorista', placa or '-', cliente or '-'
    if hora == 3:
        if template_pergunta_3h:
            return template_pergunta_3h, [nome, operacao, cliente, str(prazo)]
        if template_3h:
            return template_3h, [nome, placa, texto_horas(hora), cliente, operacao, str(prazo)]
        return template, [nome, placa, cliente, operacao]
    if template_pergunta:
        return template_pergunta, [nome, operacao, cliente]
    if not template_hora:
        raise TemplateNaoConfigurado('template de 1h/2h não configurado')
    return template_hora, [nome, placa, texto_horas(hora), cliente, operacao]


def montar_lembrete(hora, minutos_restantes, nome, cliente, operacao, template_lembrete=None,
                    template_lembrete_3h=None):
    """Template e parâmetros do lembrete ("ainda estou aguardando a sua resposta") de uma pergunta: HORA 2 =
    template_lembrete, HORA 3 = template_lembrete_3h, os dois com 3 parâmetros (nome, operação, cliente; o modelo
    aprovado do lembrete das 3 h não tem os minutos que faltam — minutos_restantes só vai para o log).
    HORA 1, ou hora sem o template configurado → TemplateNaoConfigurado (nada vai para a Meta)."""
    hora = hora_da_pergunta(hora)
    nome, cliente = nome or 'motorista', cliente or '-'
    if hora == 2 and template_lembrete:
        return template_lembrete, [nome, operacao, cliente]
    if hora == 3 and template_lembrete_3h:
        return template_lembrete_3h, [nome, operacao, cliente]
    raise TemplateNaoConfigurado(f'template do lembrete de {hora}h não configurado')


def normalizar_telefone(tel):
    """Número no formato da Meta (55 + DDD + número, só dígitos). '011987654321' → '5511987654321'.
    Devolve '' se não parecer um celular/telefone brasileiro."""
    num = re.sub(r'\D', '', str(tel or '')).lstrip('0')
    if not num.startswith('55') or len(num) < 12:
        num = '55' + num
    return num if 12 <= len(num) <= 13 else ''


def chave_telefone(tel):
    """DDD + 8 últimos dígitos: o WhatsApp às vezes manda o número sem o 9 (5511987654321 x 551187654321)."""
    num = normalizar_telefone(tel)
    return num[2:4] + num[-8:] if num else ''


def montar_template(cabecalho, corpo, params_cabecalho=(), params_corpo=()):
    """Texto de um template como chegou ao contato: {{n}} trocado pelo n-ésimo parâmetro (sem parâmetro, fica
    {{n}}). Cabeçalho na primeira linha. None se não há corpo."""
    if not corpo:
        return None

    def trocar(texto, params):
        return re.sub(r'\{\{(\d+)\}\}', lambda m: str(params[int(m.group(1)) - 1])
                      if 0 < int(m.group(1)) <= len(params) else m.group(0), texto)
    corpo = trocar(corpo, list(params_corpo or ()))
    return trocar(cabecalho, list(params_cabecalho or ())) + '\n' + corpo if cabecalho else corpo


def mascarar(tel):
    num = re.sub(r'\D', '', str(tel or ''))
    return ('*' * max(len(num) - 4, 0)) + num[-4:]


def payload_botao(id_pergunta, resposta):
    return f'PERG:{int(id_pergunta)}:{resposta}'


def ler_payload(payload):
    """'PERG:12:SIM' → (12, 'SIM'); qualquer outra coisa → None."""
    m = _PAYLOAD.match(str(payload or '').strip())
    return (int(m.group(1)), m.group(2)) if m else None


def interpretar_texto(texto):
    """Resposta escrita pelo motorista → 'SIM', 'NAO' ou None (não deu para entender)."""
    sem_acento = unicodedata.normalize('NFKD', str(texto or '')).encode('ascii', 'ignore').decode().lower()
    palavras = re.findall(r'[a-z]+', sem_acento)
    if not palavras or len(palavras) > 12:  # mensagem longa não é resposta à pergunta
        return None
    if any(p in _PALAVRAS_NAO for p in palavras):
        return 'NAO'
    if any(p in _PALAVRAS_SIM for p in palavras):
        return 'SIM'
    return None


def assinatura_valida(corpo, cabecalho, app_secret):
    """X-Hub-Signature-256 = 'sha256=' + HMAC-SHA256(corpo bruto, app secret)."""
    if not app_secret or not cabecalho or not cabecalho.startswith('sha256='):
        return False
    esperado = hmac.new(app_secret.encode(), corpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado, cabecalho[len('sha256='):].strip())


def eventos_do_webhook(dados, phone_id):
    """Respostas do motorista (botão ou texto) para este número: lista de dicts com wamid, telefone, contexto, tipo
    ('BOTAO'/'TEXTO'), payload e texto (até 200 caracteres). Derivado de itens_do_webhook."""
    return [{**m, 'texto': (m['texto'] or '')[:200] if m['tipo'] == 'TEXTO' else m['texto']}
            for m in itens_do_webhook(dados, phone_id)['mensagens'] if m['nosso_numero'] and m['tipo'] in ('BOTAO', 'TEXTO')]


def _quando_meta(ts):
    """Timestamp da Meta (segundos, em texto) → ISO local; None se não vier."""
    try:
        return datetime.fromtimestamp(int(ts)).isoformat(timespec='seconds')
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _mensagem(msg):
    """Uma mensagem recebida, qualquer tipo. tipo: 'BOTAO', 'LISTA', 'TEXTO' ou o tipo da Meta (image, audio...).
    Áudio, foto, vídeo, documento e figurinha trazem também midia_id, midia_mime e midia_nome (nome do documento)."""
    tipo, payload, texto = (msg.get('type') or '?'), None, None
    midia = {'midia_id': None, 'midia_mime': None, 'midia_nome': None}
    if tipo == 'button':
        botao = msg.get('button') or {}
        tipo, payload, texto = 'BOTAO', botao.get('payload'), botao.get('text')
    elif tipo == 'interactive':
        inter = msg.get('interactive') or {}
        resposta = inter.get('button_reply') or inter.get('list_reply') or {}
        tipo = {'button_reply': 'BOTAO', 'list_reply': 'LISTA'}.get(inter.get('type'), 'interactive')
        payload, texto = resposta.get('id'), resposta.get('title')
    elif tipo == 'text':
        tipo, texto = 'TEXTO', (msg.get('text') or {}).get('body') or ''
    else:  # mídia, localização, reação...: a legenda e, se for arquivo, o id da mídia na Meta (baixado depois)
        corpo = msg.get(tipo) if isinstance(msg.get(tipo), dict) else {}
        texto = corpo.get('caption')
        if tipo in TIPOS_MIDIA and re.fullmatch(r'\d{5,30}', str(corpo.get('id') or '')):
            midia = {'midia_id': str(corpo['id']), 'midia_mime': str(corpo.get('mime_type') or '')[:100] or None,
                     'midia_nome': str(corpo.get('filename') or '')[:200] or None}
    return {'wamid': msg.get('id'), 'telefone': str(msg.get('from') or ''), 'contexto': (msg.get('context') or {}).get('id'),
            'tipo': str(tipo)[:30], 'payload': payload, 'texto': (str(texto)[:1000] if texto is not None else None),
            'quando_meta': _quando_meta(msg.get('timestamp')), **midia}


def itens_do_webhook(dados, phone_id):
    """Tudo o que veio num POST do webhook, para o registro e o roteamento:
    {'mensagens': [...], 'status': [...], 'outros': [...]}.
    Mensagem: wamid, telefone, contexto, tipo, payload, texto, quando_meta, nosso_numero (phone_number_id confere) e
    nome_perfil (o nome que a pessoa pôs no perfil do WhatsApp, vem em value.contacts; não é o nome do cadastro).
    Status (das mensagens que o número enviou, deste serviço ou dos bots): wamid, status, telefone, erro, quando_meta.
    Outros: mudanças de outro campo (field) que a Meta mandar, só com o nome do campo."""
    itens = {'mensagens': [], 'status': [], 'outros': []}
    if not isinstance(dados, dict) or dados.get('object') != 'whatsapp_business_account':
        return itens
    for entrada in dados.get('entry') or []:
        for mudanca in (entrada or {}).get('changes') or []:
            if not isinstance(mudanca, dict):
                continue
            if mudanca.get('field') != 'messages':
                itens['outros'].append({'campo': str(mudanca.get('field') or '?')[:50]})
                continue
            valor = mudanca.get('value') or {}
            nosso = str((valor.get('metadata') or {}).get('phone_number_id', '')) == str(phone_id)
            nomes = {}
            contatos = [c for c in valor.get('contacts') or [] if isinstance(c, dict)]
            for c in contatos:
                nome = ' '.join(str((c.get('profile') or {}).get('name') or '').split())[:100]
                if nome:
                    nomes[str(c.get('wa_id') or '')] = nome
            for msg in valor.get('messages') or []:
                if isinstance(msg, dict):
                    m = _mensagem(msg)
                    # o wa_id do contato é o "from" da mensagem; com um contato só, vale para todas
                    m['nome_perfil'] = nomes.get(m['telefone']) or (next(iter(nomes.values()), None) if len(contatos) == 1 else None)
                    itens['mensagens'].append({**m, 'nosso_numero': nosso})
            for st in valor.get('statuses') or []:
                if not isinstance(st, dict):
                    continue
                erros = st.get('errors') or []
                erro = f"{erros[0].get('code')} {erros[0].get('title')}" if erros and isinstance(erros[0], dict) else None
                itens['status'].append({'wamid': st.get('id'), 'status': str(st.get('status') or '?')[:20],
                                        'telefone': str(st.get('recipient_id') or ''), 'erro': erro,
                                        'quando_meta': _quando_meta(st.get('timestamp')), 'nosso_numero': nosso})
    return itens


def _host_da_meta(url):
    partes = urlparse(str(url or ''))
    host = (partes.hostname or '').lower()
    return partes.scheme == 'https' and any(host.endswith(h) for h in _HOSTS_MIDIA)


def falhas_de_entrega(dados, phone_id=None):
    """Status 'failed' que a Meta devolve no webhook (ex.: número sem WhatsApp): [(wamid, motivo)]."""
    return [(st['wamid'], st['erro']) for st in itens_do_webhook(dados, phone_id)['status'] if st['status'] == 'failed']


class Cliente:
    def __init__(self, token, phone_id, template, idioma='pt_BR', sessao=None, template_hora=None, template_3h=None,
                 template_pergunta=None, template_pergunta_3h=None, template_lembrete=None,
                 template_lembrete_3h=None):
        self.token, self.phone_id, self.template, self.idioma = token, phone_id, template, idioma
        self.template_hora, self.template_3h = template_hora or None, template_3h or None
        self.template_pergunta, self.template_pergunta_3h = template_pergunta or None, template_pergunta_3h or None
        self.template_lembrete, self.template_lembrete_3h = template_lembrete or None, template_lembrete_3h or None
        self.sessao = sessao or requests.Session()

    def _post(self, corpo):
        try:
            res = self.sessao.post(f'{GRAPH}/{self.phone_id}/messages', json=corpo, timeout=TIMEOUT,
                                   headers={'Authorization': f'Bearer {self.token}'})
        except requests.RequestException as erro:
            raise ErroEnvio(f'falha de rede: {type(erro).__name__}') from None
        try:
            dados = res.json()
        except ValueError:
            dados = {}
        if res.status_code != 200:
            erro = (dados.get('error') or {}) if isinstance(dados, dict) else {}
            raise ErroEnvio(f"HTTP {res.status_code} {erro.get('code', '')} {erro.get('message', '')}".strip()[:400])
        try:
            return dados['messages'][0]['id']
        except (KeyError, IndexError, TypeError):
            raise ErroEnvio('resposta da Meta sem id da mensagem') from None

    def enviar_pergunta(self, telefone, id_pergunta, nome, placa, cliente, operacao, hora=3, prazo=None):
        """Template da HORA (montar_pergunta) com os payloads dos dois botões. Devolve o WAMID.
        HORA 1/2 sem WHATSAPP_TEMPLATE_PERGUNTA nem WHATSAPP_TEMPLATE_HORA: TemplateNaoConfigurado (um ErroEnvio),
        sem chamar a Meta."""
        nome_template, textos = montar_pergunta(hora, prazo, nome, placa, cliente, operacao, self.template,
                                                self.template_hora, self.template_3h, self.template_pergunta,
                                                self.template_pergunta_3h)
        return self._enviar_com_botoes(telefone, id_pergunta, nome_template, textos)

    def enviar_lembrete(self, telefone, id_pergunta, nome, cliente, operacao, hora, minutos_restantes=None):
        """Lembrete da pergunta (montar_lembrete), com os MESMOS payloads dos botões da pergunta: tocar no botão do
        lembrete responde a própria pergunta. Devolve o WAMID. Sem o template da hora: TemplateNaoConfigurado."""
        nome_template, textos = montar_lembrete(hora, minutos_restantes, nome, cliente, operacao,
                                                self.template_lembrete, self.template_lembrete_3h)
        return self._enviar_com_botoes(telefone, id_pergunta, nome_template, textos)

    def _enviar_com_botoes(self, telefone, id_pergunta, nome_template, textos):
        corpo = {
            'messaging_product': 'whatsapp', 'to': telefone, 'type': 'template',
            'template': {
                'name': nome_template, 'language': {'code': self.idioma},
                'components': [
                    {'type': 'body', 'parameters': [{'type': 'text', 'text': str(t)[:200]} for t in textos]},
                    {'type': 'button', 'sub_type': 'quick_reply', 'index': '0',
                     'parameters': [{'type': 'payload', 'payload': payload_botao(id_pergunta, 'SIM')}]},
                    {'type': 'button', 'sub_type': 'quick_reply', 'index': '1',
                     'parameters': [{'type': 'payload', 'payload': payload_botao(id_pergunta, 'NAO')}]},
                ],
            },
        }
        return self._post(corpo)

    def listar_templates(self, waba_id, max_paginas=5):
        """Templates da conta (WABA) na Meta: [{'nome', 'categoria', 'status', 'idioma', 'cabecalho', 'corpo'}]
        (cabeçalho e corpo = texto com {{1}}, {{2}}...; None se não tem). Só leitura."""
        if not re.fullmatch(r'\d{5,30}', str(waba_id or '')):
            raise ErroEnvio('WHATSAPP_WABA_ID não definido ou inválido no .env do serviço')
        url = f'{GRAPH}/{waba_id}/message_templates'
        params = {'fields': 'name,category,status,language,components', 'limit': 100}
        lista = []
        for _ in range(max_paginas):
            try:
                res = self.sessao.get(url, params=params, timeout=TIMEOUT,
                                      headers={'Authorization': f'Bearer {self.token}'})
            except requests.RequestException as erro:
                raise ErroEnvio(f'falha de rede: {type(erro).__name__}') from None
            try:
                dados = res.json()
            except ValueError:
                dados = {}
            if res.status_code != 200 or not isinstance(dados, dict):
                erro = (dados.get('error') or {}) if isinstance(dados, dict) else {}
                raise ErroEnvio(f"HTTP {res.status_code} {erro.get('code', '')} {erro.get('message', '')}".strip()[:400])
            for t in dados.get('data') or []:
                if isinstance(t, dict):
                    textos = {str(c.get('type') or '').upper(): c.get('text') for c in t.get('components') or []
                              if isinstance(c, dict) and c.get('type') and isinstance(c.get('text'), str)}
                    lista.append({'nome': str(t.get('name') or ''), 'categoria': str(t.get('category') or ''),
                                  'status': str(t.get('status') or ''), 'idioma': str(t.get('language') or ''),
                                  'cabecalho': textos.get('HEADER'), 'corpo': textos.get('BODY')})
            # próxima página: só se for a própria Graph API (o link vem na resposta)
            proxima = ((dados.get('paging') or {}).get('next') or '')
            if not proxima.startswith(GRAPH + '/'):
                break
            url, params = proxima, None
        return lista

    def enviar_texto(self, telefone, texto):
        """Texto livre: só vale dentro das 24 h depois de o motorista escrever (a confirmação da resposta, o chat)."""
        return self._post({'messaging_product': 'whatsapp', 'to': telefone, 'type': 'text',
                           'text': {'body': texto[:1000], 'preview_url': False}})

    def baixar_midia(self, midia_id, max_bytes):
        """Arquivo recebido (áudio, foto...): pede o endereço à Graph API e baixa com o token. Devolve os bytes.
        O endereço vale 5 min; o id, enquanto a Meta guardar o arquivo. Confere tamanho e sha256 quando vierem."""
        if not re.fullmatch(r'\d{5,30}', str(midia_id or '')):
            raise ErroEnvio('id de mídia inválido')
        auth = {'Authorization': f'Bearer {self.token}'}
        try:
            res = self.sessao.get(f'{GRAPH}/{midia_id}', timeout=TIMEOUT, headers=auth)
        except requests.RequestException as erro:
            raise ErroEnvio(f'falha de rede: {type(erro).__name__}') from None
        try:
            info = res.json()
        except ValueError:
            info = {}
        if res.status_code != 200 or not isinstance(info, dict):
            erro = (info.get('error') or {}) if isinstance(info, dict) else {}
            raise ErroEnvio(f"HTTP {res.status_code} {erro.get('code', '')} {erro.get('message', '')}".strip()[:400])
        url = str(info.get('url') or '')
        if not _host_da_meta(url):
            raise ErroEnvio('endereço da mídia fora dos servidores da Meta')
        tamanho = info.get('file_size')
        if isinstance(tamanho, int) and tamanho > max_bytes:
            raise ErroEnvio(f'arquivo grande demais ({tamanho // 1024} KB)')
        try:
            # requests tira o Authorization se um redirecionamento trocar de servidor; o destino final também é conferido
            with self.sessao.get(url, timeout=TIMEOUT_MIDIA, headers=auth, stream=True) as arq:
                if not _host_da_meta(arq.url):
                    raise ErroEnvio('download redirecionado para fora dos servidores da Meta')
                if arq.status_code != 200:
                    raise ErroEnvio(f'download da mídia: HTTP {arq.status_code}')
                dados = bytearray()
                for bloco in arq.iter_content(64 * 1024):
                    dados += bloco
                    if len(dados) > max_bytes:
                        raise ErroEnvio(f'arquivo grande demais (mais de {max_bytes // 1024} KB)')
        except requests.RequestException as erro:
            raise ErroEnvio(f'falha de rede no download: {type(erro).__name__}') from None
        esperado = str(info.get('sha256') or '').lower()
        if re.fullmatch(r'[0-9a-f]{64}', esperado) and hashlib.sha256(dados).hexdigest() != esperado:
            raise ErroEnvio('arquivo baixado não confere com o sha256 da Meta')
        return bytes(dados)
