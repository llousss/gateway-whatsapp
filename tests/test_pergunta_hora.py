"""Pergunta a cada hora no cliente (1 h, 2 h e 3 h): template por HORA, compatibilidade com o banco e o .env antigos,
PRAZO_ENCERRADO e as palavras do sentido novo ("já foi chamado?"). Nada aqui fala com a Meta ou o banco."""
import hashlib
import hmac
import json
from datetime import datetime

import pytest

import app as servico
import banco
import whatsapp

TOKEN = 'p' * 40
NOVOS = {'template_hora': 'alerta_tempo_cliente_hora', 'template_3h': 'alerta_tempo_cliente_3h'}


class _Resposta:
    status_code = 200

    def json(self):
        return {'messages': [{'id': 'wamid.X'}]}


class _Sessao:
    def __init__(self):
        self.chamadas = []

    def post(self, url, json=None, timeout=None, headers=None):
        self.chamadas.append(json)
        return _Resposta()


def _cliente_meta(**templates):
    sessao = _Sessao()
    return whatsapp.Cliente('tok', '111', 'alerta_tempo_cliente', sessao=sessao, **templates), sessao


def _corpo(chamada):
    tpl = chamada['template']
    return tpl['name'], [p['text'] for p in tpl['components'][0]['parameters']], \
        [c['parameters'][0]['payload'] for c in tpl['components'][1:]]


# ---------------------------------------------------------------- escolha do template e parâmetros

@pytest.mark.parametrize('hora, template, textos', [
    (1, 'alerta_tempo_cliente_hora', ['Jose', 'ABC-1D23', '1 hora', 'CLIENTE ALFA', 'descarga']),
    (2, 'alerta_tempo_cliente_hora', ['Jose', 'ABC-1D23', '2 horas', 'CLIENTE ALFA', 'descarga']),
    (3, 'alerta_tempo_cliente_3h', ['Jose', 'ABC-1D23', '3 horas', 'CLIENTE ALFA', 'descarga', '10']),
])
def test_template_e_parametros_por_hora(hora, template, textos):
    cli, sessao = _cliente_meta(**NOVOS)
    assert cli.enviar_pergunta('5511987654321', 12, 'Jose', 'ABC-1D23', 'CLIENTE ALFA', 'descarga',
                               hora=hora, prazo=10 if hora == 3 else 30) == 'wamid.X'
    assert _corpo(sessao.chamadas[0]) == (template, textos, ['PERG:12:SIM', 'PERG:12:NAO'])


def test_prazo_da_pergunta_das_3h_vai_no_parametro_6():
    assert whatsapp.montar_pergunta(3, 10, 'Jose', 'X', 'C', 'coleta', 'antigo', **NOVOS)[1][5] == '10'
    # sem MINUTOS_PRAZO (banco antigo) ou valor estranho: 30
    for prazo in (None, '', 'abc', 0, 9999):
        assert whatsapp.montar_pergunta(3, prazo, 'Jose', 'X', 'C', 'coleta', 'antigo', **NOVOS)[1][5] == '30'


def test_sem_templates_novos_vale_o_antigo_com_4_parametros():
    cli, sessao = _cliente_meta()
    cli.enviar_pergunta('5511987654321', 12, 'Jose', 'ABC-1D23', 'CLIENTE ALFA', 'coleta', hora=3, prazo=10)
    assert _corpo(sessao.chamadas[0])[:2] == ('alerta_tempo_cliente', ['Jose', 'ABC-1D23', 'CLIENTE ALFA', 'coleta'])
    # chamada antiga (sem hora): a pergunta das 3 h de sempre
    cli.enviar_pergunta('5511987654321', 13, 'Jose', 'ABC-1D23', 'CLIENTE ALFA', 'coleta')
    assert _corpo(sessao.chamadas[1])[0] == 'alerta_tempo_cliente'


