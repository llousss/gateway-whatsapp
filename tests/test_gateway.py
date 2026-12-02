"""Registro de eventos, roteamento por prefixo e API interna do painel (fase 1 do gateway)."""
import hashlib
import hmac
import json
import sqlite3
from datetime import datetime, timedelta

import pytest

import app as servico
import banco
import roteador
import whatsapp

TOKEN = 'p' * 40


class ClienteFalso:
    def __init__(self):
        self.textos, self.perguntas = [], []

    def enviar_pergunta(self, telefone, id_pergunta, *resto, **kw):
        self.perguntas.append((telefone, id_pergunta))
        return f'wamid.p{id_pergunta}'

    def enviar_texto(self, telefone, texto):
        self.textos.append((telefone, texto))
        return 'wamid.conf'


@pytest.fixture
def falsos(monkeypatch):
    chamadas = {'resposta': [], 'envio': []}
    valor = {'r': {'RESULTADO': 'REGISTRADA', 'ID': 5, 'PLACA': 'ABC-1D23', 'TIPO_OPERACAO': 'DESCARGA',
                   'CLIENTE_NOME': 'CLIENTE ALFA', 'RESPOSTA': 'SIM'}}

    def resposta(*a, **k):
        chamadas['resposta'].append((a, k))
        return valor['r']
    monkeypatch.setattr(banco, 'registrar_resposta', resposta)
    monkeypatch.setattr(banco, 'registrar_envio', lambda *a, **k: chamadas['envio'].append((a, k)))
    monkeypatch.setattr(banco, 'perguntas_pendentes', lambda: [
        {'ID': 5, 'PLACA': 'ABC-1D23', 'TIPO_OPERACAO': 'DESCARGA', 'CLIENTE_NOME': 'CLIENTE ALFA', 'MOTORISTA_ID': 77,
         'NOME_MOTORISTA': 'JOSE', 'TELEFONE': '019988887777', 'TENTATIVAS': 0}])
    cliente = ClienteFalso()
    monkeypatch.setattr(servico, 'cliente_whatsapp', lambda: cliente)
    monkeypatch.setitem(servico.CONFIG, 'painel_token', TOKEN)
    servico._vistas.clear()
    return chamadas, valor, cliente


@pytest.fixture
def http():
    return servico.app.test_client()


def _post(http, dados):
    corpo = json.dumps(dados).encode()
    sig = 'sha256=' + hmac.new(b'segredo-teste', corpo, hashlib.sha256).hexdigest()
    return http.post('/webhook', data=corpo, content_type='application/json', headers={'X-Hub-Signature-256': sig})


def _webhook(mensagens=(), statuses=(), phone_id='111'):
    valor = {'metadata': {'phone_number_id': phone_id}}
    if mensagens:
        valor['messages'] = list(mensagens)
    if statuses:
        valor['statuses'] = list(statuses)
    return {'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': valor}]}]}


def _msg(wamid, tipo='text', de='5519900001111', **extra):
    m = {'from': de, 'id': wamid, 'type': tipo, 'timestamp': '1760000000'}
    if tipo == 'text':
        m['text'] = {'body': extra.pop('body', 'oi')}
    elif tipo == 'button':
        m['button'] = {'payload': extra.pop('payload'), 'text': 'Sim'}
    else:
        m[tipo] = extra.pop('conteudo', {})
    m.update(extra)
    return m


def _eventos(**filtros):
    return servico.registro.listar(**filtros)


# ---------------------------------------------------------------- roteamento

def test_botao_vai_para_pergunta_prazo_e_fica_registrado(http, falsos):
    chamadas, _, _ = falsos
    assert _post(http, _webhook([_msg('w1', 'button', payload='PERG:5:SIM')])).status_code == 200
    assert len(chamadas['resposta']) == 1
    ev = _eventos(categoria='mensagem')[0]
    assert (ev['handler'], ev['resultado'], ev['estado'], ev['tipo'], ev['payload']) == \
        ('pergunta_prazo', 'REGISTRADA', 'ok', 'BOTAO', 'PERG:5:SIM')
    conf = _eventos(categoria='envio')[0]  # a confirmação ao motorista também fica registrada
    assert conf['handler'] == 'pergunta_prazo' and conf['wamid'] == 'wamid.conf'


