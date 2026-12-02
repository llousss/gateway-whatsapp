"""Pergunta no formato curto (nome, operação e cliente) e lembrete "ainda estou aguardando a sua resposta" (2 h aos
30 min do envio; 3 h a 5 min do fim do prazo). Só mocks: nada aqui fala com a Meta ou com o banco."""
import hashlib
import hmac
import json
from datetime import datetime, timedelta

import pytest

import app as servico
import banco
import eventos
import whatsapp

T0 = datetime(2026, 11, 19, 10, 0, 0)
CURTOS = {'template_pergunta': 'pergunta_curta', 'template_pergunta_3h': 'pergunta_curta_3h'}
ANTERIORES = {'template_hora': 'alerta_tempo_cliente_hora', 'template_3h': 'alerta_tempo_cliente_3h'}
LEMBRETES = {'template_lembrete': 'lembrete_pergunta', 'template_lembrete_3h': 'lembrete_pergunta_3h'}
TEL_VALIDACAO = '5519900001111'  # conftest: WA_TELEFONE_VALIDACAO=019900001111 e MODO_VALIDACAO=1


class _Resposta:
    status_code = 200

    def __init__(self, wamid):
        self.wamid = wamid

    def json(self):
        return {'messages': [{'id': self.wamid}]}


class _Sessao:
    """Sessão HTTP falsa: guarda o corpo e devolve wamid.p<id> (pergunta) ou wamid.l<id> (lembrete)."""

    def __init__(self, falhar=False):
        self.chamadas, self.falhar = [], falhar

    def post(self, url, json=None, timeout=None, headers=None):
        if self.falhar:
            raise whatsapp.requests.ConnectionError('sem rede')
        self.chamadas.append(json)
        if json.get('type') != 'template':  # confirmação em texto livre
            return _Resposta(f'wamid.t{len(self.chamadas)}')
        tpl = json['template']
        id_pergunta = tpl['components'][1]['parameters'][0]['payload'].split(':')[1]
        return _Resposta(f"wamid.{'l' if 'lembrete' in tpl['name'] else 'p'}{id_pergunta}")


def _cliente(sessao=None, **templates):
    sessao = sessao or _Sessao()
    return whatsapp.Cliente('tok', '111', 'alerta_tempo_cliente', sessao=sessao, **templates), sessao


def _corpo(chamada):
    tpl = chamada['template']
    return (tpl['name'], [p['text'] for p in tpl['components'][0]['parameters']],
            [c['parameters'][0]['payload'] for c in tpl['components'][1:]])


# ---------------------------------------------------------------- precedência e parâmetros

@pytest.mark.parametrize('chaves, esperado', [
    ({**CURTOS}, ('pergunta_curta', 'pergunta_curta', 'pergunta_curta_3h')),
    ({**CURTOS, **ANTERIORES}, ('pergunta_curta', 'pergunta_curta', 'pergunta_curta_3h')),
    ({'template_pergunta': 'pergunta_curta', **ANTERIORES},
     ('pergunta_curta', 'pergunta_curta', 'alerta_tempo_cliente_3h')),
    ({'template_pergunta_3h': 'pergunta_curta_3h', **ANTERIORES},
     ('alerta_tempo_cliente_hora', 'alerta_tempo_cliente_hora', 'pergunta_curta_3h')),
    ({'template_pergunta': 'pergunta_curta'}, ('pergunta_curta', 'pergunta_curta',
                                                     'alerta_tempo_cliente')),
    ({**ANTERIORES}, ('alerta_tempo_cliente_hora', 'alerta_tempo_cliente_hora', 'alerta_tempo_cliente_3h')),
])
def test_precedencia_dos_templates_por_hora(chaves, esperado):
    nomes = tuple(whatsapp.montar_pergunta(h, 15, 'Jose', 'ABC-1D23', 'CLIENTE ALFA', 'descarga', 'alerta_tempo_cliente',
                                           **chaves)[0] for h in (1, 2, 3))
    assert nomes == esperado


def test_so_a_chave_curta_das_3h_nao_libera_a_de_1h():
    with pytest.raises(whatsapp.TemplateNaoConfigurado):
        whatsapp.montar_pergunta(1, 30, 'Jose', 'X', 'C', 'coleta', 'antigo', template_pergunta_3h='pergunta_curta_3h')


