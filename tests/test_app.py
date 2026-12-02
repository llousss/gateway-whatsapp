import hashlib
import hmac
import json

import pytest

import app as servico
import banco
import whatsapp


class ClienteFalso:
    def __init__(self, falhar=False):
        self.perguntas, self.textos, self.horas, self.falhar = [], [], [], falhar

    def enviar_pergunta(self, telefone, id_pergunta, nome, placa, cliente, operacao, hora=3, prazo=None):
        if self.falhar:
            raise whatsapp.ErroEnvio('HTTP 400 132001 template')
        self.perguntas.append((telefone, id_pergunta, nome, placa, cliente, operacao))
        self.horas.append((hora, prazo))
        return f'wamid.{id_pergunta}'

    def enviar_texto(self, telefone, texto):
        self.textos.append((telefone, texto))
        return 'wamid.txt'


@pytest.fixture
def falsos(monkeypatch):
    chamadas = {'envio': [], 'resposta': []}
    respostas = {'valor': {'RESULTADO': 'REGISTRADA', 'ID': 5, 'PLACA': 'ABC-1D23', 'TIPO_OPERACAO': 'DESCARGA',
                           'CLIENTE_NOME': 'CLIENTE ALFA', 'RESPOSTA': 'SIM'}}
    monkeypatch.setattr(banco, 'perguntas_pendentes', lambda: [
        {'ID': 5, 'PLACA': 'ABC-1D23', 'TIPO_OPERACAO': 'DESCARGA', 'CLIENTE_NOME': 'CLIENTE ALFA ', 'MOTORISTA_ID': 77,
         'NOME_MOTORISTA': 'JOSE DA SILVA', 'TELEFONE': '019988887777', 'TENTATIVAS': 0}])
    monkeypatch.setattr(banco, 'registrar_envio', lambda *a, **k: chamadas['envio'].append((a, k)))

    def resposta(*a, **k):
        chamadas['resposta'].append((a, k))
        return respostas['valor']
    monkeypatch.setattr(banco, 'registrar_resposta', resposta)
    cliente = ClienteFalso()
    monkeypatch.setattr(servico, 'cliente_whatsapp', lambda: cliente)
    servico._vistas.clear()
    return chamadas, respostas, cliente


def _assinar(corpo):
    return 'sha256=' + hmac.new(b'segredo-teste', corpo, hashlib.sha256).hexdigest()


def _post(cliente_http, dados, assinatura=None):
    corpo = json.dumps(dados).encode()
    return cliente_http.post('/webhook', data=corpo, content_type='application/json',
                             headers={'X-Hub-Signature-256': assinatura or _assinar(corpo)})


def _botao(payload, wamid='w1', de='5519900001111'):
    return {'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
        'metadata': {'phone_number_id': '111'},
        'messages': [{'from': de, 'id': wamid, 'type': 'button', 'button': {'payload': payload, 'text': 'Sim'}}]}}]}]}


def _texto(body, wamid='t1', de='5519900001111'):
    return {'object': 'whatsapp_business_account', 'entry': [{'changes': [{'field': 'messages', 'value': {
        'metadata': {'phone_number_id': '111'},
        'messages': [{'from': de, 'id': wamid, 'type': 'text', 'text': {'body': body}}]}}]}]}


@pytest.fixture
def http():
    return servico.app.test_client()


def test_verificacao_do_webhook(http):
    ok = http.get('/webhook?hub.mode=subscribe&hub.verify_token=verifica-teste&hub.challenge=123')
    assert ok.status_code == 200 and ok.data == b'123'
    assert http.get('/webhook?hub.mode=subscribe&hub.verify_token=errado&hub.challenge=123').status_code == 403
    assert http.get('/webhook').status_code == 403


def test_webhook_sem_assinatura_valida_e_recusado(http, falsos):
    chamadas, _, _ = falsos
    r = _post(http, _botao('PERG:5:SIM'), assinatura='sha256=' + '0' * 64)
    assert r.status_code == 403 and chamadas['resposta'] == []
    r = http.post('/webhook', data=b'{}', content_type='application/json')
    assert r.status_code == 403