@pytest.mark.parametrize('msg', [
    _msg('c1', 'button', payload='PV:123:OK'),          # prefixo sem tratador (fase 2)
    _msg('c2', 'text', body='bom dia, tudo bem?'),       # texto que ninguém entende
    _msg('c3', 'image', conteudo={'caption': 'foto da nota'}),
    _msg('c4', 'button', payload='PERG:x:SIM'),          # prefixo do tratador, mas inválido
])
def test_sem_tratador_vai_para_caixa_de_entrada(http, falsos, msg):
    chamadas, _, cliente = falsos
    assert _post(http, _webhook([msg])).status_code == 200
    ev = _eventos(categoria='mensagem')[0]
    assert ev['handler'] is None and ev['resultado'] == roteador.CAIXA_ENTRADA and ev['estado'] == 'ok'
    assert chamadas['resposta'] == [] and cliente.textos == []


def test_texto_de_quem_nao_tem_pergunta_aberta_vai_para_caixa(http, falsos):
    chamadas, valor, cliente = falsos
    valor['r'] = {'RESULTADO': 'NAO_ENCONTRADA'}
    _post(http, _webhook([_msg('t1', body='sim')]))
    assert len(chamadas['resposta']) == 1 and cliente.textos == []
    assert _eventos(categoria='mensagem')[0]['resultado'] == roteador.CAIXA_ENTRADA


def test_novo_tratador_por_prefixo(http, falsos, monkeypatch):
    rot = roteador.Roteador()
    rot.registrar('pergunta_prazo', servico.tratar_pergunta_prazo, prefixos=('PERG:',), texto_livre=True)
    recebidos = []
    rot.registrar('prog_veiculo', lambda m: recebidos.append(m['payload']) or 'OK', prefixos=('PV:',))
    monkeypatch.setattr(servico, 'ROTEADOR', rot)
    _post(http, _webhook([_msg('p1', 'button', payload='PV:9:OK')]))
    assert recebidos == ['PV:9:OK']
    ev = _eventos(categoria='mensagem')[0]
    assert (ev['handler'], ev['resultado']) == ('prog_veiculo', 'OK')


def test_prefixo_em_conflito_ou_nome_repetido_e_recusado():
    rot = roteador.Roteador()
    rot.registrar('pergunta_prazo', lambda m: None, prefixos=('PERG:',))
    with pytest.raises(ValueError):
        rot.registrar('outro', lambda m: None, prefixos=('PERG:X',))
    with pytest.raises(ValueError):
        rot.registrar('pergunta_prazo', lambda m: None, prefixos=('PV:',))
    with pytest.raises(ValueError):
        rot.registrar('Nome Ruim', lambda m: None)


def test_texto_livre_tenta_os_tratadores_em_ordem():
    rot = roteador.Roteador()
    ordem = []
    rot.registrar('primeiro', lambda m: ordem.append(1), texto_livre=True)       # devolve None: não é com ele
    rot.registrar('segundo', lambda m: ordem.append(2) or 'OK', texto_livre=True)
    rot.registrar('so_botao', lambda m: ordem.append(3) or 'X', prefixos=('B:',))
    assert rot.rotear({'tipo': 'TEXTO', 'texto': 'oi'}) == ('segundo', 'OK') and ordem == [1, 2]


# ---------------------------------------------------------------- deduplicação e falhas

def test_dedup_vale_depois_de_reiniciar_o_servico(http, falsos):
    chamadas, _, _ = falsos
    _post(http, _webhook([_msg('d1', 'button', payload='PERG:5:SIM')]))
    servico._vistas.clear()  # como num reinício: só o registro local lembra
    _post(http, _webhook([_msg('d1', 'button', payload='PERG:5:SIM')]))
    assert len(chamadas['resposta']) == 1
    assert len(_eventos(categoria='mensagem')) == 1


