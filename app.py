"""Gateway do WhatsApp — porta de entrada do WhatsApp (webhook da Meta). Hoje: pergunta ao motorista a cada hora de
permanência no cliente (1 h, 2 h e 3 h): "você já foi chamado para a descarga/coleta?".

Todo evento do webhook (mensagem, status de entrega) fica no registro local (eventos.py, SQLite, 30 dias); cada
mensagem é roteada pelo prefixo do payload para o tratador registrado (roteador.py). Sem tratador = caixa de entrada.

Tratador "pergunta_prazo" (payload PERG:<id>:SIM/NAO e texto livre). A sp_processa_permanencia grava a pergunta no
banco; este serviço:
  - a cada INTERVALO_ENVIO s manda as perguntas pendentes (template da Meta com botões SIM/NÃO; por hora, o formato
    curto WHATSAPP_TEMPLATE_PERGUNTA/_PERGUNTA_3H, senão WHATSAPP_TEMPLATE_HORA/_3H, senão o template antigo, só
    para a HORA 3);
  - manda o lembrete a quem não respondeu (WHATSAPP_TEMPLATE_LEMBRETE: pergunta de 2 h, 30 min depois do envio;
    WHATSAPP_TEMPLATE_LEMBRETE_3H: pergunta de 3 h, 5 min antes do fim do prazo), conferindo a cada minuto pela
    sp_perguntas_abertas; sem a chave, nada de lembrete;
  - recebe a resposta no webhook da Meta (POST /webhook, assinatura conferida) e grava no banco;
  - responde ao motorista confirmando o que foi registrado (ou que o prazo terminou: PRAZO_ENCERRADO).

Uso:
  python app.py                       sobe o serviço (porta PORT, padrão 8000, em HOST, padrão 127.0.0.1)
  python app.py enviar-teste [1|2|3|lembrete-2|lembrete-3]
                                      manda a pergunta (ou o lembrete) da hora indicada (padrão: pergunta das 3 h)
                                      com dados de exemplo para WA_TELEFONE_VALIDACAO e sai

Mídia recebida (áudio, foto, vídeo, documento): baixada da Meta logo depois do webhook, numa thread própria, para a
pasta MIDIA_DIR (o painel toca/mostra pela API interna). Chat do painel: o usuário do painel responde em texto livre,
só dentro das 24 h depois da última mensagem do contato (regra da Meta); fica no registro como envio do tratador 'chat'.

Rotas: GET /webhook (verificação da Meta), POST /webhook (eventos), GET /saude (estado, sem dados pessoais),
/interno/* (API para o painel do servidor e o do Operacional: recusa o que vem pelo túnel e exige WPP_PAINEL_TOKEN
ou WPP_OPERACIONAL_TOKEN; este só nas rotas de ROTAS_OPERACIONAL), POST /interno/envios (os bots BOT_PROGRAMACAO,
BOT_DESLOCAMENTO e BOT_VIAGEM, que mandam direto pela Meta, avisam cada envio com WPP_BOTS_TOKEN: template, parâmetros,
motorista e placa; o texto é montado com o corpo do template lido da Meta).
O acesso de fora é só por um túnel reverso (Cloudflare Tunnel: host público → http://localhost:PORT, só o caminho
/webhook).
"""
import hmac
import json
import logging
import math
import os
import queue
import re
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Flask, Response, abort, g, jsonify, request, send_file

import configuracao

BASE_DIR = Path(__file__).resolve().parent
ARQUIVOS_ENV = configuracao.carregar(BASE_DIR)

import banco  # noqa: E402
import eventos  # noqa: E402
import roteador  # noqa: E402
import whatsapp  # noqa: E402

PORTA_PADRAO = 8000
log = logging.getLogger('gateway_whatsapp')


def _minutos(valor, padrao):
    """Minutos de uma chave do .env (1 a 600); vazio ou estranho = padrão."""
    valor = str(valor or '').strip()
    return int(valor) if valor.isdigit() and 1 <= int(valor) <= 600 else padrao


def _config():
    e = os.environ.get
    return {
        'token': e('WHATSAPP_TOKEN', ''),
        'phone_id': e('WHATSAPP_PHONE_ID', ''),
        'app_secret': e('WHATSAPP_APP_SECRET', ''),
        'verify_token': e('WHATSAPP_VERIFY_TOKEN', ''),
        'template': e('WHATSAPP_TEMPLATE', 'alerta_tempo_cliente'),
        # pergunta a cada hora, por hora: formato curto (_PERGUNTA/_PERGUNTA_3H) > com placa e horas (_HORA/_3H) >
        # template antigo (só a das 3 h sai)
        'template_pergunta': e('WHATSAPP_TEMPLATE_PERGUNTA', '').strip(),
        'template_pergunta_3h': e('WHATSAPP_TEMPLATE_PERGUNTA_3H', '').strip(),
        'template_hora': e('WHATSAPP_TEMPLATE_HORA', '').strip(),
        'template_3h': e('WHATSAPP_TEMPLATE_3H', '').strip(),
        # lembrete "ainda estou aguardando a sua resposta": sem a chave da hora, não sai lembrete daquela hora
        'template_lembrete': e('WHATSAPP_TEMPLATE_LEMBRETE', '').strip(),
        'template_lembrete_3h': e('WHATSAPP_TEMPLATE_LEMBRETE_3H', '').strip(),
        'lembrete_2h_min': _minutos(e('LEMBRETE_2H_MINUTOS', ''), 30),
        'lembrete_3h_antes': _minutos(e('LEMBRETE_3H_ANTES_MINUTOS', ''), 5),
        'idioma': e('WHATSAPP_TEMPLATE_IDIOMA', 'pt_BR'),
        # sem a chave, fica em validação: nunca manda para motorista por engano
        'validacao': e('MODO_VALIDACAO', '1').strip().lower() not in ('0', 'nao', 'não', 'no', 'false'),
        'telefone_validacao': whatsapp.normalizar_telefone(e('WA_TELEFONE_VALIDACAO', '')),
        'intervalo': max(5, int(e('INTERVALO_ENVIO', '20')) if e('INTERVALO_ENVIO', '20').strip().isdigit() else 20),
        # DRY_RUN=1 (env_teste do painel): instância de teste, não manda pergunta nenhuma (a de produção manda)
        'dry_run': e('DRY_RUN', '0').strip().lower() in ('1', 'sim', 'yes', 'true'),
        # API interna do painel: sem token (ou curto demais), fica desligada
        'painel_token': e('WPP_PAINEL_TOKEN', '').strip(),
        # painel do Operacional: token próprio, só as rotas de ROTAS_OPERACIONAL
        'operacional_token': e('WPP_OPERACIONAL_TOKEN', '').strip(),
        # bots BOT_PROGRAMACAO, BOT_DESLOCAMENTO e BOT_VIAGEM: token próprio, só para avisar os envios (POST /interno/envios)
        'bots_token': e('WPP_BOTS_TOKEN', '').strip(),
        'waba_id': e('WHATSAPP_WABA_ID', '').strip(),
        'eventos_db': e('EVENTOS_DB', '').strip() or str(BASE_DIR / 'eventos.db'),
        'retencao_dias': max(1, int(e('RETENCAO_DIAS', '30'))) if e('RETENCAO_DIAS', '30').strip().isdigit() else 30,
        # áudios, fotos e documentos recebidos (baixados da Meta), apagados junto com o registro
        'midia_dir': e('MIDIA_DIR', '').strip() or str(BASE_DIR / 'midia'),
        'midia_max': (int(e('MIDIA_MAX_MB', '16')) if e('MIDIA_MAX_MB', '16').strip().isdigit() else 16) * 2**20,
    }


CONFIG = _config()
TOKEN_MIN = 32
app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 512 * 1024  # o webhook da Meta manda poucos KB

registro = eventos.Registro(CONFIG['eventos_db'], CONFIG['retencao_dias'])
ROTEADOR = roteador.Roteador()

ESTADO = {'inicio': datetime.now().isoformat(timespec='seconds'), 'ultimo_ciclo': None, 'ultimo_erro_ciclo': None,
          'enviadas': 0, 'falhas_envio': 0, 'respostas': 0, 'webhooks_recusados': 0, 'ultima_limpeza': None,
          'lembretes': 0, 'falhas_lembrete': 0, 'ultimo_ciclo_lembrete': None, 'ultimo_erro_lembrete': None}
