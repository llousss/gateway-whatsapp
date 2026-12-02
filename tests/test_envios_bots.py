"""Aviso de envio dos bots BOT_PROGRAMACAO, BOT_DESLOCAMENTO e BOT_VIAGEM (POST /interno/envios, WPP_BOTS_TOKEN)."""
import json
from datetime import datetime, timedelta

import pytest

import app as servico
import whatsapp
from test_gateway import TOKEN, _get, _msg, _post, _webhook, falsos, http  # noqa: F401 (fixtures)
from test_gateway import TOKEN_OP

TOKEN_BOTS = 'b' * 40
WAMID = 'wamid.HBgNNTUxMTk4NzY1NDMyMRUCABEYEjQ1'
TEL = '5511987654321'


@pytest.fixture
def bots(falsos, monkeypatch):
    monkeypatch.setitem(servico.CONFIG, 'bots_token', TOKEN_BOTS)
    monkeypatch.setitem(servico.CONFIG, 'waba_id', '')
    servico._CACHE_TEMPLATES.update(quando=0.0, dados=None)
    return falsos


def _aviso(**k):
    a = {'id_aviso': 'a1b2c3d4-0001', 'bot': 'bot_programacao', 'resultado': 'ENVIADA', 'wamid': WAMID, 'telefone': TEL,
         'destinatario': 'motorista', 'template': 'v2_prog_veic',
         'parametros': ['JOAO DA SILVA - Programação: 123', '29/10/2026', '08:00'], 'nome': 'JOAO DA SILVA',
         'codigo': '4321', 'placa': 'ABC1D23', 'referencia': 'Programação 123'}
    a.update(k)
    return a


def _avisar(http, token=TOKEN_BOTS, **k):
    return http.post('/interno/envios', json=_aviso(**k), headers={'X-Painel-Token': token})


def _status(wamid=WAMID, st='sent', tel=TEL):
    return _webhook(statuses=[{'id': wamid, 'status': st, 'recipient_id': tel, 'timestamp': '1760000000'}])


def test_aviso_grava_envio_do_bot_e_ganha_os_status(http, bots):
    assert _avisar(http).status_code == 201
    _post(http, _status())
    _post(http, _status(st='read'))
    lista = _get(http, '/interno/eventos').get_json()['eventos']
    envio = next(e for e in lista if e['categoria'] == 'envio')
    assert (envio['handler'], envio['template'], envio['placa'], envio['referencia'], envio['nome_contato']) == \
        ('bot_programacao', 'v2_prog_veic', 'ABC1D23', 'Programação 123', 'JOAO DA SILVA')
    assert envio['parametros']['corpo'][0].startswith('JOAO') and envio['telefone_final'] == '4321'
    status = [e for e in lista if e['categoria'] == 'status']
    assert {e['origem'] for e in status} == {'bot_programacao'}
    assert {e['nome_contato'] for e in status} == {'JOAO DA SILVA'}  # o nome do cadastro vale para o telefone todo
    assert TEL[2:] not in json.dumps(lista)


def test_status_que_chega_antes_do_aviso_ganha_a_origem_depois(http, bots):
    _post(http, _status())
    assert _get(http, '/interno/eventos?categoria=status').get_json()['eventos'][0]['origem'] == 'outro'
    _avisar(http)
    assert _get(http, '/interno/eventos?categoria=status').get_json()['eventos'][0]['origem'] == 'bot_programacao'


def test_aviso_repetido_nao_duplica(http, bots):
    assert _avisar(http).status_code == 201
    r = _avisar(http)
    assert r.status_code == 200 and r.get_json()['novo'] is False
    assert len(_get(http, '/interno/eventos?categoria=envio').get_json()['eventos']) == 1


def test_falha_do_bot_sem_wamid_aparece_como_falha(http, bots):
    assert _avisar(http, id_aviso='falha-0001', resultado='FALHA', wamid=None, erro='HTTP 400 131026 x').status_code == 201
    assert _avisar(http, id_aviso='falha-0002', resultado='FALHA', wamid=None, telefone='', erro='Telefone Inválido') \
        .status_code == 201
    envios = _get(http, '/interno/eventos?categoria=envio').get_json()['eventos']
    assert [(e['resultado'], e['telefone_final']) for e in envios] == [('FALHA', None), ('FALHA', '4321')]
    resumo = _get(http, '/interno/saude').get_json()['eventos_24h']
    assert (resumo['falhas_bots'], resumo['falhas_envio']) == (2, 0)