def test_falha_no_registro_local_devolve_500_e_a_nova_entrega_e_tratada(http, falsos, monkeypatch):
    chamadas, _, _ = falsos
    original = servico.registro.reservar_mensagem

    def quebra(msg):
        raise sqlite3.OperationalError('database is locked')
    monkeypatch.setattr(servico.registro, 'reservar_mensagem', quebra)
    assert _post(http, _webhook([_msg('f1', 'button', payload='PERG:5:SIM')])).status_code == 500
    assert chamadas['resposta'] == [] and 'f1' not in servico._vistas
    monkeypatch.setattr(servico.registro, 'reservar_mensagem', original)
    assert _post(http, _webhook([_msg('f1', 'button', payload='PERG:5:SIM')])).status_code == 200
    assert len(chamadas['resposta']) == 1


def test_erro_no_banco_marca_erro_e_a_nova_entrega_reprocessa(http, falsos, monkeypatch):
    chamadas, _, _ = falsos
    ok = banco.registrar_resposta

    def quebra(*a, **k):
        raise banco.ErroBanco('sem conexão com o banco')
    monkeypatch.setattr(banco, 'registrar_resposta', quebra)
    assert _post(http, _webhook([_msg('e1', 'button', payload='PERG:5:SIM')])).status_code == 500
    ev = _eventos(categoria='mensagem')[0]
    assert (ev['estado'], ev['handler'], ev['resultado']) == ('erro', 'pergunta_prazo', 'ERRO')
    servico._vistas.clear()
    monkeypatch.setattr(banco, 'registrar_resposta', ok)
    assert _post(http, _webhook([_msg('e1', 'button', payload='PERG:5:SIM')])).status_code == 200
    ev = _eventos(categoria='mensagem')[0]
    assert (ev['estado'], ev['resultado'], ev['tentativas']) == ('ok', 'REGISTRADA', 2)


def test_status_registrados_com_origem_e_sem_repetir(http, falsos):
    _, _, cliente = falsos
    servico.enviar_pendentes(cliente)  # pergunta 5 → wamid.p5 registrado como envio do pergunta_prazo
    st = [{'id': 'wamid.p5', 'status': 'delivered', 'recipient_id': '5519900001111', 'timestamp': '1760000000'},
          {'id': 'wamid.BOT', 'status': 'read', 'recipient_id': '5519900002222'},
          {'id': 'wamid.BOT2', 'status': 'failed', 'errors': [{'code': 131026, 'title': 'Undeliverable'}]}]
    _post(http, _webhook(statuses=st))
    _post(http, _webhook(statuses=st))  # a Meta repete: não duplica
    lista = {e['wamid']: e for e in _eventos(categoria='status')}
    assert len(lista) == 3
    assert lista['wamid.p5']['origem'] == 'pergunta_prazo' and lista['wamid.BOT']['origem'] == 'outro'
    assert lista['wamid.BOT2']['erro'] == '131026 Undeliverable'
    assert servico.registro.resumo()['falhas_entrega'] == 1


def test_assinatura_recusada_conta_no_resumo(http, falsos):
    http.post('/webhook', data=b'{}', content_type='application/json', headers={'X-Hub-Signature-256': 'sha256=00'})
    http.post('/webhook', data=b'{}', content_type='application/json')
    assert servico.registro.resumo()['assinaturas_recusadas'] == 2
    assert _eventos() == []  # recusa não vira evento (um ataque não enche a tabela)


def test_mensagem_para_outro_numero_so_e_registrada(http, falsos):
    chamadas, _, _ = falsos
    _post(http, _webhook([_msg('o1', 'button', payload='PERG:5:SIM')], phone_id='999'))
    assert chamadas['resposta'] == []
    assert _eventos(categoria='mensagem')[0]['resultado'] == 'OUTRO_NUMERO'


def test_retencao_apaga_o_que_passou_do_prazo(falsos):
    reg = servico.registro
    reg.outro('teste')
    velho = (datetime.now() - timedelta(days=31)).isoformat(timespec='seconds')
    conn = sqlite3.connect(str(reg.caminho))
    with conn:
        conn.execute("INSERT INTO eventos (quando, categoria, tipo) VALUES (?, 'outro', 'velho')", (velho,))
        conn.execute('INSERT INTO recusas (minuto, n) VALUES (?, 3)', (velho[:16],))
    conn.close()
    assert reg.limpar() == 1
    assert [e['tipo'] for e in reg.listar()] == ['teste'] and reg.resumo(24 * 40)['assinaturas_recusadas'] == 0


# ---------------------------------------------------------------- API interna