@pytest.mark.parametrize('hora, prazo, template, textos', [
    (1, 30, 'pergunta_curta', ['Jose', 'descarga', 'CLIENTE ALFA']),
    (2, 30, 'pergunta_curta', ['Jose', 'descarga', 'CLIENTE ALFA']),
    (3, 15, 'pergunta_curta_3h', ['Jose', 'descarga', 'CLIENTE ALFA', '15']),
    (3, 10, 'pergunta_curta_3h', ['Jose', 'descarga', 'CLIENTE ALFA', '10']),  # banco antes da mudança para 15
    (3, None, 'pergunta_curta_3h', ['Jose', 'descarga', 'CLIENTE ALFA', '30']),  # banco antigo
])
def test_parametros_da_pergunta_curta(hora, prazo, template, textos):
    cli, sessao = _cliente(**CURTOS, **ANTERIORES)
    cli.enviar_pergunta('5511987654321', 12, 'Jose', 'ABC-1D23', 'CLIENTE ALFA', 'descarga', hora=hora, prazo=prazo)
    assert _corpo(sessao.chamadas[0]) == (template, textos, ['PERG:12:SIM', 'PERG:12:NAO'])


@pytest.mark.parametrize('hora, faltam, template, textos', [
    (2, None, 'lembrete_pergunta', ['Jose', 'coleta', 'CLIENTE ALFA']),
    (3, 5, 'lembrete_pergunta_3h', ['Jose', 'coleta', 'CLIENTE ALFA']),  # o modelo aprovado não tem os minutos
    (3, None, 'lembrete_pergunta_3h', ['Jose', 'coleta', 'CLIENTE ALFA']),
])
def test_parametros_do_lembrete_e_mesmos_botoes_da_pergunta(hora, faltam, template, textos):
    cli, sessao = _cliente(**LEMBRETES)
    assert cli.enviar_lembrete('5511987654321', 12, 'Jose', 'CLIENTE ALFA', 'coleta', hora=hora,
                               minutos_restantes=faltam) == 'wamid.l12'
    assert _corpo(sessao.chamadas[0]) == (template, textos, ['PERG:12:SIM', 'PERG:12:NAO'])


@pytest.mark.parametrize('hora, chaves', [(1, LEMBRETES), (2, {'template_lembrete_3h': 'x'}),
                                          (3, {'template_lembrete': 'x'})])
def test_lembrete_sem_template_da_hora_nao_chama_a_meta(hora, chaves):
    cli, sessao = _cliente(**chaves)
    with pytest.raises(whatsapp.TemplateNaoConfigurado):
        cli.enviar_lembrete('5511987654321', 12, 'Jose', 'CLIENTE ALFA', 'coleta', hora=hora, minutos_restantes=5)
    assert sessao.chamadas == []


# ---------------------------------------------------------------- serviço: envio e lembrete

def _pendente(id_pergunta, hora, prazo, **extra):
    return {'ID': id_pergunta, 'PLACA': 'ABC-1D23', 'TIPO_OPERACAO': 'DESCARGA', 'CLIENTE_NOME': 'CLIENTE ALFA ',
            'MOTORISTA_ID': 77, 'NOME_MOTORISTA': 'JOSE DA SILVA', 'TELEFONE': '019988887777', 'TENTATIVAS': 0,
            'HORA': hora, 'MINUTOS_PRAZO': prazo, **extra}


def _aberta(id_pergunta, hora, visita=99, **extra):
    """Linha da sp_perguntas_abertas: enviada, sem resposta, visita aceitando resposta."""
    return {'ID': id_pergunta, 'ID_VISITA': visita, 'HORA': hora, 'STATUS': 'E', 'DATA_ENVIO': T0,
            'RESPOSTA': None, 'PRAZO_RESPOSTA': None, 'PODE_RESPONDER_PAINEL': True, 'TELEFONE_FINAL': '1111',
            **extra}