def test_sem_template_3h_a_das_3h_usa_o_antigo_mesmo_com_o_de_hora():
    nome, textos = whatsapp.montar_pergunta(3, 10, 'Jose', 'X', 'C', 'coleta', 'alerta_tempo_cliente',
                                            template_hora='alerta_tempo_cliente_hora')
    assert (nome, len(textos)) == ('alerta_tempo_cliente', 4)


@pytest.mark.parametrize('hora', [1, 2])
def test_hora_1_e_2_sem_template_novo_nao_chama_a_meta(hora):
    cli, sessao = _cliente_meta(template_3h='alerta_tempo_cliente_3h')
    with pytest.raises(whatsapp.TemplateNaoConfigurado) as erro:
        cli.enviar_pergunta('5511987654321', 12, 'Jose', 'ABC-1D23', 'CLIENTE ALFA', 'coleta', hora=hora, prazo=30)
    assert str(erro.value) == 'template de 1h/2h não configurado'
    assert isinstance(erro.value, whatsapp.ErroEnvio) and sessao.chamadas == []


@pytest.mark.parametrize('valor, esperado', [(None, 3), ('', 3), (1, 1), (2, 2), (3, 3), ('2', 2), (0, 3), (7, 3),
                                             ('x', 3)])
def test_hora_ausente_ou_estranha_vale_3(valor, esperado):
    assert whatsapp.hora_da_pergunta(valor) == esperado


def test_texto_das_horas():
    assert [whatsapp.texto_horas(h) for h in (1, 2, 3)] == ['1 hora', '2 horas', '3 horas']


# ---------------------------------------------------------------- envio pelo serviço

class ClienteFalso:
    def __init__(self, cliente_real=None):
        self.perguntas, self.textos, self.real = [], [], cliente_real

    def enviar_pergunta(self, telefone, id_pergunta, nome, placa, cliente, operacao, hora=3, prazo=None):
        if self.real:  # escolhe o template de verdade, mas sem rede (sessão falsa)
            self.real.enviar_pergunta(telefone, id_pergunta, nome, placa, cliente, operacao, hora=hora, prazo=prazo)
        self.perguntas.append({'id': id_pergunta, 'hora': hora, 'prazo': prazo})
        return f'wamid.p{id_pergunta}'

    def enviar_texto(self, telefone, texto):
        self.textos.append((telefone, texto))
        return 'wamid.conf'


def _pendente(id_pergunta, **extra):
    return {'ID': id_pergunta, 'PLACA': 'ABC-1D23', 'TIPO_OPERACAO': 'DESCARGA', 'CLIENTE_NOME': 'CLIENTE ALFA',
            'MOTORISTA_ID': 77, 'NOME_MOTORISTA': 'JOSE', 'TELEFONE': '019988887777', 'TENTATIVAS': 0, **extra}


@pytest.fixture
def falsos(monkeypatch):
    chamadas = {'envio': [], 'resposta': []}
    valor = {'r': {'RESULTADO': 'REGISTRADA', 'ID': 5, 'PLACA': 'ABC-1D23', 'TIPO_OPERACAO': 'DESCARGA',
                   'CLIENTE_NOME': 'CLIENTE ALFA', 'RESPOSTA': 'SIM', 'HORA': 2, 'PRAZO_RESPOSTA': None}}
    monkeypatch.setattr(banco, 'registrar_envio', lambda *a, **k: chamadas['envio'].append((a, k)))

    def resposta(*a, **k):
        chamadas['resposta'].append((a, k))
        return valor['r']
    monkeypatch.setattr(banco, 'registrar_resposta', resposta)
    cliente = ClienteFalso()
    monkeypatch.setattr(servico, 'cliente_whatsapp', lambda: cliente)
    monkeypatch.setitem(servico.CONFIG, 'painel_token', TOKEN)
    servico._vistas.clear()
    servico._sem_registro.clear()
    return chamadas, valor, cliente