def _get(http, caminho, token=TOKEN, **headers):
    if token is not None:
        headers['X-Painel-Token'] = token
    return http.get(caminho, headers=headers)


@pytest.mark.parametrize('cabecalho', ['Cf-Connecting-Ip', 'X-Forwarded-For', 'Cf-Ray', 'Forwarded'])
def test_api_interna_recusa_o_que_vem_pelo_tunel_mesmo_com_token(http, falsos, cabecalho):
    for caminho in ('/interno/saude', '/interno/eventos', '/interno/perguntas', '/interno/templates'):
        assert _get(http, caminho, **{cabecalho: '1.2.3.4'}).status_code == 404
    r = http.post('/interno/perguntas/5/resposta', json={'resposta': 'SIM', 'usuario': 'x'},
                  headers={'X-Painel-Token': TOKEN, cabecalho: '1.2.3.4'})
    assert r.status_code == 404 and falsos[0]['resposta'] == []


def test_api_interna_recusa_quem_nao_e_da_propria_maquina(http, falsos):
    r = http.get('/interno/saude', headers={'X-Painel-Token': TOKEN}, environ_base={'REMOTE_ADDR': '203.0.113.50'})
    assert r.status_code == 404


def test_api_interna_exige_token(http, falsos, monkeypatch):
    assert _get(http, '/interno/saude', token=None).status_code == 401
    assert _get(http, '/interno/saude', token='errado').status_code == 401
    r = http.post('/interno/perguntas/5/resposta', json={'resposta': 'SIM', 'usuario': 'x'})
    assert r.status_code == 401 and falsos[0]['resposta'] == []
    monkeypatch.setitem(servico.CONFIG, 'painel_token', 'curto')  # token fraco: API desligada
    assert _get(http, '/interno/saude', token='curto').status_code == 503
    monkeypatch.setitem(servico.CONFIG, 'painel_token', '')
    assert _get(http, '/interno/saude', token='').status_code == 503


def test_api_interna_saude(http, falsos):
    _post(http, _webhook([_msg('s1', body='bom dia')]))
    d = _get(http, '/interno/saude').get_json()
    assert d['modo_validacao'] is True and d['tratadores'] == ['pergunta_prazo']
    assert d['eventos_24h']['mensagens'] == 1 and d['eventos_24h']['caixa_entrada'] == 1
    assert d['eventos_24h']['ultima_mensagem'] and 'inicio' in d['servico']
    texto = json.dumps(d)
    assert 'token-teste' not in texto and 'segredo-teste' not in texto and TOKEN not in texto


def test_api_interna_eventos_so_com_final_do_telefone_e_filtros(http, falsos):
    _post(http, _webhook([_msg('a1', 'button', payload='PERG:5:SIM'), _msg('a2', body='bom dia')]))
    d = _get(http, '/interno/eventos').get_json()
    assert all('telefone' not in e for e in d['eventos'])
    assert '5519900001111' not in json.dumps(d) and {e['telefone_final'] for e in d['eventos']} == {'1111'}
    caixa = _get(http, '/interno/eventos?handler=caixa').get_json()['eventos']
    assert [e['wamid'] for e in caixa] == ['a2']
    hoje = datetime.now().date().isoformat()
    assert len(_get(http, f'/interno/eventos?categoria=mensagem&desde={hoje}&ate={hoje}').get_json()['eventos']) == 2
    assert _get(http, '/interno/eventos?categoria=mensagem&desde=2000-01-01&ate=2000-01-02').get_json()['eventos'] == []
    assert _get(http, '/interno/eventos?desde=ontem').status_code == 400
    assert _get(http, "/interno/eventos?handler=x' OR 1=1--").status_code == 400
    assert 'pergunta_prazo' in _get(http, '/interno/eventos').get_json()['valores']['handlers']