@pytest.fixture
def cenario(monkeypatch):
    """Serviço com as chaves novas, relógio do registro parado em T0 e banco falso."""
    for chave, valor in {**CURTOS, **LEMBRETES, 'lembrete_2h_min': 30, 'lembrete_3h_antes': 5}.items():
        monkeypatch.setitem(servico.CONFIG, chave, valor)
    relogio = {'agora': T0}
    monkeypatch.setattr(eventos, '_agora', lambda: relogio['agora'])
    estado = {'abertas': [], 'consultas': 0, 'envio': [], 'resposta': []}

    def abertas(horas):
        estado['consultas'] += 1
        assert horas == 6
        return estado['abertas']
    monkeypatch.setattr(banco, 'perguntas_abertas', abertas)
    monkeypatch.setattr(banco, 'registrar_envio', lambda *a, **k: estado['envio'].append((a, k)))

    def resposta(*a, **k):
        estado['resposta'].append((a, k))
        return {'RESULTADO': 'REGISTRADA', 'ID': 5, 'PLACA': 'ABC-1D23', 'TIPO_OPERACAO': 'DESCARGA',
                'RESPOSTA': 'SIM', 'HORA': 2}
    monkeypatch.setattr(banco, 'registrar_resposta', resposta)
    cli, sessao = _cliente(**CURTOS, **LEMBRETES)
    monkeypatch.setattr(servico, 'cliente_whatsapp', lambda: cli)
    monkeypatch.setitem(servico.CONFIG, 'painel_token', 'p' * 40)
    servico._sem_registro.clear()
    servico._vistas.clear()
    servico._ultima_busca_lembrete[0] = 0.0
    return estado, relogio, cli, sessao


def _enviar(monkeypatch, cli, *pendentes):
    monkeypatch.setattr(banco, 'perguntas_pendentes', lambda: list(pendentes))
    return servico.enviar_pendentes(cli)


def _lembretes(sessao):
    return [_corpo(c) for c in sessao.chamadas if 'lembrete' in c['template']['name']]


def test_pergunta_enviada_fica_no_registro_com_o_telefone_de_validacao(cenario, monkeypatch):
    _, _, cli, sessao = cenario
    assert _enviar(monkeypatch, cli, _pendente(5, 2, 30)) == 1
    assert _corpo(sessao.chamadas[0])[:2] == ('pergunta_curta',
                                              ['Jose [teste, motorista 77]', 'descarga', 'CLIENTE ALFA'])
    c = servico.registro.perguntas_sem_lembrete([2], T0 - timedelta(hours=1))[5]
    assert (c['telefone'], c['nome'], c['operacao'], c['cliente'], c['hora'], c['minutos_prazo'], c['wamid'],
            c['enviada_em']) == (TEL_VALIDACAO, 'Jose [teste, motorista 77]', 'descarga', 'CLIENTE ALFA', 2, 30,
                                 'wamid.p5', T0)


def test_lembrete_da_2h_aos_30_min(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    estado['abertas'] = [_aberta(5, 2)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=29)) == 0
    assert estado['consultas'] == 0  # fora do horário nem consulta o banco
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=30)) == 1
    assert _lembretes(sessao) == [('lembrete_pergunta', ['Jose [teste, motorista 77]', 'descarga', 'CLIENTE ALFA'],
                                   ['PERG:5:SIM', 'PERG:5:NAO'])]
    assert sessao.chamadas[-1]['to'] == TEL_VALIDACAO
    ev = [e for e in servico.registro.listar(categoria='envio') if e['tipo'] == 'lembrete_prazo'][0]
    assert (ev['handler'], ev['texto'], ev['resultado'], ev['wamid']) == (
        'pergunta_prazo', 'lembrete da pergunta 5 (2h) · descarga', 'ENVIADA', 'wamid.l5')
    assert servico.ESTADO['lembretes'] >= 1


def test_sem_lembrete_da_2h_se_a_visita_ja_tem_a_pergunta_das_3h(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    estado['abertas'] = [_aberta(6, 3, visita=99), _aberta(5, 2, visita=99)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=35)) == 0
    assert _lembretes(sessao) == []
    # outra visita com pergunta das 3 h não atrapalha
    estado['abertas'] = [_aberta(6, 3, visita=100), _aberta(5, 2, visita=99)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=35)) == 1


def test_lembrete_da_2h_atrasado_demais_nao_sai(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    estado['abertas'] = [_aberta(5, 2)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=30 + 21)) == 0
    assert _lembretes(sessao) == [] and estado['consultas'] == 0
    # até 20 min além do horário ainda sai
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=30 + 20)) == 1