def test_banco_antigo_sem_hora_manda_a_das_3h(falsos, monkeypatch):
    chamadas, _, cliente = falsos
    monkeypatch.setattr(banco, 'perguntas_pendentes', lambda: [_pendente(5)])  # sem HORA nem MINUTOS_PRAZO
    assert servico.enviar_pendentes(cliente) == 1
    assert cliente.perguntas == [{'id': 5, 'hora': 3, 'prazo': None}]
    ev = servico.registro.listar(categoria='envio')[0]
    assert ev['texto'] == 'pergunta 5 (3h) · ABC-1D23 · descarga'


def test_banco_novo_passa_hora_e_prazo(falsos, monkeypatch):
    _, _, cliente = falsos
    monkeypatch.setattr(banco, 'perguntas_pendentes', lambda: [_pendente(5, HORA=1, MINUTOS_PRAZO=30),
                                                               _pendente(6, HORA=3, MINUTOS_PRAZO=10)])
    servico.enviar_pendentes(cliente)
    assert cliente.perguntas == [{'id': 5, 'hora': 1, 'prazo': 30}, {'id': 6, 'hora': 3, 'prazo': 10}]
    textos = sorted(ev['texto'] for ev in servico.registro.listar(categoria='envio'))
    assert textos == ['pergunta 5 (1h) · ABC-1D23 · descarga', 'pergunta 6 (3h) · ABC-1D23 · descarga']


def test_hora_1_sem_template_novo_grava_falha_no_banco_e_nao_envia(falsos, monkeypatch):
    chamadas, _, _ = falsos
    real, sessao = _cliente_meta()  # .env antigo: sem WHATSAPP_TEMPLATE_HORA/_3H
    cliente = ClienteFalso(real)
    monkeypatch.setattr(banco, 'perguntas_pendentes', lambda: [_pendente(5, HORA=1, MINUTOS_PRAZO=30),
                                                               _pendente(6, HORA=3, MINUTOS_PRAZO=10)])
    assert servico.enviar_pendentes(cliente) == 1
    assert sessao.chamadas[0]['template']['name'] == 'alerta_tempo_cliente' and len(sessao.chamadas) == 1
    falha, ok = chamadas['envio']
    assert falha[0] == (5, False) and falha[1]['erro'] == 'template de 1h/2h não configurado'
    assert ok[0] == (6, True)
    ev = [e for e in servico.registro.listar(categoria='envio') if e['resultado'] == 'FALHA'][0]
    assert ev['texto'] == 'pergunta 5 (1h) · ABC-1D23 · descarga'


def test_cliente_do_servico_le_os_templates_do_env(monkeypatch):
    monkeypatch.setattr(servico, '_cliente', None)
    monkeypatch.setitem(servico.CONFIG, 'template_hora', 'alerta_tempo_cliente_hora')
    monkeypatch.setitem(servico.CONFIG, 'template_3h', '')
    cli = servico.cliente_whatsapp()
    assert (cli.template_hora, cli.template_3h, cli.template) == ('alerta_tempo_cliente_hora', None,
                                                                   'alerta_tempo_cliente')
    monkeypatch.setattr(servico, '_cliente', None)
    assert 'alerta_tempo_cliente (antigo)' in servico.descrever_templates()


# ---------------------------------------------------------------- respostas

def _post(http, dados):
    corpo = json.dumps(dados).encode()
    sig = 'sha256=' + hmac.new(b'segredo-teste', corpo, hashlib.sha256).hexdigest()
    return http.post('/webhook', data=corpo, content_type='application/json', headers={'X-Hub-Signature-256': sig})


def _msg(wamid, tipo, payload=None, texto=None):
    m = {'from': '5519900001111', 'id': wamid, 'type': tipo}
    if tipo == 'button':
        m['button'] = {'payload': payload, 'text': 'Sim, já fui chamado'}
    else:
        m['text'] = {'body': texto}
    return {'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
        'metadata': {'phone_number_id': '111'}, 'messages': [m]}}]}]}


@pytest.fixture
def http():
    return servico.app.test_client()