def test_texto_montado_com_o_corpo_do_template(http, bots, monkeypatch):
    monkeypatch.setitem(servico.CONFIG, 'waba_id', '123456789')
    servico._CACHE_TEMPLATES.update(quando=1e12, dados={'templates': [
        {'nome': 'desloc_veic', 'idioma': 'pt_BR', 'cabecalho': 'Deslocamento {{1}}',
         'corpo': 'Olá {{1}}, placa {{2}}: {{3}}'}]})
    _avisar(http, bot='bot_deslocamento', template='desloc_veic', cabecalho=['456'],
            parametros=['MARIA', 'XYZ9A87', 'RETORNO A BASE'])
    envio = _get(http, '/interno/eventos?categoria=envio').get_json()['eventos'][0]
    assert envio['texto'] == 'Deslocamento 456\nOlá MARIA, placa XYZ9A87: RETORNO A BASE'


def test_texto_sem_template_conhecido_e_montado_depois(http, bots, monkeypatch):
    _avisar(http, template='liberacao_veiculo_sm', bot='bot_viagem', parametros=['PEDRO'])
    assert _get(http, '/interno/eventos?categoria=envio').get_json()['eventos'][0]['texto'] is None
    monkeypatch.setitem(servico.CONFIG, 'waba_id', '123456789')
    servico._CACHE_TEMPLATES.update(quando=1e12, dados={'templates': [
        {'nome': 'liberacao_veiculo_sm', 'idioma': 'pt_BR', 'cabecalho': None, 'corpo': '{{1}}, veículo liberado.'}]})
    assert _get(http, '/interno/eventos?categoria=envio').get_json()['eventos'][0]['texto'] == 'PEDRO, veículo liberado.'


def test_texto_nao_espera_a_meta(http, bots, monkeypatch):
    """Cache vazio: monta sem texto e pede a leitura em segundo plano (nunca dentro do pedido do bot)."""
    monkeypatch.setitem(servico.CONFIG, 'waba_id', '123456789')
    pedidos = []
    monkeypatch.setattr(servico, '_ler_templates_em_segundo_plano', lambda: pedidos.append(1))
    assert _avisar(http).status_code == 201
    assert pedidos


@pytest.mark.parametrize('campos', [
    {'bot': 'outro_bot'}, {'bot': None}, {'id_aviso': 'x'}, {'id_aviso': "a'; drop--"}, {'resultado': 'TALVEZ'},
    {'wamid': 'nao-e-wamid'}, {'template': 'Com Espaço'}, {'destinatario': 'cliente'},
    {'telefone': '123'}, {'parametros': 'texto solto'}, {'parametros': ['x'] * 21},
])
def test_aviso_invalido_e_recusado(http, bots, campos):
    r = _avisar(http, **campos)
    assert r.status_code == 400 and 'aviso inválido' in r.get_json()['erro']
    assert _get(http, '/interno/eventos?categoria=envio').get_json()['eventos'] == []


def test_campos_longos_sao_cortados_e_quebras_somem(http, bots):
    _avisar(http, nome='JOAO\nDA   SILVA', placa='P' * 100, parametros=['x' * 5000])
    e = _get(http, '/interno/eventos?categoria=envio').get_json()['eventos'][0]
    assert e['nome_contato'] == 'JOAO DA SILVA' and len(e['placa']) == 40 and len(e['parametros']['corpo'][0]) == 1024


def test_quando_do_bot_vale_so_se_razoavel(http, bots):
    ontem = (datetime.now() - timedelta(minutes=30)).replace(microsecond=0)
    _avisar(http, id_aviso='quando-0001', quando=ontem.isoformat())
    _avisar(http, id_aviso='quando-0002', wamid=WAMID + 'X', quando='2001-01-01T00:00:00')
    quandos = {e['wamid'][-1]: e['quando'] for e in _get(http, '/interno/eventos?categoria=envio').get_json()['eventos']}
    assert quandos[WAMID[-1]] == ontem.isoformat()
    assert quandos['X'][:10] == datetime.now().date().isoformat()


def test_token_dos_bots_so_abre_o_aviso_e_so_ele_avisa(http, bots, monkeypatch):
    monkeypatch.setitem(servico.CONFIG, 'operacional_token', TOKEN_OP)
    for caminho in ('/interno/saude', '/interno/eventos', '/interno/conversas', '/interno/templates'):
        assert _get(http, caminho, token=TOKEN_BOTS).status_code == 403, caminho
    assert _avisar(http, token=TOKEN).status_code == 403      # painel do servidor não inventa envio de bot
    assert _avisar(http, token=TOKEN_OP).status_code == 403   # nem o do Operacional
    assert _avisar(http, token='errado' * 8).status_code == 401
    r = http.post('/interno/envios', json=_aviso(), headers={'X-Painel-Token': TOKEN_BOTS, 'Cf-Connecting-Ip': '1.2.3.4'})
    assert r.status_code == 404
    r = http.post('/interno/envios', json=_aviso(), headers={'X-Painel-Token': TOKEN_BOTS},
                  environ_base={'REMOTE_ADDR': '203.0.113.50'})
    assert r.status_code == 404
    monkeypatch.setitem(servico.CONFIG, 'bots_token', 'curto')
    assert _avisar(http, token='curto').status_code == 401