def test_lembrete_2h_minutos_configuravel(cenario, monkeypatch):
    estado, _, cli, _ = cenario
    monkeypatch.setitem(servico.CONFIG, 'lembrete_2h_min', 20)
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    estado['abertas'] = [_aberta(5, 2)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=20)) == 1


@pytest.mark.parametrize('prazo_resposta', [T0 + timedelta(minutes=15), None, '2026-11-19T10:15:00'])
def test_lembrete_da_3h_aos_10_min_com_prazo_15_faltam_5(cenario, monkeypatch, prazo_resposta):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(6, 3, 15))
    estado['abertas'] = [_aberta(6, 3, PRAZO_RESPOSTA=prazo_resposta)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=9, seconds=59)) == 0
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=10)) == 1
    assert _lembretes(sessao) == [('lembrete_pergunta_3h',
                                   ['Jose [teste, motorista 77]', 'descarga', 'CLIENTE ALFA'],
                                   ['PERG:6:SIM', 'PERG:6:NAO'])]
    ev = [e for e in servico.registro.listar(categoria='envio') if e['tipo'] == 'lembrete_prazo'][0]
    assert ev['texto'] == 'lembrete da pergunta 6 (3h) · descarga'


def test_lembrete_da_3h_dentro_dos_ultimos_5_min_sai_com_3_parametros(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(6, 3, 15))
    estado['abertas'] = [_aberta(6, 3, PRAZO_RESPOSTA=T0 + timedelta(minutes=15))]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=10, seconds=30)) == 1
    assert len(_lembretes(sessao)[0][1]) == 3


def test_lembrete_da_3h_com_o_banco_ainda_em_10_min(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(6, 3, 10))
    estado['abertas'] = [_aberta(6, 3, PRAZO_RESPOSTA=T0 + timedelta(minutes=10))]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=4)) == 0
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=5)) == 1
    assert len(_lembretes(sessao)[0][1]) == 3


def test_lembrete_da_3h_nao_sai_depois_do_prazo(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(6, 3, 15))
    estado['abertas'] = [_aberta(6, 3, PRAZO_RESPOSTA=T0 + timedelta(minutes=15))]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=15)) == 0
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=20)) == 0
    assert _lembretes(sessao) == []


@pytest.mark.parametrize('mudanca', [{'RESPOSTA': 'NAO'}, {'RESPOSTA': 'SIM'}, {'PODE_RESPONDER_PAINEL': 0},
                                     {'PODE_RESPONDER_PAINEL': False}, {'PODE_RESPONDER_PAINEL': None},
                                     {'STATUS': 'F'}, {'STATUS': 'X'}])
@pytest.mark.parametrize('hora, prazo, minutos', [(2, 30, 30), (3, 15, 10)])
def test_sem_lembrete_com_resposta_status_ou_visita_encerrada(cenario, monkeypatch, mudanca, hora, prazo, minutos):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(5, hora, prazo))
    estado['abertas'] = [_aberta(5, hora, **mudanca)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=minutos)) == 0
    assert _lembretes(sessao) == []


def test_pergunta_que_o_servico_nao_mandou_nao_tem_lembrete(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    estado['abertas'] = [_aberta(5, 2), _aberta(77, 2)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=30)) == 1
    assert [c[2] for c in _lembretes(sessao)] == [['PERG:5:SIM', 'PERG:5:NAO']]


def test_pergunta_de_1h_nunca_tem_lembrete(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(4, 1, 30))
    estado['abertas'] = [_aberta(4, 1)]
    for minutos in (10, 25, 30, 40):
        assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=minutos)) == 0
    assert _lembretes(sessao) == [] and estado['consultas'] == 0


def test_lembrete_nao_sai_duas_vezes_nem_depois_de_reiniciar(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    estado['abertas'] = [_aberta(5, 2)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=30)) == 1
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=31)) == 0
    # "reinício": outro Registro no mesmo arquivo
    monkeypatch.setattr(servico, 'registro', eventos.Registro(servico.registro.caminho))
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=32)) == 0
    assert len(_lembretes(sessao)) == 1