@pytest.mark.parametrize('mensagem', [_msg('b1', 'button', payload='PERG:5:SIM'), _msg('t1', 'text', texto='já fui chamado')])
def test_prazo_encerrado_avisa_o_motorista(http, falsos, mensagem):
    _, valor, cliente = falsos
    valor['r'] = {**valor['r'], 'RESULTADO': 'PRAZO_ENCERRADO', 'HORA': 3,
                  'PRAZO_RESPOSTA': datetime(2026, 11, 18, 10, 10)}
    assert _post(http, mensagem).status_code == 200
    (_, texto), = cliente.textos
    assert 'prazo' in texto and 'não foi registrada' in texto and 'ABC-1D23' in texto
    ev = servico.registro.listar(categoria='mensagem')[0]
    assert ev['resultado'] == 'PRAZO_ENCERRADO'


def test_confirmacao_sim_no_sentido_novo(http, falsos):
    _, _, cliente = falsos
    _post(http, _msg('b2', 'button', payload='PERG:5:SIM'))
    assert cliente.textos[0][1] == 'Obrigado! Registramos que você já foi chamado para a descarga do veículo ABC-1D23.'


@pytest.mark.parametrize('resposta, trecho', [('SIM', '(já chamado para a descarga)'),
                                              ('NAO', '(ainda aguardando ser chamado para a descarga)'),
                                              (None, 'ABC-1D23 já estava registrada.')])
def test_ja_respondida_com_ou_sem_resposta(http, falsos, resposta, trecho):
    _, valor, cliente = falsos
    valor['r'] = {**valor['r'], 'RESULTADO': 'JA_RESPONDIDA', 'RESPOSTA': resposta}
    _post(http, _msg('b3', 'button', payload='PERG:5:NAO'))
    assert trecho in cliente.textos[0][1]


def test_resposta_manual_repassa_prazo_encerrado_e_colunas_novas(http, falsos):
    _, valor, cliente = falsos
    valor['r'] = {**valor['r'], 'RESULTADO': 'PRAZO_ENCERRADO', 'HORA': 3,
                  'PRAZO_RESPOSTA': datetime(2026, 11, 18, 10, 10)}
    r = http.post('/interno/perguntas/5/resposta', json={'resposta': 'SIM', 'usuario': 'joao'},
                  headers={'X-Painel-Token': TOKEN})
    d = r.get_json()
    assert r.status_code == 200 and d['RESULTADO'] == 'PRAZO_ENCERRADO'
    assert d['HORA'] == 3 and d['PRAZO_RESPOSTA'] == '2026-11-18T10:10:00'
    assert cliente.textos == []  # pelo painel nada vai para o motorista
    assert servico.registro.listar(categoria='painel')[0]['resultado'] == 'PRAZO_ENCERRADO'


def test_perguntas_abertas_repassa_colunas_novas(http, falsos, monkeypatch):
    monkeypatch.setattr(banco, 'perguntas_abertas', lambda horas: [
        {'ID': 7, 'HORA': 2, 'ID_VISITA': 99, 'PRAZO_RESPOSTA': datetime(2026, 11, 18, 10, 10), 'ALERTA_HORA': None}])
    d = http.get('/interno/perguntas', headers={'X-Painel-Token': TOKEN}).get_json()
    assert d['perguntas'] == [{'ID': 7, 'HORA': 2, 'ID_VISITA': 99, 'PRAZO_RESPOSTA': '2026-11-18T10:10:00',
                               'ALERTA_HORA': None}]


# ---------------------------------------------------------------- texto livre no sentido novo

@pytest.mark.parametrize('texto, esperado', [
    ('já fui chamado', 'SIM'), ('Me chamaram agora', 'SIM'), ('chamou sim', 'SIM'), ('fui liberado', 'SIM'),
    ('liberaram a doca', 'SIM'), ('já fui chamada', 'SIM'),
    ('ainda não fui chamado', 'NAO'), ('não me chamaram', 'NAO'), ('ninguém chamou', 'NAO'),
    ('nada ainda', 'NAO'), ('aguardo', 'NAO'), ('não fui liberado', 'NAO'),
])
def test_palavras_do_sentido_novo(texto, esperado):
    assert whatsapp.interpretar_texto(texto) == esperado