_estado_lock = threading.Lock()
_vistas = OrderedDict()         # wamid das mensagens já tratadas: a Meta pode entregar a mesma mais de uma vez
_vistas_lock = threading.Lock()
MAX_VISTAS = 2000


def _contar(chave, n=1):
    with _estado_lock:
        ESTADO[chave] += n


def _ja_vista(wamid):
    if not wamid:
        return False
    with _vistas_lock:
        if wamid in _vistas:
            return True
        _vistas[wamid] = True
        while len(_vistas) > MAX_VISTAS:
            _vistas.popitem(last=False)
        return False


_cliente = None


def cliente_whatsapp():
    """Um cliente só (reaproveita a conexão HTTPS com a Meta); requests.Session aguenta uso entre threads aqui."""
    global _cliente
    if _cliente is None:
        _cliente = whatsapp.Cliente(CONFIG['token'], CONFIG['phone_id'], CONFIG['template'], CONFIG['idioma'],
                                    template_hora=CONFIG['template_hora'], template_3h=CONFIG['template_3h'],
                                    template_pergunta=CONFIG['template_pergunta'],
                                    template_pergunta_3h=CONFIG['template_pergunta_3h'],
                                    template_lembrete=CONFIG['template_lembrete'],
                                    template_lembrete_3h=CONFIG['template_lembrete_3h'])
    return _cliente


def _operacao(tipo):
    return 'descarga' if str(tipo or '').upper() == 'DESCARGA' else 'coleta'


def _registrar(funcao, *args, **kwargs):
    """Gravação no registro local que não pode atrapalhar o envio (o envio já aconteceu): falha só vai para o log."""
    try:
        funcao(*args, **kwargs)
    except sqlite3.Error as erro:
        log.error('Registro local de eventos falhou: %s', erro)


# ---------------------------------------------------------------- envio das perguntas

# perguntas que a Meta aceitou mas cujo envio não foi gravado no banco (banco instável): {id: kwargs do registro}.
# Enquanto estiverem aqui, não são enviadas de novo; o registro é tentado de novo a cada ciclo.
_sem_registro = {}


def _registrar_envio_ok(id_pergunta, **dados):
    try:
        banco.registrar_envio(id_pergunta, True, **dados)
        _sem_registro.pop(id_pergunta, None)
    except banco.ErroBanco as erro:
        _sem_registro[id_pergunta] = dados
        log.error('Pergunta %s enviada mas não gravada no banco (tenta de novo no próximo ciclo): %s', id_pergunta, erro)


def enviar_pendentes(cliente=None):
    """Um ciclo: manda cada pergunta pendente e grava o resultado. Devolve quantas foram enviadas."""
    cliente = cliente or cliente_whatsapp()
    for id_pergunta, dados in list(_sem_registro.items()):
        _registrar_envio_ok(id_pergunta, **dados)
    enviadas = 0
    for p in banco.perguntas_pendentes():
        id_pergunta = p['ID']
        if id_pergunta in _sem_registro:  # já foi para o WhatsApp; falta só gravar
            continue
        # banco antigo não tem HORA/MINUTOS_PRAZO: vale a pergunta das 3 h com 30 min
        hora = whatsapp.hora_da_pergunta(p.get('HORA'))
        prazo = whatsapp.minutos_prazo(p.get('MINUTOS_PRAZO'))
        operacao = _operacao(p.get('TIPO_OPERACAO'))
        cliente_razao = (p.get('CLIENTE_NOME') or '').strip()
        descricao = f"pergunta {id_pergunta} ({hora}h) · {p.get('PLACA') or '-'} · {operacao}"
        nome = (p.get('NOME_MOTORISTA') or '').strip().split(' ')[0].title() or 'motorista'
        if CONFIG['validacao']:
            telefone = CONFIG['telefone_validacao']
            nome = f"{nome} [teste, motorista {p.get('MOTORISTA_ID')}]"
        else:
            telefone = whatsapp.normalizar_telefone(p.get('TELEFONE'))
        if not telefone:
            banco.registrar_envio(id_pergunta, False, erro='telefone inválido')
            log.warning('Pergunta %s (%dh): telefone inválido no cadastro do motorista %s', id_pergunta, hora,
                        p.get('MOTORISTA_ID'))
            _contar('falhas_envio')
            continue
        try:
            wamid = cliente.enviar_pergunta(telefone, id_pergunta, nome, p.get('PLACA'), cliente_razao, operacao,
                                            hora=hora, prazo=p.get('MINUTOS_PRAZO'))
        except whatsapp.ErroEnvio as erro:
            _registrar(registro.envio, 'pergunta_prazo', 'template', telefone, texto=descricao,
                       resultado='FALHA', erro=erro)
            banco.registrar_envio(id_pergunta, False, telefone_envio=telefone,
                                  telefone_chave=whatsapp.chave_telefone(telefone), erro=str(erro))
            if isinstance(erro, whatsapp.TemplateNaoConfigurado):
                log.error('Pergunta %s (%dh) não enviada: template de 1h/2h não configurado (defina '
                          'WHATSAPP_TEMPLATE_PERGUNTA e WHATSAPP_TEMPLATE_PERGUNTA_3H no .env depois de a Meta '
                          'aprovar os templates); gravada como falha no envio', id_pergunta, hora)
            else:
                log.warning('Pergunta %s (%dh): falha no envio para %s: %s', id_pergunta, hora,
                            whatsapp.mascarar(telefone), erro)
            _contar('falhas_envio')
            continue
        _registrar(registro.envio, 'pergunta_prazo', 'template', telefone, wamid=wamid, texto=descricao)
        # o que o lembrete precisa (o banco só devolve o fim do telefone): na validação, o telefone de validação
        _registrar(registro.pergunta_enviada, id_pergunta, telefone, nome, operacao, cliente_razao, hora, prazo, wamid)
        _registrar_envio_ok(id_pergunta, wamid=wamid, telefone_envio=telefone,
                            telefone_chave=whatsapp.chave_telefone(telefone))
        log.info('Pergunta %s (%dh) enviada (%s, veículo %s) para %s%s', id_pergunta, hora, operacao,
                 p.get('PLACA'), whatsapp.mascarar(telefone), ' [validação]' if CONFIG['validacao'] else '')
        enviadas += 1
        _contar('enviadas')
    return enviadas


# ---------------------------------------------------------------- lembrete ("ainda estou aguardando a sua resposta")
# Pergunta de 2 h: LEMBRETE_2H_MINUTOS (30) depois do envio. Pergunta de 3 h: LEMBRETE_3H_ANTES_MINUTOS (5) antes do
# fim do prazo dela. A de 1 h não tem. Só para pergunta que este serviço mandou (registro local), ainda sem resposta,
# com a visita aceitando resposta (PODE_RESPONDER_PAINEL) — o banco só é lido pela sp_perguntas_abertas.

LEMBRETE_INTERVALO_S = 60                     # de quanto em quanto tempo o laço de envio procura lembretes
LEMBRETE_ATRASO_MAX = timedelta(minutes=20)   # lembrete da de 2 h mais atrasado que isso (serviço parado) não sai
LEMBRETE_HORAS_ABERTAS = 6                    # @HORAS da sp_perguntas_abertas
LEMBRETE_FOLGA_3H = timedelta(minutes=15)     # a das 3 h é candidata até envio + prazo + folga (o fim vem do banco)
_ultima_busca_lembrete = [0.0]


def _horas_com_lembrete():
    return [h for h, chave in ((2, 'template_lembrete'), (3, 'template_lembrete_3h')) if CONFIG[chave]]


def _data(valor):
    """datetime do pyodbc ou texto ISO → datetime local sem fuso (como datetime.now()); outra coisa → None."""
    if not isinstance(valor, datetime):
        try:
            valor = datetime.fromisoformat(str(valor).strip()) if valor else None
        except ValueError:
            return None
    if valor is not None and valor.tzinfo is not None:  # datetimeoffset: passa para a hora local
        valor = valor.astimezone().replace(tzinfo=None)
    return valor