def test_sem_a_chave_do_lembrete_nada_muda(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    monkeypatch.setitem(servico.CONFIG, 'template_lembrete', '')
    monkeypatch.setitem(servico.CONFIG, 'template_lembrete_3h', '')
    _enviar(monkeypatch, cli, _pendente(5, 2, 30), _pendente(6, 3, 15))
    estado['abertas'] = [_aberta(5, 2), _aberta(6, 3, visita=100, PRAZO_RESPOSTA=T0 + timedelta(minutes=15))]
    for minutos in (10, 30):
        assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=minutos)) == 0
    assert servico.ciclo_lembretes() is None
    assert estado['consultas'] == 0 and _lembretes(sessao) == []


def test_so_a_chave_da_2h_liga_so_o_lembrete_da_2h(cenario, monkeypatch):
    estado, _, cli, sessao = cenario
    monkeypatch.setitem(servico.CONFIG, 'template_lembrete_3h', '')
    _enviar(monkeypatch, cli, _pendente(5, 2, 30), _pendente(6, 3, 15))
    estado['abertas'] = [_aberta(6, 3, visita=100, PRAZO_RESPOSTA=T0 + timedelta(minutes=15)), _aberta(5, 2)]
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=10)) == 0
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=30)) == 1
    assert [c[0] for c in _lembretes(sessao)] == ['lembrete_pergunta']


def test_falha_no_envio_do_lembrete_so_registra_e_nao_tenta_de_novo(cenario, monkeypatch):
    estado, _, cli, _ = cenario
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    estado['abertas'] = [_aberta(5, 2)]
    envios_banco = len(estado['envio'])
    cli.sessao = _Sessao(falhar=True)
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=30)) == 0
    ev = [e for e in servico.registro.listar(categoria='envio') if e['tipo'] == 'lembrete_prazo'][0]
    assert ev['resultado'] == 'FALHA' and 'falha de rede' in ev['erro']
    cli.sessao = _Sessao()
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=31)) == 0
    assert cli.sessao.chamadas == [] and len(estado['envio']) == envios_banco  # banco não é tocado


def test_ciclo_de_lembretes_no_maximo_a_cada_minuto(cenario, monkeypatch):
    chamadas = []
    monkeypatch.setattr(servico, 'enviar_lembretes', lambda: chamadas.append(1) or 0)
    assert servico.ciclo_lembretes() == 0
    assert servico.ciclo_lembretes() is None
    assert len(chamadas) == 1 and servico.ESTADO['ultimo_ciclo_lembrete']


def test_banco_fora_no_lembrete_nao_derruba_o_laco(cenario, monkeypatch):
    estado, _, cli, sessao = cenario

    def fora(horas):
        raise banco.ErroBanco('sem conexão com o banco (OperationalError)')
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    monkeypatch.setattr(banco, 'perguntas_abertas', fora)
    with pytest.raises(banco.ErroBanco):
        servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=30))
    assert _lembretes(sessao) == []
    # nada foi marcado: no próximo ciclo, com o banco de volta, o lembrete sai
    monkeypatch.setattr(banco, 'perguntas_abertas', lambda horas: [_aberta(5, 2)])
    assert servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=31)) == 1
    # o ciclo do laço só registra o erro
    monkeypatch.setattr(servico, 'enviar_lembretes', lambda: fora(6))
    servico._ultima_busca_lembrete[0] = 0.0
    assert servico.ciclo_lembretes() is None
    assert 'sem conexão' in servico.ESTADO['ultimo_erro_lembrete']


# ---------------------------------------------------------------- resposta citando o lembrete

def _post(http, dados):
    corpo = json.dumps(dados).encode()
    sig = 'sha256=' + hmac.new(b'segredo-teste', corpo, hashlib.sha256).hexdigest()
    return http.post('/webhook', data=corpo, content_type='application/json', headers={'X-Hub-Signature-256': sig})


def _texto(wamid, texto, contexto=None):
    m = {'from': '5519900001111', 'id': wamid, 'type': 'text', 'text': {'body': texto}}
    if contexto:
        m['context'] = {'id': contexto}
    return {'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
        'metadata': {'phone_number_id': '111'}, 'messages': [m]}}]}]}