def test_api_interna_perguntas_abertas(http, falsos, monkeypatch):
    pedidos = []

    def abertas(horas):
        pedidos.append(horas)
        return [{'ID': 7, 'DATINC': datetime(2026, 10, 20, 3, 0), 'TELEFONE_FINAL': '7777', 'PODE_RESPONDER_PAINEL': True}]
    monkeypatch.setattr(banco, 'perguntas_abertas', abertas)
    d = _get(http, '/interno/perguntas?horas=9999').get_json()
    assert pedidos == [720] and d['perguntas'][0]['DATINC'] == '2026-10-20T03:00:00'

    def fora(horas):
        raise banco.ErroBanco('sem conexão com o banco')
    monkeypatch.setattr(banco, 'perguntas_abertas', fora)
    assert _get(http, '/interno/perguntas').status_code == 503


def test_api_interna_resposta_manual_usa_a_sp_com_origem_painel(http, falsos):
    chamadas, _, cliente = falsos
    r = http.post('/interno/perguntas/5/resposta', json={'resposta': 'nao', 'usuario': 'joao'},
                  headers={'X-Painel-Token': TOKEN})
    assert r.status_code == 200 and r.get_json()['RESULTADO'] == 'REGISTRADA'
    (args, kwargs), = chamadas['resposta']
    assert args == ('NAO', 'PAINEL') and kwargs['id_pergunta'] == 5 and kwargs['texto'] == 'painel: joao'
    assert kwargs.get('telefone_chave') is None
    assert cliente.textos == []  # nada vai para o motorista
    ev = _eventos(categoria='painel')[0]
    assert (ev['handler'], ev['resultado'], ev['payload']) == ('pergunta_prazo', 'REGISTRADA', 'PERG:5:NAO')


@pytest.mark.parametrize('corpo', [{'resposta': 'TALVEZ', 'usuario': 'joao'}, {'resposta': 'SIM'},
                                   {'resposta': 'SIM', 'usuario': 'Robert"); DROP'}])
def test_api_interna_resposta_manual_invalida(http, falsos, corpo):
    r = http.post('/interno/perguntas/5/resposta', json=corpo, headers={'X-Painel-Token': TOKEN})
    assert r.status_code == 400 and falsos[0]['resposta'] == []


def test_api_interna_templates(http, falsos, monkeypatch):
    assert _get(http, '/interno/templates').status_code == 503  # sem WHATSAPP_WABA_ID
    monkeypatch.setitem(servico.CONFIG, 'waba_id', '123456789')
    servico._CACHE_TEMPLATES.update(quando=0.0, dados=None)
    lidos = []

    def listar(waba):
        lidos.append(waba)
        return [{'nome': 'alerta_tempo_cliente', 'categoria': 'UTILITY', 'status': 'APPROVED', 'idioma': 'pt_BR'}]
    monkeypatch.setattr(falsos[2], 'listar_templates', listar, raising=False)
    assert _get(http, '/interno/templates').get_json()['templates'][0]['status'] == 'APPROVED'
    _get(http, '/interno/templates')
    assert lidos == ['123456789']  # o segundo pedido veio do cache


# ---------------------------------------------------------------- whatsapp.py

def test_itens_do_webhook_le_mensagens_status_e_outros():
    dados = _webhook([_msg('i1', 'image', conteudo={'caption': 'nota'}),
                      {'from': '1', 'id': 'i2', 'type': 'interactive',
                       'interactive': {'type': 'list_reply', 'list_reply': {'id': 'PV:1', 'title': 'Ok'}}}],
                     statuses=[{'id': 'x', 'status': 'sent', 'recipient_id': '55'}])
    dados['entry'][0]['changes'].append({'field': 'message_template_status_update', 'value': {}})
    itens = whatsapp.itens_do_webhook(dados, '111')
    assert [(m['wamid'], m['tipo'], m['payload'], m['texto']) for m in itens['mensagens']] == [
        ('i1', 'image', None, 'nota'), ('i2', 'LISTA', 'PV:1', 'Ok')]
    assert itens['mensagens'][0]['quando_meta'] and itens['status'][0]['status'] == 'sent'
    assert itens['outros'] == [{'campo': 'message_template_status_update'}]
    assert whatsapp.itens_do_webhook('lixo', '111') == {'mensagens': [], 'status': [], 'outros': []}


class _Resp:
    def __init__(self, status, dados):
        self.status_code, self._dados = status, dados

    def json(self):
        return self._dados