def test_so_o_token_dos_bots_liga_a_api(http, bots, monkeypatch):
    monkeypatch.setitem(servico.CONFIG, 'painel_token', '')
    assert _avisar(http).status_code == 201
    assert _get(http, '/interno/saude', token=TOKEN_BOTS).status_code == 403


# ---------------------------------------------------------------- conversas

def test_motorista_que_so_recebeu_bot_vira_conversa_com_o_nome_do_cadastro(http, bots):
    _avisar(http)
    _post(http, _status())
    convs = _get(http, '/interno/conversas').get_json()['conversas']
    assert len(convs) == 1
    c = convs[0]
    assert c['nome_contato'] == 'JOAO DA SILVA' and c['esperando'] is False and c['janela_aberta'] is False
    assert c['ultimo']['handler'] == 'bot_programacao' and c['ultimo']['referencia'] == 'Programação 123'
    conversa = _get(http, f"/interno/conversas/{c['id']}").get_json()
    assert conversa['nome_contato'] == 'JOAO DA SILVA'
    assert [e['categoria'] for e in conversa['eventos']] == ['envio', 'status']


def test_copia_para_o_operacional_nao_vira_conversa(http, bots):
    _avisar(http, id_aviso='copia-0001', destinatario='operacional', telefone='5511900009999',
            wamid=WAMID + 'OP')
    assert _get(http, '/interno/conversas').get_json()['conversas'] == []
    envio = _get(http, '/interno/eventos?categoria=envio').get_json()['eventos'][0]
    assert (envio['nome_contato'], envio['motorista_copia']) == ('Operacional (cópia dos bots)', 'JOAO DA SILVA')


def test_status_da_copia_do_operacional_nao_herda_o_nome_do_motorista(http, bots):
    _avisar(http)  # para o motorista
    _avisar(http, id_aviso='copia-0002', destinatario='operacional', telefone='5511900009999', wamid=WAMID + 'OP')
    _post(http, _status(wamid=WAMID + 'OP', tel='5511900009999'))
    _post(http, _status())
    nomes = {e['telefone_final']: (e['nome_contato'], e['motorista_copia'])
             for e in _get(http, '/interno/eventos?categoria=status').get_json()['eventos']}
    assert nomes == {'9999': ('Operacional (cópia dos bots)', None), '4321': ('JOAO DA SILVA', None)}


def test_mensagem_de_bot_nao_tira_a_conversa_de_esperando(http, bots):
    _post(http, _webhook([_msg('m1', body='bom dia, chego 10h', de=TEL)]))
    _avisar(http)  # depois que o motorista escreveu, o bot mandou a programação
    c = _get(http, '/interno/conversas').get_json()['conversas'][0]
    assert c['esperando'] is True and c['ultimo']['handler'] == 'bot_programacao'
    _post(http, _webhook([_msg('m2', body='ok', de=TEL)]))
    bots[2].textos.clear()
    r = http.post(f"/interno/conversas/{c['id']}/mensagens", json={'texto': 'Certo', 'usuario': 'joao'},
                  headers={'X-Painel-Token': TOKEN})
    assert r.status_code == 200
    assert _get(http, '/interno/conversas').get_json()['conversas'][0]['esperando'] is False


# ---------------------------------------------------------------- whatsapp.py

def test_montar_template():
    assert whatsapp.montar_template(None, 'Olá {{1}}, {{2}} {{3}}', [], ['A', 'B']) == 'Olá A, B {{3}}'
    assert whatsapp.montar_template('Vazio {{1}}', 'x', ['9'], []) == 'Vazio 9\nx'
    assert whatsapp.montar_template('Cab', None, [], []) is None
    assert whatsapp.montar_template(None, '{{1}}', [], ['\\1 {{2}}']) == '\\1 {{2}}'  # parâmetro entra como texto


def test_listar_templates_le_cabecalho_e_corpo():
    class Resp:
        status_code = 200

        def json(self):
            return {'data': [{'name': 'desloc_veic', 'category': 'UTILITY', 'status': 'APPROVED', 'language': 'pt_BR',
                              'components': [{'type': 'HEADER', 'format': 'TEXT', 'text': 'Vazio {{1}}'},
                                             {'type': 'BODY', 'text': 'Olá {{1}}'},
                                             {'type': 'BUTTONS', 'buttons': []}]}]}

    class Sessao:
        def get(self, url, params=None, timeout=None, headers=None):
            assert 'components' in params['fields']
            return Resp()
    t = whatsapp.Cliente('tok', '111', 'x', sessao=Sessao()).listar_templates('123456')[0]
    assert (t['cabecalho'], t['corpo']) == ('Vazio {{1}}', 'Olá {{1}}')


def test_envio_sem_wamid_e_aceito_sem_ligar_aos_status(http, bots):
    assert _avisar(http, wamid=None).status_code == 201
    assert _get(http, '/interno/eventos?categoria=envio').get_json()['eventos'][0]['resultado'] == 'ENVIADA'