def _candidata(c, agora):
    """Filtro local, antes de ler o banco: a pergunta pode estar no horário do lembrete agora?"""
    if c['hora'] == 2:
        quando = c['enviada_em'] + timedelta(minutes=CONFIG['lembrete_2h_min'])
        return quando <= agora <= quando + LEMBRETE_ATRASO_MAX
    return agora < c['enviada_em'] + timedelta(minutes=c['minutos_prazo']) + LEMBRETE_FOLGA_3H


def enviar_lembretes(cliente=None, agora=None):
    """Um ciclo: manda o lembrete de cada pergunta que está no horário e continua sem resposta. Devolve quantos
    foram enviados. O lembrete é marcado no registro local ANTES da Meta: sai uma vez só, mesmo que falhe."""
    horas = _horas_com_lembrete()
    if not horas:
        return 0
    agora = agora or datetime.now()
    candidatas = {i: c for i, c in registro.perguntas_sem_lembrete(
        horas, agora - timedelta(hours=LEMBRETE_HORAS_ABERTAS)).items() if _candidata(c, agora)}
    if not candidatas:  # nada no horário: nem consulta o banco
        return 0
    linhas = banco.perguntas_abertas(LEMBRETE_HORAS_ABERTAS)
    # visita que já tem a pergunta das 3 h: o lembrete da de 2 h não sai mais
    visitas_3h = {l.get('ID_VISITA') for l in linhas
                  if l.get('ID_VISITA') is not None and whatsapp.hora_da_pergunta(l.get('HORA')) == 3}
    cliente = cliente or cliente_whatsapp()
    enviados = 0
    for l in linhas:
        try:
            id_pergunta = int(l.get('ID'))
        except (TypeError, ValueError):
            continue
        c = candidatas.pop(id_pergunta, None)
        if not c:  # não foi este serviço que mandou, já teve lembrete ou não está no horário
            continue
        if (str(l.get('STATUS') or '').strip().upper() != 'E' or l.get('RESPOSTA') not in (None, '')
                or str(l.get('PODE_RESPONDER_PAINEL')).strip().lower() not in ('1', 'true')):
            continue
        hora, faltam = c['hora'], None
        if hora == 2 and l.get('ID_VISITA') in visitas_3h:
            continue
        if hora == 3:
            fim = _data(l.get('PRAZO_RESPOSTA')) or c['enviada_em'] + timedelta(minutes=c['minutos_prazo'])
            if not fim - timedelta(minutes=CONFIG['lembrete_3h_antes']) <= agora < fim:
                continue
            faltam = max(1, math.ceil((fim - agora).total_seconds() / 60))
        if not registro.marcar_lembrete(id_pergunta):  # outra execução já marcou
            continue
        descricao = f"lembrete da pergunta {id_pergunta} ({hora}h) · {c['operacao']}"
        try:
            wamid = cliente.enviar_lembrete(c['telefone'], id_pergunta, c['nome'], c['cliente'], c['operacao'],
                                            hora=hora, minutos_restantes=faltam)
        except whatsapp.ErroEnvio as erro:  # não mexe no banco nem tenta de novo: a pergunta segue valendo
            _registrar(registro.lembrete_falhou, id_pergunta, erro)
            _registrar(registro.envio, 'pergunta_prazo', 'lembrete_prazo', c['telefone'], texto=descricao,
                       resultado='FALHA', erro=erro)
            log.warning('Lembrete da pergunta %s (%dh): falha no envio para %s: %s', id_pergunta, hora,
                        whatsapp.mascarar(c['telefone']), erro)
            _contar('falhas_lembrete')
            continue
        _registrar(registro.lembrete_enviado, id_pergunta, wamid)
        _registrar(registro.envio, 'pergunta_prazo', 'lembrete_prazo', c['telefone'], wamid=wamid, texto=descricao)
        log.info('Lembrete da pergunta %s (%dh, %s) enviado para %s%s%s', id_pergunta, hora, c['operacao'],
                 whatsapp.mascarar(c['telefone']), f' (faltam {faltam} min)' if faltam else '',
                 ' [validação]' if CONFIG['validacao'] else '')
        enviados += 1
        _contar('lembretes')
    return enviados


def ciclo_lembretes():
    """Dentro do laço de envio, no máximo a cada LEMBRETE_INTERVALO_S; só com alguma chave de lembrete no .env."""
    if not _horas_com_lembrete():
        return None
    if _ultima_busca_lembrete[0] and time.monotonic() - _ultima_busca_lembrete[0] < LEMBRETE_INTERVALO_S:
        return None
    _ultima_busca_lembrete[0] = time.monotonic()
    try:
        n = enviar_lembretes()
    except Exception as erro:  # banco fora do ar, registro local etc.: tenta no próximo ciclo
        with _estado_lock:
            ESTADO['ultimo_erro_lembrete'] = f"{datetime.now().isoformat(timespec='seconds')} {erro}"
        log.error('Ciclo de lembretes falhou: %s', erro)
        return None
    with _estado_lock:
        ESTADO['ultimo_ciclo_lembrete'] = datetime.now().isoformat(timespec='seconds')
    return n


LIMPEZA_A_CADA = 6 * 3600
_ultima_limpeza = [0.0]


def limpar_registro(agora=None):
    """Retenção do registro local (RETENCAO_DIAS): roda no começo e a cada 6 h, dentro do laço de envio."""
    agora = agora or time.monotonic()
    if _ultima_limpeza[0] and agora - _ultima_limpeza[0] < LIMPEZA_A_CADA:
        return None
    _ultima_limpeza[0] = agora
    try:
        n = registro.limpar()
    except sqlite3.Error as erro:
        log.error('Limpeza do registro local falhou: %s', erro)
        return None
    with _estado_lock:
        ESTADO['ultima_limpeza'] = datetime.now().isoformat(timespec='seconds')
    if n:
        log.info('Registro local: %d evento(s) com mais de %d dias apagados', n, CONFIG['retencao_dias'])
    arquivos = _limpar_midia()
    if arquivos:
        log.info('Mídia: %d arquivo(s) com mais de %d dias apagados', arquivos, CONFIG['retencao_dias'])
    return n


# ---------------------------------------------------------------- mídia recebida (áudio, foto, vídeo, documento)

_fila_midia = queue.Queue()
_na_fila = set()  # ids já na fila: a varredura não enfileira de novo o que o webhook acabou de pôr
_na_fila_lock = threading.Lock()
# o painel pode pedir o mesmo arquivo que a thread está baixando: uma trava por id (16 listras), não uma global,
# para um download lento não segurar os outros
_travas_midia = [threading.Lock() for _ in range(16)]
MIDIA_VARREDURA_S = 300
_EXTENSOES = {'audio/ogg': '.ogg', 'audio/mpeg': '.mp3', 'audio/mp4': '.m4a', 'audio/aac': '.aac', 'audio/amr': '.amr',
              'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'video/mp4': '.mp4',
              'video/3gpp': '.3gp', 'application/pdf': '.pdf'}
_RE_MIME = re.compile(r'^[a-z]+/[a-z0-9.+-]{1,80}$')


def _mime(mime):
    """'audio/ogg; codecs=opus' → 'audio/ogg'; qualquer coisa estranha vira application/octet-stream."""
    base = str(mime or '').split(';')[0].strip().lower()
    return base if _RE_MIME.match(base) else 'application/octet-stream'


def _limpar_midia():
    """Arquivos de mídia mais velhos que a retenção (o registro do evento já foi apagado) e sobras de download."""
    pasta = Path(CONFIG['midia_dir'])
    if not pasta.is_dir():
        return 0
    agora = time.time()
    n = 0
    for arq in pasta.iterdir():
        try:
            idade = agora - arq.stat().st_mtime
            if arq.is_file() and (idade > CONFIG['retencao_dias'] * 86400 or (arq.suffix == '.parcial' and idade > 3600)):
                arq.unlink()
                n += 1
        except OSError as erro:
            log.warning('Mídia %s não apagada: %s', arq.name, erro)
    return n