def test_listar_templates_segue_paginas_so_da_graph():
    pagina2 = whatsapp.GRAPH + '/123456/message_templates?after=abc'
    respostas = [_Resp(200, {'data': [{'name': 'a', 'category': 'UTILITY', 'status': 'APPROVED', 'language': 'pt_BR'}],
                             'paging': {'next': pagina2}}),
                 _Resp(200, {'data': [{'name': 'b', 'category': 'MARKETING', 'status': 'PAUSED', 'language': 'pt_BR'}],
                             'paging': {'next': 'https://evil.example/x'}})]
    urls = []

    class Sessao:
        def get(self, url, params=None, timeout=None, headers=None):
            urls.append(url)
            return respostas.pop(0)
    cli = whatsapp.Cliente('tok', '111', 'x', sessao=Sessao())
    assert [t['nome'] for t in cli.listar_templates('123456')] == ['a', 'b']
    assert urls == [whatsapp.GRAPH + '/123456/message_templates', pagina2]
    with pytest.raises(whatsapp.ErroEnvio):
        cli.listar_templates('')


def test_dry_run_nao_manda_pergunta(falsos, monkeypatch):
    _, _, cliente = falsos
    monkeypatch.setitem(servico.CONFIG, 'dry_run', True)
    monkeypatch.setitem(servico.CONFIG, 'intervalo', 0)

    class Parar:
        voltas = 0

        def is_set(self):
            return self.voltas >= 2

        def wait(self, s):
            self.voltas += 1
    servico._laco_envio(Parar())
    assert cliente.perguntas == []


def test_mensagem_interrompida_por_reinicio_e_tratada_na_proxima_entrega(http, falsos):
    chamadas, _, _ = falsos
    msg = whatsapp.itens_do_webhook(_webhook([_msg('r1', 'button', payload='PERG:5:SIM')]), '111')['mensagens'][0]
    assert servico.registro.reservar_mensagem(msg)  # processo caiu aqui, antes de tratar
    assert _post(http, _webhook([_msg('r1', 'button', payload='PERG:5:SIM')])).status_code == 200
    assert chamadas['resposta'] == []  # ainda 'processando' (há menos de 10 min): ignorada
    servico._vistas.clear()
    assert servico.registro.liberar_interrompidas() == 1  # na subida do serviço
    _post(http, _webhook([_msg('r1', 'button', payload='PERG:5:SIM')]))
    assert len(chamadas['resposta']) == 1 and _eventos(categoria='mensagem')[0]['estado'] == 'ok'


def test_falha_no_texto_livre_registra_o_tratador(http, falsos, monkeypatch):
    def quebra(*a, **k):
        raise banco.ErroBanco('sem conexão com o banco')
    monkeypatch.setattr(banco, 'registrar_resposta', quebra)
    assert _post(http, _webhook([_msg('x1', body='sim')])).status_code == 500
    ev = _eventos(categoria='mensagem')[0]
    assert (ev['estado'], ev['handler']) == ('erro', 'pergunta_prazo')


def test_api_interna_nao_devolve_o_wamid_inteiro(http, falsos):
    import base64
    wamid = 'wamid.' + base64.b64encode(b'\x1c\x18\r5519900001111\x15\x02\x00\x12\x18 ABCDEF0123456789').decode()
    _post(http, _webhook([_msg(wamid, body='bom dia', context={'id': wamid})]))
    texto = json.dumps(_get(http, '/interno/eventos').get_json())
    assert wamid not in texto and base64.b64encode(b'5519900001111').decode()[:8] not in texto
    assert 'HBgN' not in texto


def test_nome_do_perfil_do_whatsapp_fica_registrado_e_vale_para_os_status(http, falsos):
    dados = _webhook([_msg('n1', body='bom dia', de='5519900002222')])
    dados['entry'][0]['changes'][0]['value']['contacts'] = [{'wa_id': '5519900002222', 'profile': {'name': '  Zé   da Silva 🚛 '}}]
    _post(http, dados)
    _post(http, _webhook(statuses=[{'id': 'wamid.B1', 'status': 'delivered', 'recipient_id': '5519900002222'},
                                   {'id': 'wamid.B2', 'status': 'read', 'recipient_id': '5519900003333'}]))
    lista = _get(http, '/interno/eventos').get_json()['eventos']
    por_wamid = {e['wamid']: e['nome_perfil'] for e in lista}
    assert por_wamid['n1'] == 'Zé da Silva 🚛'
    assert por_wamid['wamid.B1'] == 'Zé da Silva 🚛'   # status para quem já escreveu: o último nome conhecido
    assert por_wamid['wamid.B2'] is None