def test_botao_grava_resposta_e_confirma(http, falsos):
    chamadas, _, cliente = falsos
    r = _post(http, _botao('PERG:5:SIM'))
    assert r.status_code == 200
    (args, kwargs), = chamadas['resposta']
    assert args == ('SIM', 'BOTAO') and kwargs['id_pergunta'] == 5 and kwargs['telefone_chave'] == '1900001111'
    assert cliente.textos == [('5519900001111', 'Obrigado! Registramos que você já foi chamado para a descarga do veículo ABC-1D23.')]


def test_mesma_mensagem_entregue_duas_vezes_e_tratada_uma(http, falsos):
    chamadas, _, _ = falsos
    _post(http, _botao('PERG:5:SIM', wamid='dup'))
    _post(http, _botao('PERG:5:SIM', wamid='dup'))
    assert len(chamadas['resposta']) == 1


def test_botao_de_outra_mensagem_e_ignorado(http, falsos):
    chamadas, _, cliente = falsos
    assert _post(http, _botao('OUTRO_BOT:1')).status_code == 200
    assert chamadas['resposta'] == [] and cliente.textos == []


def test_texto_sim_nao(http, falsos):
    chamadas, respostas, cliente = falsos
    respostas['valor'] = {**respostas['valor'], 'RESPOSTA': 'NAO'}
    _post(http, _texto('ainda não'))
    (args, kwargs), = chamadas['resposta']
    assert args == ('NAO', 'TEXTO') and kwargs.get('id_pergunta') is None and kwargs['telefone_chave'] == '1900001111'
    assert 'ainda aguarda ser chamado para a descarga' in cliente.textos[0][1]
    assert 'segue contando' in cliente.textos[0][1]


def test_texto_sem_pergunta_aberta_nao_responde(http, falsos):
    _, respostas, cliente = falsos
    respostas['valor'] = {'RESULTADO': 'NAO_ENCONTRADA'}
    _post(http, _texto('sim'))
    assert cliente.textos == []


def test_texto_que_nao_e_resposta_e_ignorado(http, falsos):
    chamadas, _, cliente = falsos
    _post(http, _texto('bom dia, tudo bem?'))
    assert chamadas['resposta'] == [] and cliente.textos == []


@pytest.mark.parametrize('resultado, trecho', [('JA_RESPONDIDA', 'já estava registrada'), ('EXPIRADA', 'prazo')])
def test_confirmacoes(http, falsos, resultado, trecho):
    _, respostas, cliente = falsos
    respostas['valor'] = {**respostas['valor'], 'RESULTADO': resultado}
    _post(http, _botao('PERG:5:SIM'))
    assert trecho in cliente.textos[0][1]


def test_erro_no_banco_devolve_500_para_a_meta_tentar_de_novo(http, falsos, monkeypatch):
    chamadas, _, _ = falsos

    def quebra(*a, **k):
        raise banco.ErroBanco('sem conexão com o banco')
    monkeypatch.setattr(banco, 'registrar_resposta', quebra)
    assert _post(http, _botao('PERG:5:SIM', wamid='r1')).status_code == 500
    monkeypatch.setattr(banco, 'registrar_resposta', lambda *a, **k: chamadas['resposta'].append(a) or
                        {'RESULTADO': 'REGISTRADA', 'RESPOSTA': 'SIM'})
    assert _post(http, _botao('PERG:5:SIM', wamid='r1')).status_code == 200  # a nova tentativa é tratada
    assert len(chamadas['resposta']) == 1


def test_envio_em_validacao_vai_so_para_o_telefone_de_teste(falsos):
    chamadas, _, cliente = falsos
    assert servico.enviar_pendentes(cliente) == 1
    telefone, id_pergunta, nome, placa, cli, op = cliente.perguntas[0]
    assert telefone == '5519900001111'            # WA_TELEFONE_VALIDACAO, não o do motorista
    assert (id_pergunta, placa, cli, op) == (5, 'ABC-1D23', 'CLIENTE ALFA', 'descarga')
    assert nome.startswith('Jose [teste')
    (args, kwargs), = chamadas['envio']
    assert args == (5, True) and kwargs['wamid'] == 'wamid.5' and kwargs['telefone_chave'] == '1900001111'