def test_texto_citando_o_lembrete_vale_para_a_pergunta(cenario, monkeypatch):
    estado, _, cli, _ = cenario
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    estado['abertas'] = [_aberta(5, 2)]
    servico.enviar_lembretes(cli, agora=T0 + timedelta(minutes=30))
    http = servico.app.test_client()
    assert _post(http, _texto('t1', 'já fui chamado', contexto='wamid.l5')).status_code == 200
    assert _post(http, _texto('t2', 'sim', contexto='wamid.p5')).status_code == 200
    assert _post(http, _texto('t3', 'sim', contexto='wamid.de-outro-bot')).status_code == 200
    assert _post(http, _texto('t4', 'sim')).status_code == 200
    contextos = [k['wamid_contexto'] for _, k in estado['resposta']]
    assert contextos == ['wamid.p5', 'wamid.p5', 'wamid.de-outro-bot', None]


def test_botao_do_lembrete_responde_a_pergunta(cenario):
    estado, _, _, _ = cenario
    http = servico.app.test_client()
    m = {'from': '5519900001111', 'id': 'b1', 'type': 'button', 'context': {'id': 'wamid.l5'},
         'button': {'payload': 'PERG:5:SIM', 'text': 'Sim, já fui chamado'}}
    _post(http, {'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
        'metadata': {'phone_number_id': '111'}, 'messages': [m]}}]}]})
    (a, k), = estado['resposta']
    assert a == ('SIM', 'BOTAO') and k['id_pergunta'] == 5


# ---------------------------------------------------------------- saúde, log de início e retenção

def test_saude_e_log_de_inicio_mostram_os_templates_em_uso(cenario, monkeypatch):
    monkeypatch.setitem(servico.CONFIG, 'template_hora', 'alerta_tempo_cliente_hora')
    d = servico.app.test_client().get('/interno/saude', headers={'X-Painel-Token': 'p' * 40}).get_json()
    t = d['templates_pergunta']
    assert t['em_uso'] == {'1h/2h': 'pergunta_curta', '3h': 'pergunta_curta_3h',
                           'lembrete_2h': 'lembrete_pergunta', 'lembrete_3h': 'lembrete_pergunta_3h'}
    assert (t['hora'], t['antigo'], t['lembrete_2h_minutos'], t['lembrete_3h_antes_minutos']) == (
        'alerta_tempo_cliente_hora', 'alerta_tempo_cliente', 30, 5)
    texto = servico.descrever_templates()
    assert '1h/2h = pergunta_curta (curto)' in texto and '3h = pergunta_curta_3h (curto)' in texto
    assert 'lembrete 2h = lembrete_pergunta (30 min depois do envio)' in texto
    assert 'lembrete 3h = lembrete_pergunta_3h (5 min antes do fim do prazo)' in texto


def test_log_de_inicio_sem_as_chaves_novas(monkeypatch):
    for chave in ('template_pergunta', 'template_pergunta_3h', 'template_lembrete', 'template_lembrete_3h',
                  'template_hora', 'template_3h'):
        monkeypatch.setitem(servico.CONFIG, chave, '')
    assert servico.descrever_templates() == ('1h/2h = NÃO CONFIGURADO (perguntas de 1h/2h falham); '
                                             '3h = alerta_tempo_cliente (antigo); lembrete 2h = desligado; '
                                             'lembrete 3h = desligado')


@pytest.mark.parametrize('valor, esperado', [('', 30), ('20', 20), ('0', 30), ('abc', 30), ('601', 30), (' 45 ', 45)])
def test_minutos_do_env(valor, esperado):
    assert servico._minutos(valor, 30) == esperado


def test_cliente_do_servico_le_as_chaves_novas(monkeypatch):
    monkeypatch.setattr(servico, '_cliente', None)
    for chave, valor in {**CURTOS, **LEMBRETES}.items():
        monkeypatch.setitem(servico.CONFIG, chave, valor)
    cli = servico.cliente_whatsapp()
    assert (cli.template_pergunta, cli.template_pergunta_3h, cli.template_lembrete, cli.template_lembrete_3h) == (
        'pergunta_curta', 'pergunta_curta_3h', 'lembrete_pergunta', 'lembrete_pergunta_3h')
    monkeypatch.setattr(servico, '_cliente', None)


def test_registro_das_perguntas_segue_a_retencao(cenario, monkeypatch):
    _, relogio, cli, _ = cenario
    _enviar(monkeypatch, cli, _pendente(5, 2, 30))
    relogio['agora'] = T0 + timedelta(days=31)
    servico.registro.limpar()
    assert servico.registro.perguntas_sem_lembrete([2, 3], T0 - timedelta(days=1)) == {}