def baixar_midia(id_evento, cliente=None):
    """Baixa (se ainda não baixou) o arquivo de uma mensagem recebida para MIDIA_DIR. Devolve o caminho, ou None se
    a mensagem não tem mídia ou o download falhou (o erro fica no registro e a varredura tenta de novo)."""
    pasta = Path(CONFIG['midia_dir'])

    def ja_baixado():
        m = registro.midia(id_evento)
        caminho = m and m['midia_arquivo'] and pasta / m['midia_arquivo']
        return m, (caminho if caminho and caminho.is_file() else None)

    m, caminho = ja_baixado()  # arquivo já baixado não espera download nenhum
    if not m or caminho:
        return caminho
    with _travas_midia[int(id_evento) % len(_travas_midia)]:
        m, caminho = ja_baixado()  # outra thread pode ter baixado enquanto esta esperava
        if not m or caminho:
            return caminho
        try:
            dados = (cliente or cliente_whatsapp()).baixar_midia(m['midia_id'], CONFIG['midia_max'])
            nome = f"{int(id_evento)}{_EXTENSOES.get(_mime(m['midia_mime']), '.bin')}"
            pasta.mkdir(parents=True, exist_ok=True)
            parcial = pasta / f'{nome}.parcial'
            parcial.write_bytes(dados)
            os.replace(parcial, pasta / nome)
        except (whatsapp.ErroEnvio, OSError) as erro:
            _registrar(registro.midia_falhou, id_evento, erro)
            log.warning('Mídia do evento %s (%s) não baixada: %s', id_evento, m['tipo'], erro)
            return None
        _registrar(registro.midia_baixada, id_evento, nome)
        log.info('Mídia do evento %s (%s, %d KB) baixada', id_evento, m['tipo'], len(dados) // 1024)
        return pasta / nome


def enfileirar_midia(id_evento):
    with _na_fila_lock:
        if id_evento in _na_fila:
            return
        _na_fila.add(id_evento)
    _fila_midia.put(id_evento)


def _laco_midia(parar):
    """Baixa a mídia que chega pelo webhook (fila) e, a cada 5 min, o que ficou para trás (serviço caiu, Meta falhou)."""
    proxima_varredura = 0.0
    while not parar.is_set():
        if time.monotonic() >= proxima_varredura:
            proxima_varredura = time.monotonic() + MIDIA_VARREDURA_S
            try:
                for id_evento in registro.midias_pendentes():
                    enfileirar_midia(id_evento)
            except sqlite3.Error as erro:
                log.error('Registro local: busca de mídia pendente falhou: %s', erro)
        try:
            id_evento = _fila_midia.get(timeout=5)
        except queue.Empty:
            continue
        with _na_fila_lock:
            _na_fila.discard(id_evento)
        try:
            baixar_midia(id_evento)
        except Exception as erro:  # registro local fora etc.: a varredura tenta de novo
            log.error('Download da mídia do evento %s falhou: %r', id_evento, erro)


def _laco_envio(parar):
    while not parar.is_set():
        limpar_registro()
        if CONFIG['dry_run']:
            parar.wait(CONFIG['intervalo'])
            continue
        try:
            enviar_pendentes()
            with _estado_lock:
                ESTADO['ultimo_ciclo'] = datetime.now().isoformat(timespec='seconds')
        except Exception as erro:  # banco fora do ar etc.: tenta de novo no próximo ciclo
            with _estado_lock:
                ESTADO['ultimo_erro_ciclo'] = f"{datetime.now().isoformat(timespec='seconds')} {erro}"
            log.error('Ciclo de envio falhou: %s', erro)
        ciclo_lembretes()
        parar.wait(CONFIG['intervalo'])


# ---------------------------------------------------------------- webhook

def _texto_confirmacao(r):
    """Texto livre ao motorista depois da resposta dele (dentro da janela de 24 h que a própria mensagem abriu).
    A pergunta é "você já foi chamado para a descarga/coleta?": SIM = sem cobrança da espera; NÃO = segue contando."""
    placa, op = r.get('PLACA') or '', _operacao(r.get('TIPO_OPERACAO'))
    resultado = r.get('RESULTADO')
    if resultado == 'REGISTRADA':
        if r.get('RESPOSTA') == 'SIM':
            return f'Obrigado! Registramos que você já foi chamado para a {op} do veículo {placa}.'
        return (f'Obrigado! Registramos que o veículo {placa} ainda aguarda ser chamado para a {op}. '
                'O tempo no cliente segue contando.')
    if resultado == 'JA_RESPONDIDA':
        # banco novo: também quando a visita já tem um SIM em outra pergunta (RESPOSTA pode não vir)
        resposta = {'SIM': f'já chamado para a {op}', 'NAO': f'ainda aguardando ser chamado para a {op}'}.get(
            r.get('RESPOSTA'))
        return f"Sua resposta para o veículo {placa} já estava registrada{f' ({resposta})' if resposta else ''}."
    if resultado == 'EXPIRADA':
        return f'O prazo para responder sobre o veículo {placa} terminou. Em caso de dúvida, fale com o Operacional.'
    if resultado == 'PRAZO_ENCERRADO':
        return (f'O prazo para responder sobre o veículo {placa} terminou; sua resposta não foi registrada. '
                'Em caso de dúvida, fale com o Operacional.')
    return None


def _hora_log(r):
    """' (2h)' quando o banco devolve a HORA da pergunta (banco novo); '' no banco antigo."""
    return f" ({whatsapp.hora_da_pergunta(r.get('HORA'))}h)" if r.get('HORA') is not None else ''


def _contexto_da_pergunta(contexto):
    """A sp_pergunta_resposta só conhece o WAMID da pergunta (@WAMID_CONTEXTO): resposta escrita que cita o
    lembrete troca o contexto pelo WAMID da pergunta dele. Outro contexto (ou nenhum) segue como veio."""
    if not contexto:
        return contexto
    try:
        da_pergunta = registro.wamid_da_pergunta_do_lembrete(contexto)
    except sqlite3.Error as erro:
        log.error('Registro local: busca do lembrete citado falhou: %s', erro)
        return contexto
    return da_pergunta or contexto


def tratar_pergunta_prazo(msg, cliente=None):
    """Tratador "pergunta_prazo": botão PERG:<id>:SIM/NAO ou texto livre com sim/não. Grava a resposta no banco e
    confirma ao motorista. Devolve o RESULTADO da SP, ou None quando a mensagem não é com ele (caixa de entrada)."""
    chave = whatsapp.chave_telefone(msg.get('telefone'))
    if msg.get('payload'):
        lido = whatsapp.ler_payload(msg.get('payload'))
        if not lido:
            log.info('Botão da pergunta inválido (de %s)', whatsapp.mascarar(msg.get('telefone')))
            return None
        id_pergunta, resposta = lido
        origem = 'BOTAO'
        r = banco.registrar_resposta(resposta, 'BOTAO', id_pergunta=id_pergunta, telefone_chave=chave,
                                     texto=msg.get('texto'))
    else:
        texto_msg = (msg.get('texto') or '')[:200]
        resposta = whatsapp.interpretar_texto(texto_msg)
        if not resposta:
            log.info('Texto sem SIM/NÃO (de %s): caixa de entrada', whatsapp.mascarar(msg.get('telefone')))
            return None
        origem = 'TEXTO'
        # texto em resposta a outra mensagem (ex.: de outro bot) só vale se for a própria pergunta (WAMID); citando o
        # lembrete, vale como resposta à pergunta dele
        r = banco.registrar_resposta(resposta, 'TEXTO', telefone_chave=chave, texto=texto_msg,
                                     wamid_contexto=_contexto_da_pergunta(msg.get('contexto')))
        if r.get('RESULTADO') == 'NAO_ENCONTRADA':  # texto de quem não tem pergunta aberta: não é com este serviço
            return None
    log.info('Resposta %s (%s) da pergunta %s%s: %s', resposta, origem, r.get('ID'), _hora_log(r), r.get('RESULTADO'))
    if r.get('RESULTADO') == 'REGISTRADA':
        _contar('respostas')
    texto = _texto_confirmacao(r)
    if texto:
        try:
            wamid = (cliente or cliente_whatsapp()).enviar_texto(msg['telefone'], texto)
            _registrar(registro.envio, 'pergunta_prazo', 'texto', msg['telefone'], wamid=wamid, texto=texto)
        except whatsapp.ErroEnvio as erro:  # a resposta já está gravada; só a confirmação falhou
            _registrar(registro.envio, 'pergunta_prazo', 'texto', msg['telefone'], texto=texto, resultado='FALHA',
                       erro=erro)
            log.warning('Confirmação não enviada para %s: %s', whatsapp.mascarar(msg['telefone']), erro)
    return r.get('RESULTADO') or '?'


# Tratadores registrados. Novo uso = nova função + uma linha aqui (prefixo próprio no payload dos botões).
ROTEADOR.registrar('pergunta_prazo', tratar_pergunta_prazo, prefixos=('PERG:',), texto_livre=True)
# ROTEADOR.registrar('prog_veiculo', tratar_pv, prefixos=('PV:',))         # fase 2
# ROTEADOR.registrar('bot_deslocamento', tratar_vazio, prefixos=('VAZIO:',))   # fase 2


def _liberar(wamid):
    with _vistas_lock:
        _vistas.pop(wamid, None)


def tratar_mensagem(msg):
    """Uma mensagem recebida: reserva no registro (deduplicação), roteia e grava o resultado.
    Exceção = a gravação falhou (registro local ou banco): o webhook devolve 500 e a Meta entrega de novo."""
    wamid = msg.get('wamid')
    if not msg.get('nosso_numero', True):
        registro.mensagem_ignorada(msg, 'OUTRO_NUMERO')
        return None
    if _ja_vista(wamid):  # mesma mensagem já tratada (ou sendo tratada) neste processo
        return None
    try:
        id_evento = registro.reservar_mensagem(msg)  # entre reinícios do serviço, vale o registro
    except Exception:
        _liberar(wamid)
        raise
    if id_evento is None:
        return None
    try:
        handler, resultado = ROTEADOR.rotear(msg)
    except Exception as erro:
        _liberar(wamid)
        _registrar(registro.falhou, id_evento, getattr(erro, 'tratador', None),
                   erro if isinstance(erro, banco.ErroBanco) else repr(erro))
        raise
    if handler is None:
        log.info('Mensagem %s de %s sem tratador: caixa de entrada', msg.get('tipo'), whatsapp.mascarar(msg.get('telefone')))
    # a resposta já está no banco: se só a anotação local falhar, não pede nova entrega à Meta
    _registrar(registro.concluir, id_evento, handler, resultado)
    if msg.get('midia_id'):  # baixa fora do webhook: a Meta espera a resposta em poucos segundos
        enfileirar_midia(id_evento)
    return resultado


@app.get('/webhook')
def webhook_verificacao():
    """Verificação da Meta ao cadastrar o webhook: devolve o hub.challenge se o verify token bater."""
    if (CONFIG['verify_token'] and request.args.get('hub.mode') == 'subscribe'
            and hmac.compare_digest(request.args.get('hub.verify_token', '').encode(), CONFIG['verify_token'].encode())):
        return Response(request.args.get('hub.challenge', ''), mimetype='text/plain')
    return Response('proibido', status=403, mimetype='text/plain')


@app.post('/webhook')
def webhook_mensagens():
    corpo = request.get_data(cache=False)
    if not whatsapp.assinatura_valida(corpo, request.headers.get('X-Hub-Signature-256'), CONFIG['app_secret']):
        _contar('webhooks_recusados')
        _registrar(registro.recusa)
        log.warning('Webhook recusado: assinatura inválida')
        return Response('proibido', status=403, mimetype='text/plain')
    try:
        dados = json.loads(corpo)
    except ValueError:
        return Response('json inválido', status=400, mimetype='text/plain')
    itens = whatsapp.itens_do_webhook(dados, CONFIG['phone_id'])
    try:
        for st in itens['status']:
            if registro.status(st) and st['status'] == 'failed':
                log.warning('Meta não entregou a mensagem %s: %s', st['wamid'], st['erro'])
        for outro in itens['outros']:
            registro.outro(outro['campo'])
    except sqlite3.Error as erro:
        log.error('Registro local de eventos falhou (a Meta entrega de novo): %s', erro)
        return Response('erro', status=500, mimetype='text/plain')
    for msg in itens['mensagens']:
        try:
            tratar_mensagem(msg)
        except Exception as erro:
            # 500 = a Meta tenta de novo depois; o wamid foi liberado para a nova tentativa ser tratada
            log.error('Mensagem não gravada: %s', erro if isinstance(erro, (banco.ErroBanco, sqlite3.Error)) else repr(erro))
            return Response('erro', status=500, mimetype='text/plain')
    return Response('ok', mimetype='text/plain')


@app.get('/saude')
def saude():
    # só para quem está no próprio servidor: o que chega pelo Cloudflare Tunnel traz o cabeçalho Cf-Connecting-Ip
    if request.headers.get('Cf-Connecting-Ip') or request.headers.get('X-Forwarded-For'):
        return Response('não encontrado', status=404, mimetype='text/plain')
    with _estado_lock:
        estado = dict(ESTADO)
    estado['modo_validacao'] = CONFIG['validacao']
    estado['dry_run'] = CONFIG['dry_run']
    return jsonify(estado)


# ---------------------------------------------------------------- API interna (painel do servidor e do Operacional)
# O túnel só expõe /webhook, mas a API não depende disso: recusa qualquer pedido que passou por proxy (o cloudflared
# põe Cf-Connecting-Ip), que não veio da própria máquina ou sem um dos tokens: WPP_PAINEL_TOKEN (painel do servidor,
# tudo menos o aviso dos bots), WPP_OPERACIONAL_TOKEN (painel do Operacional, só ROTAS_OPERACIONAL; revogável sem mexer
# no outro) ou WPP_BOTS_TOKEN (os três bots, só ROTAS_BOTS).

_CABECALHOS_PROXY = ('Cf-Connecting-Ip', 'Cf-Ray', 'Cdn-Loop', 'X-Forwarded-For', 'X-Forwarded-Host', 'X-Real-Ip',
                     'Forwarded')
_RE_DIA = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_RE_USUARIO = re.compile(r'^[a-z0-9._-]{1,30}$')
_RE_FILTRO = re.compile(r'^[A-Za-z0-9_]{1,40}$')
TEXTO_CHAT_MAX = 1000
_CACHE_TEMPLATES = {'quando': 0.0, 'dados': None}
TEMPLATES_CACHE_S = 600
TEMPLATES_FORCAR_S = 60


# o que o painel do Operacional usa (conferir envios, responder pergunta e conversa); templates continuam só no painel
# do servidor
ROTAS_OPERACIONAL = {'interno_saude', 'interno_eventos', 'interno_midia', 'interno_conversas', 'interno_conversa',
                     'interno_enviar', 'interno_perguntas', 'interno_resposta'}
# bots BOT_PROGRAMACAO, BOT_DESLOCAMENTO e BOT_VIAGEM (WPP_BOTS_TOKEN): só avisam os envios, não leem nada; e só eles avisam
ROTAS_BOTS = {'interno_envios'}
_TOKENS = (('painel', 'painel_token'), ('operacional', 'operacional_token'), ('bots', 'bots_token'))


def _erro(msg, status):
    return jsonify(erro=msg), status


def _cliente_api(enviado):
    """'painel', 'operacional' ou 'bots' conforme o token enviado; None se não bate com nenhum token ligado (32+)."""
    achado = None
    for nome, chave in _TOKENS:
        token = CONFIG[chave]
        # compara com todos sempre (mesmo tempo) e só vale token ligado
        if hmac.compare_digest(enviado.encode(), token.encode()) and len(token) >= TOKEN_MIN and not achado:
            achado = nome
    return achado


@app.before_request
def _proteger_interno():
    if not request.path.startswith('/interno'):
        return None
    if any(request.headers.get(h) for h in _CABECALHOS_PROXY) or request.remote_addr not in ('127.0.0.1', '::1'):
        return Response('não encontrado', status=404, mimetype='text/plain')
    if all(len(CONFIG[chave]) < TOKEN_MIN for _, chave in _TOKENS):
        return _erro('API interna desligada: defina WPP_PAINEL_TOKEN (32+ caracteres) no .env do serviço.', 503)
    cliente = _cliente_api(request.headers.get('X-Painel-Token', ''))
    if not cliente:
        log.warning('API interna: token inválido')
        return _erro('token inválido', 401)
    if cliente == 'operacional' and request.endpoint not in ROTAS_OPERACIONAL:
        return _erro('rota não liberada para o painel do Operacional', 403)
    if (cliente == 'bots') != (request.endpoint in ROTAS_BOTS):
        return _erro('rota não liberada para este token', 403)
    g.cliente_api = cliente
    return None


def _iso(v):
    return v.isoformat(timespec='seconds') if isinstance(v, (datetime, date)) else v


@app.get('/interno/saude')
def interno_saude():
    with _estado_lock:
        estado = dict(ESTADO)
    try:
        resumo = registro.resumo(24)
    except sqlite3.Error as erro:
        resumo = {'erro': f'registro local: {erro}'}
    return jsonify(servico=estado, eventos_24h=resumo, modo_validacao=CONFIG['validacao'], dry_run=CONFIG['dry_run'],
                   intervalo_envio=CONFIG['intervalo'], tratadores=ROTEADOR.nomes(),
                   api_templates=bool(CONFIG['waba_id']),
                   templates_pergunta={'hora': CONFIG['template_hora'] or None, '3h': CONFIG['template_3h'] or None,
                                       'antigo': CONFIG['template'],
                                       'pergunta': CONFIG['template_pergunta'] or None,
                                       'pergunta_3h': CONFIG['template_pergunta_3h'] or None,
                                       'lembrete': CONFIG['template_lembrete'] or None,
                                       'lembrete_3h': CONFIG['template_lembrete_3h'] or None,
                                       'em_uso': templates_em_uso(),
                                       'lembrete_2h_minutos': CONFIG['lembrete_2h_min'],
                                       'lembrete_3h_antes_minutos': CONFIG['lembrete_3h_antes']},
                   agora=datetime.now().isoformat(timespec='seconds'))


@app.get('/interno/eventos')
def interno_eventos():
    a = request.args
    filtros = {}
    for k in ('categoria', 'tipo', 'handler'):
        v = (a.get(k) or '').strip()
        if v:
            if not _RE_FILTRO.match(v):
                return _erro(f'filtro {k} inválido', 400)
            filtros[k] = v
    for k in ('desde', 'ate'):
        v = (a.get(k) or '').strip()
        if v:
            if not _RE_DIA.match(v):
                return _erro(f'{k}: use AAAA-MM-DD', 400)
            try:
                date.fromisoformat(v)
            except ValueError:
                return _erro(f'{k}: data inválida', 400)
            filtros[k] = v
    final = re.sub(r'\D', '', a.get('telefone_final') or '')
    if final:
        filtros['telefone_final'] = final[-4:]
    try:
        lista = registro.listar(antes_id=a.get('antes_id', type=int), limite=a.get('limite', 100, type=int), **filtros)
        valores = registro.valores()
    except sqlite3.Error as erro:
        return _erro(f'registro local: {erro}', 503)
    return jsonify(eventos=[_evento_publico(ev) for ev in lista], valores=valores, limite=eventos.LIMITE_LISTA)


def _final(tel):
    num = re.sub(r'\D', '', tel or '')
    return num[-4:] if num else None


def _evento_publico(ev):
    """Evento como sai para o painel: o telefone completo nunca sai do serviço, nem o id da mídia na Meta."""
    ev['telefone_final'] = _final(ev.pop('telefone', None))
    # o wamid da Meta ("wamid.HBgN" + base64) leva o telefone completo dentro: sai só o fim (id da mensagem)
    for campo in ('wamid', 'contexto'):
        ev[campo] = ev[campo][-12:] if ev.get(campo) else None
    ev['tem_midia'] = bool(ev.pop('midia_id', None))
    ev['midia_baixada'] = bool(ev.pop('midia_arquivo', None))
    return _com_texto_bot(ev)


def _com_texto_bot(ev):
    """Envio avisado por bot: parâmetros como lista e, se o aviso chegou antes de o serviço conhecer o template, o
    texto montado agora com o corpo dele (do cache; sem o corpo, o painel mostra os parâmetros)."""
    if not ev or not ev.get('template'):
        return ev
    try:
        p = json.loads(ev.get('parametros') or '{}')
    except ValueError:
        p = {}
    ev['parametros'] = {'cabecalho': p.get('cabecalho') or [], 'corpo': p.get('corpo') or []}
    if not ev.get('texto'):
        ev['texto'] = _texto_template(ev['template'], ev['parametros']['cabecalho'], ev['parametros']['corpo'])
    return ev


@app.get('/interno/midia/<int:id_evento>')
def interno_midia(id_evento):
    """Arquivo de uma mensagem recebida. Se ainda não foi baixado (ou o download falhou), tenta agora."""
    try:
        m = registro.midia(id_evento)
        caminho = baixar_midia(id_evento) if m else None
    except sqlite3.Error as erro:
        return _erro(f'registro local: {erro}', 503)
    if not m:
        return _erro('mensagem sem arquivo', 404)
    if not caminho:
        erro = (registro.midia(id_evento) or {}).get('midia_erro') or 'download falhou'
        return _erro(f'Não foi possível baixar o arquivo da Meta: {erro}', 502)
    return send_file(caminho, mimetype=_mime(m['midia_mime']), max_age=0, conditional=True)


@app.get('/interno/conversas')
def interno_conversas():
    try:
        lista = registro.conversas(request.args.get('limite', 100, type=int))
    except sqlite3.Error as erro:
        return _erro(f'registro local: {erro}', 503)
    for c in lista:
        c['telefone_final'] = _final(c.pop('telefone'))
        _com_texto_bot(c['ultimo'])
    return jsonify(conversas=lista, agora=datetime.now().isoformat(timespec='seconds'))


@app.get('/interno/conversas/<int:id_conversa>')
def interno_conversa(id_conversa):
    try:
        c = registro.conversa(id_conversa, request.args.get('limite', eventos.LIMITE_CONVERSA, type=int))
    except sqlite3.Error as erro:
        return _erro(f'registro local: {erro}', 503)
    if not c:
        return _erro('conversa não encontrada (mais de 30 dias sem mensagens?)', 404)
    c['telefone_final'] = _final(c.pop('telefone'))
    c['eventos'] = [_evento_publico(ev) for ev in c['eventos']]
    return jsonify({**c, 'agora': datetime.now().isoformat(timespec='seconds'), 'pode_enviar': not CONFIG['dry_run']})


@app.post('/interno/conversas/<int:id_conversa>/mensagens')
def interno_enviar(id_conversa):
    """Texto escrito no chat do painel. A Meta só aceita texto livre até 24 h depois da última mensagem do contato."""
    d = request.get_json(silent=True) or {}
    texto = str(d.get('texto') or '').strip()
    usuario = str(d.get('usuario') or '').strip().lower()
    if not texto or len(texto) > TEXTO_CHAT_MAX or not _RE_USUARIO.match(usuario):
        return _erro(f'pedido inválido (texto de 1 a {TEXTO_CHAT_MAX} caracteres e usuário do painel)', 400)
    if CONFIG['dry_run']:
        return _erro('Instância de teste (DRY_RUN): não manda mensagens.', 409)
    try:
        c = registro.conversa(id_conversa, limite=1)
    except sqlite3.Error as erro:
        return _erro(f'registro local: {erro}', 503)
    if not c:
        return _erro('conversa não encontrada', 404)
    if not c['janela_aberta']:
        return _erro('Fora da janela de 24 h: o WhatsApp só deixa responder em texto até 24 h depois da última '
                     'mensagem do contato. Espere ele escrever de novo ou ligue.', 409)
    try:
        wamid = cliente_whatsapp().enviar_texto(c['telefone'], texto)
    except whatsapp.ErroEnvio as erro:
        _registrar(registro.envio, 'chat', 'texto', c['telefone'], texto=texto, resultado='FALHA', erro=erro,
                   usuario=usuario)
        log.warning('Chat: mensagem de %s para %s não enviada: %s', usuario, whatsapp.mascarar(c['telefone']), erro)
        return _erro(f'A Meta recusou o envio: {erro}', 502)
    try:
        id_evento = registro.envio('chat', 'texto', c['telefone'], wamid=wamid, texto=texto, usuario=usuario)
    except sqlite3.Error as erro:  # a mensagem saiu; só não ficou no registro local
        log.error('Chat: mensagem enviada mas não registrada: %s', erro)
        id_evento = None
    log.info('Chat: %s (%s) respondeu %s (conversa %s)', usuario, g.cliente_api, whatsapp.mascarar(c['telefone']),
             id_conversa)
    return jsonify(ok=True, id=id_evento)


@app.get('/interno/perguntas')
def interno_perguntas():
    horas = min(max(request.args.get('horas', 24, type=int), 1), 720)
    try:
        linhas = banco.perguntas_abertas(horas)
    except banco.ErroBanco as erro:
        return _erro(str(erro), 503)
    return jsonify(perguntas=[{k: _iso(v) for k, v in l.items()} for l in linhas], horas=horas)


@app.post('/interno/perguntas/<int:id_pergunta>/resposta')
def interno_resposta(id_pergunta):
    """Resposta registrada à mão no painel (o motorista avisou por telefone). Quem decide se vale é a SP: o RESULTADO
    volta como veio (REGISTRADA, JA_RESPONDIDA, EXPIRADA, PRAZO_ENCERRADO — passou o prazo da pergunta das 3 h da
    visita —, NAO_ENCONTRADA, INVALIDA), com as colunas novas (HORA, PRAZO_RESPOSTA) quando o banco mandar."""
    d = request.get_json(silent=True) or {}
    resposta = str(d.get('resposta') or '').upper()
    usuario = str(d.get('usuario') or '').strip().lower()
    if resposta not in ('SIM', 'NAO') or not _RE_USUARIO.match(usuario) or id_pergunta <= 0:
        return _erro('pedido inválido (resposta SIM/NAO e usuário do painel)', 400)
    texto = f'{g.cliente_api}: {usuario}'  # 'painel: joao' ou 'operacional: ana' (quem registrou e de onde)
    try:
        r = banco.registrar_resposta(resposta, 'PAINEL', id_pergunta=id_pergunta, texto=texto)
    except banco.ErroBanco as erro:
        return _erro(str(erro), 503)
    resultado = r.get('RESULTADO') or '?'
    _registrar(registro.painel, 'pergunta_prazo', 'resposta_manual', f'PERG:{id_pergunta}:{resposta}', texto, resultado)
    log.info('Resposta %s da pergunta %s%s pelo %s (%s): %s', resposta, id_pergunta, _hora_log(r), g.cliente_api,
             usuario, resultado)
    if resultado == 'REGISTRADA':
        _contar('respostas')
    return jsonify({k: _iso(v) for k, v in r.items()})


def _ler_templates():
    """Busca a lista na Meta e guarda no cache. Erro = whatsapp.ErroEnvio."""
    lista = cliente_whatsapp().listar_templates(CONFIG['waba_id'])
    _CACHE_TEMPLATES.update(quando=time.monotonic(), dados={'templates': lista,
                                                            'lido_em': datetime.now().isoformat(timespec='seconds')})


_templates_lendo = threading.Lock()


def _ler_templates_em_segundo_plano():
    if not _templates_lendo.acquire(blocking=False):  # já tem uma leitura em andamento
        return

    def ler():
        try:
            _ler_templates()
        except whatsapp.ErroEnvio as erro:
            log.warning('Templates da Meta não lidos (texto das mensagens dos bots fica só com os campos): %s', erro)
        finally:
            _templates_lendo.release()
    threading.Thread(target=ler, name='templates', daemon=True).start()


def _texto_template(nome, params_cabecalho, params_corpo):
    """Texto do template com os parâmetros, pelo cache (nunca espera a Meta: se o cache está vazio ou velho, pede
    uma leitura em segundo plano e a próxima consulta já monta). None se o corpo não é conhecido."""
    dados = _CACHE_TEMPLATES['dados']
    if CONFIG['waba_id'] and (dados is None or time.monotonic() - _CACHE_TEMPLATES['quando'] > TEMPLATES_CACHE_S):
        _ler_templates_em_segundo_plano()
    achados = [t for t in (dados or {}).get('templates') or [] if t.get('nome') == nome and t.get('corpo')]
    t = next((t for t in achados if t.get('idioma') == CONFIG['idioma']), achados[0] if achados else None)
    return whatsapp.montar_template(t.get('cabecalho'), t.get('corpo'), params_cabecalho, params_corpo) if t else None


@app.get('/interno/templates')
def interno_templates():
    if not CONFIG['waba_id']:
        return _erro('Defina WHATSAPP_WABA_ID (ID da conta do WhatsApp Business) no .env do serviço.', 503)
    idade = time.monotonic() - _CACHE_TEMPLATES['quando']
    # "Atualizar" na tela fura o cache, mas no máximo 1 vez por minuto (o token é o mesmo dos bots)
    if _CACHE_TEMPLATES['dados'] is None or idade > TEMPLATES_CACHE_S \
            or (request.args.get('forcar') == '1' and idade > TEMPLATES_FORCAR_S):
        try:
            _ler_templates()
        except whatsapp.ErroEnvio as erro:
            return _erro(f'Meta: {erro}', 502)
    return jsonify(_CACHE_TEMPLATES['dados'])


# ---------------------------------------------------------------- aviso de envio dos bots (WPP_BOTS_TOKEN)

_RE_ID_AVISO = re.compile(r'^[A-Za-z0-9-]{8,64}$')
_RE_WAMID = re.compile(r'^wamid\.[A-Za-z0-9+/=_-]{8,200}$')
_RE_TEMPLATE = re.compile(r'^[a-z0-9_]{1,100}$')
_DESTINATARIOS = ('motorista', 'operacional')
PARAMETROS_MAX = 20
PARAMETRO_MAX = 1024  # a Meta aceita até 1024 caracteres por parâmetro do corpo


def _texto_curto(v, maximo):
    v = ' '.join(str(v or '').split())  # sem quebras de linha nem espaços em excesso
    return v[:maximo] or None


def _lista_textos(v):
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > PARAMETROS_MAX:
        raise ValueError(f'parâmetros: lista de até {PARAMETROS_MAX} textos')
    return [str(x if x is not None else '')[:PARAMETRO_MAX] for x in v]


def _quando_do_bot(v):
    """Hora do envio no bot (o aviso pode chegar minutos depois, numa nova tentativa); fora do razoável = agora."""
    try:
        q = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    if q.tzinfo is not None:
        return None
    agora = datetime.now()
    return q.isoformat(timespec='seconds') if agora - timedelta(hours=1) <= q <= agora + timedelta(minutes=5) else None


def _aviso_valido(d):
    """Corpo do POST /interno/envios conferido e limpo. ValueError com o motivo se não serve."""
    if not isinstance(d, dict):
        raise ValueError('corpo JSON esperado')
    bot = str(d.get('bot') or '')
    if bot not in eventos.BOTS:
        raise ValueError(f"bot: um de {', '.join(eventos.BOTS)}")
    id_aviso = str(d.get('id_aviso') or '')
    if not _RE_ID_AVISO.match(id_aviso):
        raise ValueError('id_aviso: 8 a 64 letras, números ou hífen')
    resultado = str(d.get('resultado') or 'ENVIADA').upper()
    if resultado not in ('ENVIADA', 'FALHA'):
        raise ValueError('resultado: ENVIADA ou FALHA')
    wamid = str(d.get('wamid') or '') or None
    if wamid and not _RE_WAMID.match(wamid):
        raise ValueError('wamid inválido')
    template = str(d.get('template') or '')
    if not _RE_TEMPLATE.match(template):
        raise ValueError('template: nome do modelo na Meta')
    destinatario = str(d.get('destinatario') or 'motorista')
    if destinatario not in _DESTINATARIOS:
        raise ValueError('destinatario: motorista ou operacional')
    telefone = whatsapp.normalizar_telefone(d.get('telefone'))
    if not telefone and resultado == 'ENVIADA':
        raise ValueError('telefone inválido')
    cabecalho, corpo = _lista_textos(d.get('cabecalho')), _lista_textos(d.get('parametros'))
    return {'id_aviso': id_aviso, 'bot': bot, 'wamid': wamid, 'resultado': resultado,
            'erro': _texto_curto(d.get('erro'), 500) if resultado == 'FALHA' else None,
            'telefone': telefone or None, 'template': template, 'destinatario': destinatario,
            'parametros': json.dumps({'cabecalho': cabecalho, 'corpo': corpo}, ensure_ascii=False),
            'texto': _texto_template(template, cabecalho, corpo),
            'nome': _texto_curto(d.get('nome'), 100), 'codigo': _texto_curto(d.get('codigo'), 20),
            'placa': _texto_curto(d.get('placa'), 40), 'referencia': _texto_curto(d.get('referencia'), 100),
            'quando': _quando_do_bot(d.get('quando'))}


@app.post('/interno/envios')
def interno_envios():
    """Um bot avisa uma mensagem que mandou (ou tentou mandar) direto pela Meta: template, parâmetros, motorista,
    placa e referência. O bot nunca espera por isso: avisa em segundo plano e tenta de novo (mesmo id_aviso)."""
    try:
        aviso = _aviso_valido(request.get_json(silent=True))
    except ValueError as erro:
        return _erro(f'aviso inválido: {erro}', 400)
    try:
        novo = registro.envio_bot(aviso)
    except sqlite3.Error as erro:
        return _erro(f'registro local: {erro}', 503)
    if novo and aviso['resultado'] == 'FALHA':
        log.warning('Bot %s não conseguiu mandar %s para %s: %s', aviso['bot'], aviso['template'],
                    whatsapp.mascarar(aviso['telefone']), aviso['erro'])
    return jsonify(ok=True, novo=novo), 201 if novo else 200


# ---------------------------------------------------------------- início

def conferir_config():
    faltando = [k for k in ('WHATSAPP_TOKEN', 'WHATSAPP_PHONE_ID', 'WHATSAPP_APP_SECRET', 'WHATSAPP_VERIFY_TOKEN',
                            'DB_SERVER', 'DB_DATABASE') if not os.environ.get(k)]
    if CONFIG['validacao'] and not CONFIG['telefone_validacao']:
        faltando.append('WA_TELEFONE_VALIDACAO (obrigatório com MODO_VALIDACAO=1)')
    return faltando


def templates_em_uso():
    """Template que cada envio usa agora, pela precedência (None = não sai)."""
    c = CONFIG
    return {'1h/2h': c['template_pergunta'] or c['template_hora'] or None,
            '3h': c['template_pergunta_3h'] or c['template_3h'] or c['template'],
            'lembrete_2h': c['template_lembrete'] or None, 'lembrete_3h': c['template_lembrete_3h'] or None}


def descrever_templates():
    """Para o log de início: quais templates a pergunta e o lembrete usam (só nomes, nada secreto)."""
    c, u = CONFIG, templates_em_uso()
    if c['template_pergunta']:
        hora = f"{u['1h/2h']} (curto)"
    else:
        hora = f"{u['1h/2h']} (com placa e horas)" if u['1h/2h'] else 'NÃO CONFIGURADO (perguntas de 1h/2h falham)'
    tres = u['3h'] + (' (curto)' if c['template_pergunta_3h'] else ' (com placa e horas)' if c['template_3h']
                      else ' (antigo)')
    l2 = f"{u['lembrete_2h']} ({c['lembrete_2h_min']} min depois do envio)" if u['lembrete_2h'] else 'desligado'
    l3 = (f"{u['lembrete_3h']} ({c['lembrete_3h_antes']} min antes do fim do prazo)" if u['lembrete_3h']
          else 'desligado')
    return f'1h/2h = {hora}; 3h = {tres}; lembrete 2h = {l2}; lembrete 3h = {l3}'


def enviar_teste(hora=3, lembrete=False):
    """Pergunta (ou lembrete) de exemplo para WA_TELEFONE_VALIDACAO, com o template que o serviço usaria."""
    if not CONFIG['telefone_validacao']:
        sys.exit('Defina WA_TELEFONE_VALIDACAO no .env.')
    prazo = 15 if hora == 3 else 30  # como o banco novo manda
    tipo = 'Lembrete' if lembrete else 'Pergunta'
    try:
        if lembrete:
            wamid = cliente_whatsapp().enviar_lembrete(CONFIG['telefone_validacao'], 0, 'Teste', 'CLIENTE DE TESTE',
                                                       'descarga', hora=hora, minutos_restantes=CONFIG['lembrete_3h_antes'])
        else:
            wamid = cliente_whatsapp().enviar_pergunta(CONFIG['telefone_validacao'], 0, 'Teste', 'ABC-1D23',
                                                       'CLIENTE DE TESTE', 'descarga', hora=hora, prazo=prazo)
    except whatsapp.TemplateNaoConfigurado as erro:
        sys.exit(f'Falhou: {erro} (veja as chaves WHATSAPP_TEMPLATE_* no .env e no README).')
    except whatsapp.ErroEnvio as erro:
        sys.exit(f'Falhou: {erro}')
    print(f'{tipo} de {hora}h enviado(a) para {whatsapp.mascarar(CONFIG["telefone_validacao"])} (id {wamid}). '
          'Tocar no botão não grava nada (a pergunta 0 não existe); com o serviço no ar, a resposta aparece no log.')


USO_TESTE = 'Uso: python app.py enviar-teste [1|2|3|lembrete-2|lembrete-3]'


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    if len(sys.argv) in (2, 3) and sys.argv[1] == 'enviar-teste':
        opcao = sys.argv[2] if len(sys.argv) == 3 else '3'
        if opcao not in ('1', '2', '3', 'lembrete-2', 'lembrete-3'):
            sys.exit(USO_TESTE)
        enviar_teste(int(opcao[-1]), lembrete=opcao.startswith('lembrete'))
        return
    if len(sys.argv) > 1:
        sys.exit(__doc__)
    log.info('Configuração lida de: %s', ', '.join(ARQUIVOS_ENV) or 'nenhum arquivo (só variáveis do processo)')
    faltando = conferir_config()
    if faltando:
        sys.exit('Falta no .env: ' + ', '.join(faltando))
    from waitress import serve
    host = os.environ.get('HOST', '127.0.0.1')
    porta = int(os.environ.get('PORT', PORTA_PADRAO))
    try:  # o que ficou 'processando' na execução anterior (caiu no meio) volta a valer na próxima entrega da Meta
        n = registro.liberar_interrompidas()
        if n:
            log.warning('%d mensagem(ns) interrompida(s) no último encerramento: tratadas de novo na próxima entrega', n)
    except sqlite3.Error as erro:
        log.error('Registro local de eventos indisponível: %s', erro)
    parar = threading.Event()
    threading.Thread(target=_laco_envio, args=(parar,), name='envio', daemon=True).start()
    threading.Thread(target=_laco_midia, args=(parar,), name='midia', daemon=True).start()
    log.info('Gateway do WhatsApp em http://%s:%d (%s; envio a cada %d s)', host, porta,
             'DRY_RUN: não manda pergunta nenhuma' if CONFIG['dry_run']
             else 'VALIDAÇÃO: tudo vai para ' + whatsapp.mascarar(CONFIG['telefone_validacao']) if CONFIG['validacao']
             else 'PRODUÇÃO: perguntas vão para os motoristas', CONFIG['intervalo'])
    log.info('Registro de eventos em %s (%d dias); mídia em %s; API do painel %s', CONFIG['eventos_db'],
             CONFIG['retencao_dias'], CONFIG['midia_dir'],
             'ligada' if len(CONFIG['painel_token']) >= TOKEN_MIN else 'DESLIGADA (sem WPP_PAINEL_TOKEN)')
    log.info('Templates da pergunta: %s', descrever_templates())
    log.info('API do painel do Operacional %s', 'ligada' if len(CONFIG['operacional_token']) >= TOKEN_MIN
             else 'desligada (sem WPP_OPERACIONAL_TOKEN)')
    ligados = [CONFIG[c] for _, c in _TOKENS if len(CONFIG[c]) >= TOKEN_MIN]
    if len(set(ligados)) < len(ligados):
        log.error('WPP_PAINEL_TOKEN, WPP_OPERACIONAL_TOKEN e WPP_BOTS_TOKEN precisam ser diferentes: com valores '
                  'iguais, vale o primeiro e o outro cliente fica sem acesso (os bots recebem 403)')
    log.info('Aviso de envio dos bots %s', 'ligado' if len(CONFIG['bots_token']) >= TOKEN_MIN
             else 'desligado (sem WPP_BOTS_TOKEN)')
    try:
        serve(app, host=host, port=porta, threads=4, ident=None)
    finally:
        parar.set()


if __name__ == '__main__':
    main()