def test_banco_antigo_ganha_a_coluna_do_nome(tmp_path_factory=None):
    import tempfile
    import eventos
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as pasta:
        arq = f'{pasta}/antigo.db'
        conn = sqlite3.connect(arq)
        conn.execute("CREATE TABLE eventos (id INTEGER PRIMARY KEY, chave TEXT UNIQUE, quando TEXT NOT NULL, quando_meta TEXT, "
                     "categoria TEXT NOT NULL, tipo TEXT, origem TEXT, wamid TEXT, contexto TEXT, telefone TEXT, payload TEXT, "
                     "texto TEXT, handler TEXT, resultado TEXT, erro TEXT, estado TEXT NOT NULL DEFAULT 'ok', "
                     "tentativas INTEGER NOT NULL DEFAULT 1, atualizado TEXT)")
        conn.execute("INSERT INTO eventos (quando, categoria, tipo) VALUES ('2026-10-20T10:00:00', 'outro', 'velho')")
        conn.commit()
        conn.close()
        reg = eventos.Registro(arq)
        assert [(e['tipo'], e['nome_perfil']) for e in reg.listar()] == [('velho', None)]


def test_itens_do_webhook_le_o_nome_do_perfil():
    dados = _webhook([_msg('p1', de='551199'), _msg('p2', de='552288')])
    dados['entry'][0]['changes'][0]['value']['contacts'] = [{'wa_id': '551199', 'profile': {'name': 'Ana'}},
                                                            {'wa_id': '552288', 'profile': {}}]
    m = whatsapp.itens_do_webhook(dados, '111')['mensagens']
    assert [x['nome_perfil'] for x in m] == ['Ana', None]


# ---------------------------------------------------------------- token do painel do Operacional

TOKEN_OP = 'o' * 40


def test_token_do_operacional_libera_so_as_rotas_dele(http, falsos, monkeypatch):
    monkeypatch.setitem(servico.CONFIG, 'operacional_token', TOKEN_OP)
    for caminho in ('/interno/saude', '/interno/eventos', '/interno/conversas'):
        assert _get(http, caminho, token=TOKEN_OP).status_code == 200, caminho
    r = _get(http, '/interno/templates', token=TOKEN_OP)
    assert r.status_code == 403 and 'Operacional' in r.get_json()['erro']
    assert _get(http, '/interno/templates', token=TOKEN).status_code != 403  # o do painel do servidor continua


def test_token_do_operacional_desligado_nao_entra(http, falsos, monkeypatch):
    monkeypatch.setitem(servico.CONFIG, 'operacional_token', '')
    assert _get(http, '/interno/saude', token='').status_code == 401
    monkeypatch.setitem(servico.CONFIG, 'operacional_token', 'curto')
    assert _get(http, '/interno/saude', token='curto').status_code == 401
    # só o token do Operacional ligado: a API funciona para ele (e recusa o resto)
    monkeypatch.setitem(servico.CONFIG, 'painel_token', '')
    monkeypatch.setitem(servico.CONFIG, 'operacional_token', TOKEN_OP)
    assert _get(http, '/interno/saude', token=TOKEN_OP).status_code == 200
    assert _get(http, '/interno/saude', token='').status_code == 401


def test_resposta_pelo_operacional_fica_marcada_no_texto(http, falsos, monkeypatch):
    monkeypatch.setitem(servico.CONFIG, 'operacional_token', TOKEN_OP)
    r = http.post('/interno/perguntas/5/resposta', json={'resposta': 'NAO', 'usuario': 'ana.souza'},
                  headers={'X-Painel-Token': TOKEN_OP})
    assert r.status_code == 200
    assert falsos[0]['resposta'][-1][1]['texto'] == 'operacional: ana.souza'
    http.post('/interno/perguntas/5/resposta', json={'resposta': 'NAO', 'usuario': 'joao'},
              headers={'X-Painel-Token': TOKEN})
    assert falsos[0]['resposta'][-1][1]['texto'] == 'painel: joao'