def test_envio_em_producao_vai_para_o_motorista(falsos, monkeypatch):
    _, _, cliente = falsos
    monkeypatch.setitem(servico.CONFIG, 'validacao', False)
    servico.enviar_pendentes(cliente)
    assert cliente.perguntas[0][0] == '5519988887777' and cliente.perguntas[0][2] == 'Jose'


def test_falha_no_envio_e_gravada(falsos):
    chamadas, _, _ = falsos
    servico.enviar_pendentes(ClienteFalso(falhar=True))
    (args, kwargs), = chamadas['envio']
    assert args == (5, False) and '132001' in kwargs['erro']


def test_telefone_invalido_conta_como_falha(falsos, monkeypatch):
    chamadas, _, cliente = falsos
    monkeypatch.setitem(servico.CONFIG, 'validacao', False)
    monkeypatch.setattr(banco, 'perguntas_pendentes', lambda: [{'ID': 9, 'TELEFONE': '123', 'TIPO_OPERACAO': 'CARGA'}])
    servico.enviar_pendentes(cliente)
    assert cliente.perguntas == [] and chamadas['envio'][0][1]['erro'] == 'telefone inválido'


def test_validacao_sem_telefone_de_teste_nao_sobe(monkeypatch):
    monkeypatch.setitem(servico.CONFIG, 'telefone_validacao', '')
    assert any('WA_TELEFONE_VALIDACAO' in f for f in servico.conferir_config())


def test_envio_aceito_mas_nao_gravado_nao_reenvia(falsos, monkeypatch):
    chamadas, _, cliente = falsos
    estado = {'quebrado': True}

    def registrar(*a, **k):
        if estado['quebrado'] and a[1]:
            raise banco.ErroBanco('timeout')
        chamadas['envio'].append((a, k))
    monkeypatch.setattr(banco, 'registrar_envio', registrar)
    pendente = banco.perguntas_pendentes()
    # como no banco: depois de gravado o envio ('E'), a pergunta sai da lista de pendentes
    monkeypatch.setattr(banco, 'perguntas_pendentes', lambda: [] if chamadas['envio'] else pendente)
    servico._sem_registro.clear()
    servico.enviar_pendentes(cliente)
    servico.enviar_pendentes(cliente)          # pergunta continua 'P' no banco, mas não sai de novo
    assert len(cliente.perguntas) == 1
    estado['quebrado'] = False
    servico.enviar_pendentes(cliente)          # banco voltou: grava o envio que faltava
    assert len(cliente.perguntas) == 1 and chamadas['envio'][0][1]['wamid'] == 'wamid.5'
    assert servico._sem_registro == {}


def test_texto_respondendo_mensagem_passa_o_contexto(http, falsos):
    chamadas, _, _ = falsos
    dados = _texto('sim')
    dados['entry'][0]['changes'][0]['value']['messages'][0]['context'] = {'id': 'wamid.OUTRO_BOT'}
    _post(http, dados)
    assert chamadas['resposta'][0][1]['wamid_contexto'] == 'wamid.OUTRO_BOT'


def test_erro_inesperado_tambem_libera_o_retry(http, falsos, monkeypatch):
    def quebra(*a, **k):
        raise KeyError('x')
    monkeypatch.setattr(banco, 'registrar_resposta', quebra)
    assert _post(http, _botao('PERG:5:SIM', wamid='k1')).status_code == 500
    assert 'k1' not in servico._vistas


def test_saude_nao_responde_pelo_tunel(http):
    assert http.get('/saude', headers={'Cf-Connecting-Ip': '1.2.3.4'}).status_code == 404


def test_saude_nao_expoe_configuracao(http):
    dados = http.get('/saude').get_json()
    assert dados['modo_validacao'] is True
    texto = json.dumps(dados)
    assert 'token-teste' not in texto and 'segredo-teste' not in texto and '19900001111' not in texto


def test_banco_so_chama_as_procedures_da_pergunta():
    for sql in banco.COMANDOS:
        assert sql.startswith('EXEC dbo.sp_pergunta')
        assert '?' in sql or sql.endswith('pendentes')
